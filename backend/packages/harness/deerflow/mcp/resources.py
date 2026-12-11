"""Run-scoped access to text resources returned by deployment MCP tools."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware
from langchain_core.tools import BaseTool, ToolException
from mcp.types import TextResourceContents

from deerflow.constants import MCP_RESOURCE_READER_USE
from deerflow.constants import MCP_RESOURCE_RUN_CONTEXT_KEY as MCP_RESOURCE_RUN_CONTEXT_KEY
from deerflow.mcp.session_pool import StaleMCPBindingError, StaleMCPSessionError, _is_mcp_transport_disconnect, read_pooled_session_resource
from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY, mcp_session_scope_key, runtime_thread_incarnation

if TYPE_CHECKING:
    from langgraph.prebuilt.tool_node import ToolCallRequest
    from mcp import ClientSession
    from pydantic import AnyUrl

    from deerflow.config.app_config import AppConfig
    from deerflow.guardrails.middleware import GuardrailMiddleware
    from deerflow.mcp.session_pool import MCPSessionPool, ServerBinding
    from deerflow.tools.types import Runtime

logger = logging.getLogger(__name__)

_MAX_HANDLES = 64
_MAX_TEXT_BYTES = 32 * 1024
_MAX_READ_SECONDS = 15
_NON_RESOURCE_SCHEMES = frozenset({"file", "http", "https", "ws", "wss", "ftp", "ftps", "data", "blob"})
_STALE_HANDLE = "MCP resource handle is unavailable. Call the source MCP tool again for a fresh link."


@dataclass(frozen=True, slots=True)
class _SourceCall:
    run: McpResourceRun
    tool: BaseTool
    call: dict[str, Any]
    guards: tuple[GuardrailMiddleware, ...]
    app_config: AppConfig


@dataclass(frozen=True, slots=True)
class _Resource:
    source: _SourceCall
    pool: MCPSessionPool
    binding: ServerBinding
    session: ClientSession
    uri: AnyUrl
    timeout: float

    def verify_source(self) -> bool:
        from deerflow.config.app_config import get_app_config
        from deerflow.mcp.cache import verify_mcp_resource_source

        # Providers belong to the graph's build. A changed operator policy
        # requires a new build before these providers can authorize a read.
        config = get_app_config(use_runtime_override=False)
        admitted = self.source.app_config
        if config.authorization != admitted.authorization or config.guardrails != admitted.guardrails or config.hitl_approval != admitted.hitl_approval:
            return False
        if not any(tool.use == MCP_RESOURCE_READER_USE for tool in config.tools):
            return False
        return verify_mcp_resource_source(self.pool, self.binding, self.source.tool)


@dataclass(slots=True)
class _SourceCallScope:
    source: _SourceCall | None


_source_call: ContextVar[_SourceCallScope | None] = ContextVar("mcp_resource_source_call", default=None)


def get_mcp_resource_run(context: object) -> McpResourceRun | None:
    if not isinstance(context, Mapping) or context.get("is_subagent") or context.get("is_bootstrap"):
        return None
    run = context.get(MCP_RESOURCE_RUN_CONTEXT_KEY)
    return run if isinstance(run, McpResourceRun) and run.matches_context(context) else None


class McpResourceSourceMiddleware(AgentMiddleware):
    """Capture the bound tool and arguments that passed the lead's access checks."""

    def __init__(self, guards: tuple[GuardrailMiddleware, ...], app_config: AppConfig) -> None:
        self.guards = guards
        self.app_config = app_config

    def _can_recheck(self, name: str, context: dict[str, Any]) -> bool:
        approval = self.app_config.hitl_approval
        if not approval.enabled:
            return True
        from deerflow.approvals.policy import resolve_mode

        if name in approval.deny_tools or name in approval.always_ask_tools:
            return False
        return resolve_mode(approval, context) == "full" or name in approval.allow_tools or (not approval.review_unknown_tools and name not in approval.tools)

    async def awrap_tool_call(self, request: ToolCallRequest, handler):
        from deerflow.tools.mcp_metadata import get_mcp_source

        context = request.runtime.context
        run = get_mcp_resource_run(context)
        source = get_mcp_source(request.tool)
        if run is None or source is None or source["transport"] != "stdio" or not self._can_recheck(request.tool.name, context):
            return await handler(request)
        scope = _SourceCallScope(_SourceCall(run, request.tool, deepcopy(request.tool_call), self.guards, self.app_config))
        token = _source_call.set(scope)
        try:
            return await handler(request)
        finally:
            # A session owner task may inherit this context and outlive the call.
            scope.source = None
            _source_call.reset(token)


