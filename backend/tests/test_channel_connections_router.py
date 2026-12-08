"""Router tests for browser-connectable IM channels."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from tempfile import NamedTemporaryFile, TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from _router_auth_helpers import make_authed_test_app
from fastapi.testclient import TestClient
from support.symlinks import symlink_or_skip

from app.channels.base import Channel
from app.channels.catalog import CHANNEL_DEFINITIONS
from app.channels.runtime_config_store import ChannelRuntimeConfigStore, merge_runtime_channel_configs
from app.channels.service import ChannelService
from app.gateway.auth.models import User
from app.gateway.routers import channel_connections, channels
from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
from deerflow.config.channel_connections_config import BindingCodeChannelConnectionConfig, ChannelConnectionsConfig
from deerflow.persistence.engine import close_engine
from deerflow.utils.file_lock import advisory_lock_path, legacy_advisory_lock_path


@pytest.fixture(autouse=True)
def _stub_app_config(monkeypatch):
    """Keep router tests independent from a developer-local config.yaml."""
    monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "0")
    monkeypatch.delenv("GATEWAY_WORKERS", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("DEER_FLOW_MULTI_INSTANCE", raising=False)
    set_app_config(AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}}))
    yield
    reset_app_config()


def _user() -> User:
    return User(
        id=UUID("11111111-2222-3333-4444-555555555555"),
        email="alice@example.com",
        password_hash="x",
        system_role="admin",
    )


def _non_admin_user() -> User:
    return User(
        id=UUID("99999999-8888-7777-6666-555555555555"),
        email="bob@example.com",
        password_hash="x",
        system_role="user",
    )


async def _make_repo(tmp_path):
    from deerflow.persistence.channel_connections import ChannelConnectionRepository
    from deerflow.persistence.engine import get_session_factory, init_engine

    await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'router.db'}", sqlite_dir=str(tmp_path))
    return ChannelConnectionRepository(get_session_factory())


def _make_app(
    config: ChannelConnectionsConfig,
    repo,
    channels_config: dict | None = None,
    *,
    runtime_config_store: ChannelRuntimeConfigStore | None = None,
    set_channels_config_state: bool = True,
    user_factory=_user,
):
    app = make_authed_test_app(user_factory=user_factory)
    app.state.channel_connections_config = config
    app.state.channel_connection_repo = repo
    if set_channels_config_state:
        # The ``channels`` blocks of config.yaml; the router overlays the runtime store on every request.
        set_app_config(AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, "channels": channels_config or {}}))
    if runtime_config_store is None:
        runtime_config_dir = TemporaryDirectory()
        app.state.channel_runtime_config_tmpdir = runtime_config_dir
        runtime_config_store = ChannelRuntimeConfigStore(f"{runtime_config_dir.name}/runtime-config.json")
    app.state.channel_runtime_config_store = runtime_config_store
    app.include_router(channel_connections.router)
    return app


def _channels(app) -> dict:
    """The channel configs the router serves now: config.yaml ``channels`` with the runtime store overlaid."""
    from deerflow.config.app_config import get_app_config

    result = dict((get_app_config().model_extra or {}).get("channels") or {})
    merge_runtime_channel_configs(result, app.state.channel_connections_config, store=app.state.channel_runtime_config_store)
    return result


class _CatalogTextChannel(Channel):
    def __init__(self, bus, config):
        super().__init__("catalog-text", bus, config)

    async def start(self):
        self._running = True

    async def stop(self):
        self._running = False

    async def send(self, msg):
        return None

    async def confirm(self, code):
        repo = self._connection_repo
        state = await repo.consume_oauth_state(provider=self.name, state=code)
        assert state is not None
        return await repo.upsert_connection(
            provider=self.name,
            owner_user_id=state["owner_user_id"],
            external_account_id="catalog-account",
            external_account_name="Catalog account",
            binding_attempt_id=state["attempt_id"],
        )


@pytest.mark.parametrize("binding", [{"enabled": True}, BindingCodeChannelConnectionConfig(enabled=True)], ids=["mapping", "model"])
def test_catalog_entry_uses_shared_setup_and_binding_routes(tmp_path, monkeypatch, binding):
    import anyio

    from app.channels import service as channels
    from app.channels.catalog import ChannelCredentialField, ChannelDefinition
    from app.channels.store import JsonChannelStore
    from deerflow.config.app_config import get_app_config

    provider = "catalog-text"
    monkeypatch.setitem(
        CHANNEL_DEFINITIONS,
        provider,
        ChannelDefinition("Catalog Text", f"{__name__}:_CatalogTextChannel", credential_fields=(ChannelCredentialField("token", "Token", secret=True),)),
    )
    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig(enabled=True, **{provider: binding, "unregistered": {"enabled": True}, "github": {"enabled": True}})
    runtime = {provider: {"enabled": True, "token": "local-fixture"}}
    app = _make_app(config, repo, runtime, user_factory=_non_admin_user)
    service = channels.ChannelService(runtime, connection_repo=repo, store=JsonChannelStore(tmp_path / "threads.json"))
    monkeypatch.setattr(channels, "_channel_service", service)

    try:
        binding_only_config = get_app_config().model_copy(update={"channels": {}, "channel_connections": config})
        assert channels.enabled_transport_providers(binding_only_config) == [provider]
        with TestClient(app) as client:
            client.portal.call(service.start)
            try:
                transport = service.get_channel(provider)
                assert isinstance(transport, _CatalogTextChannel) and transport.is_running
                response = client.get("/api/channels/providers")
                assert response.status_code == 200
                [entry] = response.json()["providers"]
                assert entry["provider"] == provider and entry["connectable"] and entry["setup_mode"] == "credentials"
                assert entry["credential_values"] == {"token": "********"} and "adapter" not in entry
                assert not entry["proactive_notifications"] and not entry["proactive_group_notifications"]
                for other in ("unregistered", "github"):
                    assert client.post(f"/api/channels/{other}/connect").status_code == 404
                assert client.post(f"/api/channels/{provider}/connect", json={"group_name": "test group"}).status_code == 422
                response = client.post(f"/api/channels/{provider}/connect")
                assert response.status_code == 200
                bind = response.json()
                assert bind["mode"] == "binding_code"
                receipt = f"/api/channels/{provider}/connect/{bind['attempt_id']}"
                assert client.get(receipt).json() == {"connection_id": None}
                connection = client.portal.call(transport.confirm, bind["code"])
                assert client.get(receipt).json() == {"connection_id": connection["id"]}
                [row] = client.get("/api/channels/connections").json()["connections"]
                assert row["id"] == connection["id"] and row["external_account_name"] == "Catalog account"
                assert client.delete(f"/api/channels/{provider}/runtime-config").status_code == 403
                assert client.delete(f"/api/channels/connections/{row['id']}").status_code == 204
                assert client.get(receipt).json() == {"connection_id": None}
                assert service.get_channel(provider).is_running
            finally:
                client.portal.call(service.stop)
    finally:
        anyio.run(close_engine)


def _enabled_connections_config() -> ChannelConnectionsConfig:
    return ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "telegram": {"enabled": True, "bot_username": "deerflow_bot"},
            "slack": {"enabled": True},
            "discord": {"enabled": True},
            "feishu": {"enabled": True},
            "dingtalk": {"enabled": True},
            "wechat": {"enabled": True},
            "wecom": {"enabled": True},
        }
    )


def _channels_config() -> dict:
    return {
        "telegram": {"enabled": True, "bot_token": "telegram-token"},
        "slack": {"enabled": True, "bot_token": "xoxb-operator", "app_token": "xapp-operator"},
        "discord": {"enabled": True, "bot_token": "discord-bot"},
        "feishu": {"enabled": True, "app_id": "feishu-app", "app_secret": "feishu-secret"},
        "dingtalk": {"enabled": True, "client_id": "dingtalk-client", "client_secret": "dingtalk-secret"},
        "wechat": {"enabled": True, "bot_token": "wechat-token"},
        "wecom": {"enabled": True, "bot_id": "wecom-bot", "bot_secret": "wecom-secret"},
    }


def test_get_providers_only_returns_enabled_channels_and_setup_fields(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "slack": {"enabled": True},
            "discord": {"enabled": False},
        }
    )
    app = _make_app(config, repo, {})

    with TestClient(app) as client:
        response = client.get("/api/channels/providers")

    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is True
    assert [provider["provider"] for provider in body["providers"]] == ["slack"]
    assert body["providers"][0]["configured"] is False
    assert body["providers"][0]["connectable"] is False
    assert body["providers"][0]["credential_fields"] == [
        {
            "name": "bot_token",
            "label": "Bot token",
            "type": "password",
            "required": True,
        },
        {
            "name": "app_token",
            "label": "App token",
            "type": "password",
            "required": True,
        },
    ]

    anyio.run(close_engine)


@pytest.mark.asyncio
async def test_provider_list_reads_one_encrypted_sql_catalog(tmp_path):
    from cryptography.fernet import Fernet
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker

    from app.channels.runtime_config_store import SqlChannelRuntimeConfigStore
    from deerflow.config.credentials_key import CredentialsCipher
    from deerflow.persistence.channel_runtime_configs import ChannelRuntimeConfigRow, SqlChannelRuntimeConfigRepository

    config = ChannelConnectionsConfig.model_validate({"enabled": True, "slack": {"enabled": True}, "discord": {"enabled": True}})
    engine = create_engine(f"sqlite:///{(tmp_path / 'runtime.db').as_posix()}")
    reads = []
    try:
        ChannelRuntimeConfigRow.__table__.create(engine)
        store = SqlChannelRuntimeConfigStore(
            SqlChannelRuntimeConfigRepository(sessionmaker(engine)),
            cipher=CredentialsCipher.from_keys([Fernet.generate_key()]),
        )
        store.set_provider_config("slack", {"enabled": True, "bot_token": "slack-fixture", "app_token": "app-fixture"})
        store.set_provider_config("discord", {"enabled": True, "bot_token": "discord-fixture"})

        @event.listens_for(engine, "before_cursor_execute")
        def record_catalog_read(_conn, _cursor, statement, _parameters, _context, _many):
            if statement.lstrip().startswith("SELECT") and "FROM channel_runtime_configs" in statement:
                reads.append(statement)

        app = _make_app(config, None, runtime_config_store=store)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/channels/providers")

        assert response.status_code == 200
        assert {item["provider"] for item in response.json()["providers"] if item["configured"]} == {"slack", "discord"}
        assert len(reads) == 1
    finally:
        engine.dispose()


def test_get_providers_uses_existing_channels_config(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())

    with TestClient(app) as client:
        response = client.get("/api/channels/providers")

    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is True
    by_provider = {item["provider"]: item for item in body["providers"]}
    assert set(by_provider) == {"telegram", "slack", "discord", "feishu", "dingtalk", "wechat", "wecom"}
    assert all(provider["personal_binding_enabled"] for provider in by_provider.values())
    assert by_provider["telegram"]["configured"] is True
    assert by_provider["telegram"]["auth_mode"] == "deep_link"
    assert by_provider["telegram"]["credential_values"] == {
        "bot_token": "********",
        "bot_username": "deerflow_bot",
    }
    assert by_provider["slack"]["configured"] is True
    assert by_provider["slack"]["auth_mode"] == "binding_code"
    assert by_provider["slack"]["connection_status"] == "not_connected"
    assert by_provider["slack"]["credential_values"] == {
        "bot_token": "********",
        "app_token": "********",
    }
    assert by_provider["discord"]["configured"] is True
    assert by_provider["discord"]["auth_mode"] == "binding_code"
    assert by_provider["discord"]["credential_values"] == {"bot_token": "********"}
    assert by_provider["feishu"]["configured"] is True
    assert by_provider["feishu"]["auth_mode"] == "binding_code"
    assert by_provider["feishu"]["connection_status"] == "not_connected"
    assert by_provider["feishu"]["credential_values"] == {
        "app_id": "feishu-app",
        "app_secret": "********",
    }
    assert by_provider["dingtalk"]["configured"] is True
    assert by_provider["dingtalk"]["auth_mode"] == "binding_code"
    assert by_provider["dingtalk"]["credential_values"] == {
        "client_id": "dingtalk-client",
        "client_secret": "********",
    }
    assert by_provider["wechat"]["configured"] is True
    assert by_provider["wechat"]["auth_mode"] == "binding_code"
    assert by_provider["wechat"]["credential_values"] == {"bot_token": "********"}
    assert by_provider["wecom"]["configured"] is True
    assert by_provider["wecom"]["auth_mode"] == "binding_code"
    assert by_provider["wecom"]["credential_values"] == {
        "bot_id": "wecom-bot",
        "bot_secret": "********",
    }
    # Scheduled-task updates are pushed only where the provider implements
    # proactive push; Settings shows that per provider card.
    assert {name: item["proactive_notifications"] for name, item in by_provider.items()} == {
        "telegram": False,
        "slack": False,
        "discord": False,
        "feishu": True,
        "dingtalk": False,
        "wechat": True,
        "wecom": True,
    }

    anyio.run(close_engine)


def test_get_providers_degrades_when_persistence_is_unavailable(monkeypatch):
    monkeypatch.setattr(channel_connections, "get_session_factory", lambda: None)
    app = _make_app(_enabled_connections_config(), None, _channels_config())

    with TestClient(app) as client:
        response = client.get("/api/channels/providers")

    assert response.status_code == 200
    by_provider = {item["provider"]: item for item in response.json()["providers"]}
    assert by_provider["slack"]["configured"] is True
    assert by_provider["slack"]["connectable"] is True
    assert by_provider["slack"]["connection_status"] == "not_connected"


def test_get_providers_reports_connected_without_binding_in_auth_disabled_mode(tmp_path, monkeypatch):
    import anyio

    monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")
    monkeypatch.delenv("DEER_FLOW_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    repo = anyio.run(_make_repo, tmp_path)

    async def seed_history():
        await repo.upsert_connection(owner_user_id=str(_user().id), provider="slack", external_account_id="U-old", status="revoked")

    anyio.run(seed_history)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())

    with TestClient(app) as client:
        response = client.get("/api/channels/providers")

    assert response.status_code == 200
    by_provider = {item["provider"]: item for item in response.json()["providers"]}
    # Auth-disabled local mode routes channel messages to the default user, so
    # a configured running channel is effectively connected without a binding.
    assert all(not provider["personal_binding_enabled"] for provider in by_provider.values())
    assert by_provider["slack"]["connection_status"] == "connected"
    assert by_provider["feishu"]["connection_status"] == "connected"

    anyio.run(close_engine)


def test_get_providers_reports_unconfigured_when_runtime_channel_is_missing(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    app = _make_app(_enabled_connections_config(), repo, {"telegram": {"enabled": True, "bot_token": "telegram-token"}})

    with TestClient(app) as client:
        response = client.get("/api/channels/providers")

    assert response.status_code == 200
    by_provider = {item["provider"]: item for item in response.json()["providers"]}
    assert by_provider["telegram"]["configured"] is True
    assert by_provider["slack"]["configured"] is False
    assert by_provider["slack"]["connectable"] is False
    assert "Slack credentials" in by_provider["slack"]["unavailable_reason"]
    assert by_provider["discord"]["configured"] is False
    assert "Discord credentials" in by_provider["discord"]["unavailable_reason"]
    assert by_provider["feishu"]["configured"] is False
    assert "Feishu credentials" in by_provider["feishu"]["unavailable_reason"]
    assert by_provider["dingtalk"]["configured"] is False
    assert "DingTalk credentials" in by_provider["dingtalk"]["unavailable_reason"]
    assert by_provider["wechat"]["configured"] is False
    assert "WeChat credentials" in by_provider["wechat"]["unavailable_reason"]
    assert by_provider["wecom"]["configured"] is False
    assert "WeCom credentials" in by_provider["wecom"]["unavailable_reason"]

    anyio.run(close_engine)


def test_get_providers_reports_configured_channel_not_running(tmp_path, monkeypatch):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())
    service = SimpleNamespace(
        get_status=lambda: {
            "service_running": True,
            "channels": {
                "feishu": {
                    "enabled": True,
                    "running": False,
                }
            },
        }
    )
    monkeypatch.setattr("app.channels.service.get_channel_service", lambda: service)

    with TestClient(app) as client:
        response = client.get("/api/channels/providers")

    assert response.status_code == 200
    by_provider = {item["provider"]: item for item in response.json()["providers"]}
    assert by_provider["feishu"]["configured"] is True
    assert by_provider["feishu"]["connectable"] is False
    assert by_provider["feishu"]["connection_status"] == "not_connected"
    assert "configured but is not running" in by_provider["feishu"]["unavailable_reason"]

    anyio.run(close_engine)


def test_get_providers_provider_unavailable_overrides_stale_connected_row(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)

    async def seed_connection():
        await repo.upsert_connection(
            owner_user_id=str(_user().id),
            provider="slack",
            external_account_id="U123",
            status="connected",
        )

    anyio.run(seed_connection)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "slack": {"enabled": True},
        }
    )
    app = _make_app(config, repo, {})

    with TestClient(app) as client:
        response = client.get("/api/channels/providers")

    assert response.status_code == 200
    by_provider = {item["provider"]: item for item in response.json()["providers"]}
    assert by_provider["slack"]["configured"] is False
    assert by_provider["slack"]["connectable"] is False
    assert by_provider["slack"]["connection_status"] == "not_connected"
    assert "Slack credentials" in by_provider["slack"]["unavailable_reason"]

    anyio.run(close_engine)


def test_get_providers_restarts_configured_channel_when_service_can_reconcile(tmp_path, monkeypatch):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "feishu": {"enabled": True},
        }
    )
    channels_config = {
        "feishu": {
            "enabled": True,
            "app_id": "feishu-app",
            "app_secret": "feishu-secret",
        }
    }
    app = _make_app(config, repo, channels_config)
    status = {
        "service_running": True,
        "channels": {
            "feishu": {
                "enabled": True,
                "running": False,
            }
        },
    }
    reconciled: list[tuple[str, dict]] = []

    async def ensure_channel_ready(provider, runtime_config):
        reconciled.append((provider, dict(runtime_config)))
        status["channels"][provider]["running"] = True
        return True

    service = SimpleNamespace(
        get_status=lambda: status,
        ensure_channel_ready=ensure_channel_ready,
    )
    monkeypatch.setattr("app.channels.service.get_channel_service", lambda: service)

    with TestClient(app) as client:
        response = client.get("/api/channels/providers")

    assert response.status_code == 200
    by_provider = {item["provider"]: item for item in response.json()["providers"]}
    assert by_provider["feishu"]["configured"] is True
    assert by_provider["feishu"]["connectable"] is True
    assert by_provider["feishu"]["connection_status"] == "not_connected"
    assert by_provider["feishu"]["unavailable_reason"] is None
    assert reconciled == [("feishu", channels_config["feishu"])]

    anyio.run(close_engine)


@pytest.mark.parametrize("newest_status", ["connected", "pending"])
def test_get_providers_uses_newest_connection_status_per_provider(tmp_path, newest_status):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)

    async def seed_connections():
        await repo.upsert_connection(
            owner_user_id=str(_user().id),
            provider="slack",
            external_account_id="U-old",
            workspace_id="T-old",
            status="revoked",
        )
        await anyio.sleep(0.01)
        await repo.upsert_connection(
            owner_user_id=str(_user().id),
            provider="slack",
            external_account_id="U-new",
            workspace_id="T-new",
            status=newest_status,
        )

    anyio.run(seed_connections)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())

    with TestClient(app) as client:
        response = client.get("/api/channels/providers")

    assert response.status_code == 200
    by_provider = {item["provider"]: item for item in response.json()["providers"]}
    assert by_provider["slack"]["connection_status"] == newest_status

    anyio.run(close_engine)


def test_get_providers_stays_connected_until_the_last_workspace_is_unlinked(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    app = _make_app(_enabled_connections_config(), repo, _channels_config(), user_factory=_non_admin_user)

    async def bind(workspace):
        return await repo.upsert_connection(owner_user_id=str(_non_admin_user().id), provider="slack", external_account_id="U1", workspace_id=workspace)

    try:
        with TestClient(app) as client:
            bindings = [client.portal.call(bind, workspace) for workspace in ("T1", "T2")]
            for binding, expected in zip(bindings, ("connected", "revoked"), strict=True):
                assert client.delete(f"/api/channels/connections/{binding['id']}").status_code == 204
                providers = client.get("/api/channels/providers").json()["providers"]
                assert next(item["connection_status"] for item in providers if item["provider"] == "slack") == expected
    finally:
        anyio.run(close_engine)


def test_get_connections_returns_current_user_connections_only(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)

    async def seed_connections():
        await repo.upsert_connection(
            owner_user_id=str(_user().id),
            provider="telegram",
            external_account_id="42",
            external_account_name="Alice",
            status="connected",
        )
        await repo.upsert_connection(
            owner_user_id="other-user",
            provider="telegram",
            external_account_id="99",
            external_account_name="Bob",
            status="connected",
        )

    anyio.run(seed_connections)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())

    with TestClient(app) as client:
        response = client.get("/api/channels/connections")

    assert response.status_code == 200
    body = response.json()
    assert len(body["connections"]) == 1
    assert body["connections"][0]["provider"] == "telegram"
    assert body["connections"][0]["external_account_id"] == "42"

    anyio.run(close_engine)


def test_connect_telegram_returns_deep_link_and_persists_state(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())

    with TestClient(app) as client:
        response = client.post("/api/channels/telegram/connect")

    assert response.status_code == 200
    body = response.json()
    assert body["provider"] == "telegram"
    assert body["mode"] == "deep_link"
    assert body["url"].startswith("https://t.me/deerflow_bot?start=")
    assert body["code"]
    assert "/start" in body["instruction"]

    async def count_states():
        return await repo.count_oauth_states(owner_user_id=str(_user().id), provider="telegram")

    assert anyio.run(count_states) == 1

    anyio.run(close_engine)


def test_connect_slack_returns_binding_command_and_persists_state(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())

    with TestClient(app) as client:
        response = client.post("/api/channels/slack/connect")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["provider"] == "slack"
    assert body["mode"] == "binding_code"
    assert body["url"] is None
    assert len(body["code"]) >= 22
    assert body["instruction"] == f"Send /connect {body['code']} to the DeerFlow Slack bot."

    async def count_states():
        return await repo.count_oauth_states(owner_user_id=str(_user().id), provider="slack")

    assert anyio.run(count_states) == 1

    anyio.run(close_engine)


def test_connect_attempt_reports_only_its_own_completed_slack_binding(tmp_path, monkeypatch):
    from queue import Queue

    import anyio
    from slack_sdk import WebClient

    from app.channels.message_bus import MessageBus
    from app.channels.slack import SlackChannel

    repo = anyio.run(_make_repo, tmp_path)
    user = _non_admin_user()
    app = _make_app(_enabled_connections_config(), repo, _channels_config(), user_factory=lambda: user)
    slack = SlackChannel(bus=MessageBus(), config={"connection_repo": repo})
    slack._web_client = WebClient(token="offline")
    replies = Queue()

    def post_reply(url, args):
        replies.put(args["json"]["text"])
        return {"status": 200, "headers": {}, "body": '{"ok": true}'}

    monkeypatch.setattr(slack._web_client, "_perform_urllib_http_request", post_reply)

    def bind(code, workspace, *, ts="1710000000.000100"):
        slack._handle_message_event({"type": "message", "user": "U1", "channel": "C1", "ts": ts, "text": f"/connect {code}"}, team_id=workspace)
        reply = replies.get(timeout=5)
        assert code not in reply
        return reply

    try:
        with TestClient(app) as client:
            slack._loop = client.portal.call(asyncio.get_running_loop)

            def poll(attempt, provider="slack"):
                response = client.get(f"/api/channels/{provider}/connect/{attempt['attempt_id']}")
                assert response.status_code == 200
                assert response.headers["cache-control"] == "no-store"
                return response.json()

            first, second, incomplete = [client.post("/api/channels/slack/connect").json() for _ in range(3)]
            assert first["code"] != first["attempt_id"]
            pending = {"connection_id": None}
            bind(first["attempt_id"], "T1")
            assert poll(first) == pending
            bind(second["code"], "T2")
            rows = client.get("/api/channels/connections").json()["connections"]
            assert [row["workspace_id"] for row in rows] == ["T2"]
            second_receipt = {"connection_id": rows[0]["id"]}
            assert poll(second) == second_receipt
            assert poll(first) == pending
            bind(first["code"], "T1")
            bind(incomplete["code"], "")
            rows = client.get("/api/channels/connections").json()["connections"]
            assert poll(first) == {"connection_id": next(row["id"] for row in rows if row["workspace_id"] == "T1")}
            assert poll(second) == second_receipt
            assert poll(incomplete) == poll({"attempt_id": "unknown"}) == pending
            assert bind(incomplete["code"], "T1", ts="1710000000.000200") == "Slack connected to DeerFlow."
            assert poll(incomplete) == poll(first)
            assert bind(incomplete["code"], "T1", ts="1710000000.000200") == "Slack connection request was already processed."
            assert bind(incomplete["code"], "T1", ts="1710000000.000300") == "Slack connection code is invalid or expired."
            assert poll(first, "discord") == pending
            original_user = user
            user = _user()
            assert poll(first) == pending
            user = original_user
            first_id = poll(first)["connection_id"]
            assert client.delete(f"/api/channels/connections/{first_id}").status_code == 204
            assert bind(incomplete["code"], "T1", ts="1710000000.000200") == "Slack connection request was already processed."
            assert poll(incomplete) == pending
            assert poll(second) == second_receipt
    finally:
        anyio.run(close_engine)


def test_connect_binding_code_caps_pending_states_per_provider(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())

    with TestClient(app) as client:
        responses = [client.post("/api/channels/slack/connect") for _ in range(6)]

    assert [response.status_code for response in responses[:5]] == [200, 200, 200, 200, 200]
    assert responses[5].status_code == 429
    assert "Too many pending channel connection codes" in responses[5].json()["detail"]

    async def count_states():
        return await repo.count_oauth_states(owner_user_id=str(_user().id), provider="slack")

    assert anyio.run(count_states) == 5

    anyio.run(close_engine)


def test_connect_discord_returns_binding_command_and_persists_state(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())

    with TestClient(app) as client:
        response = client.post("/api/channels/discord/connect")

    assert response.status_code == 200
    body = response.json()
    assert body["provider"] == "discord"
    assert body["mode"] == "binding_code"
    assert body["url"] is None
    assert body["code"]
    assert body["instruction"] == f"Send /connect {body['code']} to the DeerFlow Discord bot."

    async def count_states():
        return await repo.count_oauth_states(owner_user_id=str(_user().id), provider="discord")

    assert anyio.run(count_states) == 1

    anyio.run(close_engine)


def test_connect_existing_binding_code_channels_return_command_and_persist_state(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())

    providers = ["feishu", "dingtalk", "wechat", "wecom"]
    with TestClient(app) as client:
        responses = {provider: client.post(f"/api/channels/{provider}/connect") for provider in providers}

    for provider, response in responses.items():
        expected_display_name = {
            "feishu": "Feishu",
            "dingtalk": "DingTalk",
            "wechat": "WeChat",
            "wecom": "WeCom",
        }[provider]
        assert response.status_code == 200
        body = response.json()
        assert body["provider"] == provider
        assert body["mode"] == "binding_code"
        assert body["url"] is None
        assert len(body["code"]) >= 22
        assert body["instruction"] == f"Send /connect {body['code']} to the DeerFlow {expected_display_name} bot."

        async def count_states(provider=provider):
            return await repo.count_oauth_states(owner_user_id=str(_user().id), provider=provider)

        assert anyio.run(count_states) == 1

    anyio.run(close_engine)


@pytest.mark.parametrize("provider", ["qq", "wecom"])
def test_browser_group_names_survive_state_consumption_and_bind_two_groups(tmp_path, monkeypatch, provider):
    import anyio

    from app.channels.message_bus import MessageBus
    from app.channels.qq import QQChannel
    from app.channels.wecom import WeComChannel

    monkeypatch.setattr(channel_connections, "_ensure_runtime_channel_ready_if_available", AsyncMock())
    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate({"enabled": True, provider: {"enabled": True}})
    runtime = {"qq": {"enabled": True, "app_id": "app-1", "client_secret": "offline"}, "wecom": {"enabled": True, "bot_id": "bot-1", "bot_secret": "offline"}}
    app = _make_app(config, repo, runtime)
    try:
        with TestClient(app) as client:
            responses = [client.post(f"/api/channels/{provider}/connect", json={"group_name": name}) for name in ("Release team", "Support team")]
        assert all(response.status_code == 200 for response in responses), [response.text for response in responses]

        async def bind_groups():
            if provider == "qq":
                channel = QQChannel(MessageBus(), {"app_id": "app-1", "connection_repo": repo})
                channel.send = AsyncMock()
            else:
                channel = WeComChannel(MessageBus(), {"connection_repo": repo})
                channel._send_connection_reply = AsyncMock()
            for index, response in enumerate(responses):
                code = response.json()["code"]
                if provider == "qq":
                    await channel._handle_inbound({"t": "GROUP_AT_MESSAGE_CREATE", "d": {"id": f"message-{index}", "author": {"member_openid": "alice"}, "group_openid": f"group-{index}", "content": f"/connect {code}"}})
                else:
                    await channel._bind_connection_from_connect_code(frame={"body": {"aibotid": "bot-1", "chattype": "group", "chatid": f"wr-group-{index}"}}, user_id="alice", code=code)
            return await repo.list_connections(str(_user().id))

        rows = anyio.run(bind_groups)
        assert len(rows) == 2
        assert len({row["id"] for row in rows}) == 2
        assert len({row["workspace_id"] for row in rows}) == 2
        assert {row["workspace_name"] for row in rows} == {"Release team", "Support team"}
        with TestClient(app) as client:
            for response, name in zip(responses, ("Release team", "Support team"), strict=True):
                attempt_id = response.json()["attempt_id"]
                receipt = client.get(f"/api/channels/{provider}/connect/{attempt_id}").json()
                assert receipt["connection_id"] == next(row["id"] for row in rows if row["workspace_name"] == name)
    finally:
        anyio.run(close_engine)


def test_connect_unconfigured_runtime_channel_returns_400(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    app = _make_app(_enabled_connections_config(), repo, {})

    with TestClient(app) as client:
        response = client.post("/api/channels/slack/connect")

    assert response.status_code == 400
    assert "Slack credentials" in response.json()["detail"]

    anyio.run(close_engine)


@pytest.mark.parametrize("provider", ["enabled", "require_bound_identity", "provider_status", "unknown_provider"])
def test_connect_rejects_non_provider_config_attribute_with_404(tmp_path, provider):
    import anyio

    # A request-supplied provider name that collides with a real (non-provider)
    # ChannelConnectionsConfig attribute -- e.g. the "enabled" /
    # "require_bound_identity" bool fields, or the "provider_status" method --
    # must resolve to the intended 404. Before the allowlist check, an
    # unrestricted getattr returned that attribute instead of falling through to
    # the 404, and the connect handler then dereferenced it as a provider config
    # (AttributeError -> HTTP 500) for any authenticated user.
    repo = anyio.run(_make_repo, tmp_path)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(f"/api/channels/{provider}/connect")

    assert response.status_code == 404
    assert response.json()["detail"] == "Unknown channel provider"

    anyio.run(close_engine)


def test_configure_provider_runtime_credentials_enables_connect_without_file_edits(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "slack": {"enabled": True},
        }
    )
    app = _make_app(config, repo, {})

    with TestClient(app) as client:
        configure_response = client.post(
            "/api/channels/slack/runtime-config",
            json={"values": {"bot_token": "xoxb-ui", "app_token": "xapp-ui"}},
        )
        connect_response = client.post("/api/channels/slack/connect")

    assert configure_response.status_code == 200
    configured = configure_response.json()
    assert configured["provider"] == "slack"
    assert configured["configured"] is True
    assert configured["connectable"] is True
    assert configured["connection_status"] == "not_connected"
    assert _channels(app)["slack"] == {
        "enabled": True,
        "bot_token": "xoxb-ui",
        "app_token": "xapp-ui",
    }
    assert connect_response.status_code == 200
    assert connect_response.json()["provider"] == "slack"

    anyio.run(close_engine)


def test_runtime_config_endpoints_require_admin(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "slack": {"enabled": True},
        }
    )
    app = make_authed_test_app(user_factory=_non_admin_user)
    app.state.channel_connections_config = config
    app.state.channel_connection_repo = repo
    runtime_config_dir = TemporaryDirectory()
    app.state.channel_runtime_config_tmpdir = runtime_config_dir
    app.state.channel_runtime_config_store = ChannelRuntimeConfigStore(f"{runtime_config_dir.name}/runtime-config.json")
    app.include_router(channel_connections.router)

    with TestClient(app) as client:
        configure_response = client.post(
            "/api/channels/slack/runtime-config",
            json={"values": {"bot_token": "xoxb-ui", "app_token": "xapp-ui"}},
        )
        disconnect_response = client.delete("/api/channels/slack/runtime-config")
        providers_response = client.get("/api/channels/providers")

    assert configure_response.status_code == 403
    assert "Admin privileges" in configure_response.json()["detail"]
    assert disconnect_response.status_code == 403
    # Read-only provider listing stays available to regular users.
    assert providers_response.status_code == 200

    anyio.run(close_engine)


@pytest.mark.parametrize("method", ["POST", "DELETE"])
@pytest.mark.parametrize("failure", ["loop", "unreadable", "readonly-directory", "replace"])
def test_runtime_config_rejects_unavailable_path_before_changing_channel(tmp_path, monkeypatch, method, failure):
    import anyio

    if failure in {"unreadable", "readonly-directory"} and (os.name != "posix" or os.geteuid() == 0):
        pytest.skip("requires POSIX file permission enforcement")

    path = tmp_path / "channels" / "runtime-config.json"
    path.parent.mkdir()
    destination = tmp_path / "destination"
    destination.mkdir()
    peer = destination / "peer.json"
    symlink_or_skip(path, peer)
    original = b'{"telegram":{"enabled":true}}'
    if failure == "loop":
        symlink_or_skip(peer, path)
    else:
        peer.write_bytes(original)
    lock_path = advisory_lock_path(peer)
    lock_paths = {lock_path}
    if (legacy := legacy_advisory_lock_path(peer, lock_path)) is not None:
        lock_paths.add(legacy)
    for lock in lock_paths:
        lock.touch()

    store = ChannelRuntimeConfigStore(path)
    before = store.load_all()
    replace_attempted = threading.Event()
    original_replace = type(peer).replace

    def replace(staging, target):
        if target == peer:
            assert staging.parent == destination
            assert staging.read_bytes()
            replace_attempted.set()
            raise OSError("simulated runtime config publication failure")
        return original_replace(staging, target)

    repo = anyio.run(_make_repo, tmp_path)
    try:
        if failure == "unreadable":
            peer.chmod(0)
            with pytest.raises(PermissionError):
                peer.read_bytes()
        elif failure == "readonly-directory":
            destination.chmod(0o500)
            assert path.read_bytes() == original
            for lock in lock_paths:
                with lock.open("a+b"):
                    pass
            with pytest.raises(PermissionError), NamedTemporaryFile(dir=destination):
                pass
        elif failure == "replace":
            monkeypatch.setattr(type(peer), "replace", replace)

        async def seed_connection():
            await repo.upsert_connection(owner_user_id=str(_user().id), provider="slack", external_account_id="U123", status="connected")

        anyio.run(seed_connection)
        service = SimpleNamespace(configure_channel=AsyncMock(return_value=True), remove_channel=AsyncMock(return_value=True))
        monkeypatch.setattr("app.channels.service.get_channel_service", lambda: service)
        app = _make_app(_enabled_connections_config(), repo, _channels_config(), runtime_config_store=store)
        body = {"values": {"bot_token": "xoxb-fixture", "app_token": "xapp-fixture"}} if method == "POST" else None

        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.request(method, "/api/channels/slack/runtime-config", json=body)

        assert replace_attempted.is_set() == (failure == "replace")
        assert response.status_code == 503
        service.configure_channel.assert_not_awaited()
        service.remove_channel.assert_not_awaited()
        assert anyio.run(repo.list_connections, str(_user().id))[0]["status"] == "connected"
        assert str(path) not in response.text and str(peer) not in response.text
        assert "xoxb-fixture" not in response.text
        assert path.readlink() == peer
        assert store.load_all() == before
        assert set(destination.iterdir()) == {peer, *lock_paths}
    finally:
        if failure == "unreadable":
            peer.chmod(0o600)
        elif failure == "readonly-directory":
            destination.chmod(0o700)
        anyio.run(close_engine)
    if failure == "loop":
        assert peer.readlink() == path
    else:
        assert peer.read_bytes() == original
        assert ChannelRuntimeConfigStore(path).load_all() == before


def test_configure_provider_runtime_rolls_back_visible_state_when_start_fails(tmp_path, monkeypatch):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "slack": {"enabled": True},
        }
    )
    existing_runtime_config = {
        "enabled": True,
        "bot_token": "xoxb-old",
        "app_token": "xapp-old",
    }
    runtime_config_store = ChannelRuntimeConfigStore(tmp_path / "channels" / "runtime-config.json")
    runtime_config_store.set_provider_config("slack", existing_runtime_config)
    service = SimpleNamespace(configure_channel=AsyncMock(return_value=False))
    monkeypatch.setattr("app.channels.service.get_channel_service", lambda: service)
    app = _make_app(
        config,
        repo,
        {"slack": dict(existing_runtime_config)},
        runtime_config_store=runtime_config_store,
    )

    with TestClient(app) as client:
        response = client.post(
            "/api/channels/slack/runtime-config",
            json={"values": {"bot_token": "xoxb-new", "app_token": "xapp-new"}},
        )

    assert response.status_code == 400
    assert "Failed to start Slack channel" in response.json()["detail"]
    service.configure_channel.assert_awaited_once_with(
        "slack",
        {
            "enabled": True,
            "bot_token": "xoxb-new",
            "app_token": "xapp-new",
        },
    )
    assert _channels(app)["slack"] == existing_runtime_config
    assert runtime_config_store.get_provider_config("slack") == existing_runtime_config

    anyio.run(close_engine)


class _RuntimeConfigTransport:
    def __init__(self, *, bus, config):
        self.is_running = False
        self.token = config["bot_token"]
        self.fail_stop = False

    async def start(self):
        self.is_running = self.token != "reject-start"

    async def stop(self):
        if self.fail_stop:
            raise OSError("simulated transport stop failure")
        self.is_running = False


@pytest.mark.parametrize("readiness", ["providers", "connect", "service"])
@pytest.mark.parametrize("previous", [None, {"enabled": False}], ids=["missing", "disabled"])
def test_failed_first_runtime_config_retries_transport_cleanup(tmp_path, monkeypatch, readiness, previous):
    store = ChannelRuntimeConfigStore(tmp_path / "runtime-config.json")
    channels_config = {"slack": previous} if previous is not None else {}
    config = ChannelConnectionsConfig(enabled=True, slack={"enabled": True})
    app = _make_app(config, None, channels_config, runtime_config_store=store)
    service = ChannelService(channels_config=channels_config, runtime_config_store=store)
    monkeypatch.setattr("app.channels.service.get_channel_service", lambda: service)
    monkeypatch.setitem(CHANNEL_DEFINITIONS, "slack", replace(CHANNEL_DEFINITIONS["slack"], adapter=f"{__name__}:_RuntimeConfigTransport"))
    starts = []
    stops = []

    async def fail_start_after_opening(transport):
        starts.append(transport)
        transport.is_running = True
        raise OSError("simulated startup failure after opening the transport")

    async def stop(transport):
        stops.append(transport)
        if len(stops) <= 2:
            raise OSError("simulated temporary transport stop failure")
        transport.is_running = False

    monkeypatch.setattr(_RuntimeConfigTransport, "start", fail_start_after_opening)
    monkeypatch.setattr(_RuntimeConfigTransport, "stop", stop)
    with TestClient(app) as client:
        client.portal.call(service.start)
        try:
            response = client.post("/api/channels/slack/runtime-config", json={"values": {"bot_token": "fixture-token", "app_token": "fixture-app"}})
            assert response.status_code == 503
            [retained] = starts
            assert retained.is_running
            assert stops == [retained, retained]
            assert service.get_channel("slack") is None
            assert store.get_provider_config("slack") is None

            if readiness == "providers":
                response = client.get("/api/channels/providers")
                assert response.status_code == 200
                [provider] = response.json()["providers"]
                assert not provider["configured"] and not provider["connectable"]
            elif readiness == "connect":
                assert client.post("/api/channels/slack/connect").status_code == 400
            else:
                assert not client.portal.call(service.ensure_channel_ready, "slack")

            assert service.get_channel("slack") is None
            assert starts == [retained]
            assert stops == [retained, retained, retained]
            assert not retained.is_running
            assert store.get_provider_config("slack") is None
        finally:
            client.portal.call(service.stop)


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        ("start", 400),
        ("start-recovery", 400),
        ("start-retained", 400),
        ("start-retained-readiness", 503),
        ("stop", 400),
        ("revoke", 500),
        ("revoke-after-rotation", 500),
        ("revoke-retired-conflict", 503),
        ("revoke-active-conflict", 503),
        ("revoke-both-conflict", 503),
        ("revoke-sibling-conflict", 503),
        ("revoke-repeated-rotation", 500),
        ("revoke-unreadable", 503),
        ("readback", 500),
    ],
)
def test_runtime_config_keeps_file_binding_and_live_transport_in_sync(tmp_path, monkeypatch, failure, status):
    import anyio

    path = tmp_path / "runtime-config.json"
    before = {"enabled": True, "bot_token": "xoxb-old", "app_token": "xapp-old"}
    newer = {"enabled": True, "bot_token": "xoxb-new", "app_token": "xapp-new"}
    peer = {"enabled": True, "bot_token": "xoxb-peer", "app_token": "xapp-peer"}
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    if failure in {"revoke-after-rotation", "revoke-repeated-rotation"} or failure.endswith("-conflict"):
        symlink_or_skip(path, first)
        ChannelRuntimeConfigStore(second).set_provider_config("slack", newer)
    store = ChannelRuntimeConfigStore(path)
    store.set_provider_config("slack", before)
    repo = anyio.run(_make_repo, tmp_path)
    app = _make_app(_enabled_connections_config(), repo, {"slack": before}, runtime_config_store=store)
    service = ChannelService(channels_config={"slack": before}, runtime_config_store=store)
    monkeypatch.setattr("app.channels.service.get_channel_service", lambda: service)
    monkeypatch.setitem(CHANNEL_DEFINITIONS, "slack", replace(CHANNEL_DEFINITIONS["slack"], adapter=f"{__name__}:_RuntimeConfigTransport"))

    def rotate(target=second):
        replacement = path.with_suffix(".next")
        symlink_or_skip(replacement, target)
        replacement.replace(path)

    publications = []
    sibling = {"enabled": True, "bot_token": "tg-peer"}
    if failure.endswith("-conflict") or failure == "revoke-repeated-rotation":
        save = store._save
        publication_count = 3 if failure == "revoke-repeated-rotation" else 2

        def rotate_after_publication(target, data):
            revision = save(target, data)
            if len(publications) < publication_count:
                assert data["slack"]["_runtime_disabled"] is True
                publications.append(target)
                if len(publications) == 1:
                    rotate()
                elif len(publications) == 2 and failure == "revoke-repeated-rotation":
                    ChannelRuntimeConfigStore(first).set_provider_config("telegram", sibling)
                    rotate(first)
            return revision

        monkeypatch.setattr(store, "_save", rotate_after_publication)

    async def fail_revoke(**_kwargs):
        assert service.get_channel("slack") is None
        if failure == "revoke-after-rotation":
            await asyncio.to_thread(rotate)
        if failure == "revoke-unreadable":
            await asyncio.to_thread(path.write_text, "{", encoding="utf-8")
        if failure.endswith("-conflict"):
            assert publications == [first, second]
            for target, conflict in [(first, "retired"), (second, "active")]:
                if failure in {f"revoke-{conflict}-conflict", "revoke-both-conflict"}:
                    await asyncio.to_thread(ChannelRuntimeConfigStore(target).set_provider_config, "slack", peer)
        if failure == "revoke-sibling-conflict":
            await asyncio.to_thread(ChannelRuntimeConfigStore(second).set_provider_config, "telegram", sibling)
        if failure == "revoke-repeated-rotation":
            assert publications == [first, second, first]
        raise RuntimeError("fixture repository unavailable")

    revoke = AsyncMock(side_effect=fail_revoke)
    readback_failed = threading.Event()
    previous_start_rejected = False
    retained_stop_attempts = 0

    if failure.startswith("start-retained"):
        start = _RuntimeConfigTransport.start
        stop = _RuntimeConfigTransport.stop

        async def fail_started_transport(transport):
            if transport.token == "reject-start":
                transport.is_running = True
                raise OSError("fixture startup failed after connecting")
            await start(transport)

        async def fail_first_cleanup(transport):
            nonlocal retained_stop_attempts
            if transport.token == "reject-start":
                retained_stop_attempts += 1
                failures = 2 if failure == "start-retained-readiness" else 1
                if retained_stop_attempts <= failures:
                    raise OSError("fixture temporary stop failure")
            await stop(transport)

        monkeypatch.setattr(_RuntimeConfigTransport, "start", fail_started_transport)
        monkeypatch.setattr(_RuntimeConfigTransport, "stop", fail_first_cleanup)

    if failure == "start-recovery":
        start = _RuntimeConfigTransport.start
        old_starts = 0

        async def fail_first_restart(transport):
            nonlocal old_starts, previous_start_rejected
            if transport.token == before["bot_token"]:
                old_starts += 1
                if old_starts == 2:
                    previous_start_rejected = True
                    return
            await start(transport)

        monkeypatch.setattr(_RuntimeConfigTransport, "start", fail_first_restart)

    async def seed_connection():
        await repo.upsert_connection(owner_user_id=str(_user().id), provider="slack", external_account_id="original-user", status="connected")

    try:
        anyio.run(seed_connection)
        if failure.startswith("revoke"):
            monkeypatch.setattr(repo, "disconnect_provider_connections", revoke)
        if failure == "readback":
            original_read = channel_connections._get_channels_config

            async def read(request):
                if service.get_channel("slack").token == "xoxb-new":
                    readback_failed.set()
                    raise OSError("fixture readback failure after commit")
                return await original_read(request)

            monkeypatch.setattr(channel_connections, "_get_channels_config", read)

        with TestClient(app, raise_server_exceptions=False) as client:
            client.portal.call(service.start)
            original = service.get_channel("slack")
            assert original is not None and original.is_running
            original.fail_stop = failure == "stop"
            try:
                if failure.startswith("start") or failure == "readback":
                    token = "reject-start" if failure.startswith("start") else "xoxb-new"
                    response = client.post("/api/channels/slack/runtime-config", json={"values": {"bot_token": token, "app_token": "xapp-new"}})
                else:
                    response = client.delete("/api/channels/slack/runtime-config")
                assert response.status_code == status
                if failure.startswith("revoke"):
                    revoke.assert_awaited_once_with(provider="slack")
                if failure == "readback":
                    assert readback_failed.is_set()
                if failure == "start-recovery":
                    assert previous_start_rejected
                if failure == "start-retained":
                    assert retained_stop_attempts == 2
                if failure == "start-retained-readiness":
                    assert retained_stop_attempts == 2
                    assert store.get_provider_config("slack") == before
                    assert service.get_channel_config("slack") == before
                    assert service.get_status()["channels"]["slack"]["running"] is False
                    assert service.get_channel("slack") is None
                    assert client.portal.call(service.ensure_channel_ready, "slack") is True
                    assert retained_stop_attempts == 3
                if failure in {"revoke-active-conflict", "revoke-both-conflict"}:
                    expected = peer
                    assert "active channel configuration changed" in response.json()["detail"]
                elif failure in {"readback", "revoke-after-rotation", "revoke-retired-conflict"}:
                    expected = newer
                elif failure == "revoke-sibling-conflict":
                    expected = {"enabled": False, "_runtime_disabled": True}
                else:
                    expected = before
                if failure == "revoke-retired-conflict":
                    assert "retired channel configuration file changed" in response.json()["detail"]
                if failure == "revoke-after-rotation" or failure.endswith("-conflict"):
                    assert path.readlink() == second
                    retired = peer if failure in {"revoke-retired-conflict", "revoke-both-conflict"} else before
                    assert ChannelRuntimeConfigStore(first).get_provider_config("slack") == retired
                if failure == "revoke-repeated-rotation":
                    assert path.readlink() == first
                    assert ChannelRuntimeConfigStore(second).get_provider_config("slack") == newer
                    assert store.get_provider_config("telegram") == sibling
                active = service.get_channel("slack")
                if failure in {"revoke-sibling-conflict", "revoke-unreadable"}:
                    assert active is None
                else:
                    assert active is not None and active.is_running and active.token == expected["bot_token"]
                    assert service.get_channel_config("slack") == expected
                assert store.get_provider_config("slack") == expected
                if failure == "revoke-unreadable":
                    assert path.read_text(encoding="utf-8") == "{"
                else:
                    assert json.loads(path.read_bytes())["slack"] == expected
                assert client.portal.call(repo.list_connections, str(_user().id))[0]["status"] == "connected"
                if failure.endswith("-conflict") or failure == "revoke-unreadable":
                    response = client.post("/api/channels/slack/runtime-config", json={"values": {"bot_token": "xoxb-next", "app_token": "xapp-next"}})
                    assert response.status_code == 200
                    active = service.get_channel("slack")
                    assert active is not None and active.is_running and active.token == "xoxb-next"
                    assert ChannelRuntimeConfigStore(path).get_provider_config("slack") == service.get_channel_config("slack")
                    if failure == "revoke-sibling-conflict":
                        assert store.get_provider_config("telegram") == sibling
                    assert client.portal.call(repo.list_connections, str(_user().id))[0]["status"] == "connected"
                assert not list(tmp_path.glob("*.tmp"))
            finally:
                original.fail_stop = False
                client.portal.call(service.stop)
    finally:
        anyio.run(close_engine)


@pytest.mark.parametrize("rotation", ["before-post", "during-start", "missing-masked-value", "invalid-replay-with-conflict"])
def test_runtime_config_post_uses_the_selected_file_through_transport_start(tmp_path, monkeypatch, rotation):
    path, first, second = (tmp_path / name for name in ("runtime.json", "first.json", "second.json"))
    before = {"enabled": True, "bot_token": "xoxb-first", "app_token": "xapp-first", "allowed_users": ["first"]}
    selected = {"enabled": True, "bot_token": "xoxb-second", "allowed_users": ["second"]}
    if rotation not in {"missing-masked-value", "invalid-replay-with-conflict"}:
        selected["app_token"] = "xapp-second"
    ChannelRuntimeConfigStore(first).set_provider_config("slack", before)
    ChannelRuntimeConfigStore(second).set_provider_config("slack", selected)
    symlink_or_skip(path, first)
    replacement = path.with_suffix(".next")
    symlink_or_skip(replacement, second)
    store = ChannelRuntimeConfigStore(path)
    service = ChannelService(channels_config={"slack": before}, runtime_config_store=store)
    monkeypatch.setattr("app.channels.service.get_channel_service", lambda: service)
    monkeypatch.setitem(CHANNEL_DEFINITIONS, "slack", replace(CHANNEL_DEFINITIONS["slack"], adapter=f"{__name__}:_RuntimeConfigTransport"))
    start = _RuntimeConfigTransport.start

    async def start_with_rotation(transport):
        if transport.token == "xoxb-edit":
            await asyncio.to_thread(replacement.replace, path)
        await start(transport)

    if rotation == "during-start":
        monkeypatch.setattr(_RuntimeConfigTransport, "start", start_with_rotation)

    sibling = {"enabled": True, "bot_token": "tg-peer"}
    if rotation == "invalid-replay-with-conflict":
        save, load = store._save, store._load

        def save_then_rotate(target, data):
            revision = save(target, data)
            if target == first:
                replacement.replace(path)
            return revision

        def update_retired_on_replay(target, **kwargs):
            if target == second and not ChannelRuntimeConfigStore(first).get_provider_config("telegram"):
                ChannelRuntimeConfigStore(first).set_provider_config("telegram", sibling)
            return load(target, **kwargs)

        monkeypatch.setattr(store, "_save", save_then_rotate)
        monkeypatch.setattr(store, "_load", update_retired_on_replay)

    app = _make_app(_enabled_connections_config(), None, runtime_config_store=store)
    with TestClient(app) as client:
        client.portal.call(service.start)
        try:
            if rotation in {"before-post", "missing-masked-value"}:
                replacement.replace(path)
            response = client.post(
                "/api/channels/slack/runtime-config",
                json={"values": {"bot_token": "xoxb-edit", "app_token": channel_connections._MASKED_CREDENTIAL_VALUE}},
            )
            if rotation == "during-start":
                assert response.status_code == 503
                assert json.loads(first.read_bytes())["slack"] == {**before, "bot_token": "xoxb-edit"}
                expected = live_expected = selected
            elif rotation == "invalid-replay-with-conflict":
                assert response.status_code == 503
                assert ChannelRuntimeConfigStore(first).load_all() == {"slack": {**before, "bot_token": "xoxb-edit"}, "telegram": sibling}
                expected, live_expected = selected, before
            else:
                assert json.loads(first.read_bytes())["slack"] == before
                if rotation == "missing-masked-value":
                    assert response.status_code == 400
                    expected, live_expected = selected, before
                else:
                    assert response.status_code == 200
                    expected = live_expected = {**selected, "bot_token": "xoxb-edit"}
            assert path.resolve() == second
            assert ChannelRuntimeConfigStore(path).get_provider_config("slack") == expected
            assert service.get_channel_config("slack") == live_expected
            active = service.get_channel("slack")
            assert active is not None and active.is_running and active.token == live_expected["bot_token"]
        finally:
            client.portal.call(service.stop)


def test_runtime_config_disconnect_keeps_committed_tombstone_when_selected_file_is_unreadable(tmp_path, monkeypatch):
    import anyio

    path, first, second = (tmp_path / name for name in ("runtime.json", "first.json", "second.json"))
    before = {"enabled": True, "bot_token": "xoxb-first", "app_token": "xapp-first"}
    ChannelRuntimeConfigStore(first).set_provider_config("slack", before)
    second.write_text("{", encoding="utf-8")
    symlink_or_skip(path, first)
    replacement = path.with_suffix(".next")
    symlink_or_skip(replacement, second)
    store = ChannelRuntimeConfigStore(path)
    repo = anyio.run(_make_repo, tmp_path)
    service = ChannelService(channels_config={"slack": before}, runtime_config_store=store)
    monkeypatch.setattr("app.channels.service.get_channel_service", lambda: service)
    monkeypatch.setitem(CHANNEL_DEFINITIONS, "slack", replace(CHANNEL_DEFINITIONS["slack"], adapter=f"{__name__}:_RuntimeConfigTransport"))
    revoke = repo.disconnect_provider_connections

    async def revoke_and_rotate(**kwargs):
        await revoke(**kwargs)
        await asyncio.to_thread(replacement.replace, path)

    async def seed_connection():
        await repo.upsert_connection(owner_user_id=str(_user().id), provider="slack", external_account_id="original-user", status="connected")

    monkeypatch.setattr(repo, "disconnect_provider_connections", revoke_and_rotate)
    app = _make_app(_enabled_connections_config(), repo, runtime_config_store=store)
    try:
        with TestClient(app) as client:
            client.portal.call(seed_connection)
            client.portal.call(service.start)
            try:
                assert service.get_channel("slack").is_running
                response = client.delete("/api/channels/slack/runtime-config")
                assert response.status_code == 503
                assert client.portal.call(repo.list_connections, str(_user().id))[0]["status"] == "revoked"
                assert second.read_text(encoding="utf-8") == "{"
                assert store.get_provider_config("slack") == ChannelRuntimeConfigStore(first).get_provider_config("slack") == {"enabled": False, "_runtime_disabled": True}
                assert client.get("/api/channels/providers").status_code == 200
                assert service.get_channel("slack") is None
            finally:
                client.portal.call(service.stop)
    finally:
        anyio.run(close_engine)


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "url"), [("GET", "/api/channels/providers"), ("POST", "/api/channels/slack/connect")])
async def test_pending_readiness_allows_an_unrelated_runtime_update(tmp_path, monkeypatch, method, url):
    slack = {"enabled": True, "bot_token": "xoxb-paused", "app_token": "xapp-fixture"}
    telegram = {"enabled": True, "bot_token": "telegram-fixture", "bot_username": "fixture_bot"}
    store = ChannelRuntimeConfigStore(tmp_path / "runtime-config.json")
    repo = await _make_repo(tmp_path)
    app = _make_app(_enabled_connections_config(), repo, {"slack": slack}, runtime_config_store=store)
    service = ChannelService(channels_config={}, runtime_config_store=store)
    monkeypatch.setattr("app.channels.service.get_channel_service", lambda: service)
    for provider in ("slack", "telegram"):
        monkeypatch.setitem(CHANNEL_DEFINITIONS, provider, replace(CHANNEL_DEFINITIONS[provider], adapter=f"{__name__}:_RuntimeConfigTransport"))

    entered = asyncio.Event()
    release = asyncio.Event()
    start = _RuntimeConfigTransport.start

    async def pause_slack(transport):
        if transport.token == slack["bot_token"]:
            entered.set()
            await release.wait()
        await start(transport)

    monkeypatch.setattr(_RuntimeConfigTransport, "start", pause_slack)
    try:
        await service.start()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            readiness = asyncio.create_task(client.request(method, url))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                values = {key: telegram[key] for key in ("bot_token", "bot_username")}
                update = await asyncio.wait_for(client.post("/api/channels/telegram/runtime-config", json={"values": values}), timeout=5)
                assert update.status_code == 200
                assert update.json()["credential_values"]["bot_username"] == telegram["bot_username"]
                assert not readiness.done()
                assert await asyncio.to_thread(store.load_all) == {"telegram": telegram}
                live_telegram = service.get_channel("telegram")
                assert live_telegram is not None and live_telegram.is_running and live_telegram.token == telegram["bot_token"]
            finally:
                release.set()
                await asyncio.gather(readiness, return_exceptions=True)
            assert readiness.result().status_code == 200
    finally:
        release.set()
        await service.stop()
        await close_engine()


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "url"), [("GET", "/api/channels/providers"), ("POST", "/api/channels/slack/restart")])
@pytest.mark.parametrize("provider", ["slack", "catalog-text"])
async def test_runtime_readiness_waits_for_a_pending_credential_change(tmp_path, monkeypatch, method, url, provider):
    url = url.replace("slack", provider)
    config = ChannelConnectionsConfig(enabled=True, **{provider: {"enabled": True}})
    before = {"enabled": True, "bot_token": "xoxb-old", "app_token": "xapp-old"}
    path = tmp_path / "runtime-config.json"
    store = ChannelRuntimeConfigStore(path)
    await asyncio.to_thread(store.set_provider_config, provider, before)
    app = _make_app(config, None, {provider: before}, runtime_config_store=store)
    app.include_router(channels.router)
    service = ChannelService(channels_config={provider: before}, runtime_config_store=store)
    monkeypatch.setattr("app.channels.service.get_channel_service", lambda: service)
    monkeypatch.setitem(CHANNEL_DEFINITIONS, provider, replace(CHANNEL_DEFINITIONS["slack"], adapter=f"{__name__}:_RuntimeConfigTransport"))
    published = threading.Event()
    release = threading.Event()
    waiting = asyncio.Event()
    acquired = asyncio.Event()
    publish = store.publish_for_live_update
    guard = channel_connections._runtime_config_mutation

    def pause_after_publication(*args):
        restore = publish(*args)
        published.set()
        assert release.wait(timeout=10)
        return restore

    target_provider = provider

    @asynccontextmanager
    async def observe_guard(request, provider=None):
        observe = request.url.path == url and provider == target_provider
        if observe:
            waiting.set()
        async with guard(request, provider):
            if observe:
                acquired.set()
            yield

    monkeypatch.setattr(store, "publish_for_live_update", pause_after_publication)
    monkeypatch.setattr(channel_connections, "_runtime_config_mutation", observe_guard)
    monkeypatch.setattr(channels, "_runtime_config_mutation", observe_guard)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        await service.start()
        tasks = []
        try:
            bad = {"bot_token": "reject-start", "app_token": "xapp-new"}
            write = asyncio.create_task(client.post(f"/api/channels/{provider}/runtime-config", json={"values": bad}))
            tasks.append(write)
            assert await asyncio.to_thread(published.wait, 5)
            read = asyncio.create_task(client.request(method, url))
            tasks.append(read)
            await asyncio.wait_for(waiting.wait(), timeout=5)
            assert not acquired.is_set()
            release.set()
            assert (await write).status_code == 400
            response = await read
            assert response.status_code == 200
            assert acquired.is_set()
            if method == "POST":
                assert response.json()["success"]
            assert service.get_channel_config(provider) == before
            assert service.get_channel(provider).is_running
            assert service.get_channel(provider).token == before["bot_token"]
            assert await asyncio.to_thread(store.get_provider_config, provider) == before
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await service.stop()


def test_configure_telegram_runtime_uses_new_bot_username_for_deep_link_without_mutating_config(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "telegram": {"enabled": True, "bot_username": "old_bot"},
        }
    )
    app = _make_app(config, repo, {})

    with TestClient(app) as client:
        configure_response = client.post(
            "/api/channels/telegram/runtime-config",
            json={"values": {"bot_token": "tg-token", "bot_username": "new_bot"}},
        )
        connect_response = client.post("/api/channels/telegram/connect")

    assert configure_response.status_code == 200
    assert configure_response.json()["credential_values"]["bot_username"] == "new_bot"
    assert connect_response.status_code == 200
    assert connect_response.json()["url"].startswith("https://t.me/new_bot?start=")
    # The original config object cached by get_app_config() must stay untouched.
    assert config.telegram.bot_username == "old_bot"

    anyio.run(close_engine)


def test_configure_provider_runtime_credentials_survive_local_restart(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "slack": {"enabled": True},
        }
    )
    runtime_config_path = tmp_path / "channels" / "runtime-config.json"
    first_app = _make_app(
        config,
        repo,
        {},
        runtime_config_store=ChannelRuntimeConfigStore(runtime_config_path),
    )

    with TestClient(first_app) as client:
        configure_response = client.post(
            "/api/channels/slack/runtime-config",
            json={"values": {"bot_token": "xoxb-ui", "app_token": "xapp-ui"}},
        )

    assert configure_response.status_code == 200

    restarted_app = _make_app(
        config,
        repo,
        runtime_config_store=ChannelRuntimeConfigStore(runtime_config_path),
        set_channels_config_state=False,
    )

    with TestClient(restarted_app) as client:
        response = client.get("/api/channels/providers")

    assert response.status_code == 200
    by_provider = {item["provider"]: item for item in response.json()["providers"]}
    assert by_provider["slack"]["configured"] is True
    assert by_provider["slack"]["connectable"] is True
    assert by_provider["slack"]["connection_status"] == "not_connected"
    assert _channels(restarted_app)["slack"] == {
        "enabled": True,
        "bot_token": "xoxb-ui",
        "app_token": "xapp-ui",
    }

    anyio.run(close_engine)


def test_runtime_config_saved_on_peer_workers_both_survive_restart(tmp_path):
    """Each Gateway worker keeps its own store; a save must not drop a peer's provider."""
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = _enabled_connections_config()
    runtime_config_path = tmp_path / "channels" / "runtime-config.json"
    # Both workers load the (empty) file before either one saves.
    worker_a = _make_app(config, repo, {}, runtime_config_store=ChannelRuntimeConfigStore(runtime_config_path))
    worker_b = _make_app(config, repo, {}, runtime_config_store=ChannelRuntimeConfigStore(runtime_config_path))

    with TestClient(worker_a) as client:
        telegram_response = client.post(
            "/api/channels/telegram/runtime-config",
            json={"values": {"bot_token": "tg-token", "bot_username": "ui_bot"}},
        )
    with TestClient(worker_b) as client:
        slack_response = client.post(
            "/api/channels/slack/runtime-config",
            json={"values": {"bot_token": "xoxb-ui", "app_token": "xapp-ui"}},
        )

    assert telegram_response.status_code == 200
    assert slack_response.status_code == 200
    assert ChannelRuntimeConfigStore(runtime_config_path).load_all() == {
        "telegram": {"enabled": True, "bot_token": "tg-token", "bot_username": "ui_bot"},
        "slack": {"enabled": True, "bot_token": "xoxb-ui", "app_token": "xapp-ui"},
    }

    anyio.run(close_engine)


