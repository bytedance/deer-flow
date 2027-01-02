"""OAuth token support for MCP HTTP/SSE servers."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Collection
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from weakref import WeakValueDictionary

from deerflow_extension_api import canonical_hash

from deerflow.config.extensions_config import ExtensionsConfig, McpOAuthConfig
from deerflow.mcp import oauth_store
from deerflow.mcp.config_normalization import normalize_mcp_server_config
from deerflow.mcp.headers import apply_header_overrides, header_spellings, illegal_header_value_reason
from deerflow.mcp.oauth_store import (
    McpOAuthTokenKey,
    McpOAuthTokenKeyUnavailable,
    McpOAuthTokenStore,
    McpOAuthTokenStoreUnavailable,
    get_mcp_oauth_token_store,
    oauth_config_fingerprint,
    oauth_token_request_fingerprint,
)
from deerflow.utils.file_io import await_drained

logger = logging.getLogger(__name__)

# Used when the token endpoint omits ``expires_in`` or returns a value the
# manager cannot turn into a lifetime.
_DEFAULT_TOKEN_LIFETIME_SECONDS = 3600
# How often a still-valid token retries storing a rotation the store missed.
_UNSAVED_ROTATION_RETRY_SECONDS = 5.0


class McpOAuthReauthorizationRequired(RuntimeError):
    """The token endpoint rejected the refresh token (``invalid_grant``); only a new one fixes the connection.

    The message names the server and the remedy, never a token: on the tool
    interceptor path it is the model-visible tool error the owner reads.
    """


class _RefreshTokenRejected(Exception):
    """Internal: ``invalid_grant`` for a refresh_token request, before the server name is known."""

    def __init__(self) -> None:
        super().__init__("invalid_grant")
        # Set when this process fell back to the seed because it could not
        # decrypt the chain a peer stored: a key mismatch, not a lapsed grant.
        self.stored_chain_unreadable = False


def _is_invalid_grant(response: Any) -> bool:
    if getattr(response, "status_code", None) not in (400, 401):
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("error") == "invalid_grant"


def _reauthorization_message(server_name: str, *, stored_chain_unreadable: bool) -> str:
    message = f"The OAuth provider rejected the refresh token for MCP server '{server_name}' (invalid_grant). Re-authorize this connection by configuring a new refresh token for it."
    if stored_chain_unreadable:
        message += " This Gateway instance could not decrypt the token chain another instance stored, so every instance needs the same DEER_FLOW_CREDENTIALS_KEY; ask the operator to set it."
    return message


@dataclass
class _OAuthToken:
    """Cached OAuth token."""

    access_token: str
    token_type: str
    expires_at: datetime


@dataclass
class _OAuthState:
    """One connection's mutable tokens and loop-independent refresh signal."""

    config: McpOAuthConfig
    token: _OAuthToken | None = None
    # Protect short state transitions only; never hold this lock across an await.
    lock: threading.Lock = field(default_factory=threading.Lock)
    refresh_done: Future[None] | None = None
    # Shared-store row and token-chain identity; only the refresh_token grant
    # has a rotating credential worth sharing across processes.
    store_key: McpOAuthTokenKey | None = None
    fingerprint: str | None = None
    request_fingerprint: str | None = None
    # Set when this process's latest refresh could not be stored: the row
    # version it refreshed from. Peers still see the consumed refresh token,
    # so the live one in ``config`` is written back before anything older is
    # adopted or refreshed with.
    unsaved_base_version: int | None = None
    unsaved_retry_at: float = 0.0


