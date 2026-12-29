"""Tests for auth type system hardening.

Covers structured error responses, typed decode_token callers,
CSRF middleware path matching, config-driven cookie security,
and unhappy paths / edge cases for all auth boundaries.
"""

import os
import secrets
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from unittest.mock import patch

import jwt as pyjwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.gateway.auth.config import AuthConfig, set_auth_config
from app.gateway.auth.errors import AuthErrorCode, TokenError
from app.gateway.auth.jwt import decode_token
from app.gateway.csrf_middleware import (
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    CSRFMiddleware,
    is_auth_endpoint,
    should_check_csrf,
)

# ── Setup ────────────────────────────────────────────────────────────

_TEST_SECRET = "test-secret-for-auth-type-system-tests-min32"


@pytest.fixture
def make_auth_client(tmp_path):
    """Give each Gateway test a fresh SQLite database, shared by its clients."""
    import asyncio

    from app.gateway import deps
    from deerflow.persistence.engine import close_engine, init_engine

    url = f"sqlite+aiosqlite:///{tmp_path}/auth_types.db"
    asyncio.run(init_engine("sqlite", url=url, sqlite_dir=str(tmp_path)))
    deps._cached_local_provider = None
    deps._cached_repo = None

    def make_client(**kwargs) -> TestClient:
        # Create the app after the test configures auth and the environment.
        from app.gateway.app import create_app

        return TestClient(create_app(), **kwargs)

    try:
        yield make_client
    finally:
        deps._cached_local_provider = None
        deps._cached_repo = None
        asyncio.run(close_engine())


def _setup_config():
    set_auth_config(AuthConfig(jwt_secret=_TEST_SECRET))


# ── CSRF Middleware Path Matching ────────────────────────────────────


class _FakeRequest:
    """Minimal request mock for CSRF path matching tests."""

    def __init__(self, path: str, method: str = "POST"):
        self.method = method
        self.scope = {"path": path, "root_path": ""}

        class _URL:
            def __init__(self, p):
                self.path = p

        self.url = _URL(path)
        self.cookies = {}
        self.headers = {}


def test_csrf_exempts_login_local():
    """login/local (actual route) should be exempt from CSRF."""
    req = _FakeRequest("/api/v1/auth/login/local")
    assert is_auth_endpoint(req) is True


def test_csrf_does_not_exempt_me():
    req = _FakeRequest("/api/v1/auth/me")
    assert is_auth_endpoint(req) is False


def test_csrf_skips_get_requests():
    req = _FakeRequest("/api/v1/auth/me", method="GET")
    assert should_check_csrf(req) is False


# ── Structured Error Response Format ────────────────────────────────


# ── decode_token Caller Pattern ──────────────────────────────────────


# ── Login Response Format ────────────────────────────────────────────


# ── AuthConfig in Route ──────────────────────────────────────────────


# ── UserResponse Type Preservation ───────────────────────────────────


# ══════════════════════════════════════════════════════════════════════
# UNHAPPY PATHS / EDGE CASES
# ══════════════════════════════════════════════════════════════════════


# ── get_current_user structured 401 responses ────────────────────────


def test_get_current_user_no_cookie_returns_not_authenticated():
    """No cookie → 401 with code=not_authenticated."""
    import asyncio

    from fastapi import HTTPException

    from app.gateway.deps import get_current_user_from_request

    mock_request = type("MockRequest", (), {"cookies": {}})()
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(get_current_user_from_request(mock_request))
    assert exc_info.value.status_code == 401
    detail = exc_info.value.detail
    assert detail["code"] == "not_authenticated"


def test_get_current_user_malformed_token_returns_token_invalid():
    """Garbage token → 401 with code=token_invalid."""
    import asyncio

    from fastapi import HTTPException

    from app.gateway.deps import get_current_user_from_request

    _setup_config()
    mock_request = type("MockRequest", (), {"cookies": {"access_token": "not-a-jwt"}})()
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(get_current_user_from_request(mock_request))
    assert exc_info.value.status_code == 401
    detail = exc_info.value.detail
    assert detail["code"] == "token_invalid"


# ── decode_token edge cases ──────────────────────────────────────────