def test_runtime_disconnect_on_one_worker_is_not_undone_by_a_peer_save(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = _enabled_connections_config()
    runtime_config_path = tmp_path / "channels" / "runtime-config.json"
    slack_config = {"enabled": True, "bot_token": "xoxb-ui", "app_token": "xapp-ui"}
    ChannelRuntimeConfigStore(runtime_config_path).set_provider_config("slack", slack_config)
    worker_a = _make_app(config, repo, {"slack": dict(slack_config)}, runtime_config_store=ChannelRuntimeConfigStore(runtime_config_path))
    worker_b = _make_app(config, repo, {"slack": dict(slack_config)}, runtime_config_store=ChannelRuntimeConfigStore(runtime_config_path))

    with TestClient(worker_a) as client:
        disconnect_response = client.delete("/api/channels/slack/runtime-config")
    with TestClient(worker_b) as client:
        telegram_response = client.post(
            "/api/channels/telegram/runtime-config",
            json={"values": {"bot_token": "tg-token", "bot_username": "ui_bot"}},
        )

    assert disconnect_response.status_code == 200
    assert telegram_response.status_code == 200
    persisted = ChannelRuntimeConfigStore(runtime_config_path).load_all()
    assert persisted["slack"] == {"enabled": False, "_runtime_disabled": True}
    assert persisted["telegram"]["bot_token"] == "tg-token"

    anyio.run(close_engine)


def test_configure_provider_runtime_credentials_preserves_masked_secrets(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "feishu": {"enabled": True},
        }
    )
    runtime_config_store = ChannelRuntimeConfigStore(tmp_path / "channels" / "runtime-config.json")
    app = _make_app(
        config,
        repo,
        {
            "feishu": {
                "enabled": True,
                "app_id": "old-app-id",
                "app_secret": "old-secret",
            }
        },
        runtime_config_store=runtime_config_store,
    )

    with TestClient(app) as client:
        configure_response = client.post(
            "/api/channels/feishu/runtime-config",
            json={
                "values": {
                    "app_id": "new-app-id",
                    "app_secret": "********",
                }
            },
        )
        providers_response = client.get("/api/channels/providers")

    assert configure_response.status_code == 200
    assert _channels(app)["feishu"] == {
        "enabled": True,
        "app_id": "new-app-id",
        "app_secret": "old-secret",
    }
    assert runtime_config_store.get_provider_config("feishu") == {
        "enabled": True,
        "app_id": "new-app-id",
        "app_secret": "old-secret",
    }
    by_provider = {item["provider"]: item for item in providers_response.json()["providers"]}
    assert by_provider["feishu"]["credential_values"] == {
        "app_id": "new-app-id",
        "app_secret": "********",
    }

    anyio.run(close_engine)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime_config", "expected_persisted"),
    [
        ({"enabled": True, "bot_token": "new-token"}, {"enabled": True, "bot_token": "new-token"}),
        (None, {"enabled": False, "_runtime_disabled": True}),
    ],
)
async def test_runtime_config_commit_drains_persistence_across_cancellation(
    monkeypatch,
    runtime_config,
    expected_persisted,
):
    started = threading.Event()
    release = threading.Event()
    persisted: dict[str, dict] = {}
    live_channels_config = {
        "telegram": {"enabled": True, "bot_token": "sibling"},
        "slack": {"enabled": True, "bot_token": "old-token"},
    }

    def set_provider_config(provider, value):
        started.set()
        assert release.wait(timeout=5)
        persisted[provider] = dict(value)

    def set_provider_disconnected(provider):
        started.set()
        assert release.wait(timeout=5)
        persisted[provider] = {"enabled": False, "_runtime_disabled": True}

    store = SimpleNamespace(
        set_provider_config=set_provider_config,
        set_provider_disconnected=set_provider_disconnected,
    )

    async def get_store(_request):
        return store

    async def get_channels_config(_request):
        return live_channels_config

    monkeypatch.setattr(channel_connections, "_get_runtime_config_store", get_store)
    monkeypatch.setattr(channel_connections, "_get_channels_config", get_channels_config)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

    task = asyncio.create_task(channel_connections._commit_runtime_channel_config(request, "slack", runtime_config))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert persisted["slack"] == expected_persisted


