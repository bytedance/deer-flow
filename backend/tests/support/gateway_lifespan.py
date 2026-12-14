"""Shared offline dependencies for Gateway lifespan tests."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch


@asynccontextmanager
async def noop_langgraph_runtime(_app, _startup_config):
    yield


def gateway_lifespan_patches(startup_config, *, pool=None, browser_manager=None, computer_manager=None):
    """Common patch set for driving the Gateway lifespan in a unit test."""
    channel_service = MagicMock()
    channel_service.get_status.return_value = {}
    patches = [
        patch("app.gateway.app.get_app_config", return_value=startup_config),
        patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
        patch("app.gateway.app.langgraph_runtime", noop_langgraph_runtime),
        patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
        patch("app.channels.service.start_channel_service", AsyncMock(return_value=channel_service)),
        patch("app.channels.service.stop_channel_service", AsyncMock()),
        patch("deerflow.skills.projection.ensure_public_skill_projection"),
        patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
    ]
    if pool is not None:
        patches.append(patch("deerflow.mcp.session_pool.get_session_pool", return_value=pool))
    if browser_manager is not None:
        patches.append(
            patch(
                "deerflow.community.browser_automation.get_browser_session_manager",
                return_value=browser_manager,
            )
        )
    if computer_manager is not None:
        patches.append(
            patch(
                "deerflow.computer.get_computer_session_manager",
                return_value=computer_manager,
            )
        )
    return patches
