"""Load only the caller's personal tools; never publish them in the global cache."""

from __future__ import annotations

import asyncio
import functools
import inspect
import threading
from typing import TYPE_CHECKING

from langchain_core.tools import ToolException

from deerflow.mcp.personal_access import require_personal_mcp_access
from deerflow.mcp.user_config import PersonalMcpConfigSnapshot, load_user_mcp_config, load_user_mcp_config_if_changed
from deerflow.runtime.user_context import AUTO, _AutoSentinel, resolve_runtime_owner
from deerflow.tools.mcp_metadata import get_mcp_source
from deerflow.tools.sync import make_sync_tool_wrapper

if TYPE_CHECKING:
    from deerflow.mcp.tools import McpDiscoveryStatus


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


async def _load(owner: str, config, discovery_status: McpDiscoveryStatus | None = None):
    from deerflow.mcp.tools import get_mcp_tools

    tools = await get_mcp_tools(config, personal_user_id=owner, discovery_status=discovery_status)
    return [_guard(tool, owner, source["server_name"]) for tool in tools if (source := get_mcp_source(tool))]


def personal_catalog_current(owner: str | None, servers: tuple[str, ...] | None) -> bool:
    """Personal runtime names include the owner and the literal connection revision."""
    if servers is None:
        return True
    if not owner:
        return False
    try:
        return tuple(load_user_mcp_config(owner).mcp_servers) == servers
    except Exception:
        # Assembly handles and reports an unreadable personal configuration.
        return False


def get_user_mcp_tools(owner: str | None | _AutoSentinel = AUTO, *, discovery_status: McpDiscoveryStatus | None = None):
    """Discover from one literal snapshot, with an ownership check on every call.

    Deliberately keep personal discovery out of the deployment's singleton
    cache. Stdio session reuse remains owner/thread/revision-scoped.
    """
    if isinstance(owner, _AutoSentinel):
        owner = resolve_runtime_owner(None)
    if not owner:
        from deerflow.config.extensions_config import ExtensionsConfig

        return [], ExtensionsConfig()
    config = load_user_mcp_config(owner)
    if discovery_status is not None:
        # Capture even the empty catalog so adding the first connection is visible.
        discovery_status["personal_servers"] = tuple(config.mcp_servers)
    if not config.get_enabled_mcp_servers():
        return [], config
    tools = make_sync_tool_wrapper(_load, "personal MCP discovery")(owner, config, discovery_status)
    return tools, config