@pytest.mark.asyncio
async def test_cancelled_runtime_config_request_drains_live_application(tmp_path, monkeypatch):
    path = tmp_path / "runtime-config.json"
    store = ChannelRuntimeConfigStore(path)
    app = _make_app(_enabled_connections_config(), None, {}, runtime_config_store=store)
    entered = asyncio.Event()
    release = asyncio.Event()
    active = {}

    async def configure(provider, config):
        entered.set()
        await release.wait()
        active[provider] = config
        return True

    monkeypatch.setattr("app.channels.service.get_channel_service", lambda: SimpleNamespace(configure_channel=configure))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        values = {"bot_token": "xoxb-fixture", "app_token": "xapp-fixture"}
        request = asyncio.create_task(client.post("/api/channels/slack/runtime-config", json={"values": values}))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert json.loads(await asyncio.to_thread(path.read_bytes))["slack"] == {"enabled": True, **values}
            request.cancel()
            await asyncio.sleep(0)
            assert not request.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await request
        finally:
            release.set()
            await asyncio.gather(request, return_exceptions=True)
    assert active["slack"] == store.get_provider_config("slack")


def test_disconnect_provider_runtime_config_clears_connected_state(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "slack": {"enabled": True},
        }
    )
    runtime_config_store = ChannelRuntimeConfigStore(tmp_path / "channels" / "runtime-config.json")
    app = _make_app(config, repo, {}, runtime_config_store=runtime_config_store)

    with TestClient(app) as client:
        configure_response = client.post(
            "/api/channels/slack/runtime-config",
            json={"values": {"bot_token": "xoxb-ui", "app_token": "xapp-ui"}},
        )
        disconnect_response = client.delete("/api/channels/slack/runtime-config")
        providers_response = client.get("/api/channels/providers")

    assert configure_response.status_code == 200
    assert disconnect_response.status_code == 200
    disconnected = disconnect_response.json()
    assert disconnected["provider"] == "slack"
    assert disconnected["configured"] is False
    assert disconnected["connectable"] is False
    assert disconnected["connection_status"] == "not_connected"
    assert runtime_config_store.get_provider_config("slack") == {
        "enabled": False,
        "_runtime_disabled": True,
    }

    assert providers_response.status_code == 200
    by_provider = {item["provider"]: item for item in providers_response.json()["providers"]}
    assert by_provider["slack"]["connection_status"] == "not_connected"

    anyio.run(close_engine)


