"""Exercise the split protocol over HTTPX's transport boundary, without live credentials."""

import asyncio
import hashlib
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from langchain_core.tools import ToolException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from deerflow.config.extensions_config import McpServerConfig
from deerflow.mcp import browser_oauth as oauth
from deerflow.mcp import oauth_store


@pytest.fixture
def server():
    return McpServerConfig.model_validate(
        {
            "type": "http",
            "url": "https://observability.example/mcp",
            "user_oauth": {"client_id": "monitor", "issuer": "https://login.example", "redirect_uri": "https://gateway.example/api/mcp/user-oauth/callback", "scope": "logs:read"},
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pkce", [True, False])
async def test_metadata_challenge_and_preregistered_client(monkeypatch, server, pkce):
    from base64 import urlsafe_b64encode
    from unittest.mock import Mock

    seen = []
    issuer = server.user_oauth.issuer
    resource = server.url

    def responder(request):
        seen.append(request.url.path)
        if request.url.path == "/mcp":
            return httpx.Response(401, headers={"www-authenticate": 'Bearer resource_metadata="https://observability.example/mcp-metadata", scope="logs:read"'})
        if request.url.path == "/mcp-metadata":
            return httpx.Response(200, json={"resource": resource, "authorization_servers": [issuer]})
        assert request.url.path == "/.well-known/oauth-authorization-server"
        return httpx.Response(200, json={"issuer": issuer, "authorization_endpoint": issuer + "/authorize", "token_endpoint": issuer + "/token", "code_challenge_methods_supported": ["S256"] if pkce else []})

    store = Mock()
    monkeypatch.setattr(oauth, "_transport", lambda *_a, **_kw: httpx.MockTransport(responder))
    monkeypatch.setattr(oauth, "resolve_public_addresses", lambda *a, **k: ["192.0.2.1"])
    monkeypatch.setattr(oauth, "_store", lambda: store)
    if pkce:
        url = await oauth.begin_connection("logs", server, "alice", "browser-binding", "transaction-state")
        query = parse_qs(urlsplit(url).query)
        _, data = store.begin_delegated.call_args
        challenge = urlsafe_b64encode(hashlib.sha256(data["code_verifier"].encode()).digest()).decode().rstrip("=")
        assert query["resource"] == [resource] and query["client_id"] == ["monitor"] and query["scope"] == ["logs:read"]
        assert query["state"] == ["transaction-state"] and query["code_challenge"] == [challenge] and query["code_challenge_method"] == ["S256"]
    else:
        with pytest.raises(oauth.BrowserOAuthError, match="S256"):
            await oauth.begin_connection("logs", server, "alice", "browser-binding", "transaction-state")
        store.begin_delegated.assert_not_called()
    assert seen == ["/mcp", "/mcp-metadata", "/.well-known/oauth-authorization-server"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body", "expected"), [(400, {"error": "invalid_grant"}, oauth._InvalidGrant), (503, {}, oauth.BrowserOAuthError), (302, {}, oauth.BrowserOAuthError)])
async def test_token_errors_and_redirects_have_distinct_local_outcomes(monkeypatch, server, status, body, expected):
    from deerflow.mcp.oauth_store import DelegatedOAuthContext

    ctx = DelegatedOAuthContext(server.user_oauth.issuer, server.url, "https://login.example/token")
    called = []

    def responder(request):
        called.append(request.url.path)
        assert parse_qs(request.content.decode())["resource"] == [server.url]
        return httpx.Response(status, json=body, headers={"Location": "https://login.example/other"})

    monkeypatch.setattr(oauth, "_transport", lambda *_a, **_kw: httpx.MockTransport(responder))
    with pytest.raises(oauth.BrowserOAuthError) as exc:
        await oauth._exchange(server, ctx, {"grant_type": "refresh_token", "refresh_token": "example-token"})
    assert type(exc.value) is expected
    assert called == ["/token"]


@pytest.mark.asyncio
async def test_transport_does_not_connect_to_unregistered_destination(server):
    async with oauth.mcp_client_factory(server)() as client:
        with pytest.raises(oauth.BrowserOAuthError, match="configured MCP connection"):
            await client.get("https://other.example/mcp")


@contextmanager
def _sqlite_grant_store(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    from deerflow.config.credentials_key import CredentialsCipher
    from deerflow.persistence.base import Base
    from deerflow.persistence.mcp_oauth_tokens import McpOAuthAttemptRow, McpOAuthTokenRow, SqlMcpOAuthTokenRepository

    engine = create_engine("sqlite:///" + str(tmp_path / "grants.db"), connect_args={"check_same_thread": False})
    sessions = sessionmaker(engine)
    try:
        Base.metadata.create_all(engine, tables=[McpOAuthTokenRow.__table__, McpOAuthAttemptRow.__table__])
        store = oauth_store.McpOAuthTokenStore(SqlMcpOAuthTokenRepository(sessions), cipher=CredentialsCipher.from_keys([Fernet.generate_key()]))
        monkeypatch.setattr(oauth_store, "get_mcp_oauth_token_store", lambda: store)
        yield store, sessions, McpOAuthTokenRow
    finally:
        engine.dispose()


def _seed_delegated_grant(store, server, owner: str, *, access_token: str, expires_in_seconds: int, refresh_token: str | None = None) -> int:
    context = oauth_store.DelegatedOAuthContext(server.user_oauth.issuer, server.url, "https://login.example/token")
    key = oauth_store.McpOAuthTokenKey.for_delegated("logs", owner)
    epoch = store.begin_delegated(key, fingerprint=oauth.browser_grant_fingerprint(server), state=owner, browser_binding=owner, code_verifier="opaque", context=context)
    attempt = store.consume_delegated(owner, owner_user_id=owner, browser_binding=owner)
    assert store.complete_delegated(attempt, access_token=access_token, expires_at=datetime.now(UTC) + timedelta(seconds=expires_in_seconds), refresh_token=refresh_token)
    return epoch


@pytest.mark.asyncio
async def test_access_only_grant_survives_until_expired_or_rejected(server, tmp_path, monkeypatch):
    with _sqlite_grant_store(tmp_path, monkeypatch) as (store, _sessions, _row_cls):
        for user, duration, reject in [("alice", 120, True), ("bob", -1, False)]:
            epoch = _seed_delegated_grant(store, server, user, access_token=user, expires_in_seconds=duration)
            if reject:
                assert await oauth.get_call_token("logs", server, user) == (user, epoch)
            with pytest.raises(ToolException, match="Capability Center"):
                await oauth.get_call_token("logs", server, user, rejected_token=user if reject else None)
            assert oauth.connection_state("logs", server, user) == "reconnect_required"


@pytest.mark.asyncio
async def test_cancelled_refresh_preserves_rotated_refresh_token_and_clears_lease(server, tmp_path, monkeypatch):
    with _sqlite_grant_store(tmp_path, monkeypatch) as (store, sessions, row_cls):
        epoch = _seed_delegated_grant(store, server, "alice", access_token="access-v1", expires_in_seconds=-1, refresh_token="refresh-v1")
        started = asyncio.Event()
        proceed = asyncio.Event()
        seen_refresh: list[str] = []

        async def responder(request):
            seen_refresh.extend(parse_qs(request.content.decode())["refresh_token"])
            started.set()
            await proceed.wait()
            return httpx.Response(200, json={"access_token": "access-v2", "token_type": "Bearer", "expires_in": 3600, "refresh_token": "refresh-v2"})

        monkeypatch.setattr(oauth, "_transport", lambda *_a, **_kw: httpx.MockTransport(responder))
        task = asyncio.create_task(oauth.get_call_token("logs", server, "alice"))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        await asyncio.sleep(0)
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

        key = oauth_store.McpOAuthTokenKey.for_delegated("logs", "alice")
        grant = store.get_delegated(key, fingerprint=oauth.browser_grant_fingerprint(server))
        assert grant is not None
        assert grant.token.access_token == "access-v2"
        assert grant.token.refresh_token == "refresh-v2"
        with sessions() as session:
            row = session.scalar(select(row_cls).where(row_cls.owner_user_id == "alice", row_cls.server_key == "logs"))
            assert row is not None and row.refresh_lease_owner is None
        assert await oauth.get_call_token("logs", server, "alice") == ("access-v2", epoch)
        assert seen_refresh == ["refresh-v1"]


@pytest.mark.asyncio
async def test_cancel_during_claim_releases_late_refresh_lease(server, tmp_path, monkeypatch):
    with _sqlite_grant_store(tmp_path, monkeypatch) as (store, sessions, row_cls):
        _seed_delegated_grant(store, server, "alice", access_token="access-v1", expires_in_seconds=-1, refresh_token="refresh-v1")
        entered = threading.Event()
        proceed = threading.Event()
        finished = threading.Event()
        original_claim = store.claim
        exchanged = False

        def blocked_claim(*args, **kwargs):
            entered.set()
            assert proceed.wait(timeout=5)
            try:
                return original_claim(*args, **kwargs)
            finally:
                finished.set()

        async def fail_exchange(*_a, **_kw):
            nonlocal exchanged
            exchanged = True
            raise AssertionError("token exchange must not start after cancellation during claim")

        monkeypatch.setattr(store, "claim", blocked_claim)
        monkeypatch.setattr(oauth, "_exchange", fail_exchange)

        task = asyncio.create_task(oauth.get_call_token("logs", server, "alice"))
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert await asyncio.to_thread(finished.wait, 5)

        assert exchanged is False
        with sessions() as session:
            row = session.scalar(select(row_cls).where(row_cls.owner_user_id == "alice", row_cls.server_key == "logs"))
            assert row is not None and row.refresh_lease_owner is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["saved", "invalid_grant", "save_rejected", "unavailable"])
async def test_release_not_called_after_committed_save_or_invalid_grant_and_release_error_does_not_mask(server, tmp_path, monkeypatch, mode: str):
    with _sqlite_grant_store(tmp_path, monkeypatch) as (store, _sessions, _row_cls):
        epoch = _seed_delegated_grant(store, server, "alice", access_token="access-v1", expires_in_seconds=-1, refresh_token="refresh-v1")
        release_calls: list[str] = []

        def failing_release(key, lease_owner):
            release_calls.append(lease_owner)
            raise oauth_store.McpOAuthTokenStoreUnavailable("db down")

        def responder(request):
            if mode in ("saved", "save_rejected"):
                return httpx.Response(200, json={"access_token": "access-v2", "token_type": "Bearer", "expires_in": 3600, "refresh_token": "refresh-v2"})
            if mode == "invalid_grant":
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(503, json={})

        monkeypatch.setattr(store, "release", failing_release)
        if mode == "save_rejected":
            monkeypatch.setattr(store, "save", lambda *_a, **_kw: False)
        monkeypatch.setattr(oauth, "_transport", lambda *_a, **_kw: httpx.MockTransport(responder))

        if mode == "saved":
            assert await oauth.get_call_token("logs", server, "alice") == ("access-v2", epoch)
            assert release_calls == []
        elif mode == "invalid_grant":
            with pytest.raises(ToolException, match="Capability Center"):
                await oauth.get_call_token("logs", server, "alice")
            assert oauth.connection_state("logs", server, "alice") == "reconnect_required"
            assert release_calls == []
        elif mode == "save_rejected":
            with pytest.raises(ToolException, match="Capability Center"):
                await oauth.get_call_token("logs", server, "alice")
            assert len(release_calls) == 1
        else:
            with pytest.raises(ToolException, match="authorization service is unavailable"):
                await oauth.get_call_token("logs", server, "alice")
            assert len(release_calls) == 1


def test_registered_callback_only_allows_exact_route_and_https_or_loopback(server):
    from pydantic import ValidationError

    from deerflow.config.extensions_config import MCP_USER_OAUTH_CALLBACK_PATH, McpUserOAuthConfig

    entry = server.user_oauth.model_dump()
    for origin in ("http://localhost:8001", "http://127.0.0.1:8001", "http://[::1]:8001", "https://gateway.example"):
        assert McpUserOAuthConfig(**{**entry, "redirect_uri": origin + MCP_USER_OAUTH_CALLBACK_PATH}).redirect_uri == origin + MCP_USER_OAUTH_CALLBACK_PATH
    for bad in (
        "http://other.example" + MCP_USER_OAUTH_CALLBACK_PATH,
        "https://gateway.example/elsewhere",
        "https://user@gateway.example" + MCP_USER_OAUTH_CALLBACK_PATH,
        "https://gateway.example" + MCP_USER_OAUTH_CALLBACK_PATH + "?code=old",
    ):
        with pytest.raises(ValidationError):
            McpUserOAuthConfig(**{**entry, "redirect_uri": bad})