class DiscoveryOAuthStates:
    """Keep recent rotations across discovery retries for one session pool."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: WeakValueDictionary[tuple[McpOAuthTokenKey, str], _OAuthState] = WeakValueDictionary()
        self._recent: OrderedDict[tuple[McpOAuthTokenKey, str], _OAuthState] = OrderedDict()

    def bind(self, manager: OAuthTokenManager, config: ExtensionsConfig, names: Collection[str]) -> None:
        if manager._token_store is not None or get_mcp_oauth_token_store() is not None:
            return
        for name in names:
            state = manager._states.get(name)
            if state is None or state.store_key is None:
                continue
            server = config.mcp_servers[name]
            if state.store_key.scope == "deployment" and server.task_toolsets:
                continue  # The frozen task runtime already owns this state.
            key = state.store_key, canonical_hash(normalize_mcp_server_config(server, task_runtime=True))
            with self._lock:
                # Eviction must not split the refresh lock of a still-live tool or discovery.
                shared = self._live.setdefault(key, state)
                manager._states[name] = self._recent[key] = shared
                self._recent.move_to_end(key)
                if len(self._recent) > 128:
                    self._recent.popitem(last=False)


class OAuthTokenManager:
    """Acquire/cache/refresh OAuth tokens for MCP servers."""

    def __init__(
        self,
        oauth_by_server: dict[str, McpOAuthConfig],
        *,
        owner_user_id: str | None = None,
        token_store: McpOAuthTokenStore | None = None,
    ):
        # Refresh-token rotation belongs to runtime state, not the parsed config
        # used by cache/snapshot validation or custom interceptor builders.
        # Sync tool wrappers use a fresh asyncio.run() per call. Refresh waiters
        # therefore need a signal that can be awaited from different loops.
        #
        # ``owner_user_id`` marks a personal connection's manager; ``token_store``
        # overrides the host-installed store (``oauth_store``) for refresh_token
        # connections, which then survive restarts and are shared by replicas.
        self._token_store = token_store
        self._states = {name: self._new_state(name, oauth, owner_user_id) for name, oauth in oauth_by_server.items()}

    @staticmethod
    def _new_state(server_name: str, oauth: McpOAuthConfig, owner_user_id: str | None) -> _OAuthState:
        state = _OAuthState(config=oauth.model_copy(deep=True))
        if oauth.grant_type == "refresh_token":
            state.store_key = McpOAuthTokenKey.for_server(server_name, owner_user_id)
            state.fingerprint = oauth_config_fingerprint(oauth)
            state.request_fingerprint = oauth_token_request_fingerprint(oauth)
        return state

    @classmethod
    def from_extensions_config(
        cls,
        extensions_config: ExtensionsConfig,
        *,
        shared_manager: OAuthTokenManager | None = None,
        owner_user_id: str | None = None,
        token_store: McpOAuthTokenStore | None = None,
    ) -> OAuthTokenManager:
        """Build a manager, optionally reusing already-validated connection state.

        The durable runtime supplies ``shared_manager`` only after validating
        the deployment snapshot. Personal connections must never use it; they
        pass their ``owner_user_id`` instead, which keys their stored tokens.
        """
        oauth_by_server: dict[str, McpOAuthConfig] = {}
        for server_name, server_config in extensions_config.get_enabled_mcp_servers().items():
            if server_config.oauth and server_config.oauth.enabled:
                oauth_by_server[server_name] = server_config.oauth
        manager = cls(oauth_by_server, owner_user_id=owner_user_id, token_store=token_store)
        if shared_manager is not None:
            for name in manager._states.keys() & shared_manager._states.keys():
                manager._states[name] = shared_manager._states[name]
        return manager

    def has_oauth_servers(self) -> bool:
        return bool(self._states)

    def oauth_server_names(self) -> list[str]:
        return list(self._states)

    async def get_authorization_header(self, server_name: str) -> str | None:
        state = self._states.get(server_name)
        if state is None:
            return None

        oauth = state.config
        while True:
            with state.lock:
                token = state.token
                if token and not self._is_expiring(token, oauth) and state.unsaved_base_version is None:
                    return self._authorization_value(token, server_name)
                refresh_done = state.refresh_done
                if refresh_done is None:
                    refresh_done = state.refresh_done = Future()
                    break
            # Blocking lock waiters can exhaust the default executor needed by
            # the refresh owner's DNS lookup and shared token-store operations.
            # Cancelling a waiter must not cancel the shared completion signal.
            await asyncio.shield(asyncio.wrap_future(refresh_done))

        try:
            store = self._token_store or get_mcp_oauth_token_store()
            token = state.token
            if token and not self._is_expiring(token, oauth):
                if state.unsaved_base_version is not None and store is not None:
                    await self._retry_unsaved_rotation(state, store)
                return self._authorization_value(token, server_name)

            fresh = None
            try:
                if store is not None and state.store_key is not None:
                    try:
                        fresh = await self._refresh_shared(state, store, server_name)
                    except McpOAuthTokenKeyUnavailable:
                        logger.warning("Keeping OAuth tokens for MCP server '%s' in this process only: the credentials key cannot be loaded", server_name)
                if fresh is None and oauth.grant_type == "refresh_token":
                    caller = asyncio.current_task()
                    initial_cancels = caller.cancelling() if caller is not None else 0
                    return await await_drained(self._rotate_in_memory(state, server_name, caller, initial_cancels))
                if fresh is None:
                    fresh = await self._fetch_token(oauth)
                    logger.info(f"Refreshed OAuth access token for MCP server: {server_name}")
            except _RefreshTokenRejected as exc:
                logger.warning("OAuth refresh token for MCP server '%s' was rejected (invalid_grant); the connection needs a new refresh token", server_name)
                raise McpOAuthReauthorizationRequired(_reauthorization_message(server_name, stored_chain_unreadable=exc.stored_chain_unreadable)) from exc.__cause__
            with state.lock:
                state.token = fresh
            return self._authorization_value(fresh, server_name)
        finally:
            with state.lock:
                state.refresh_done = None
            # Wake every loop even when this caller fails or is cancelled. They
            # recheck the cache and may elect a new owner. Notify outside the lock.
            refresh_done.set_result(None)

    async def _rotate_in_memory(self, state: _OAuthState, server_name: str, caller: asyncio.Task[Any] | None, initial_cancels: int) -> str:
        # Skip a rotation cancelled while queued. Once started, publish it before waking waiters.
        if caller is not None and caller.cancelling() > initial_cancels:
            raise asyncio.CancelledError
        async with asyncio.timeout(oauth_store.REFRESH_MAX_SECONDS):
            fresh = await self._fetch_token(state.config)
        with state.lock:
            state.token = fresh
        logger.info("Refreshed OAuth access token for MCP server: %s", server_name)
        return self._authorization_value(fresh, server_name)

    async def _claim_refresh(self, store: McpOAuthTokenStore, key: McpOAuthTokenKey, fingerprint: str, version: int | None) -> str | None:
        # Cancellation cannot stop a running SQL worker. Retain its result
        # so we can release a late claim without starting a token exchange.
        owner: str | None = None

        async def claim() -> None:
            nonlocal owner
            owner = await asyncio.to_thread(store.claim, key, fingerprint=fingerprint, expected_version=version)

        try:
            await await_drained(claim())
        except asyncio.CancelledError:
            if owner is not None:
                await await_drained(asyncio.to_thread(self._release_quietly, store, key, owner))
            raise
        return owner

    async def _refresh_shared(self, state: _OAuthState, store: McpOAuthTokenStore, server_name: str) -> _OAuthToken:
        """Adopt a peer's token from the shared row, or refresh once for every process.

        Called only by the connection's refresh owner. The row is re-read first,
        since a peer (another replica, or this process before a restart) may
        already hold a newer token. A refresh is claimed with a lease plus a
        compare-and-set on the row's version and never holds a row lock across
        the token request; the lease is renewed while the request runs, because
        HTTP timeouts bound each I/O wait rather than the whole request. While
        a peer holds the lease, the row is polled until its token lands or the
        lease expires. The refreshed tokens, including a rotated refresh token,
        are written back under the claim; a rotation the store missed stays
        pending and is written back before anything older is used.
        """
        key, fingerprint, request_fingerprint, oauth = state.store_key, state.fingerprint, state.request_fingerprint, state.config
        assert key is not None and fingerprint is not None and request_fingerprint is not None
        # Allow one lease interval beyond the request limit for write-back.
        deadline = time.monotonic() + oauth_store.REFRESH_MAX_SECONDS + oauth_store.REFRESH_LEASE_SECONDS
        while True:
            version, stored, unreadable = await asyncio.to_thread(store.load, key, fingerprint=fingerprint, request_fingerprint=request_fingerprint)
            if state.unsaved_base_version is not None and version != state.unsaved_base_version:
                # A peer stored a newer chain after this process's rotation.
                state.unsaved_base_version = None
            if state.unsaved_base_version is not None:
                # The row still holds the refresh token this process consumed;
                # store the live one first, then continue from the row.
                if await await_drained(self._store_unsaved_rotation(state, store, version)):
                    continue
            else:
                if stored is not None:
                    # The row continues this chain; without one (or under another
                    # fingerprint) the configured seed is the refresh token.
                    oauth.refresh_token = stored.refresh_token
                    if stored.access_token and stored.expires_at is not None:
                        token = _OAuthToken(access_token=stored.access_token, token_type=stored.token_type or oauth.default_token_type, expires_at=stored.expires_at)
                        if not self._is_expiring(token, oauth):
                            return token
                lease_owner = await self._claim_refresh(store, key, fingerprint, version)
                if lease_owner is not None:
                    break
            if time.monotonic() >= deadline:
                raise McpOAuthTokenStoreUnavailable(f"Timed out waiting for another DeerFlow process to refresh the OAuth token for MCP server '{server_name}'")
            await asyncio.sleep(oauth_store.REFRESH_POLL_SECONDS)

        # The provider may consume the old refresh token before we see the
        # response. Drain the exchange and write before waking waiters or
        # letting a cancelled sync wrapper close its event loop.
        async def finish_claim() -> _OAuthToken:
            stop = asyncio.Event()
            renewal = asyncio.create_task(self._renew_lease(store, key, lease_owner, server_name, stop), name=f"oauth-lease-renewal:{server_name}")
            try:
                return await self._refresh_claimed(state, store, server_name, lease_owner, version, unreadable)
            finally:
                # Wake a sleeping renewal, but let any in-flight SQL finish.
                stop.set()
                await renewal

        return await await_drained(finish_claim())

    async def _refresh_claimed(self, state: _OAuthState, store: McpOAuthTokenStore, server_name: str, lease_owner: str, version: int | None, unreadable: bool) -> _OAuthToken:
        key, fingerprint, request_fingerprint, oauth = state.store_key, state.fingerprint, state.request_fingerprint, state.config
        assert key is not None and fingerprint is not None and request_fingerprint is not None
        used_refresh_token = oauth.refresh_token
        try:
            async with asyncio.timeout(oauth_store.REFRESH_MAX_SECONDS):
                fresh = await self._fetch_token(oauth)
        except (Exception, asyncio.CancelledError) as exc:
            await asyncio.to_thread(self._release_quietly, store, key, lease_owner)
            if isinstance(exc, _RefreshTokenRejected):
                exc.stored_chain_unreadable = unreadable
            if isinstance(exc, TimeoutError):
                raise RuntimeError(f"The OAuth token request for MCP server '{server_name}' did not finish within {oauth_store.REFRESH_MAX_SECONDS:g} seconds") from None
            raise
        logger.info(f"Refreshed OAuth access token for MCP server: {server_name}")

        async def save() -> bool:
            return await asyncio.to_thread(
                store.save,
                key,
                lease_owner=lease_owner,
                fingerprint=fingerprint,
                request_fingerprint=request_fingerprint,
                access_token=fresh.access_token,
                token_type=fresh.token_type,
                expires_at=fresh.expires_at,
                refresh_token=oauth.refresh_token or "",
                rotated=oauth.refresh_token != used_refresh_token,
            )

        try:
            saved = await save()
        except McpOAuthTokenStoreUnavailable:
            # Discovery may discard this manager. Retry the write once
            # under the same lease, never the token exchange or a lost claim.
            try:
                saved = await save()
            except McpOAuthTokenStoreUnavailable:
                saved = False
                await asyncio.to_thread(self._release_quietly, store, key, lease_owner)
        if saved:
            state.unsaved_base_version = None
        else:
            # A cancelled owner won't reach the normal cache update. Keep
            # both tokens for the retry, even on a newly claimed row (version 0).
            with state.lock:
                state.token = fresh
                state.unsaved_base_version = 0 if version is None else version
                state.unsaved_retry_at = time.monotonic() + _UNSAVED_ROTATION_RETRY_SECONDS
            logger.warning("The new OAuth token for MCP server '%s' could not be stored; this process keeps it and retries storing it before other processes refresh again", server_name)
        return fresh

    async def _store_unsaved_rotation(self, state: _OAuthState, store: McpOAuthTokenStore, version: int | None) -> bool:
        """Write the pending rotation over the row it was refreshed from; ``False`` while a peer holds the lease."""
        key, oauth, token = state.store_key, state.config, state.token
        assert key is not None and state.fingerprint is not None and state.request_fingerprint is not None
        if token is None:
            state.unsaved_base_version = None
            return True
        lease_owner = await asyncio.to_thread(store.claim, key, fingerprint=state.fingerprint, expected_version=version)
        if lease_owner is None:
            return False
        try:
            saved = await asyncio.to_thread(
                store.save,
                key,
                lease_owner=lease_owner,
                fingerprint=state.fingerprint,
                request_fingerprint=state.request_fingerprint,
                access_token=token.access_token,
                token_type=token.token_type,
                expires_at=token.expires_at,
                refresh_token=oauth.refresh_token or "",
                rotated=True,
            )
        except McpOAuthTokenStoreUnavailable:
            await asyncio.to_thread(self._release_quietly, store, key, lease_owner)
            raise
        if saved:
            state.unsaved_base_version = None
        return saved

    async def _retry_unsaved_rotation(self, state: _OAuthState, store: McpOAuthTokenStore) -> None:
        """While the local token is still valid, retry storing a missed rotation now and then.

        Until it is stored, a peer whose token expires first would refresh with
        the consumed refresh token. Best effort: failures wait for the next try.
        """
        if time.monotonic() < state.unsaved_retry_at:
            return
        state.unsaved_retry_at = time.monotonic() + _UNSAVED_ROTATION_RETRY_SECONDS
        key = state.store_key
        assert key is not None and state.fingerprint is not None and state.request_fingerprint is not None
        try:
            version, _stored, _unreadable = await asyncio.to_thread(store.load, key, fingerprint=state.fingerprint, request_fingerprint=state.request_fingerprint)
            if version != state.unsaved_base_version:
                state.unsaved_base_version = None
                return
            await await_drained(self._store_unsaved_rotation(state, store, version))
        except McpOAuthTokenStoreUnavailable:
            pass  # Logged by the store.

    async def _renew_lease(self, store: McpOAuthTokenStore, key: McpOAuthTokenKey, lease_owner: str, server_name: str, stop: asyncio.Event) -> None:
        """Keep the claim's lease alive through the token request and write."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), oauth_store.REFRESH_LEASE_SECONDS / 3)
                return
            except TimeoutError:
                pass
            try:
                renewed = await asyncio.to_thread(store.renew, key, lease_owner)
            except McpOAuthTokenStoreUnavailable:
                continue  # Logged by the store; the next tick retries.
            if not renewed and not stop.is_set():
                logger.warning("Stopping OAuth lease renewal for MCP server '%s' because this process no longer holds the lease", server_name)
                return

    @staticmethod
    def _release_quietly(store: McpOAuthTokenStore, key: McpOAuthTokenKey, lease_owner: str) -> None:
        try:
            store.release(key, lease_owner)
        except McpOAuthTokenStoreUnavailable:
            pass  # Logged by the store; the lease expires on its own.

    @staticmethod
    def _authorization_value(token: _OAuthToken, server_name: str) -> str:
        """Render the Authorization value, refusing one the transport would echo.

        The token endpoint's response is not this process's to control: an
        ``access_token`` or ``token_type`` carrying a newline reaches h11, which
        raises with the full value in the message, and
        ``ToolErrorHandlingMiddleware`` copies that message into a
        model-visible ToolMessage. Failing closed here keeps the token out of
        the prompt, the checkpoint, and traces, at the one boundary every caller
        goes through -- the tool interceptor, the initial discovery headers, and
        the durable task path all read their value from here. A token outside
        ASCII fails earlier, inside httpx, with only the offending character in
        the message; that one is refused for a deliverable error rather than for
        secrecy.

        The rendered value is what gets checked, not the two fields separately,
        because the rendered value is what the transport sees. An
        ``access_token`` of ``" abc"`` is legal once it sits after ``Bearer ``
        even though the field on its own carries leading whitespace, and
        rejecting it would deny a token the server would have accepted.
        """
        value = f"{token.token_type} {token.access_token}"
        reason = illegal_header_value_reason(value)
        if reason is not None:
            # Names the server and the reason, never the token: this message
            # travels to the model on the interceptor path.
            raise ValueError(f"OAuth token for MCP server '{server_name}' cannot be sent as an HTTP header value: the Authorization value {reason}. Check what the token endpoint returned for this server.")
        return value

    @staticmethod
    def _is_expiring(token: _OAuthToken, oauth: McpOAuthConfig) -> bool:
        now = datetime.now(UTC)
        return token.expires_at <= now + timedelta(seconds=max(oauth.refresh_skew_seconds, 0))

    async def _fetch_token(self, oauth: McpOAuthConfig) -> _OAuthToken:
        import httpx  # pyright: ignore[reportMissingImports]

        # extra_token_params is spread first so the reserved fields below
        # (grant_type, scope, audience, client_id, ...) cannot be silently
        # overridden by an operator-supplied key — otherwise the branch logic
        # below (which keys off oauth.grant_type) and the value actually sent
        # to the token endpoint would disagree.
        data: dict[str, str] = dict(oauth.extra_token_params)
        data["grant_type"] = oauth.grant_type

        if oauth.scope:
            data["scope"] = oauth.scope
        if oauth.audience:
            data["audience"] = oauth.audience

        if oauth.grant_type == "client_credentials":
            if not oauth.client_id or not oauth.client_secret:
                raise ValueError("OAuth client_credentials requires client_id and client_secret")
            data["client_id"] = oauth.client_id
            data["client_secret"] = oauth.client_secret
        elif oauth.grant_type == "refresh_token":
            if not oauth.refresh_token:
                raise ValueError("OAuth refresh_token grant requires refresh_token")
            data["refresh_token"] = oauth.refresh_token
            if oauth.client_id:
                data["client_id"] = oauth.client_id
            if oauth.client_secret:
                data["client_secret"] = oauth.client_secret
        else:
            raise ValueError(f"Unsupported OAuth grant type: {oauth.grant_type}")

        # httpx.AsyncClient() loads the platform trust store synchronously --
        # cheap on Linux, but seconds on Windows -- and this runs while the
        # refresh lease is already held. Building the client on the caller's
        # loop starves the lease-renewal task, so the lease can expire
        # mid-request and a peer re-posts the already-consumed refresh token
        # (invalid_grant). Construct it in a worker thread like the other client
        # fixes in this series (#7889, #7909).
        async with await asyncio.to_thread(httpx.AsyncClient, timeout=15.0) as client:
            response = await client.post(oauth.token_url, data=data)
            if oauth.grant_type == "refresh_token" and _is_invalid_grant(response):
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    raise _RefreshTokenRejected() from exc
            response.raise_for_status()
            payload = response.json()

        access_token = payload.get(oauth.token_field)
        if not access_token:
            raise ValueError(f"OAuth token response missing '{oauth.token_field}'")

        # Persist a rotated refresh_token so subsequent refreshes use the latest
        # value. This updates our private runtime copy only — neither the parsed
        # extensions config nor extensions_config.json; the shared token store,
        # when installed, receives it from ``_refresh_shared``. Providers that rotate
        # refresh tokens (Auth0, Okta, Google, etc.) return a new refresh_token on
        # each refresh; discarding it makes the next refresh fail with invalid_grant.
        if oauth.grant_type == "refresh_token":
            rotated = payload.get("refresh_token")
            if isinstance(rotated, str) and rotated:
                oauth.refresh_token = rotated

        token_type = str(payload.get(oauth.token_type_field, oauth.default_token_type) or oauth.default_token_type)

        expires_in_raw = payload.get(oauth.expires_in_field, _DEFAULT_TOKEN_LIFETIME_SECONDS)
        try:
            expires_in = int(expires_in_raw)
        except (TypeError, ValueError, OverflowError):
            # ``OverflowError``: ``json.loads`` accepts ``Infinity``/``NaN``, and
            # ``int()`` rejects a non-finite float. Treat it like any other
            # unusable value instead of failing the whole token fetch.
            expires_in = _DEFAULT_TOKEN_LIFETIME_SECONDS
        now = datetime.now(UTC)
        try:
            expires_at = now + timedelta(seconds=max(expires_in, 1))
        except OverflowError:
            # Either timedelta construction or datetime addition can overflow.
            # Let the arithmetic enforce its exact range, avoiding a rounded
            # total_seconds() ceiling, and use the same instant for fallback.
            expires_at = now + timedelta(seconds=_DEFAULT_TOKEN_LIFETIME_SECONDS)
        return _OAuthToken(access_token=access_token, token_type=token_type, expires_at=expires_at)