def test_disconnect_provider_runtime_config_suppresses_file_config_and_stops_channel(tmp_path, monkeypatch):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "feishu": {"enabled": True},
        }
    )
    set_app_config(
        AppConfig.model_validate(
            {
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "channels": {
                    "feishu": {
                        "enabled": True,
                        "app_id": "file-app-id",
                        "app_secret": "file-secret",
                    }
                },
            }
        )
    )
    runtime_config_store = ChannelRuntimeConfigStore(tmp_path / "channels" / "runtime-config.json")
    runtime_config_store.set_provider_config(
        "feishu",
        {
            "enabled": True,
            "app_id": "runtime-app-id",
            "app_secret": "runtime-secret",
        },
    )
    service = SimpleNamespace(
        configure_channel=AsyncMock(return_value=True),
        remove_channel=AsyncMock(return_value=True),
    )
    monkeypatch.setattr("app.channels.service.get_channel_service", lambda: service)
    app = _make_app(
        config,
        repo,
        {
            "feishu": {
                "enabled": True,
                "app_id": "runtime-app-id",
                "app_secret": "runtime-secret",
            }
        },
        runtime_config_store=runtime_config_store,
    )

    with TestClient(app) as client:
        disconnect_response = client.delete("/api/channels/feishu/runtime-config")
        providers_response = client.get("/api/channels/providers")

    assert disconnect_response.status_code == 200
    disconnected = disconnect_response.json()
    assert disconnected["provider"] == "feishu"
    assert disconnected["configured"] is False
    assert disconnected["connectable"] is False
    assert disconnected["connection_status"] == "not_connected"
    assert "feishu" not in _channels(app)
    service.remove_channel.assert_awaited_once_with("feishu")
    service.configure_channel.assert_not_awaited()

    assert providers_response.status_code == 200
    by_provider = {item["provider"]: item for item in providers_response.json()["providers"]}
    assert by_provider["feishu"]["configured"] is False
    assert by_provider["feishu"]["connection_status"] == "not_connected"

    anyio.run(close_engine)