def test_decode_token_empty_string_returns_malformed():
    _setup_config()
    result = decode_token("")
    assert result == TokenError.MALFORMED


# ── AuthConfig validation edge cases ─────────────────────────────────


def test_auth_config_token_expiry_zero_raises():
    """token_expiry_days must be >= 1."""
    with pytest.raises(ValidationError):
        AuthConfig(jwt_secret="secret", token_expiry_days=0)


def test_auth_config_token_expiry_31_raises():
    """token_expiry_days must be <= 30."""
    with pytest.raises(ValidationError):
        AuthConfig(jwt_secret="secret", token_expiry_days=31)


def test_get_auth_config_missing_env_var_generates_local_secret(tmp_path, monkeypatch, caplog):
    """Exercise first-run secret creation even when the checkout already has one."""
    import logging

    import app.gateway.auth.config as cfg

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cfg, "_auth_config", None)
    with patch.dict(os.environ, {"PYTHON_DOTENV_DISABLED": "1"}, clear=True), caplog.at_level(logging.WARNING):
        config = cfg.get_auth_config()

    assert config.jwt_secret
    assert (tmp_path / ".deer-flow" / ".jwt_secret").read_text().strip() == config.jwt_secret
    assert any("AUTH_JWT_SECRET" in msg for msg in caplog.messages)


# ── CSRF middleware integration (unhappy paths) ──────────────────────


def _make_csrf_app():
    """Create a minimal FastAPI app with CSRFMiddleware for testing."""
    from fastapi import HTTPException as _HTTPException
    from fastapi.responses import JSONResponse as _JSONResponse

    app = FastAPI()

    @app.exception_handler(_HTTPException)
    async def _http_exc_handler(request, exc):
        return _JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    app.add_middleware(CSRFMiddleware)

    @app.post("/api/v1/test/protected")
    async def protected():
        return {"ok": True}

    @app.post("/api/v1/auth/login/local")
    async def login():
        return {"ok": True}

    @app.get("/api/v1/test/read")
    async def read_endpoint():
        return {"ok": True}

    return app


def test_csrf_middleware_blocks_post_without_token():
    """POST to protected endpoint without CSRF token → 403 with structured detail."""
    client = TestClient(_make_csrf_app())
    resp = client.post("/api/v1/test/protected")
    assert resp.status_code == 403
    assert "CSRF" in resp.json()["detail"]
    assert "missing" in resp.json()["detail"].lower()


def test_csrf_middleware_blocks_post_with_mismatched_token():
    """POST with mismatched CSRF cookie/header → 403 with mismatch detail."""
    client = TestClient(_make_csrf_app())
    client.cookies.set(CSRF_COOKIE_NAME, "token-a")
    resp = client.post(
        "/api/v1/test/protected",
        headers={CSRF_HEADER_NAME: "token-b"},
    )
    assert resp.status_code == 403
    assert "mismatch" in resp.json()["detail"].lower()


def test_csrf_middleware_allows_post_with_matching_token():
    """POST with matching CSRF cookie/header → 200."""
    client = TestClient(_make_csrf_app())
    token = secrets.token_urlsafe(64)
    client.cookies.set(CSRF_COOKIE_NAME, token)
    resp = client.post(
        "/api/v1/test/protected",
        headers={CSRF_HEADER_NAME: token},
    )
    assert resp.status_code == 200


def test_csrf_middleware_allows_get_without_token():
    """GET requests bypass CSRF check."""
    client = TestClient(_make_csrf_app())
    resp = client.get("/api/v1/test/read")
    assert resp.status_code == 200


def test_csrf_middleware_exempts_login_local():
    """POST to login/local is exempt from CSRF (no token yet)."""
    client = TestClient(_make_csrf_app())
    resp = client.post("/api/v1/auth/login/local")
    assert resp.status_code == 200


def test_csrf_middleware_sets_cookie_on_auth_endpoint():
    """Auth endpoints should receive a CSRF cookie in response."""
    client = TestClient(_make_csrf_app())
    resp = client.post("/api/v1/auth/login/local")
    assert CSRF_COOKIE_NAME in resp.cookies


# ── UserResponse edge cases ──────────────────────────────────────────


# ══════════════════════════════════════════════════════════════════════
# HTTP-LEVEL API CONTRACT TESTS
# ══════════════════════════════════════════════════════════════════════


