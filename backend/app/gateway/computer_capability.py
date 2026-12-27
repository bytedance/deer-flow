"""Computer Use capability readiness and raw cua-driver MCP warnings for Gateway."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass

from app.gateway.auth_disabled import is_auth_disabled
from deerflow.community.cua.mcp_detection import is_raw_cua_driver_mcp
from deerflow.community.cua.status import computer_setup_status

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ComputerCapability:
    """Availability projection for the optional Computer Use sidecar."""

    configured: bool
    available: bool
    reason: str | None = None


def computer_capability(config: object) -> ComputerCapability:
    """Return whether Computer Use is configured and ready without probing native permissions."""
    status = computer_setup_status(config, probe_permissions=False)
    reason = status.blockers[0].message if status.blockers else None
    return ComputerCapability(configured=status.enabled, available=status.ready, reason=reason)


def warn_if_computer_use_unavailable(config: object) -> None:
    """Log a startup warning when computer_use is enabled but not ready; never raise."""
    try:
        capability = computer_capability(config)
        if capability.configured and not capability.available:
            logger.warning("computer_use is enabled but unavailable: %s", capability.reason)
    except Exception:
        logger.debug("Failed to inspect computer_use readiness during startup", exc_info=True)


def warn_raw_cua_driver_mcp(servers: Mapping[str, object], *, source: str) -> list[str]:
    """Warn when a multi-user deployment registers raw ``cua-driver mcp`` as an MCP server."""
    try:
        if is_auth_disabled():
            return []
        matched: list[str] = []
        for name, server in servers.items():
            if getattr(server, "enabled", True) is False:
                continue
            command = getattr(server, "command", None)
            args = getattr(server, "args", None) or []
            url = getattr(server, "url", None)
            if is_raw_cua_driver_mcp(command=command, args=args, url=url):
                logger.warning(
                    "MCP server %r (%s) runs raw cua-driver in a multi-user deployment: "
                    "every user who can reach it drives the same desktop without DeerFlow's "
                    "consent lease, controller arbitration or screenshot isolation. "
                    "Use computer_use with a remote desktop runtime instead. See docs/guide/computer-use.md.",
                    name,
                    source,
                )
                matched.append(name)
        return matched
    except Exception:
        logger.debug("Failed to inspect MCP servers for raw cua-driver usage", exc_info=True)
        return []
