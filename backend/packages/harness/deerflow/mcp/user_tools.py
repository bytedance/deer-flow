"""Load only the caller's personal tools; never publish them in the global cache."""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import threading

from langchain_core.tools import ToolException

from deerflow.capabilities.runtime import selected_mcp_server_names
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp.personal_access import require_personal_mcp_access
from deerflow.mcp.user_config import PersonalMcpConfigSnapshot, load_user_mcp_config, load_user_mcp_config_if_changed
from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.tools.mcp_metadata import get_mcp_source
from deerflow.tools.sync import make_sync_tool_wrapper

logger = logging.getLogger(__name__)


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


async def _load(owner: str, config, server_names: set[str] | None = None):
    from deerflow.mcp.tools import get_mcp_tools

    tools = await get_mcp_tools(config, personal_user_id=owner, server_names=server_names)
    return [_guard(tool, owner, source["server_name"]) for tool in tools if (source := get_mcp_source(tool))]


def get_user_mcp_tools(
    *,
    owner: str | None = None,
    mcp_plugins: list[str] | None = None,
    deployment_config: ExtensionsConfig | None = None,
    canonical_only: bool = False,
):
    """Discover from one literal snapshot, with an ownership check on every call.

    Deliberately keep personal discovery out of the deployment's singleton
    cache. Stdio session reuse remains owner/thread/revision-scoped.
    """
    if owner is None:
        owner = resolve_runtime_user_id(None)
    snapshot = load_user_mcp_config(owner)
    deployment_servers = deployment_config.mcp_servers if deployment_config is not None else {}
    colliding_names = deployment_servers.keys() & snapshot.mcp_servers.keys()
    config = snapshot
    if colliding_names:
        logger.warning("Skipping personal MCP tools with deployment name collisions: %s", sorted(colliding_names))
        config = snapshot.model_copy(update={"mcp_servers": {name: server for name, server in snapshot.mcp_servers.items() if name not in colliding_names}})

    selected = None
    if mcp_plugins is not None:
        # Resolve legacy selections in the same combined namespace used for
        # publication. Managed owner bindings resolve within the personal catalog.
        catalog = snapshot if canonical_only else config.model_copy(update={"mcp_servers": {**deployment_servers, **config.mcp_servers}})
        selected = selected_mcp_server_names(mcp_plugins, catalog, canonical_only=canonical_only) & config.mcp_servers.keys()
    elif colliding_names:
        selected = set(config.mcp_servers)
    if (selected is not None and not selected) or not config.get_enabled_mcp_servers():
        return [], config
    try:
        tools = make_sync_tool_wrapper(_load, "personal MCP discovery")(owner, snapshot, selected)
    except Exception as exc:
        # Preserve the catalog for ID collision checks even if its tools are
        # unavailable. Discovery must not turn an ambiguous ID into a match.
        logger.warning("Could not discover personal MCP tools (%s)", type(exc).__name__)
        tools = []
    return tools, config
