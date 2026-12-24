"""Load only the caller's personal tools; never publish them in the global cache."""

from __future__ import annotations

import asyncio
import functools
import inspect
import threading
from dataclasses import dataclass

from langchain_core.tools import ToolException

from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp.personal_access import require_personal_mcp_access
from deerflow.mcp.user_config import McpDiscoveryStatus, PersonalMcpConfigSnapshot, load_user_mcp_config, load_user_mcp_config_if_changed
from deerflow.runtime.user_context import AUTO, _AutoSentinel, resolve_runtime_owner
from deerflow.tools.mcp_metadata import get_mcp_source
from deerflow.tools.sync import make_sync_tool_wrapper


def _runtime_parameter(coroutine) -> str:
    """Name of the parameter LangGraph injects the ``ToolRuntime`` into.

    Pooled stdio wrappers expose ``deerflow_runtime`` so a business argument
    named ``runtime`` survives; HTTP/SSE tools keep ``langchain-mcp-adapters``'
    own ``runtime`` parameter.
    """
    try:
        parameters = inspect.signature(coroutine).parameters
    except (TypeError, ValueError):
        return "runtime"
    return "deerflow_runtime" if "deerflow_runtime" in parameters else "runtime"


def _guard(tool, owner: str, server_name: str):
    original = tool.coroutine
    runtime_parameter = _runtime_parameter(original)
    snapshot: PersonalMcpConfigSnapshot | None = None
    snapshot_lock = threading.Lock()

    def current_connection():
        nonlocal snapshot
        with snapshot_lock:
            snapshot = load_user_mcp_config_if_changed(owner, snapshot)
            server = snapshot.config.mcp_servers.get(server_name)
            return server if server is not None and server.enabled else None

    @functools.wraps(original)
    async def invoke(*args, **kwargs):
        if resolve_runtime_owner(kwargs.get(runtime_parameter)) != owner:
            raise ToolException("This MCP connection belongs to another user")
        server = await asyncio.to_thread(current_connection)
        if server is None:
            raise ToolException("This personal MCP connection was changed, disabled or removed; start a new run")
        await require_personal_mcp_access(owner, server)
        return await original(*args, **kwargs)

    return tool.model_copy(update={"coroutine": invoke, "func": make_sync_tool_wrapper(invoke, tool.name)})


@dataclass(frozen=True)
class McpSelection:
    personal: ExtensionsConfig
    personal_names: frozenset[str]
    deployment_names: frozenset[str] | None


def resolve_mcp_selection(owner: str | None, deployment: ExtensionsConfig, plugins: list[str] | None) -> McpSelection:
    """Resolve installation IDs before discovery, including disabled duplicates.

    Deployment runtime names take precedence. Keep the literal personal snapshot
    intact for the second read that checks for edits during discovery.
    """
    from deerflow.capabilities.runtime import selected_mcp_server_names

    personal = load_user_mcp_config(owner) if owner and plugins != [] else ExtensionsConfig()
    names = personal.get_enabled_mcp_servers().keys() - deployment.mcp_servers.keys()
    if plugins is None:
        return McpSelection(personal, frozenset(names), None)
    combined = deployment.model_copy(update={"mcp_servers": {**personal.mcp_servers, **deployment.mcp_servers}})
    selected = selected_mcp_server_names(plugins, combined)
    return McpSelection(personal, frozenset(names & selected), frozenset(deployment.mcp_servers.keys() & selected))


async def _load(owner: str, config, discovery_status: McpDiscoveryStatus | None = None, server_names: frozenset[str] | None = None):
    from deerflow.mcp.tools import get_mcp_tools

    tools = await get_mcp_tools(config, personal_user_id=owner, personal_server_names=server_names, discovery_status=discovery_status)
    return [_guard(tool, owner, source["server_name"]) for tool in tools if (source := get_mcp_source(tool))]


def get_user_mcp_tools(owner: str | None | _AutoSentinel = AUTO, *, selection: McpSelection | None = None, discovery_status: McpDiscoveryStatus | None = None):
    """Discover from one literal snapshot, with an ownership check on every call.

    Deliberately keep personal discovery out of the deployment's singleton
    cache. Stdio session reuse remains owner/thread/revision-scoped.
    """
    if isinstance(owner, _AutoSentinel):
        owner = resolve_runtime_owner(None)
    if selection is None:
        selection = resolve_mcp_selection(owner, ExtensionsConfig(), None)
    if not selection.personal_names:
        if discovery_status is not None:
            discovery_status["personal_servers"] = ()
        return [], selection.personal
    tools = make_sync_tool_wrapper(_load, "personal MCP discovery")(owner, selection.personal, discovery_status, selection.personal_names)
    return tools, selection.personal
