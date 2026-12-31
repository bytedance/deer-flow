"""Exact-name MCP calls used by the durable ordinary-task driver."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext
from datetime import timedelta
from functools import partial
from typing import Any, Literal

from deerflow.config.extensions_config import ExtensionsConfig, McpServerConfig
from deerflow.config.paths import get_paths
from deerflow.mcp.agent_auth import McpAgentAuthorizationError, bind_task_agent_authority, http_destination_digest, validate_task_agent_reference
from deerflow.mcp.client import build_server_params
from deerflow.mcp.context_headers import build_context_headers_interceptor
from deerflow.mcp.headers import apply_header_overrides
from deerflow.mcp.interceptors import build_mcp_tool_interceptors
from deerflow.mcp.oauth import OAuthTokenManager, build_oauth_tool_interceptor
from deerflow.mcp.personal_access import require_personal_mcp_access
from deerflow.mcp.session_pool import (
    MCPPoolDomain,
    MCPSessionPool,
    call_pooled_session_tool,
    get_session_pool,
    normalized_connection_fingerprint,
)
from deerflow.mcp.stdio_workspace import ensure_stdio_tmp_dir
from deerflow.mcp.tasks.ordinary import McpTaskConnectionUnavailableError, task_control_context
from deerflow.mcp.tasks.runtime import get_mcp_task_oauth_token_manager
from deerflow.mcp.user_config import PersonalMcpConfigSnapshot, load_user_mcp_config_if_changed
from deerflow.mcp.user_scoped_auth import build_user_scoped_auth_interceptor, get_http_user_auth
from deerflow.mcp_scope import mcp_session_scope_key
from deerflow.runtime.user_context import DEFAULT_USER_ID, bind_embedded_user, bind_execution_proof, get_authenticated_user_id

logger = logging.getLogger(__name__)
# Cached callers retain personal credentials and OAuth state in memory.
_MAX_PERSONAL_CALLERS = 128


def _prepare_stdio_connection(
    connection: dict[str, Any],
    *,
    user_id: str,
    thread_id: str,
) -> dict[str, Any]:
    paths = get_paths()
    paths.ensure_thread_dirs(thread_id, user_id=user_id)
    work_dir = paths.sandbox_work_dir(thread_id, user_id=user_id)
    tmp_dir = ensure_stdio_tmp_dir(work_dir)

    prepared = dict(connection)
    prepared.setdefault("cwd", str(work_dir))
    env = dict(prepared.get("env") or {})
    env.setdefault("TMPDIR", str(tmp_dir))
    env.setdefault("TMP", str(tmp_dir))
    env.setdefault("TEMP", str(tmp_dir))
    prepared["env"] = env
    return prepared


class McpTaskToolCaller:
    """Call configured raw MCP tools without exposing them back to the Agent."""

    def __init__(
        self,
        extensions_config: ExtensionsConfig,
        *,
        oauth_token_manager: OAuthTokenManager | None = None,
        connection_scope: Literal["deployment", "personal"] = "deployment",
    ) -> None:
        self._extensions_config = extensions_config
        self._personal_callers: OrderedDict[str, tuple[PersonalMcpConfigSnapshot, McpTaskToolCaller | None]] = OrderedDict()
        self._personal_callers_lock = threading.Lock()
        self._oauth_token_manager = oauth_token_manager or get_mcp_task_oauth_token_manager(extensions_config)
        context_headers_interceptor = build_context_headers_interceptor(extensions_config)
        # Built once so the two chains keep an identical interceptor order and a
        # custom ``mcpInterceptors`` builder is invoked exactly once.
        self._user_auth = build_user_scoped_auth_interceptor(extensions_config)
        self._submit_interceptors = build_mcp_tool_interceptors(
            extensions_config,
            connection_scope=connection_scope,
            oauth_builder=lambda config: build_oauth_tool_interceptor(
                config,
                token_manager=self._oauth_token_manager,
            ),
            user_auth_builder=lambda _config: self._user_auth,
            context_headers_builder=lambda _config: context_headers_interceptor,
        )
        # Only inline submission has a live tool runtime. Status and cancel
        # must use configured credentials even if another run drives the worker.
        if context_headers_interceptor is None:
            self._interceptors = self._submit_interceptors
        else:
            self._interceptors = [interceptor for interceptor in self._submit_interceptors if interceptor is not context_headers_interceptor]

    def _configured_server(self, server_name: str) -> McpServerConfig:
        server_config = self._extensions_config.get_enabled_mcp_servers().get(server_name)
        if server_config is None:
            raise McpTaskConnectionUnavailableError(f"MCP task server {server_name!r} is missing or disabled in the startup configuration")
        return server_config

    def deployment_destination_digest(self, server_name: str) -> str:
        """Identify the configured target before adding workspace or runtime credentials."""
        server = self._configured_server(server_name)
        if server.type in ("http", "sse"):
            return http_destination_digest(server)
        try:
            connection = build_server_params(server_name, server)
        except ValueError:
            raise McpTaskConnectionUnavailableError(f"MCP task server {server_name!r} has invalid launch settings") from None
        return normalized_connection_fingerprint(connection)

    async def call_tool(
        self,
        *,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        user_id: str | None,
        thread_id: str,
        thread_incarnation: str | None = None,
        request_scoped_headers: bool = False,
        submit_runtime: Any | None = None,
        connection_scope: Literal["deployment", "personal"] = "deployment",
        agent_auth: dict[str, Any] | None = None,
    ) -> Any:
        """Call a raw MCP tool.

        ``request_scoped_headers`` opts this call into the ``headers_from_context``
        interceptor. Only the durable *submit* may set it: submit is awaited
        inside the Agent run that carries the secrets, while status and cancel
        run after that run ended. ``connection_scope`` is captured in the task
        binding, so an equal deployment server name cannot change its owner.
        """
        # A host task can inherit a request user independently of a graph.
        # Direct status and cancel calls have the same scope as the driver.
        scope: AbstractContextManager = nullcontext()
        if not request_scoped_headers:
            scope = task_control_context(user_id)
        elif user_id is None:
            scope = bind_embedded_user(None, None, None)
        try:
            if connection_scope == "personal" and agent_auth is not None:
                raise McpAgentAuthorizationError("Personal MCP tasks cannot use deployment agent credentials")
            if user_id is None and agent_auth is not None:
                raise McpTaskConnectionUnavailableError("Anonymous MCP tasks cannot use agent credentials")
            authority = await validate_task_agent_reference(user_id, server_name, agent_auth) if user_id is not None else None
            # The live grant and the caller's startup snapshot can differ. Only
            # an agent-authenticated HTTP connection checks the grant's destination.
            if authority is not None and not self._configured_server(server_name).agent_auth:
                raise McpTaskConnectionUnavailableError("MCP task server no longer uses agent credentials")
            # A worker can inherit the driving host's context, but a stored
            # owner is never proof of an authenticated foreground request.
            proof = get_authenticated_user_id() if request_scoped_headers else None
            with scope, bind_task_agent_authority(authority), bind_execution_proof(user_id, proof):
                caller = self
                if connection_scope == "personal":
                    if user_id is None:
                        raise McpTaskConnectionUnavailableError("Personal MCP tasks require an owner")
                    caller = await asyncio.to_thread(self._personal_caller_for, user_id, server_name)
                    await require_personal_mcp_access(user_id, caller._extensions_config.mcp_servers[server_name])
                elif connection_scope != "deployment":
                    raise ValueError("Invalid MCP task connection scope")
                return await caller._call_configured_tool(
                    server_name=server_name,
                    tool_name=tool_name,
                    arguments=arguments,
                    user_id=user_id,
                    thread_id=thread_id,
                    thread_incarnation=thread_incarnation,
                    request_scoped_headers=request_scoped_headers,
                    submit_runtime=submit_runtime if request_scoped_headers else None,
                    connection_scope=connection_scope,
                )
        except McpAgentAuthorizationError as exc:
            raise McpTaskConnectionUnavailableError(str(exc)) from None

    def _personal_caller_for(self, user_id: str, server_name: str) -> McpTaskToolCaller:
        with self._personal_callers_lock:
            previous = self._personal_callers.get(user_id)
            snapshot = load_user_mcp_config_if_changed(user_id, previous[0] if previous else None)
            caller = previous[1] if previous and previous[0] is snapshot else None
            self._personal_callers[user_id] = (snapshot, caller)
            self._personal_callers.move_to_end(user_id)
            if len(self._personal_callers) > _MAX_PERSONAL_CALLERS:
                self._personal_callers.popitem(last=False)
            server = snapshot.config.mcp_servers.get(server_name)
            if server is None or not server.enabled:
                raise McpTaskConnectionUnavailableError("Personal MCP task connection is missing, disabled or changed")
            if caller is None:
                # A personal name can equal a deployment name. Never consult
                # the deployment OAuth state or startup snapshot for this path.
                caller = McpTaskToolCaller(snapshot.config, oauth_token_manager=OAuthTokenManager.from_extensions_config(snapshot.config, owner_user_id=user_id), connection_scope="personal")
                self._personal_callers[user_id] = (snapshot, caller)
            return caller

    async def _call_configured_tool(
        self,
        *,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        user_id: str | None,
        thread_id: str,
        thread_incarnation: str | None,
        request_scoped_headers: bool,
        submit_runtime: Any | None,
        connection_scope: MCPPoolDomain,
    ) -> Any:
        is_background_call = not request_scoped_headers
        interceptors = self._interceptors if is_background_call else self._submit_interceptors
        server_config = self._configured_server(server_name)
        # A restart can replace a static connection with a user-mapped one.
        user_auth = get_http_user_auth(server_config)
        if user_id is None and (user_auth is not None or server_config.agent_auth or server_config.uses_user_scoped_stdio_auth):
            raise McpTaskConnectionUnavailableError("Anonymous MCP tasks cannot use owner credentials")
        connection = build_server_params(server_name, server_config)
        transport = connection.get("transport", "stdio")
        scope_key = mcp_session_scope_key(
            user_id=user_id,
            thread_id=thread_id,
            thread_incarnation=thread_incarnation,
        )

        if transport == "stdio":
            pool = get_session_pool()
            binding = None
            if isinstance(pool, MCPSessionPool):
                # Resolve the opaque binding from the base connection before
                # per-call workspace cwd/TMP variables are added. Direct unit
                # tests may inject a lightweight fake pool; the production
                # singleton always takes the binding-aware path.
                binding = pool.ensure_binding(
                    server_name,
                    normalized_connection_fingerprint(connection),
                    domain=connection_scope,
                )
            connection = await asyncio.to_thread(
                _prepare_stdio_connection,
                connection,
                user_id=user_id or DEFAULT_USER_ID,
                thread_id=thread_id,
            )
            session_init_timeout = server_config.session_init_timeout
            if binding is not None:
                session_request = pool.get_session(
                    server_name,
                    scope_key,
                    connection,
                    binding=binding,
                )
            elif connection_scope == "deployment":
                session_request = pool.get_session(server_name, scope_key, connection)
            else:
                session_request = pool.get_session(server_name, scope_key, connection, domain=connection_scope)
            if session_init_timeout is not None:
                try:
                    session = await asyncio.wait_for(
                        session_request,
                        timeout=session_init_timeout,
                    )
                except TimeoutError:
                    logger.warning(
                        "MCP task session initialization for server '%s' timed out after %.1fs",
                        server_name,
                        session_init_timeout,
                    )
                    raise
            else:
                session = await session_request
            return await self._invoke(
                session=session,
                pool=pool,
                scope_key=scope_key,
                connection=connection,
                server_name=server_name,
                tool_name=tool_name,
                arguments=arguments,
                timeout_seconds=server_config.tool_call_timeout,
                session_init_timeout_seconds=None,
                persistent_session=True,
                submit_runtime=submit_runtime,
                interceptors=interceptors,
                connection_scope=connection_scope,
            )

        authorization = None if server_config.agent_auth else await self._oauth_token_manager.get_authorization_header(server_name)
        if authorization:
            connection["headers"] = apply_header_overrides(
                connection.get("headers") or {},
                {"Authorization": authorization},
            )
        # The wrapper has already resolved the execution owner. A direct
        # submit may have no ambient graph runtime, or a different host user.
        if user_auth is not None and self._user_auth is not None:
            interceptors = [partial(item, task_owner=user_id) if item is self._user_auth else item for item in interceptors]
        return await self._invoke(
            session=None,
            pool=None,
            scope_key=scope_key,
            connection=connection,
            server_name=server_name,
            tool_name=tool_name,
            arguments=arguments,
            timeout_seconds=server_config.tool_call_timeout,
            session_init_timeout_seconds=server_config.session_init_timeout,
            persistent_session=False,
            submit_runtime=submit_runtime,
            interceptors=interceptors,
            connection_scope=connection_scope,
        )

    async def _invoke(
        self,
        *,
        session: Any | None,
        pool: MCPSessionPool | None,
        scope_key: str,
        connection: dict[str, Any],
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout_seconds: float | None,
        session_init_timeout_seconds: float | None,
        persistent_session: bool,
        submit_runtime: Any | None,
        interceptors: list[Any],
        connection_scope: MCPPoolDomain,
    ) -> Any:
        from langchain_mcp_adapters.interceptors import MCPToolCallRequest
        from langchain_mcp_adapters.sessions import create_session

        async def execute(request: MCPToolCallRequest) -> Any:
            call_kwargs: dict[str, Any] = {}
            if timeout_seconds:
                call_kwargs["read_timeout_seconds"] = timedelta(seconds=timeout_seconds)

            if persistent_session:
                assert session is not None and pool is not None
                if request.headers:
                    if isinstance(request.headers, Mapping):
                        call_kwargs["meta"] = {"headers": dict(request.headers)}
                    else:
                        logger.warning(
                            "Ignoring MCP interceptor headers with unsupported type: %s",
                            type(request.headers).__name__,
                        )
                domain_kwargs = {"domain": connection_scope} if connection_scope != "deployment" else {}
                return await call_pooled_session_tool(
                    session,
                    pool,
                    server_name=server_name,
                    scope_key=scope_key,
                    tool_name=request.name,
                    arguments=request.args,
                    call_kwargs=call_kwargs,
                    **domain_kwargs,
                )

            effective_connection = dict(connection)
            if request.headers:
                effective_connection["headers"] = apply_header_overrides(
                    effective_connection.get("headers") or {},
                    dict(request.headers),
                )
            captured: BaseException | None = None
            call_result: Any | None = None
            # Bound transport entry and initialization together, keeping the
            # adapter's AnyIO context managers in the same task for cleanup.
            try:
                async with (
                    asyncio.timeout(session_init_timeout_seconds) as init_timeout,
                    create_session(effective_connection) as remote_session,
                ):
                    await remote_session.initialize()
                    # Tool calls have their own independent timeout below.
                    init_timeout.reschedule(None)
                    try:
                        call = remote_session.call_tool(
                            request.name,
                            request.args,
                            **call_kwargs,
                        )
                        if timeout_seconds:
                            call_result = await asyncio.wait_for(
                                call,
                                timeout=timeout_seconds,
                            )
                        else:
                            call_result = await call
                    except BaseException as exc:  # preserve adapter disconnect semantics
                        captured = exc
            except TimeoutError:
                if not init_timeout.expired():
                    raise
                raise TimeoutError(f"MCP task session initialization for server {server_name!r} timed out after {session_init_timeout_seconds}s") from None
            if captured is not None:
                raise captured
            if call_result is None:
                raise RuntimeError(f"MCP task tool {request.name!r} returned no result")
            return call_result

        handler = execute
        for interceptor in reversed(interceptors):
            inner = handler

            async def wrapped(request: Any, _interceptor: Any = interceptor, _inner: Any = inner) -> Any:
                return await _interceptor(request, _inner)

            handler = wrapped

        return await handler(
            MCPToolCallRequest(
                name=tool_name,
                args=arguments,
                server_name=server_name,
                runtime=submit_runtime,
            )
        )
