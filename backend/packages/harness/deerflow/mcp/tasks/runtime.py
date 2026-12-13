"""Process-local bridge from Agent tool wrappers to the Gateway task service."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from deerflow.config.extensions_config import ExtensionsConfig, McpServerConfig
from deerflow.mcp.config_normalization import normalize_mcp_interceptor_paths, normalize_mcp_server_config
from deerflow.mcp.lifecycle import InvalidMcpLifecycle, effective_tokens, parse_mcp_lifecycle, refresh_grant_tokens
from deerflow.mcp.oauth import OAuthTokenManager
from deerflow.mcp.tasks.models import TaskStatus, TaskSubmitRequest


class McpTaskConfigurationError(RuntimeError):
    """The configured long-running MCP contract cannot run safely."""


class McpTaskSubmitter(Protocol):
    async def submit(
        self,
        *,
        driver_name: str,
        request: TaskSubmitRequest,
        now: Any | None = None,
    ) -> dict: ...

    async def list_tasks(
        self,
        *,
        thread_id: str,
        user_id: str,
        thread_incarnation: str | None,
        limit: int = 50,
        active_only: bool = False,
        status: TaskStatus | None = None,
    ) -> list[dict[str, Any]]: ...

    async def cancel_matching_task(
        self,
        *,
        thread_id: str,
        user_id: str,
        thread_incarnation: str | None,
        task: str | None = None,
    ) -> dict[str, Any]: ...


_submitter: McpTaskSubmitter | None = None
_TaskServerConfigSnapshot = tuple[dict[str, dict[str, Any]], Any, dict[str, str]]


@dataclass(frozen=True)
class _FrozenTaskConfiguration:
    settings: _TaskServerConfigSnapshot
    lifecycle_tokens: dict[str, str]


_task_server_config_snapshot: _FrozenTaskConfiguration | None = None
_task_oauth_token_manager: OAuthTokenManager | None = None


def _task_enabled_servers(extensions_config: ExtensionsConfig) -> dict[str, McpServerConfig]:
    """Select the deployment connections frozen and shared by the task runtime."""
    return {name: server for name, server in extensions_config.get_enabled_mcp_servers().items() if server.task_toolsets}


def _task_server_configs(extensions_config: ExtensionsConfig) -> _TaskServerConfigSnapshot:
    servers: dict[str, dict[str, Any]] = {}
    for server_name, server in _task_enabled_servers(extensions_config).items():
        servers[server_name] = normalize_mcp_server_config(server, task_runtime=True)
    raw_interceptors = (extensions_config.model_extra or {}).get("mcpInterceptors")
    interceptors = normalize_mcp_interceptor_paths(raw_interceptors) if servers else None
    try:
        generations = {name: token for name, token in refresh_grant_tokens(extensions_config).items() if name in servers}
    except InvalidMcpLifecycle:
        # The cache rejects an invalid ledger. It cannot prove a frozen grant.
        generations = {}
    return servers, interceptors, generations


def set_mcp_task_config_snapshot(extensions_config: ExtensionsConfig | None) -> None:
    """Freeze task-enabled server settings for one Gateway process lifetime."""
    global _task_server_config_snapshot, _task_oauth_token_manager
    _task_server_config_snapshot = None
    # Keep rotating credentials for task-enabled deployment servers for this
    # Gateway lifetime, including tool-cache resets. Do not retain OAuth state
    # for hot-reloadable non-task servers or owner-scoped personal connections.
    _task_oauth_token_manager = None
    if extensions_config is not None:
        task_servers = extensions_config.model_copy(update={"mcp_servers": _task_enabled_servers(extensions_config)})
        try:
            lifecycle_tokens = effective_tokens(task_servers, parse_mcp_lifecycle(task_servers.model_extra))
        except InvalidMcpLifecycle:
            # An invalid ledger cannot prove that an existing epoch is current.
            lifecycle_tokens = {}
            live_deployment = False
        else:
            live_deployment = True
        _task_server_config_snapshot = _FrozenTaskConfiguration(_task_server_configs(extensions_config), lifecycle_tokens)
        _task_oauth_token_manager = OAuthTokenManager.from_extensions_config(task_servers, live_deployment=live_deployment)


def frozen_task_server_conflicts(extensions_config: ExtensionsConfig) -> tuple[frozenset[str], frozenset[str]]:
    """Return task servers that must stay frozen and those unavailable for discovery.

    Reconcile only ordinary bindings for a manually edited incompatible
    configuration. Existing task bindings stay owned by the startup runtime.
    """
    startup = _task_server_config_snapshot
    if startup is None:
        return frozenset(), frozenset()
    current_servers, current_interceptors, current_generations = _task_server_configs(extensions_config)
    startup_servers, startup_interceptors, startup_generations = startup.settings
    protected = frozenset(startup_servers.keys() | current_servers.keys())
    unavailable = (
        protected if current_interceptors != startup_interceptors else frozenset(name for name in protected if startup_servers.get(name) != current_servers.get(name) or startup_generations.get(name) != current_generations.get(name))
    )
    return (protected, unavailable) if unavailable else (frozenset(), frozenset())


def frozen_task_lifecycle_tokens() -> Mapping[str, str]:
    snapshot = _task_server_config_snapshot
    return snapshot.lifecycle_tokens if snapshot is not None else {}


def unchanged_frozen_task_bindings(extensions_config: ExtensionsConfig, lifecycle_tokens: Mapping[str, str]) -> frozenset[str]:
    """Identify cold bindings whose startup settings and lifecycle still match."""
    startup = _task_server_config_snapshot
    if startup is None or not startup.lifecycle_tokens:
        return frozenset()
    current_servers, current_interceptors, _ = _task_server_configs(extensions_config)
    startup_servers, startup_interceptors, _ = startup.settings
    if current_interceptors != startup_interceptors:
        return frozenset()
    return frozenset(name for name, settings in startup_servers.items() if current_servers.get(name) == settings and name in startup.lifecycle_tokens and lifecycle_tokens.get(name) == startup.lifecycle_tokens[name])


def validate_mcp_task_config_snapshot(extensions_config: ExtensionsConfig) -> None:
    """Reject hot changes that would split tool discovery from background calls."""
    if _task_server_config_snapshot is None:
        return
    current = _task_server_configs(extensions_config)
    if current == _task_server_config_snapshot.settings:
        return
    current_servers, current_interceptors, current_generations = current
    startup_servers, startup_interceptors, startup_generations = _task_server_config_snapshot.settings
    changed = sorted(name for name in current_servers.keys() | startup_servers.keys() if current_servers.get(name) != startup_servers.get(name) or current_generations.get(name) != startup_generations.get(name))
    if current_interceptors != startup_interceptors:
        changed.append("mcpInterceptors")
    names = ", ".join(changed) or "<unknown>"
    raise McpTaskConfigurationError(f"MCP task-enabled server configuration changed after Gateway startup ({names}); restart DeerFlow before using durable task tools")


def get_mcp_task_oauth_token_manager(extensions_config: ExtensionsConfig, *, selected: Collection[str] | None = None, retain_rotations: bool = False, live_deployment: bool = False) -> OAuthTokenManager:
    """Share OAuth state only for the matching frozen deployment connections."""
    if selected is None:
        validate_mcp_task_config_snapshot(extensions_config)
    else:
        _, unavailable = frozen_task_server_conflicts(extensions_config)
        if unavailable.intersection(selected):
            validate_mcp_task_config_snapshot(extensions_config)
        connections = {name: server for name, server in extensions_config.mcp_servers.items() if name in selected}
        extensions_config = extensions_config.model_copy(update={"mcp_servers": connections})
    return OAuthTokenManager.from_extensions_config(extensions_config, shared_manager=_task_oauth_token_manager, retain_rotations=retain_rotations, live_deployment=live_deployment)


def set_mcp_task_submitter(submitter: McpTaskSubmitter | None) -> None:
    """Install or clear the Gateway-owned submit boundary for this process."""
    global _submitter
    _submitter = submitter


def is_mcp_task_runtime_available() -> bool:
    """Return whether the Gateway-owned durable task runtime is installed."""
    return _submitter is not None


def get_mcp_task_submitter() -> McpTaskSubmitter:
    if _submitter is None:
        raise McpTaskConfigurationError("The MCP task runtime is not initialized. Run this tool through the Gateway with mcp_tasks.enabled=true and a SQL database backend.")
    return _submitter


def configured_task_toolset_count(extensions_config: ExtensionsConfig) -> int:
    return sum(len(server.task_toolsets) for server in extensions_config.get_enabled_mcp_servers().values())


def validate_mcp_task_runtime_configuration(
    *,
    mcp_tasks_config: Any,
    extensions_config: ExtensionsConfig,
    repository_available: bool,
) -> None:
    """Fail startup when task toolsets would silently fall back to sync calls."""
    if configured_task_toolset_count(extensions_config) == 0:
        return
    if not bool(getattr(mcp_tasks_config, "enabled", False)):
        raise McpTaskConfigurationError("MCP task_toolsets are configured, so mcp_tasks.enabled=true is required; DeerFlow will not silently expose these tools as synchronous calls.")
    if not repository_available:
        raise McpTaskConfigurationError("MCP task_toolsets require durable SQL persistence. Set database.backend to 'sqlite' or 'postgres'; the memory backend cannot recover tasks after restart.")
    from deerflow.mcp.client import build_server_params

    for server_name, server in extensions_config.get_enabled_mcp_servers().items():
        if not server.task_toolsets:
            continue
        try:
            build_server_params(server_name, server)
        except ValueError as exc:
            raise McpTaskConfigurationError(str(exc)) from exc