def test_disconnect_provider_runtime_config_revokes_all_provider_connections(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)

    async def seed_connection():
        await repo.upsert_connection(
            owner_user_id=str(_user().id),
            provider="slack",
            external_account_id="U123",
            status="connected",
        )
        await repo.upsert_connection(
            owner_user_id="other-user",
            provider="slack",
            external_account_id="U456",
            status="connected",
        )
        await repo.upsert_connection(
            owner_user_id="other-user",
            provider="telegram",
            external_account_id="42",
            status="connected",
        )

    anyio.run(seed_connection)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "slack": {"enabled": True},
        }
    )
    runtime_config_store = ChannelRuntimeConfigStore(tmp_path / "channels" / "runtime-config.json")
    app = _make_app(config, repo, {}, runtime_config_store=runtime_config_store)

    with TestClient(app) as client:
        configure_response = client.post(
            "/api/channels/slack/runtime-config",
            json={"values": {"bot_token": "xoxb-ui", "app_token": "xapp-ui"}},
        )
        disconnect_response = client.delete("/api/channels/slack/runtime-config")

    assert configure_response.status_code == 200
    assert disconnect_response.status_code == 200

    async def get_connection_statuses():
        return {
            "admin_slack": (await repo.list_connections(str(_user().id)))[0]["status"],
            "other": {item["provider"]: item["status"] for item in await repo.list_connections("other-user")},
        }

    statuses = anyio.run(get_connection_statuses)
    assert statuses["admin_slack"] == "revoked"
    assert statuses["other"]["slack"] == "revoked"
    assert statuses["other"]["telegram"] == "connected"

    anyio.run(close_engine)


