"""Shared WebSocket authentication, origin checks, and strict thread ownership helpers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import WebSocket


async def owned_thread_record(thread_store: Any, thread_id: str, user_id: str) -> Mapping[str, Any] | None:
    """Require an explicit owner for high-trust thread control surfaces.

    General thread reads retain compatibility with legacy ``user_id=NULL``
    rows. Retained browser and desktop sessions may contain authenticated
    cookies or active host state, so control endpoints and live streams use a
    stricter policy: only an existing row whose owner exactly matches may drive
    them.
    """
    record = await thread_store.get(thread_id, user_id=user_id)
    if record is not None and record.get("user_id") == user_id:
        return record
    return None


async def thread_owned_by(thread_store: Any, thread_id: str, user_id: str) -> bool:
    """Return True when ``thread_id`` exists and is explicitly owned by ``user_id``."""
    return await owned_thread_record(thread_store, thread_id, user_id) is not None


async def authenticate_ws(websocket: WebSocket):
    """Resolve the user for a WebSocket, honoring auth-disabled mode.

    WebSocket upgrades bypass ``AuthMiddleware`` (a BaseHTTPMiddleware), so we
    replicate the minimal cookie → user resolution here. Returns the user or
    ``None`` when unauthenticated.
    """
    from app.gateway.auth import decode_token
    from app.gateway.auth.errors import TokenError
    from app.gateway.auth_disabled import get_auth_disabled_user, is_auth_disabled
    from app.gateway.deps import get_local_provider

    access_token = websocket.cookies.get("access_token")
    if access_token:
        payload = decode_token(access_token)
        if not isinstance(payload, TokenError):
            provider = get_local_provider()
            user = await provider.get_user(payload.sub)
            if user is not None:
                # Same post-lookup verdicts as every other JWT surface —
                # including account suspension: WebSockets bypass
                # AuthMiddleware, so a disabled user's still-valid cookie
                # must not open a streaming/browser session.
                from app.gateway.deps import validate_resolved_session_user

                if validate_resolved_session_user(user, payload) is None:
                    return user
    if is_auth_disabled():
        return get_auth_disabled_user()
    return None


def ws_origin_allowed(websocket: WebSocket) -> bool:
    """Reject cross-origin WebSocket upgrades (WS-CSRF defense).

    WS upgrades bypass ``CSRFMiddleware`` (also a BaseHTTPMiddleware), so a
    cross-origin page could otherwise open this socket riding the victim's
    cookie and both observe frames and drive their authenticated browser. The
    ``Origin`` header is browser-controlled but always sent on cross-origin
    upgrades, so validating it is a standard, cheap mitigation.

    Allow when: no ``Origin`` (non-browser clients such as native ws/tests do
    not send it), the origin is an explicitly configured CORS origin, or it is
    same-origin with the upgrade target's host. The WS scheme (ws/wss) differs
    from the page scheme (http/https), so same-origin compares host[:port].
    """
    from app.gateway.csrf_middleware import (
        _first_header_value,
        _normalize_origin,
        get_configured_cors_origins,
    )

    origin = websocket.headers.get("origin")
    if not origin:
        return True

    normalized = _normalize_origin(origin)
    if normalized is None:
        return False
    if normalized in get_configured_cors_origins():
        return True

    target_host = _first_header_value(websocket.headers.get("x-forwarded-host")) or websocket.headers.get("host")
    if target_host:
        normalized_host = normalized.split("://", 1)[-1]
        if normalized_host == target_host.strip().lower():
            return True
    return False