def test_api_auth_me_no_cookie_returns_structured_401(make_auth_client):
    """/api/v1/auth/me without cookie → 401 with {code: 'not_authenticated'}."""
    _setup_config()
    client = make_auth_client()
    resp = client.get("/api/v1/auth/me")
    assert resp.status_code == 401
    body = resp.json()
    assert body["detail"]["code"] == "not_authenticated"
    assert "message" in body["detail"]


def test_api_auth_me_expired_token_returns_structured_401(make_auth_client):
    """/api/v1/auth/me with expired token → 401 with {code: 'token_expired'}."""
    _setup_config()
    expired = {"sub": "u1", "exp": datetime.now(UTC) - timedelta(hours=1), "iat": datetime.now(UTC)}
    token = pyjwt.encode(expired, _TEST_SECRET, algorithm="HS256")

    client = make_auth_client()
    client.cookies.set("access_token", token)
    resp = client.get("/api/v1/auth/me")
    assert resp.status_code == 401
    body = resp.json()
    assert body["detail"]["code"] == "token_expired"


def test_api_auth_me_invalid_sig_returns_structured_401(make_auth_client):
    """/api/v1/auth/me with bad signature → 401 with {code: 'token_invalid'}."""
    _setup_config()
    payload = {"sub": "u1", "exp": datetime.now(UTC) + timedelta(hours=1), "iat": datetime.now(UTC)}
    token = pyjwt.encode(payload, "wrong-key", algorithm="HS256")

    client = make_auth_client()
    client.cookies.set("access_token", token)
    resp = client.get("/api/v1/auth/me")
    assert resp.status_code == 401
    body = resp.json()
    assert body["detail"]["code"] == "token_invalid"


def test_api_login_bad_credentials_returns_structured_401(make_auth_client):
    """Login with wrong password → 401 with {code: 'invalid_credentials'}."""
    _setup_config()
    client = make_auth_client()
    resp = client.post(
        "/api/v1/auth/login/local",
        data={"username": "nonexistent@test.com", "password": "wrongpassword"},
    )
    assert resp.status_code == 401
    body = resp.json()
    assert body["detail"]["code"] == "invalid_credentials"