def build_oauth_tool_interceptor(
    extensions_config: ExtensionsConfig,
    *,
    token_manager: OAuthTokenManager | None = None,
) -> Any | None:
    """Build a tool interceptor that injects OAuth Authorization headers."""
    token_manager = token_manager or OAuthTokenManager.from_extensions_config(extensions_config)
    if not token_manager.has_oauth_servers():
        return None

    # The servers' static header spellings, so the injected token replaces a
    # static header spelled 'authorization' at the adapter's case-sensitive
    # connection merge instead of riding alongside it (see ``mcp/headers.py``).
    spellings_by_server = {server_name: header_spellings(server_config.headers) for server_name, server_config in extensions_config.get_enabled_mcp_servers().items()}

    async def oauth_interceptor(request: Any, handler: Any) -> Any:
        server = extensions_config.mcp_servers.get(request.server_name)
        if server is not None and server.agent_auth:
            return await handler(request)
        header = await token_manager.get_authorization_header(request.server_name)
        if not header:
            return await handler(request)

        updated_headers = apply_header_overrides(
            request.headers,
            {"Authorization": header},
            spellings=spellings_by_server.get(request.server_name),
        )
        return await handler(request.override(headers=updated_headers))

    return oauth_interceptor


async def get_initial_oauth_headers(
    extensions_config: ExtensionsConfig,
    *,
    token_manager: OAuthTokenManager | None = None,
    server_names: Collection[str] | None = None,
) -> dict[str, str]:
    """Get initial OAuth Authorization headers for MCP server connections."""
    token_manager = token_manager or OAuthTokenManager.from_extensions_config(extensions_config)
    if not token_manager.has_oauth_servers():
        return {}

    headers: dict[str, str] = {}
    # Discovery requests one server at a time. The manager already looks up
    # names in its state map and returns None for servers without OAuth.
    names = token_manager.oauth_server_names() if server_names is None else dict.fromkeys(server_names)
    for server_name in names:
        try:
            value = await token_manager.get_authorization_header(server_name)
        except Exception:
            logger.warning(
                "Skipping initial OAuth header for MCP server '%s' after token fetch failed",
                server_name,
                exc_info=True,
            )
            continue
        if value:
            headers[server_name] = value

    return {name: value for name, value in headers.items() if value}