class McpResourceRun:
    """Host-owned registry for one worker execution and its owner/thread scope."""

    def __init__(
        self,
        user_id: str,
        thread_id: str,
        thread_incarnation: str | None,
        run_id: str,
        *,
        owns_run: Callable[[], bool],
    ) -> None:
        self._identity = (user_id, thread_id, thread_incarnation, run_id)
        self._scope_key = mcp_session_scope_key(user_id=user_id, thread_id=thread_id, thread_incarnation=thread_incarnation)
        self._owns_run = owns_run
        self._closed = False
        self._resources: dict[str, _Resource] = {}
        self._handles: dict[tuple[int, int, str], str] = {}

    def matches_context(self, context: Mapping) -> bool:
        user_id, thread_id, incarnation, run_id = self._identity
        return (
            not self._closed
            and self._owns_run()
            and context.get("user_id") == user_id
            and context.get("thread_id") == thread_id
            and context.get("run_id") == run_id
            and THREAD_INCARNATION_CONTEXT_KEY in context
            and context[THREAD_INCARNATION_CONTEXT_KEY] == incarnation
        )

    def matches_runtime(self, runtime: Runtime) -> bool:
        from deerflow.runtime.user_context import resolve_runtime_user_id

        if get_mcp_resource_run(runtime.context) is not self or resolve_runtime_user_id(runtime) != self._identity[0]:
            return False
        try:
            return runtime_thread_incarnation(runtime) == self._identity[2]
        except RuntimeError:
            return False

    def close(self) -> None:
        self._closed = True
        self._resources.clear()
        self._handles.clear()

    def annotate(
        self,
        content: list[dict[str, Any]],
        links: list[tuple[int, AnyUrl]],
        *,
        runtime: Runtime,
        scope_key: str,
        source_tool: BaseTool,
        session: ClientSession,
        pool: MCPSessionPool,
        binding: ServerBinding,
        tool_timeout: float | None,
    ) -> None:
        scope = _source_call.get()
        source = scope.source if scope is not None else None
        if source is None or source.run is not self or source.tool is not source_tool or scope_key != self._scope_key or not self.matches_runtime(runtime):
            return
        capabilities = session.get_server_capabilities()
        if capabilities is None or capabilities.resources is None:
            return

        for index, uri in links:
            if len(uri.scheme) < 2 or uri.scheme in _NON_RESOURCE_SCHEMES:
                continue
            key = (id(source.tool), id(session), str(uri))
            handle = self._handles.get(key)
            if handle is None:
                if len(self._resources) >= _MAX_HANDLES:
                    continue
                handle = f"mcp_{uuid4().hex}"
                self._handles[key] = handle
            # A stateful server can reuse a URI for a new result. Recheck the
            # latest source arguments even when the model-visible handle stays stable.
            timeout = min(_MAX_READ_SECONDS, tool_timeout) if tool_timeout is not None else _MAX_READ_SECONDS
            self._resources[handle] = _Resource(source, pool, binding, session, uri, timeout)
            content[index]["text"] += f' Use read_mcp_resource with handle "{handle}" if you need the text.'

    async def read(self, handle: str, runtime: Runtime) -> str:
        from deerflow.guardrails.provider import GuardrailDecision

        resource = self._resources.get(handle) if self.matches_runtime(runtime) else None
        if resource is None:
            raise ToolException(_STALE_HANDLE)

        source = resource.source
        for guard in source.guards:
            try:
                request = guard.build_request(deepcopy(source.call), source.tool, runtime.context)
                decision = await guard.provider.aevaluate(request)
            except Exception as error:
                logger.warning("Could not recheck MCP resource source authorization (%s)", type(error).__name__)
                raise ToolException("MCP resource source authorization could not be verified.") from None
            if not isinstance(decision, GuardrailDecision) or decision.allow is not True:
                raise ToolException("MCP resource source authorization was denied.")

        try:
            verified = await asyncio.to_thread(resource.verify_source)
        except Exception as error:
            logger.warning("Could not verify the MCP resource source configuration (%s)", type(error).__name__)
            verified = False
        if not verified or self._resources.get(handle) is not resource or not self.matches_runtime(runtime):
            raise ToolException(_STALE_HANDLE)

        try:
            result = await read_pooled_session_resource(
                resource.session,
                resource.pool,
                binding=resource.binding,
                scope_key=self._scope_key,
                uri=resource.uri,
                timeout=resource.timeout,
            )
        except (StaleMCPBindingError, StaleMCPSessionError):
            raise ToolException(_STALE_HANDLE) from None
        except TimeoutError:
            raise ToolException("MCP resource read timed out. You can retry this handle.") from None
        except Exception as error:
            message = _STALE_HANDLE if _is_mcp_transport_disconnect(error) else "The source MCP server could not read this resource."
            raise ToolException(message) from None

        if self._resources.get(handle) is not resource or not self.matches_runtime(runtime):
            raise ToolException(_STALE_HANDLE)
        if len(result.contents) != 1:
            raise ToolException("MCP resource must return exactly one text item.")
        item = result.contents[0]
        if not isinstance(item, TextResourceContents) or item.uri != resource.uri or not item.text:
            raise ToolException("MCP resource did not return non-empty text for the requested link.")
        try:
            if len(item.text) > _MAX_TEXT_BYTES or len(item.text.encode("utf-8")) > _MAX_TEXT_BYTES:
                raise ToolException("MCP resource text exceeds the 32 KiB limit.")
        except UnicodeEncodeError:
            raise ToolException("MCP resource text is not valid UTF-8.") from None
        return item.text