def test_get_providers_preserves_revoked_status_when_provider_unavailable(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)

    async def seed_connection():
        await repo.upsert_connection(
            owner_user_id=str(_user().id),
            provider="slack",
            external_account_id="U123",
            status="revoked",
        )

    anyio.run(seed_connection)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "slack": {"enabled": True},
        }
    )
    # No runtime channels_config -> the slack provider is unavailable.
    app = _make_app(config, repo, {})

    with TestClient(app) as client:
        response = client.get("/api/channels/providers")

    assert response.status_code == 200
    by_provider = {item["provider"]: item for item in response.json()["providers"]}
    assert by_provider["slack"]["connectable"] is False
    assert by_provider["slack"]["unavailable_reason"] is not None
    # A revoked binding must stay distinguishable from a never-connected one,
    # even when the runtime provider is currently unavailable.
    assert by_provider["slack"]["connection_status"] == "revoked"

    anyio.run(close_engine)


def test_configure_provider_runtime_does_not_clobber_concurrent_config_update(tmp_path, monkeypatch):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "slack": {"enabled": True},
            "telegram": {"enabled": True, "bot_username": "deerflow_bot"},
        }
    )
    runtime_config_store = ChannelRuntimeConfigStore(tmp_path / "channels" / "runtime-config.json")
    app = _make_app(config, repo, {}, runtime_config_store=runtime_config_store)

    async def configure_channel(provider, runtime_config):
        # Simulate a concurrent admin request for a *different* provider whose
        # save lands while this request awaits the worker restart.
        await asyncio.to_thread(runtime_config_store.set_provider_config, "telegram", {"enabled": True, "bot_token": "tg-token"})
        return True

    service = SimpleNamespace(configure_channel=configure_channel)
    monkeypatch.setattr("app.channels.service.get_channel_service", lambda: service)

    with TestClient(app) as client:
        response = client.post(
            "/api/channels/slack/runtime-config",
            json={"values": {"bot_token": "xoxb-ui", "app_token": "xapp-ui"}},
        )

    assert response.status_code == 200
    # The concurrent telegram write must survive alongside the slack write.
    assert _channels(app)["slack"]["bot_token"] == "xoxb-ui"
    assert _channels(app)["telegram"]["bot_token"] == "tg-token"

    anyio.run(close_engine)


