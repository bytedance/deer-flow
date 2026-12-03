"""Gateway admission checks for WebSocket streams bound to an owned thread."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from fastapi import WebSocket

from app.gateway.authz import resolve_route_permissions
from app.gateway.csrf_middleware import _first_header_value, _normalize_origin, get_configured_cors_origins

if TYPE_CHECKING:
    from types import SimpleNamespace

    from app.gateway.auth.models import User
    from deerflow.persistence.thread_meta.base import ThreadMetaStore

logger = logging.getLogger(__name__)


async def thread_owned_by(thread_store: ThreadMetaStore, thread_id: str, user_id: str) -> bool:
    """Control of a retained session requires an explicit owner, including for legacy threads."""
    record = await thread_store.get(thread_id, user_id=user_id)
    return record is not None and record.get("user_id") == user_id


async def _authenticate_ws(websocket: WebSocket) -> User | SimpleNamespace | None:
    """Resolve a session cookie using the Gateway's usual account and token checks."""
    from app.gateway.auth import decode_token
    from app.gateway.auth.errors import TokenError
    from app.gateway.auth_disabled import get_auth_disabled_user, is_auth_disabled
    from app.gateway.deps import get_local_provider, validate_resolved_session_user

    access_token = websocket.cookies.get("access_token")
    if access_token:
        payload = decode_token(access_token)
        if not isinstance(payload, TokenError):
            user = await get_local_provider().get_user(payload.sub)
            if user is not None and validate_resolved_session_user(user, payload) is None:
                return user
    if is_auth_disabled():
        return get_auth_disabled_user()
    return None


def _ws_origin_allowed(websocket: WebSocket) -> bool:
    """Check browser origins at upgrade time. Native clients may omit Origin."""
    origin = websocket.headers.get("origin")
    if not origin:
        return True

    normalized = _normalize_origin(origin)
    if normalized is None:
        return False
    if normalized in get_configured_cors_origins():
        return True

    target_host = _first_header_value(websocket.headers.get("x-forwarded-host")) or websocket.headers.get("host")
    return target_host is not None and normalized.split("://", 1)[-1] == target_host.strip().lower()


async def authorize_owned_thread_stream(
    websocket: WebSocket,
    thread_id: str,
    *,
    required_permission: str,
    check_thread_access: Callable[[WebSocket, str, str], Awaitable[bool]] | None = None,
) -> User | SimpleNamespace | None:
    """Authorize before accept(). A custom thread check enforces ownership and closes denied handshakes."""
    # Upgrades bypass the HTTP authentication and CSRF middleware.
    user = await _authenticate_ws(websocket)
    if user is None:
        await websocket.close(code=4401)
        return None
    if not _ws_origin_allowed(websocket):
        await websocket.close(code=4403)
        return None

    # Both the session user and the local auth-disabled user are non-internal.
    try:
        permissions = await resolve_route_permissions(user, is_internal=False)
    except Exception:
        logger.warning("Failed to resolve WebSocket stream permissions", exc_info=True)
        await websocket.close(code=4501)
        return None
    if required_permission not in permissions:
        await websocket.close(code=4403)
        return None

    if check_thread_access is not None:
        return user if await check_thread_access(websocket, thread_id, str(user.id)) else None

    thread_store = getattr(websocket.app.state, "thread_store", None)
    if thread_store is None or not await thread_owned_by(thread_store, thread_id, str(user.id)):
        await websocket.close(code=4404)
        return None
    return user
