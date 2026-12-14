"""Load only the caller's personal tools; never publish them in the global cache."""

from __future__ import annotations

import asyncio
import functools
import inspect
import os
import threading

from langchain_core.tools import ToolException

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
        try:
            server = await asyncio.to_thread(current_connection)
        except (OSError, ValueError):
            raise ToolException("This personal MCP connection could not be verified") from None
        if server is None:
            raise ToolException("This personal MCP connection was changed, disabled or removed; start a new run")
        await require_personal_mcp_access(owner, server)
        return await original(*args, **kwargs)

    return tool.model_copy(update={"coroutine": invoke, "func": make_sync_tool_wrapper(invoke, tool.name)})


async def _load(owner: str, config):
    from deerflow.mcp.tools import get_mcp_tools

    tools = await get_mcp_tools(config, personal_user_id=owner)
    return [_guard(tool, owner, source["server_name"]) for tool in tools if (source := get_mcp_source(tool))]


def get_user_mcp_tools(owner: str | None = None):
    """Discover from one literal snapshot, with an ownership check on every call.

    Deliberately keep personal discovery out of the deployment's singleton
    cache. Stdio session reuse remains owner/thread/revision-scoped.
    """
    owner = owner if owner is not None else resolve_runtime_user_id(None)
    config = load_user_mcp_config(owner)
    if not config.get_enabled_mcp_servers():
        return [], config
    tools = make_sync_tool_wrapper(_load, "personal MCP discovery")(owner, config)
    return tools, config


