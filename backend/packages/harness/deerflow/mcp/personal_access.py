"""Current host account and role checks for personal connections."""

import asyncio
from collections.abc import Awaitable, Callable

from langchain_core.tools import ToolException

from deerflow.config.extensions_config import ExtensionsConfig, McpServerConfig
from deerflow.utils.assembly_io import check_assembly_cancelled

PersonalMcpAdminChecker = Callable[[str], Awaitable[bool | None]]
_admin_checker: PersonalMcpAdminChecker | None = None


def set_personal_mcp_admin_checker(checker: PersonalMcpAdminChecker | None) -> PersonalMcpAdminChecker | None:
    """Install the host's fresh authority lookup, returning the previous lookup."""
    global _admin_checker
    previous, _admin_checker = _admin_checker, checker
    return previous


def requires_admin(server: McpServerConfig) -> bool:
    # Only definitions admitted under the ordinary-user policy carry True.
    # Missing markers, including legacy personal files, require authority too.
    return (server.model_extra or {}).get("personal_public_network") is not True


async def _active_admin_flag(owner: str) -> bool | None:
    """Embedded hosts without an account provider retain ordinary access."""
    checker = _admin_checker
    if checker is None:
        return False
    try:
        flag = await checker(owner)
        return flag if isinstance(flag, bool) else None
    except Exception:
        return None


async def _is_current_admin(owner: str) -> bool:
    return await _active_admin_flag(owner) is True


async def require_personal_mcp_access(owner: str, server: McpServerConfig) -> None:
    admin = await _active_admin_flag(owner)
    if requires_admin(server) and not admin:
        raise ToolException("Current administrator access is required for this personal MCP connection; save it again under your current permissions")
    if admin is None:
        raise ToolException("Personal MCP access requires a verified active account")


async def require_current_personal_connection(owner: str, server_name: str, *, verify_selection: Callable[[], None] | None = None) -> None:
    """Revalidate an owner-bound runtime name after asynchronous preparation."""
    from deerflow.mcp.user_config import load_user_mcp_catalog

    check_assembly_cancelled()
    try:
        config, _, revision = await asyncio.to_thread(load_user_mcp_catalog, owner)
    except (OSError, ValueError):
        raise ToolException("This personal MCP connection could not be verified") from None
    server = config.mcp_servers.get(server_name)
    if server is None or not server.enabled:
        raise ToolException("This personal MCP connection was changed, disabled or removed; start a new run")
    await require_personal_mcp_access(owner, server)

    def verify_revision() -> None:
        if not revision.is_current():
            raise ToolException("This personal MCP configuration changed during preparation; retry the call")
        if verify_selection is not None:
            verify_selection()

    await asyncio.to_thread(verify_revision)
    # Catalog I/O can wait on another thread. Check the live role again at
    # dispatch, after the connection and the selection have been confirmed.
    check_assembly_cancelled()
    await require_personal_mcp_access(owner, server)
    # The authority lookup can itself wait on the Gateway's account database.
    # Confirm that the binding still spans that lookup before dispatch.
    await asyncio.to_thread(verify_revision)
    check_assembly_cancelled()


async def authorized_personal_config(owner: str, config: ExtensionsConfig) -> ExtensionsConfig:
    """Omit privileged connections before discovery can launch or contact them."""
    admin = await _active_admin_flag(owner)
    if admin is None:
        return config.model_copy(update={"mcp_servers": {}})
    if admin:
        return config
    return config.model_copy(update={"mcp_servers": {name: server for name, server in config.mcp_servers.items() if not requires_admin(server)}})