def test_api_login_success_no_token_in_body(make_auth_client):
    """Successful login → response body has expires_in but NOT access_token."""
    _setup_config()
    client = make_auth_client()
    # Register first
    client.post(
        "/api/v1/auth/register",
        json={"email": "contract-test@test.com", "password": "securepassword123"},
    )
    # Login
    resp = client.post(
        "/api/v1/auth/login/local",
        data={"username": "contract-test@test.com", "password": "securepassword123"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "expires_in" in body
    assert "access_token" not in body
    # Token should be in cookie, not body
    assert "access_token" in resp.cookies


def test_api_register_duplicate_returns_structured_400(make_auth_client):
    """Register with duplicate email → 400 with {code: 'email_already_exists'}."""
    _setup_config()
    client = make_auth_client()
    email = "dup-contract-test@test.com"
    # First register
    client.post("/api/v1/auth/register", json={"email": email, "password": "Tr0ub4dor3a"})
    # Duplicate (including case variant) must reject without re-running bcrypt.
    with patch("app.gateway.auth.local_provider.hash_password_async") as mock_hash:
        resp = client.post("/api/v1/auth/register", json={"email": "DUP-Contract-Test@test.com", "password": "AnotherStr0ngPwd!"})
    assert resp.status_code == 400
    body = resp.json()
    assert body["detail"]["code"] == "email_already_exists"
    mock_hash.assert_not_called()


# ── Cookie security: HTTP vs HTTPS ────────────────────────────────────


def _unique_email(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4)}@test.com"


def _get_set_cookie_headers(resp) -> list[str]:
    """Extract all set-cookie header values from a TestClient response."""
    return [v for k, v in resp.headers.multi_items() if k.lower() == "set-cookie"]


def _get_response_set_cookie_headers(resp) -> list[str]:
    return [v.decode("latin-1") for k, v in resp.raw_headers if k.lower() == b"set-cookie"]


def _make_request_scope(*, scheme: str = "http", host: str = "example.test", headers: dict[str, str] | None = None) -> dict:
    raw_headers = [(b"host", host.encode("ascii"))]
    for key, value in (headers or {}).items():
        raw_headers.append((key.lower().encode("ascii"), value.encode("ascii")))
    return {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/auth/login/local",
        "headers": raw_headers,
        "scheme": scheme,
        "server": (host.split(":", 1)[0], 80 if scheme == "http" else 443),
        "query_string": b"",
    }


def test_session_cookie_policy_persists_on_https():
    from starlette.requests import Request

    from app.gateway.auth.session_cookie import resolve_session_cookie_policy

    _setup_config()
    request = Request(_make_request_scope(scheme="http", host="internal:8000", headers={"x-forwarded-proto": "https", "x-forwarded-host": "deerflow.example"}))

    policy = resolve_session_cookie_policy(request, remember_me=True)

    assert policy.secure is True
    assert policy.max_age == 7 * 24 * 3600


def test_session_cookie_policy_persists_on_localhost_http():
    from starlette.requests import Request

    from app.gateway.auth.session_cookie import resolve_session_cookie_policy

    _setup_config()
    request = Request(_make_request_scope(scheme="http", host="localhost:2026"))

    policy = resolve_session_cookie_policy(request, remember_me=True)

    assert policy.secure is False
    assert policy.max_age == 7 * 24 * 3600


def test_session_cookie_policy_persists_on_ipv4_loopback_range():
    from starlette.requests import Request

    from app.gateway.auth.session_cookie import resolve_session_cookie_policy

    _setup_config()
    request = Request(_make_request_scope(scheme="http", host="127.1.2.3:2026"))

    policy = resolve_session_cookie_policy(request, remember_me=True)

    assert policy.secure is False
    assert policy.max_age == 7 * 24 * 3600


def test_session_cookie_policy_degrades_public_http_to_session_cookie():
    from starlette.requests import Request

    from app.gateway.auth.session_cookie import resolve_session_cookie_policy

    _setup_config()
    request = Request(_make_request_scope(scheme="http", host="sandbox.example"))

    policy = resolve_session_cookie_policy(request, remember_me=True)

    assert policy.secure is False
    assert policy.max_age is None


@pytest.mark.parametrize(
    "spoofed_headers",
    [
        {"x-forwarded-host": "localhost:2026"},
        {"forwarded": 'for=192.0.2.1;host="localhost:2026";proto=http'},
    ],
)
def test_session_cookie_policy_ignores_forwarded_localhost_on_public_http(spoofed_headers):
    from starlette.requests import Request

    from app.gateway.auth.session_cookie import resolve_session_cookie_policy

    _setup_config()
    request = Request(_make_request_scope(scheme="http", host="sandbox.example", headers=spoofed_headers))

    policy = resolve_session_cookie_policy(request, remember_me=True)

    assert policy.secure is False
    assert policy.max_age is None


def test_session_cookie_policy_allows_operator_opt_in_for_public_http(monkeypatch):
    from starlette.requests import Request

    from app.gateway.auth.session_cookie import ALLOW_INSECURE_PERSISTENT_COOKIE_ENV, resolve_session_cookie_policy

    _setup_config()
    monkeypatch.setenv(ALLOW_INSECURE_PERSISTENT_COOKIE_ENV, "1")
    request = Request(_make_request_scope(scheme="http", host="sandbox.example"))

    policy = resolve_session_cookie_policy(request, remember_me=True)

    assert policy.secure is False
    assert policy.max_age == 7 * 24 * 3600


def _auth_cookies(resp) -> SimpleCookie:
    cookies = SimpleCookie()
    for header in _get_set_cookie_headers(resp):
        cookies.load(header)
    # Report cookie names without exposing token values in assertion output.
    names = sorted(cookies)
    for name in ("access_token", "csrf_token"):
        assert name in names, f"{name} cookie missing from Set-Cookie headers for {resp.request.url.path}"
    assert cookies["access_token"]["httponly"]
    assert not cookies["csrf_token"]["httponly"]
    return cookies


def test_register_http_cookie_httponly_true_secure_false(make_auth_client):
    """Public HTTP keeps both registration cookies session-only."""
    _setup_config()
    client = make_auth_client()
    resp = client.post(
        "/api/v1/auth/register",
        json={"email": _unique_email("http-cookie"), "password": "Tr0ub4dor3a"},
    )
    assert resp.status_code == 201
    cookies = _auth_cookies(resp)
    assert not any(cookie["secure"] for cookie in cookies.values())
    assert not cookies["access_token"]["max-age"]
    assert not cookies["csrf_token"]["max-age"]


def test_register_https_cookie_httponly_true_secure_true(make_auth_client):
    """Forwarded HTTPS makes both registration cookies secure and persistent."""
    _setup_config()
    client = make_auth_client()
    resp = client.post(
        "/api/v1/auth/register",
        json={"email": _unique_email("https-cookie"), "password": "Tr0ub4dor3a"},
        headers={"x-forwarded-proto": "https"},
    )
    assert resp.status_code == 201
    cookies = _auth_cookies(resp)
    access, csrf = cookies["access_token"], cookies["csrf_token"]
    assert access["secure"] and csrf["secure"]
    # iOS may discard session cookies when a home-screen PWA exits. Both
    # cookies must survive together or the first write after reopening fails.
    assert int(access["max-age"]) > 0
    assert csrf["max-age"] == access["max-age"]


def test_register_remember_me_false_keeps_access_and_csrf_session_only(make_auth_client):
    _setup_config()
    client = make_auth_client(base_url="https://deerflow.example")

    resp = client.post(
        "/api/v1/auth/register",
        json={"email": _unique_email("register-session"), "password": "Tr0ub4dor3a", "remember_me": False},
    )

    assert resp.status_code == 201
    set_cookies = _get_set_cookie_headers(resp)
    access_cookies = [h for h in set_cookies if "access_token=" in h]
    csrf_cookies = [h for h in set_cookies if "csrf_token=" in h]
    preference_cookies = [h for h in set_cookies if "deerflow_session_persistent=" in h]
    assert access_cookies and csrf_cookies and preference_cookies
    assert "secure" in access_cookies[0].lower()
    assert "secure" in csrf_cookies[0].lower()
    assert "max-age" not in access_cookies[0].lower()
    assert "max-age" not in csrf_cookies[0].lower()
    assert "deerflow_session_persistent=0" in preference_cookies[0].lower()


def test_login_https_sets_secure_cookie(make_auth_client):
    """Forwarded HTTPS sets Secure on both login cookies."""
    _setup_config()
    client = make_auth_client()
    email = _unique_email("https-login")
    client.post("/api/v1/auth/register", json={"email": email, "password": "Tr0ub4dor3a"})
    resp = client.post(
        "/api/v1/auth/login/local",
        data={"username": email, "password": "Tr0ub4dor3a"},
        headers={"x-forwarded-proto": "https"},
    )
    assert resp.status_code == 200
    cookies = _auth_cookies(resp)
    assert cookies["access_token"]["secure"]
    assert cookies["csrf_token"]["secure"]


def test_login_remember_me_false_keeps_access_and_csrf_session_only(make_auth_client):
    """remember_me=false should make both access_token and csrf_token session cookies."""
    _setup_config()
    client = make_auth_client(base_url="http://localhost:2026")
    email = _unique_email("remember-false")
    client.post("/api/v1/auth/register", json={"email": email, "password": "Tr0ub4dor3a"})

    resp = client.post(
        "/api/v1/auth/login/local",
        data={"username": email, "password": "Tr0ub4dor3a", "remember_me": "false"},
    )

    assert resp.status_code == 200
    set_cookies = _get_set_cookie_headers(resp)
    access_cookies = [h for h in set_cookies if "access_token=" in h]
    csrf_cookies = [h for h in set_cookies if "csrf_token=" in h]
    assert access_cookies, "access_token cookie not set on login"
    assert csrf_cookies, "csrf_token cookie not set on login"
    assert "max-age" not in access_cookies[0].lower()
    assert "max-age" not in csrf_cookies[0].lower()


def test_login_failure_uses_csrf_fallback_cookie_lifetime_on_https(make_auth_client):
    _setup_config()
    client = make_auth_client(base_url="https://deerflow.example")

    resp = client.post(
        "/api/v1/auth/login/local",
        data={"username": "missing@example.com", "password": "wrong", "remember_me": "false"},
    )

    assert resp.status_code == 401
    csrf_cookies = [h for h in _get_set_cookie_headers(resp) if "csrf_token=" in h]
    assert csrf_cookies
    assert "secure" in csrf_cookies[0].lower()
    assert "max-age=604800" in csrf_cookies[0].lower()


def test_login_remember_me_true_keeps_access_and_csrf_max_age_in_lockstep_on_localhost(make_auth_client):
    """localhost HTTP can persist, but access_token and csrf_token must share the same max_age."""
    _setup_config()
    client = make_auth_client(base_url="http://localhost:2026")
    email = _unique_email("remember-true")
    client.post("/api/v1/auth/register", json={"email": email, "password": "Tr0ub4dor3a"})

    resp = client.post(
        "/api/v1/auth/login/local",
        data={"username": email, "password": "Tr0ub4dor3a", "remember_me": "true"},
    )

    assert resp.status_code == 200
    set_cookies = _get_set_cookie_headers(resp)
    access_cookies = [h for h in set_cookies if "access_token=" in h]
    csrf_cookies = [h for h in set_cookies if "csrf_token=" in h]
    assert access_cookies and csrf_cookies
    assert "max-age=604800" in access_cookies[0].lower()
    assert "max-age=604800" in csrf_cookies[0].lower()


def test_change_password_preserves_session_only_preference(make_auth_client):
    _setup_config()
    client = make_auth_client(base_url="https://deerflow.example")
    email = _unique_email("change-password-session")
    client.post("/api/v1/auth/register", json={"email": email, "password": "Tr0ub4dor3a"})
    client.post(
        "/api/v1/auth/login/local",
        data={"username": email, "password": "Tr0ub4dor3a", "remember_me": "false"},
    )
    csrf_token = client.cookies.get("csrf_token")

    resp = client.post(
        "/api/v1/auth/change-password",
        json={"current_password": "Tr0ub4dor3a", "new_password": "An0therStrongPwd!"},
        headers={"X-CSRF-Token": csrf_token},
    )

    assert resp.status_code == 200
    set_cookies = _get_set_cookie_headers(resp)
    access_cookies = [h for h in set_cookies if "access_token=" in h]
    preference_cookies = [h for h in set_cookies if "deerflow_session_persistent=" in h]
    assert access_cookies and preference_cookies
    assert "max-age" not in access_cookies[0].lower()
    assert "deerflow_session_persistent=0" in preference_cookies[0].lower()


def test_change_password_reissues_access_and_csrf_in_lockstep_when_preference_changes(make_auth_client):
    _setup_config()
    client = make_auth_client(base_url="https://deerflow.example")
    email = _unique_email("change-password-persistent")
    client.post("/api/v1/auth/register", json={"email": email, "password": "Tr0ub4dor3a"})
    client.post(
        "/api/v1/auth/login/local",
        data={"username": email, "password": "Tr0ub4dor3a", "remember_me": "false"},
    )
    csrf_token = client.cookies.get("csrf_token")

    resp = client.post(
        "/api/v1/auth/change-password",
        json={
            "current_password": "Tr0ub4dor3a",
            "new_password": "An0therStrongPwd!",
            "remember_me": True,
        },
        headers={"X-CSRF-Token": csrf_token},
    )

    assert resp.status_code == 200
    set_cookies = _get_set_cookie_headers(resp)
    access_cookies = [h.lower() for h in set_cookies if "access_token=" in h]
    csrf_cookies = [h.lower() for h in set_cookies if "csrf_token=" in h]
    assert access_cookies and csrf_cookies
    assert "secure" in access_cookies[0]
    assert "secure" in csrf_cookies[0]
    assert "max-age=604800" in access_cookies[0]
    assert "max-age=604800" in csrf_cookies[0]


def test_change_password_new_email_registered_after_the_precheck_is_400(make_auth_client, monkeypatch):
    """An address registered between the uniqueness pre-check and the write is a 400, not a 500.

    The route checks the new email, then hashes the password before it writes,
    so a concurrent /register of the same address can commit first. The
    unique index then rejects the update, and nothing about the account changes.
    """
    from app.gateway.deps import get_local_provider

    _setup_config()
    client = make_auth_client(base_url="https://deerflow.example")
    email = _unique_email("change-password-race")
    new_email = _unique_email("change-password-race-target")
    client.post("/api/v1/auth/register", json={"email": email, "password": "Tr0ub4dor3a"})
    client.post("/api/v1/auth/login/local", data={"username": email, "password": "Tr0ub4dor3a"})
    csrf_token = client.cookies.get("csrf_token")

    provider = get_local_provider()
    precheck = provider.get_user_by_email
    prechecked: list[str] = []

    async def precheck_then_concurrent_register(address: str):
        found = await precheck(address)
        prechecked.append(address)
        await provider.create_user(email=address, password="Rac1ngSignupPwd!", system_role="user")
        return found

    monkeypatch.setattr(provider, "get_user_by_email", precheck_then_concurrent_register)
    resp = client.post(
        "/api/v1/auth/change-password",
        json={"current_password": "Tr0ub4dor3a", "new_password": "An0therStrongPwd!", "new_email": new_email},
        headers={"X-CSRF-Token": csrf_token},
    )
    monkeypatch.undo()

    assert prechecked == [new_email]
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == AuthErrorCode.EMAIL_ALREADY_EXISTS
    # Nothing was written: the session still works, the email is unchanged,
    # and only the old password logs in.
    me = client.get("/api/v1/auth/me")
    assert me.status_code == 200
    assert me.json()["email"] == email
    fresh = make_auth_client(base_url="https://deerflow.example")
    assert fresh.post("/api/v1/auth/login/local", data={"username": email, "password": "Tr0ub4dor3a"}).status_code == 200
    assert fresh.post("/api/v1/auth/login/local", data={"username": email, "password": "An0therStrongPwd!"}).status_code == 401


def test_logout_clears_access_and_csrf_without_reissuing_csrf(make_auth_client):
    _setup_config()
    client = make_auth_client(base_url="https://deerflow.example")
    client.post(
        "/api/v1/auth/register",
        json={"email": _unique_email("logout-clear"), "password": "Tr0ub4dor3a"},
    )

    resp = client.post("/api/v1/auth/logout")

    assert resp.status_code == 200
    set_cookies = _get_set_cookie_headers(resp)
    access_cookies = [h for h in set_cookies if "access_token=" in h]
    csrf_cookies = [h for h in set_cookies if "csrf_token=" in h]
    preference_cookies = [h for h in set_cookies if "deerflow_session_persistent=" in h]
    assert access_cookies and "max-age=0" in access_cookies[0].lower()
    assert csrf_cookies and "max-age=0" in csrf_cookies[0].lower()
    assert preference_cookies and "max-age=0" in preference_cookies[0].lower()


def test_oidc_callback_access_and_csrf_cookie_lifetime_match_on_https():
    """The OIDC-callback cookie helpers keep access/csrf attributes in lockstep.

    ``routers.auth._set_csrf_cookie`` is the second place a csrf_token cookie
    is minted (GET OIDC callback, which CSRFMiddleware does not cover). It has
    the same session-vs-persistent asymmetry and the same iOS PWA failure
    mode, so it must also carry max_age over HTTPS.
    """
    from starlette.requests import Request
    from starlette.responses import Response

    from app.gateway.routers.auth import _set_csrf_cookie, _set_session_cookie

    _setup_config()
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/auth/callback/example",
        "headers": [(b"x-forwarded-proto", b"https")],
        "scheme": "http",
        "server": ("internal", 8000),
        "query_string": b"",
    }
    response = Response()
    request = Request(scope)
    _set_session_cookie(response, "token", request, remember_me=True)
    _set_csrf_cookie(response, request)
    set_cookies = [h.lower() for h in _get_response_set_cookie_headers(response)]
    access_cookies = [h for h in set_cookies if "access_token=" in h]
    csrf_cookies = [h for h in set_cookies if "csrf_token=" in h]
    assert access_cookies and csrf_cookies
    assert "secure" in access_cookies[0]
    assert "secure" in csrf_cookies[0]
    assert "max-age=604800" in access_cookies[0]
    assert "max-age=604800" in csrf_cookies[0]