def test_disconnect_provider_runtime_keeps_state_consistent_when_revoke_fails(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate(
        {
            "enabled": True,
            "slack": {"enabled": True},
        }
    )
    runtime_config_store = ChannelRuntimeConfigStore(tmp_path / "channels" / "runtime-config.json")
    app = _make_app(config, repo, {}, runtime_config_store=runtime_config_store)

    with TestClient(app) as client:
        configure_response = client.post(
            "/api/channels/slack/runtime-config",
            json={"values": {"bot_token": "xoxb-ui", "app_token": "xapp-ui"}},
        )
    assert configure_response.status_code == 200

    repo.disconnect_provider_connections = AsyncMock(side_effect=RuntimeError("db down"))

    with TestClient(app, raise_server_exceptions=False) as client:
        disconnect_response = client.delete("/api/channels/slack/runtime-config")

    assert disconnect_response.status_code == 500
    # When the DB revoke fails, the store/cache must not be left diverged from
    # the DB: the provider stays configured so a later re-configure cannot
    # silently reactivate un-revoked connection rows.
    assert _channels(app)["slack"]["bot_token"] == "xoxb-ui"
    assert runtime_config_store.get_provider_config("slack") == {
        "enabled": True,
        "bot_token": "xoxb-ui",
        "app_token": "xapp-ui",
    }

    anyio.run(close_engine)


def test_disconnect_connection_revokes_current_user_connection(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)

    async def seed_connection():
        connection = await repo.upsert_connection(
            owner_user_id=str(_user().id),
            provider="telegram",
            external_account_id="42",
            status="connected",
        )
        return connection["id"]

    connection_id = anyio.run(seed_connection)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())

    with TestClient(app) as client:
        response = client.delete(f"/api/channels/connections/{connection_id}")

    assert response.status_code == 204

    async def get_connection_status():
        return (await repo.list_connections(str(_user().id)))[0]["status"]

    assert anyio.run(get_connection_status) == "revoked"

    anyio.run(close_engine)


def test_disconnect_connection_is_current_user_scoped(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)

    async def seed_connection():
        connection = await repo.upsert_connection(
            owner_user_id="other-user",
            provider="telegram",
            external_account_id="42",
            status="connected",
        )
        return connection["id"]

    connection_id = anyio.run(seed_connection)
    app = _make_app(_enabled_connections_config(), repo, _channels_config())

    with TestClient(app) as client:
        response = client.delete(f"/api/channels/connections/{connection_id}")

    assert response.status_code == 404

    async def get_connection_status():
        return (await repo.list_connections("other-user"))[0]["status"]

    assert anyio.run(get_connection_status) == "connected"

    anyio.run(close_engine)


@pytest.mark.parametrize("environment", [{}, {"GATEWAY_WORKERS": "1"}, {"WEB_CONCURRENCY": "1"}, {"GATEWAY_WORKERS": ""}, {"DEER_FLOW_AUTH_DISABLED": "1", "DEER_FLOW_ENV": "local", "ENVIRONMENT": "local"}])
def test_wechat_qr_login_saves_credentials_without_exposing_token(monkeypatch, environment):
    from app.channels.wechat_qr_login import WechatQRLogin

    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    app = _make_app(_enabled_connections_config(), None, {})
    login = WechatQRLogin()
    login.request = AsyncMock(side_effect=[{"qrcode": "poll-secret", "qrcode_img_content": "scan-url"}, {"status": "confirmed", "bot_token": "new-secret", "ilink_bot_id": "bot-1"}])
    app.state.wechat_qr_login = login
    restart = AsyncMock(return_value=True)
    monkeypatch.setattr(channel_connections, "_restart_runtime_channel_if_available", restart)
    with TestClient(app) as client:
        started = client.post("/api/channels/wechat/qr-login")
        assert started.status_code == 200
        assert started.headers["cache-control"] == "no-store"
        assert "poll-secret" not in started.text
        url = f"/api/channels/wechat/qr-login/{started.json()['id']}"
        confirmed = client.post(f"{url}/poll")
        assert confirmed.status_code == 200
        assert confirmed.json()["status"] == "confirmed"
        assert confirmed.json()["provider"]["personal_binding_enabled"] is (environment.get("DEER_FLOW_AUTH_DISABLED") != "1")
        assert confirmed.json()["provider"]["credential_values"]["bot_token"] == "********"
        assert "new-secret" not in confirmed.text
        assert _channels(app)["wechat"]["bot_token"] == "new-secret"
        assert _channels(app)["wechat"]["ilink_bot_id"] == "bot-1"
        saved = ChannelRuntimeConfigStore(app.state.channel_runtime_config_store._path).get_provider_config("wechat")
        assert saved["bot_token"] == "new-secret"
        assert saved["ilink_bot_id"] == "bot-1"
        client.post(f"{url}/poll")
        restart.assert_awaited_once()
        assert client.delete(url).status_code == 204
        assert client.post(f"{url}/poll").status_code == 404