def get_selected_mcp_tools(
    ids: list[str] | None,
    owner: str | None,
    personal_owners: dict[str, str] | None,
    *,
    legacy_ids: bool,
    scoped_snapshot: bool = False,
    preserve_inherited_names: bool = False,
):
    """Discover selected installations while preserving inherited deployment tool precedence."""
    from deerflow.capabilities.runtime import McpCatalog, load_selection_catalog
    from deerflow.mcp.cache import McpDiscoveryChanged, discover_selected_servers, refresh_mcp_cache_if_active, verify_selected_discovery_generation
    from deerflow.mcp.session_pool import StaleMCPBindingError
    from deerflow.mcp.tasks.runtime import McpTaskConfigurationError, is_mcp_task_runtime_available
    from deerflow.mcp.tools import _flatten_server_tool_groups, _is_durable_submit, get_mcp_tools_by_server

    refresh_mcp_cache_if_active(preserve_frozen=True)
    if ids == []:
        return []
    if ids is None:
        # An ownerless child inheriting all MCP tools can discover every
        # usable deployment server. Filter these groups before flattening.
        catalog = McpCatalog.load(None)
        deployment, personal = set(catalog.deployment.mcp_servers), set()
        historical_deployment = set()
    else:
        catalog = load_selection_catalog(ids, owner, personal_owners, legacy_ids=legacy_ids, scoped_snapshot=scoped_snapshot)
        yaml_refs = not legacy_ids and personal_owners is None
        resolved = catalog.resolve(ids, owner, personal_owners, legacy_ids=legacy_ids, yaml_refs=yaml_refs, scoped_snapshot=scoped_snapshot)
        deployment = {name for domain, name in resolved.values() if domain == "deployment"}
        personal = {name for domain, name in resolved.values() if domain == "personal"}
        historical_deployment = {
            name for reference, (domain, name) in resolved.items() if domain == "deployment" and (legacy_ids or (yaml_refs and not reference.startswith(("deployment:", "legacy-deployment:") if scoped_snapshot else ("deployment:",))))
        }
    servers = catalog.deployment.get_discoverable_mcp_servers()
    shared = []
    user_scoped = []
    for name, server in servers.items():
        auth = server.user_auth
        if owner is None and auth and auth.enabled and (server.type not in {"http", "sse"} or auth.on_missing != "passthrough"):
            continue
        if server.uses_user_scoped_stdio_auth:
            if name in deployment:
                user_scoped.append(name)
        elif name in deployment or preserve_inherited_names:
            shared.append(name)
    # Resolve inherited precedence across the eligible shared deployment
    # catalog, just as Lead does. A fully personal selection needs no winners.
    if not deployment.intersection(shared):
        shared = []
    names = shared + user_scoped

    def verify_catalog(generation: int | None = None) -> None:
        current = McpCatalog.load(None) if ids is None else load_selection_catalog(ids, owner, personal_owners, legacy_ids=legacy_ids, scoped_snapshot=scoped_snapshot)
        if catalog != current or tuple(catalog.deployment.mcp_servers) != tuple(current.deployment.mcp_servers) or tuple(catalog.personal.mcp_servers) != tuple(current.personal.mcp_servers):
            raise McpDiscoveryChanged("MCP catalog changed during discovery")
        if generation is not None and (names or personal):
            verify_selected_discovery_generation(generation, source=catalog.deployment_source)
        if catalog.personal_revision is not None and not catalog.personal_revision.is_current():
            raise McpDiscoveryChanged("Personal MCP catalog changed during discovery")

    def verify_deployment_discovery() -> None:
        # discover_selected_servers has just verified the deployment path
        # and content digest. Check the other inputs to ID resolution here.
        # Keep the full comparison before publishing the assembled tools.
        if catalog.deployment_source is None or not catalog.personal_available:
            verify_catalog()
            return
        if any(os.getenv(key) != value for key, value in catalog.deployment_env):
            raise McpDiscoveryChanged("Deployment MCP environment changed during discovery")
        if owner is not None and catalog.personal_revision is not None:
            from deerflow.mcp.user_config import load_user_mcp_catalog, user_mcp_config_path

            revision = catalog.personal_revision
            if revision.path != user_mcp_config_path(owner) or not revision.is_current():
                raise McpDiscoveryChanged("Personal MCP catalog changed during discovery")
            if revision.signature is not None:
                # An in-place edit can preserve file metadata. Personal
                # runtime names include the owner, name and raw definition.
                current, _, current_revision = load_user_mcp_catalog(owner)
                if current_revision != revision or tuple(current.mcp_servers) != tuple(catalog.personal.mcp_servers):
                    raise McpDiscoveryChanged("Personal MCP catalog changed during discovery")

    groups, generation = discover_selected_servers(
        catalog.deployment,
        names,
        owner,
        source=catalog.deployment_source,
        verify_catalog=verify_deployment_discovery if historical_deployment.intersection(names) else None,
    )
    include_durable_submit = is_mcp_task_runtime_available()
    if preserve_inherited_names:
        # Lead deduplicates each group first, filters installations, and
        # finally prefers remaining shared tools when names still collide.
        tools = [tool for tool in _flatten_server_tool_groups(shared, groups) if (source := get_mcp_source(tool)) and source["server_name"] in deployment]
        tools.extend(_flatten_server_tool_groups(user_scoped, groups))
    else:
        tools = _flatten_server_tool_groups(names, groups, include_durable_submit=include_durable_submit)

    def verify_selection() -> None:
        verify_catalog(generation)

    if personal:
        assert ids is not None and owner is not None
        verify_selection()
        discover = make_sync_tool_wrapper(get_mcp_tools_by_server, "selected personal MCP discovery")
        try:
            personal_groups = discover(catalog.personal, server_names=personal, personal_user_id=owner, finite_selection=True, verify_selection=verify_selection)
        except StaleMCPBindingError as exc:
            raise McpDiscoveryChanged("MCP bindings changed before personal discovery") from exc
        except McpTaskConfigurationError:
            # An unavailable personal task runtime does not disable otherwise
            # healthy deployment tools. A changed snapshot is checked below.
            personal_groups = {}
        personal_tools = _flatten_server_tool_groups(catalog.personal.mcp_servers.keys(), personal_groups, include_durable_submit=preserve_inherited_names or include_durable_submit)
        tools.extend(_guard(tool, owner, source["server_name"]) for tool in personal_tools if (source := get_mcp_source(tool)))
    verify_selection()
    if preserve_inherited_names:
        # Only selected group winners compete across groups. Resolve the
        # Lead's names before hiding unavailable submissions, otherwise a
        # later group can silently replace the operation behind a name.
        winners = {}
        for tool in tools:
            winners.setdefault(tool.name, tool)
        return [tool for tool in winners.values() if include_durable_submit or not _is_durable_submit(tool)]
    return tools
