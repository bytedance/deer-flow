"""Load only the caller's personal tools; never publish them in the global cache."""

from __future__ import annotations

import asyncio
import functools
import inspect
import threading

from langchain_core.tools import ToolException

from deerflow.capabilities.runtime import combined_mcp_config, selected_mcp_server_names
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp.personal_access import require_personal_mcp_access
from deerflow.mcp.user_config import PersonalMcpConfigSnapshot, load_user_mcp_config, load_user_mcp_config_if_changed
from deerflow.runtime.user_context import resolve_runtime_user_id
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
        if resolve_runtime_user_id(kwargs.get(runtime_parameter)) != owner:
            raise ToolException("This MCP connection belongs to another user")
        server = await asyncio.to_thread(current_connection)
        if server is None:
            raise ToolException("This personal MCP connection was changed, disabled or removed; start a new run")
        await require_personal_mcp_access(owner, server)
        return await original(*args, **kwargs)

    return tool.model_copy(update={"coroutine": invoke, "func": make_sync_tool_wrapper(invoke, tool.name)})


async def _load(owner: str, config: ExtensionsConfig):
    from deerflow.mcp.tools import get_mcp_tools

    tools = await get_mcp_tools(config, personal_user_id=owner)
    return [_guard(tool, owner, source["server_name"]) for tool in tools if (source := get_mcp_source(tool))]


def get_user_mcp_tools(*, mcp_plugins: list[str] | None = None, deployment: ExtensionsConfig | None = None):
    """Discover from one literal snapshot, with an ownership check on every call.

    Deliberately keep personal discovery out of the deployment's singleton
    cache. Stdio session reuse remains owner/thread/revision-scoped.
    """
    owner = resolve_runtime_user_id(None)
    config = load_user_mcp_config(owner)
    discovery_config = config
    if mcp_plugins is not None:
        deployment_servers = deployment.mcp_servers if deployment is not None else {}
        combined = combined_mcp_config(deployment, config) if deployment is not None else config
        selected = selected_mcp_server_names(mcp_plugins, combined)
        personal = {name: server for name, server in config.mcp_servers.items() if name in selected and name not in deployment_servers}
        discovery_config = config.model_copy(update={"mcp_servers": personal})
    if not discovery_config.get_enabled_mcp_servers():
        return [], config
    tools = make_sync_tool_wrapper(_load, "personal MCP discovery")(owner, discovery_config)
    return tools, config
