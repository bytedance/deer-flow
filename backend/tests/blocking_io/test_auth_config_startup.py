"""Regression anchor: Gateway startup resolves auth config off the event loop.

The first call to ``get_auth_config()`` runs dotenv discovery and may read or
create ``.jwt_secret``. Resolving it in a worker during startup keeps that
filesystem I/O off the shared event loop before the first login or
authenticated request needs the configured secret.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI

from app.gateway.app import lifespan
from app.gateway.auth import config as auth_config
from app.gateway.auth.jwt import create_access_token

pytestmark = pytest.mark.asyncio


async def test_gateway_startup_loads_auth_config_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("AUTH_JWT_SECRET", "blocking-io-auth-config-test-secret-key-2026")
    monkeypatch.setattr(auth_config, "_auth_config", None)

    @asynccontextmanager
    async def noop_langgraph_runtime(_app, _startup_config):
        yield

    startup_config = SimpleNamespace(
        log_level="INFO",
        memory=SimpleNamespace(enabled=False, token_counting="char", shutdown_flush_timeout_seconds=5.0),
    )
    fake_service = MagicMock()
    fake_service.get_status.return_value = {}

    async def fake_start(_startup_config, **_kwargs):
        return fake_service

    with (
        patch("app.gateway.app.get_app_config", return_value=startup_config),
        patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
        patch("app.gateway.app.langgraph_runtime", noop_langgraph_runtime),
        patch("deerflow.skills.projection.ensure_public_skill_projection"),
        patch(
            "deerflow.config.extensions_config.ExtensionsConfig.from_file",
            return_value=MagicMock(get_enabled_mcp_servers=MagicMock(return_value={})),
        ),
        patch("app.gateway.app.setup_monocle_tracing_if_enabled"),
        patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
        patch("app.channels.service.start_channel_service", side_effect=fake_start),
        patch("app.channels.service.stop_channel_service", AsyncMock()),
    ):
        async with lifespan(FastAPI()):
            token = create_access_token("user-1")

    assert token