def test_wechat_qr_login_requires_admin_before_any_provider_calls():
    from app.channels.wechat_qr_login import WechatQRLogin

    app = make_authed_test_app(user_factory=_non_admin_user)
    login = WechatQRLogin()
    login.request = AsyncMock()
    app.state.wechat_qr_login = login
    app.include_router(channel_connections.router)
    with TestClient(app) as client:
        assert client.post("/api/channels/wechat/qr-login").status_code == 403
        assert client.post("/api/channels/wechat/qr-login/id/poll").status_code == 403
        assert client.delete("/api/channels/wechat/qr-login/id").status_code == 403
    login.request.assert_not_awaited()


def test_wechat_qr_login_respects_disabled_provider():
    app = _make_app(ChannelConnectionsConfig.model_validate({"enabled": True, "wechat": {"enabled": False}}), None)
    with TestClient(app) as client:
        assert client.post("/api/channels/wechat/qr-login").status_code == 400


@pytest.mark.parametrize("method,path", [("POST", "/api/channels/wechat/qr-login"), ("POST", "/api/channels/wechat/qr-login/session/poll"), ("DELETE", "/api/channels/wechat/qr-login/session")])
def test_wechat_qr_routes_reject_cookie_requests_without_csrf(method, path):
    from app.gateway.csrf_middleware import CSRFMiddleware

    app = _make_app(_enabled_connections_config(), None)
    app.add_middleware(CSRFMiddleware)
    with TestClient(app) as client:
        response = client.request(method, path, headers={"Cookie": "session=browser-session"})
    assert response.status_code == 403


@pytest.mark.parametrize("method", ["POST", "DELETE"])
@pytest.mark.parametrize(("provider", "expected_poll_status"), [("wechat", 404), ("catalog-text", 200)])
def test_runtime_config_change_invalidates_qr_only_for_wechat(monkeypatch, method, provider, expected_poll_status):
    from app.channels import service as channels
    from app.channels.catalog import ChannelCredentialField, ChannelDefinition
    from app.channels.wechat_qr_login import WechatQRLogin

    monkeypatch.setitem(
        CHANNEL_DEFINITIONS,
        "catalog-text",
        ChannelDefinition(
            "Catalog Text",
            f"{__name__}:_CatalogTextChannel",
            setup_mode="wechat_qr",
            credential_fields=(ChannelCredentialField("bot_token", "Bot token", secret=True),),
        ),
    )
    monkeypatch.setattr(channels, "_channel_service", None)
    config = ChannelConnectionsConfig(enabled=True, wechat={"enabled": True}, **{"catalog-text": {"enabled": True}})
    app = _make_app(config, None, {provider: {"enabled": True, "bot_token": "old-token"}})
    login = WechatQRLogin()
    login.request = AsyncMock(side_effect=[{"qrcode": "id", "qrcode_img_content": "scan"}, {"status": "wait"}])
    app.state.wechat_qr_login = login
    with TestClient(app) as client:
        started = client.post("/api/channels/wechat/qr-login")
        assert started.status_code == 200
        session_id = started.json()["id"]
        body = {"values": {"bot_token": "manual-token"}} if method == "POST" else None
        response = client.request(method, f"/api/channels/{provider}/runtime-config", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["configured"] is (method == "POST")
        poll = client.post(f"/api/channels/wechat/qr-login/{session_id}/poll")
        assert poll.status_code == expected_poll_status
        if expected_poll_status == 200:
            assert poll.json()["status"] == "pending"
    assert _channels(app).get(provider, {}).get("bot_token") == ("manual-token" if method == "POST" else None)


def test_wechat_pairing_code_is_validated_and_forwarded_without_echo(monkeypatch):
    from app.channels.wechat_qr_login import WechatQRLogin

    app = _make_app(_enabled_connections_config(), None, {})
    login = WechatQRLogin()
    login.request = AsyncMock(
        side_effect=[
            {"qrcode": "private-id", "qrcode_img_content": "scan-url"},
            {"status": "need_verifycode"},
            {"status": "confirmed", "bot_token": "new-secret", "baseurl": "https://ilinkai2.weixin.qq.com/"},
        ]
    )
    app.state.wechat_qr_login = login
    monkeypatch.setattr(channel_connections, "_restart_runtime_channel_if_available", AsyncMock(return_value=True))
    with TestClient(app) as client:
        session = client.post("/api/channels/wechat/qr-login").json()
        poll_url = f"/api/channels/wechat/qr-login/{session['id']}/poll"
        assert client.post(poll_url).json()["status"] == "verification_required"
        assert client.post(poll_url, json={"verify_code": "not-a-code"}).status_code == 422
        result = client.post(poll_url, json={"verify_code": "123456"})
        assert result.status_code == 200
        assert result.json()["status"] == "confirmed"
        assert "123456" not in result.text
        assert "new-secret" not in result.text
        assert login.request.call_args.kwargs["verify_code"] == "123456"
        saved = ChannelRuntimeConfigStore(app.state.channel_runtime_config_store._path).get_provider_config("wechat")
        assert saved["base_url"] == "https://ilinkai2.weixin.qq.com"


@pytest.mark.parametrize(
    "returned_fields,expected_id",
    [({}, "existing-bot"), ({"ilink_bot_id": None}, "existing-bot"), ({"ilink_bot_id": ""}, "existing-bot"), ({"ilink_bot_id": "   "}, "existing-bot"), ({"ilink_bot_id": "  replacement-bot  "}, "replacement-bot")],
)
def test_wechat_qr_confirmation_preserves_bot_id_unless_replaced(monkeypatch, returned_fields, expected_id):
    from app.channels.wechat_qr_login import WechatQRLogin

    existing = {"enabled": True, "bot_token": "old-token", "ilink_bot_id": "existing-bot"}
    app = _make_app(_enabled_connections_config(), None, {"wechat": existing})
    app.state.channel_runtime_config_store.set_provider_config("wechat", existing)
    login = WechatQRLogin()
    login.request = AsyncMock(side_effect=[{"qrcode": "private-id", "qrcode_img_content": "scan-url"}, {"status": "confirmed", "bot_token": "new-token", **returned_fields}])
    app.state.wechat_qr_login = login
    restart = AsyncMock(return_value=True)
    monkeypatch.setattr(channel_connections, "_restart_runtime_channel_if_available", restart)

    with TestClient(app) as client:
        started = client.post("/api/channels/wechat/qr-login")
        assert started.status_code == 200
        result = client.post(f"/api/channels/wechat/qr-login/{started.json()['id']}/poll")
        assert result.status_code == 200
        assert result.json()["status"] == "confirmed"

    expected = {**existing, "bot_token": "new-token", "ilink_bot_id": expected_id}
    restart.assert_awaited_once_with("wechat", expected)
    assert _channels(app)["wechat"] == expected
    saved = ChannelRuntimeConfigStore(app.state.channel_runtime_config_store._path).get_provider_config("wechat")
    assert saved == expected


@pytest.mark.parametrize(
    "worker_env",
    [
        {"GATEWAY_WORKERS": "2"},
        {"GATEWAY_WORKERS": "4"},
        {"WEB_CONCURRENCY": "2"},
        {"GATEWAY_WORKERS": "invalid"},
        # A blank GATEWAY_WORKERS is unset, so WEB_CONCURRENCY still decides.
        {"GATEWAY_WORKERS": "", "WEB_CONCURRENCY": "2"},
        # Kubernetes replicas run one worker each and declare their peers instead.
        {"GATEWAY_WORKERS": "1", "DEER_FLOW_MULTI_INSTANCE": "1"},
    ],
)
@pytest.mark.parametrize("method,suffix", [("POST", ""), ("POST", "/session/poll"), ("DELETE", "/session")])
def test_wechat_qr_routes_reject_unsupported_workers_before_session_access(monkeypatch, worker_env, method, suffix):
    from app.channels.wechat_qr_login import WechatQRLogin

    for name, value in worker_env.items():
        monkeypatch.setenv(name, value)
    app = _make_app(_enabled_connections_config(), None)
    login = WechatQRLogin()
    session = {"id": "session", "status": "pending", "qrcode_content": "scan-url", "expires_in": 180}
    login.start = AsyncMock(return_value=session)
    login.poll = AsyncMock(return_value=session)
    login.cancel = AsyncMock(return_value=None)
    app.state.wechat_qr_login = login

    with TestClient(app) as client:
        result = client.request(method, f"/api/channels/wechat/qr-login{suffix}")

    assert result.status_code == 503
    assert "single Gateway worker" in result.json()["detail"]
    assert "GATEWAY_WORKERS=1" in result.json()["detail"]
    login.start.assert_not_awaited()
    login.poll.assert_not_awaited()
    login.cancel.assert_not_awaited()


def test_manual_wechat_setup_remains_available_with_multiple_workers(monkeypatch):
    monkeypatch.setenv("GATEWAY_WORKERS", "2")
    app = _make_app(_enabled_connections_config(), None)
    restart = AsyncMock(return_value=True)
    monkeypatch.setattr(channel_connections, "_restart_runtime_channel_if_available", restart)

    with TestClient(app) as client:
        result = client.post("/api/channels/wechat/runtime-config", json={"values": {"bot_token": "manual-token"}})
    assert result.status_code == 200
    assert _channels(app)["wechat"]["bot_token"] == "manual-token"
    restart.assert_awaited_once()


def test_qq_provider_exposes_binding_flow_and_masks_secret(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate({"enabled": True, "qq": {"enabled": True}})
    app = _make_app(
        config,
        repo,
        {
            "qq": {
                "enabled": True,
                "app_id": "fixture-app",
                "client_secret": "fixture-private-secret",
            }
        },
    )
    try:
        with TestClient(app) as client:
            response = client.get("/api/channels/providers")
            assert response.status_code == 200
            providers = response.json()["providers"]
            assert len(providers) == 1
            provider = providers[0]
            assert provider["provider"] == "qq"
            assert provider["display_name"] == "QQ"
            assert provider["auth_mode"] == "binding_code"
            assert provider["configured"] is True
            assert provider["connectable"] is True
            assert provider["proactive_notifications"] is True
            assert "fixture-private-secret" not in response.text
            fields = {field["name"]: field for field in provider["credential_fields"]}
            assert fields["app_id"]["type"] == "text"
            assert fields["client_secret"]["type"] == "password"
            connected = client.post("/api/channels/qq/connect")
            assert connected.status_code == 200
            body = connected.json()
            assert body["mode"] == "binding_code"
            assert body["url"] is None
            assert body["instruction"] == f"Send /connect {body['code']} to the DeerFlow QQ bot."

        async def consume():
            return await repo.consume_oauth_state(provider="qq", state=body["code"])

        state = anyio.run(consume)
        assert state["owner_user_id"] == str(_user().id)
        assert anyio.run(consume) is None
    finally:
        anyio.run(close_engine)


def test_qq_runtime_credentials_can_be_configured_from_browser(tmp_path):
    import anyio

    repo = anyio.run(_make_repo, tmp_path)
    config = ChannelConnectionsConfig.model_validate({"enabled": True, "qq": {"enabled": True}})
    app = _make_app(config, repo, {})
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/channels/qq/runtime-config",
                json={
                    "values": {
                        "app_id": "fixture-app",
                        "client_secret": "fixture-private-secret",
                    }
                },
            )
            assert response.status_code == 200
            assert response.json()["configured"] is True
            assert "fixture-private-secret" not in response.text
            assert _channels(app)["qq"]["client_secret"] == "fixture-private-secret"
            assert client.post("/api/channels/qq/connect").status_code == 200
    finally:
        anyio.run(close_engine)
