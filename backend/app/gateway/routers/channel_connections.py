"""Browser-facing APIs for user-owned IM channel bindings."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.channels.capabilities import supports_proactive_group_notifications, supports_proactive_notifications
from app.channels.runtime_config_store import (
    ChannelRuntimeConfigRecoveryRequired,
    ChannelRuntimeConfigStore,
    RuntimeConfigEdit,
    RuntimeConfigStore,
    apply_runtime_connection_config,
    merge_runtime_channel_configs,
    overlay_runtime_channel_configs,
    resolve_runtime_config_store,
)
from app.channels.wechat_qr_login import QRLoginError, WechatQRLogin
from app.gateway.deps import require_admin_user
from app.gateway.persistent_writes import run_drained_write
from deerflow.config.channel_connections_config import ChannelConnectionsConfig
from deerflow.config.deployment_config import multi_instance_declaration
from deerflow.persistence.channel_connections import ChannelConnectionRepository
from deerflow.persistence.engine import get_session_factory
from deerflow.utils.file_io import await_drained

router = APIRouter(prefix="/api/channels", tags=["channel-connections"])
logger = logging.getLogger(__name__)

_STATE_TTL_SECONDS = 600
_MAX_PENDING_CONNECT_CODES_PER_PROVIDER = 5
_MASKED_CREDENTIAL_VALUE = "********"
_ADMIN_REQUIRED_DETAIL = "Admin privileges required to manage channel runtime credentials."


class ChannelCredentialFieldResponse(BaseModel):
    name: str
    label: str
    type: str = "text"
    required: bool = True


class ChannelProviderResponse(BaseModel):
    provider: str
    display_name: str
    enabled: bool
    configured: bool
    connectable: bool
    personal_binding_enabled: bool
    unavailable_reason: str | None = None
    auth_mode: str
    connection_status: str
    credential_fields: list[ChannelCredentialFieldResponse] = Field(default_factory=list)
    credential_values: dict[str, str] = Field(default_factory=dict)
    # Whether scheduled-task updates can be pushed to this app (the provider
    # implements proactive push); Settings labels each provider card with it.
    proactive_notifications: bool = False
    proactive_group_notifications: bool = False


class ChannelProvidersResponse(BaseModel):
    enabled: bool
    providers: list[ChannelProviderResponse]


class ChannelConnectionResponse(BaseModel):
    id: str
    provider: str
    status: str
    external_account_id: str | None = None
    external_account_name: str | None = None
    workspace_id: str | None = None
    workspace_name: str | None = None
    scopes: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ChannelConnectionsResponse(BaseModel):
    connections: list[ChannelConnectionResponse]


class ChannelConnectResponse(BaseModel):
    provider: str
    mode: str
    url: str | None = None
    code: str
    attempt_id: str
    instruction: str
    expires_in: int


class ChannelConnectStatusResponse(BaseModel):
    connection_id: str | None


class ChannelConnectRequest(BaseModel):
    group_name: str | None = Field(default=None, max_length=256)


class WechatQRLoginResponse(BaseModel):
    id: str
    status: Literal["pending", "scanned", "verification_required", "confirmed", "expired", "failed"]
    qrcode_content: str
    expires_in: int
    provider: ChannelProviderResponse | None = None
    error: Literal["network", "invalid_response", "verification_rejected", "verification_blocked", "already_bound"] | None = None


class WechatQRLoginPollRequest(BaseModel):
    verify_code: str | None = Field(default=None, pattern=r"^[0-9]{1,16}$")


class ChannelRuntimeConfigRequest(BaseModel):
    values: dict[str, str] = Field(default_factory=dict)


_PROVIDER_META: dict[str, dict[str, str]] = {
    "telegram": {"display_name": "Telegram", "auth_mode": "deep_link"},
    "slack": {"display_name": "Slack", "auth_mode": "binding_code"},
    "discord": {"display_name": "Discord", "auth_mode": "binding_code"},
    "feishu": {"display_name": "Feishu", "auth_mode": "binding_code"},
    "dingtalk": {"display_name": "DingTalk", "auth_mode": "binding_code"},
    "wechat": {"display_name": "WeChat", "auth_mode": "binding_code"},
    "wecom": {"display_name": "WeCom", "auth_mode": "binding_code"},
    "buzz": {"display_name": "Buzz", "auth_mode": "binding_code"},
    "qq": {"display_name": "QQ", "auth_mode": "binding_code"},
}

_CREDENTIAL_FIELDS: dict[str, tuple[dict[str, str], ...]] = {
    "telegram": (
        {"name": "bot_token", "label": "Bot token", "type": "password"},
        {"name": "bot_username", "label": "Bot username", "type": "text"},
    ),
    "slack": (
        {"name": "bot_token", "label": "Bot token", "type": "password"},
        {"name": "app_token", "label": "App token", "type": "password"},
    ),
    "discord": ({"name": "bot_token", "label": "Bot token", "type": "password"},),
    "feishu": (
        {"name": "app_id", "label": "App ID", "type": "text"},
        {"name": "app_secret", "label": "App secret", "type": "password"},
    ),
    "qq": (
        {"name": "app_id", "label": "App ID", "type": "text"},
        {"name": "client_secret", "label": "Client secret", "type": "password"},
    ),
    "dingtalk": (
        {"name": "client_id", "label": "Client ID", "type": "text"},
        {"name": "client_secret", "label": "Client secret", "type": "password"},
    ),
    "wechat": ({"name": "bot_token", "label": "Bot token", "type": "password"},),
    "wecom": (
        {"name": "bot_id", "label": "Bot ID", "type": "text"},
        {"name": "bot_secret", "label": "Bot secret", "type": "password"},
    ),
    "buzz": (
        {"name": "relay_url", "label": "Relay URL", "type": "text"},
        {"name": "private_key", "label": "Private key (hex or nsec)", "type": "password"},
    ),
}

_RUNTIME_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "telegram": ("bot_token",),
    "slack": ("bot_token", "app_token"),
    "discord": ("bot_token",),
    "feishu": ("app_id", "app_secret"),
    "dingtalk": ("client_id", "client_secret"),
    "qq": ("app_id", "client_secret"),
    "wechat": ("bot_token",),
    "wecom": ("bot_id", "bot_secret"),
    "buzz": ("relay_url", "private_key"),
}


def _get_user_id(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return str(user.id)


def _get_app_config():
    """The live app config. It stats and hashes the config files, so async callers run it through ``asyncio.to_thread``."""
    from deerflow.config.app_config import get_app_config

    return get_app_config()


async def _get_runtime_config_store(request: Request) -> RuntimeConfigStore:
    """The runtime config store, resolved once per process; every call on it blocks, so offload them."""
    store = getattr(request.app.state, "channel_runtime_config_store", None)
    if store is not None:
        return store
    # Resolving reads the config, paths and the JSON store's file from disk;
    # keep it off the event loop. The database store holds no state of its own.
    app_config = await asyncio.to_thread(_get_app_config)
    store = await asyncio.to_thread(resolve_runtime_config_store, app_config, cipher=getattr(request.app.state, "credentials_cipher", None))
    # Concurrent first requests must share one published JSON store and cache.
    if (current := getattr(request.app.state, "channel_runtime_config_store", None)) is not None:
        return current
    request.app.state.channel_runtime_config_store = store
    return store


@asynccontextmanager
async def _runtime_config_mutation(request: Request, provider: str | None = None) -> AsyncIterator[None]:
    state = request.app.state
    store = getattr(state, "channel_runtime_config_store", None)
    if (store is not None and not isinstance(store, ChannelRuntimeConfigStore)) or (provider is not None and provider not in _PROVIDER_META):
        yield
        return
    if provider is None:
        # Only writers share this lock. Store recovery checks ownership of the
        # whole published JSON revision before restoring a provider.
        lock = getattr(state, "channel_runtime_config_mutation_lock", None)
        if lock is None:
            lock = state.channel_runtime_config_mutation_lock = asyncio.Lock()
    else:
        # A reader may start a transport, so it must wait for any provisional
        # update to the same provider to finish before reading its settings.
        locks = getattr(state, "channel_runtime_provider_locks", None)
        if locks is None:
            locks = state.channel_runtime_provider_locks = {name: asyncio.Lock() for name in _PROVIDER_META}
        lock = locks[provider]
    async with lock:
        yield


async def _get_channel_connections_config(request: Request) -> ChannelConnectionsConfig:
    # Re-read on every request, never cached on app.state: another Gateway
    # instance may have saved the runtime config (e.g. the Telegram username)
    # since the last one.
    config = getattr(request.app.state, "channel_connections_config", None)
    if not isinstance(config, ChannelConnectionsConfig):
        config = (await asyncio.to_thread(_get_app_config)).channel_connections
    if not (config.enabled and config.telegram.enabled):
        # Only the Telegram deep-link username comes from the runtime store.
        return config
    return await asyncio.to_thread(apply_runtime_connection_config, config, store=await _get_runtime_config_store(request))


async def _get_channels_config(request: Request) -> dict[str, Any]:
    """``channels.*`` from config.yaml with the runtime config overlaid, read fresh for every request."""
    return await _load_channels_config(request, await _get_channel_connections_config(request))


async def _load_channels_config(request: Request, config: ChannelConnectionsConfig) -> dict[str, Any]:
    result = await _get_base_channels_config()
    await asyncio.to_thread(merge_runtime_channel_configs, result, config, store=await _get_runtime_config_store(request))
    return result


async def _get_base_channels_config() -> dict[str, Any]:
    app_config = await asyncio.to_thread(_get_app_config)
    extra = app_config.model_extra or {}
    channels_config = extra.get("channels")
    return dict(channels_config) if isinstance(channels_config, dict) else {}


def _get_repository(request: Request, config: ChannelConnectionsConfig) -> ChannelConnectionRepository:
    repo = getattr(request.app.state, "channel_connection_repo", None)
    if isinstance(repo, ChannelConnectionRepository):
        return repo

    sf = get_session_factory()
    if sf is None:
        raise HTTPException(status_code=503, detail="Channel connection persistence is not available")

    # The lifespan loads the DEER_FLOW_CREDENTIALS_KEY cipher off the event loop.
    repo = ChannelConnectionRepository(sf, cipher=getattr(request.app.state, "credentials_cipher", None))
    request.app.state.channel_connection_repo = repo
    return repo


def _provider_config(config: ChannelConnectionsConfig, provider: str):
    # Resolve provider configs only for known providers. An unrestricted
    # getattr would let a request-supplied name that happens to match another
    # config attribute (e.g. the "enabled" / "require_bound_identity" bool
    # fields) slip past the 404 and return a non-provider value, which callers
    # then dereference as a provider config (AttributeError -> HTTP 500).
    if provider not in _PROVIDER_META:
        raise HTTPException(status_code=404, detail="Unknown channel provider")
    provider_config = getattr(config, provider, None)
    if provider_config is None:
        raise HTTPException(status_code=404, detail="Unknown channel provider")
    return provider_config


def _runtime_channel_configured(provider: str, channels_config: dict[str, Any]) -> bool:
    runtime_config = channels_config.get(provider)
    if not isinstance(runtime_config, dict) or not runtime_config.get("enabled", False):
        return False
    return all(str(runtime_config.get(key) or "").strip() for key in _RUNTIME_REQUIREMENTS[provider])


def _runtime_unavailable_reason(provider: str) -> str:
    meta = _PROVIDER_META.get(provider)
    display_name = meta["display_name"] if meta else provider
    return f"Enter the required {display_name} credentials to connect this channel."


def _runtime_not_running_reason(provider: str) -> str:
    meta = _PROVIDER_META.get(provider)
    display_name = meta["display_name"] if meta else provider
    return f"{display_name} channel is configured but is not running. Check the credentials and service logs."


def _runtime_channel_running(provider: str) -> bool | None:
    try:
        from app.channels.service import get_channel_service
    except Exception:
        logger.debug("Unable to inspect channel service status", exc_info=True)
        return None

    service = get_channel_service()
    if service is None:
        return None
    try:
        status = service.get_status()
    except Exception:
        logger.debug("Unable to read channel service status", exc_info=True)
        return None

    if not status.get("service_running"):
        return False
    channel_status = status.get("channels", {}).get(provider)
    if not isinstance(channel_status, dict):
        return None
    return bool(channel_status.get("running"))


async def _ensure_runtime_channel_ready_if_available(
    provider: str,
    channels_config: dict[str, Any],
) -> bool | None:
    runtime_config = channels_config.get(provider)
    if not isinstance(runtime_config, dict) or not runtime_config.get("enabled", False):
        return None

    try:
        from app.channels.service import get_channel_service
    except Exception:
        logger.debug("Unable to import channel service for readiness reconciliation", exc_info=True)
        return None

    service = get_channel_service()
    if service is None:
        return None

    ensure_channel_ready = getattr(service, "ensure_channel_ready", None)
    if ensure_channel_ready is None:
        return None

    try:
        return await ensure_channel_ready(provider, runtime_config)
    except Exception:
        logger.exception("Failed to reconcile runtime channel readiness")
        return False


def _provider_unavailable_reason(
    config: ChannelConnectionsConfig,
    channels_config: dict[str, Any],
    provider: str,
) -> str | None:
    provider_config = _provider_config(config, provider)
    if not provider_config.enabled:
        return None
    if not provider_config.configured:
        return _runtime_unavailable_reason(provider)
    if not _runtime_channel_configured(provider, channels_config):
        return _runtime_unavailable_reason(provider)
    if _runtime_channel_running(provider) is False:
        return _runtime_not_running_reason(provider)
    return None


def _provider_status(
    config: ChannelConnectionsConfig,
    channels_config: dict[str, Any],
    provider: str,
) -> tuple[dict[str, bool], str | None]:
    declared = config.provider_status(provider)
    unavailable_reason = _provider_unavailable_reason(config, channels_config, provider)
    configured = declared["configured"] and _runtime_channel_configured(provider, channels_config)
    return {"enabled": declared["enabled"], "configured": configured}, unavailable_reason


def _new_binding_code() -> str:
    return secrets.token_urlsafe(16)


async def _create_state(
    repo: ChannelConnectionRepository,
    *,
    owner_user_id: str,
    provider: str,
    metadata: dict[str, Any] | None = None,
) -> str:
    now = datetime.now(UTC)
    state = _new_binding_code()
    # Atomic delete-expired + count + insert so concurrent connect POSTs from one
    # owner cannot each see count < cap and all insert past the cap.
    inserted = await repo.create_oauth_state_within_cap(
        owner_user_id=owner_user_id,
        provider=provider,
        state=state,
        expires_at=now + timedelta(seconds=_STATE_TTL_SECONDS),
        max_pending=_MAX_PENDING_CONNECT_CODES_PER_PROVIDER,
        now=now,
        metadata=metadata,
    )
    if not inserted:
        raise HTTPException(
            status_code=429,
            detail="Too many pending channel connection codes. Wait for existing codes to expire or use one of them.",
        )
    return state


def _connect_instruction(provider: str, code: str) -> str:
    if provider == "telegram":
        return f"Send /start {code} to the DeerFlow Telegram bot."
    meta = _PROVIDER_META.get(provider)
    if meta is None:
        raise HTTPException(status_code=404, detail="Unknown channel provider")
    return f"Send /connect {code} to the DeerFlow {meta['display_name']} bot."


def _connect_url(config: ChannelConnectionsConfig, provider: str, code: str) -> str | None:
    if provider == "telegram":
        provider_config = _provider_config(config, provider)
        return f"https://t.me/{provider_config.bot_username}?start={code}"
    if _PROVIDER_META.get(provider, {}).get("auth_mode") == "binding_code":
        return None
    raise HTTPException(status_code=404, detail="Unknown channel provider")


def _credential_fields(provider: str) -> list[ChannelCredentialFieldResponse]:
    fields = _CREDENTIAL_FIELDS.get(provider)
    if fields is None:
        raise HTTPException(status_code=404, detail="Unknown channel provider")
    return [ChannelCredentialFieldResponse(**field) for field in fields]


def _credential_values(provider: str, channels_config: dict[str, Any]) -> dict[str, str]:
    runtime_config = channels_config.get(provider)
    if not isinstance(runtime_config, dict):
        return {}

    values: dict[str, str] = {}
    for field in _credential_fields(provider):
        value = str(runtime_config.get(field.name) or "").strip()
        if not value:
            continue
        values[field.name] = _MASKED_CREDENTIAL_VALUE if field.type == "password" else value
    return values


def _provider_response(
    config: ChannelConnectionsConfig,
    channels_config: dict[str, Any],
    provider: str,
    meta: dict[str, str],
    binding_statuses: Sequence[str] = (),
) -> ChannelProviderResponse:
    from app.gateway.auth_disabled import is_auth_disabled

    personal_binding_enabled = not is_auth_disabled()
    status, unavailable_reason = _provider_status(config, channels_config, provider)
    connectable = status["enabled"] and status["configured"] and unavailable_reason is None
    connection_status = binding_statuses[0] if binding_statuses else "not_connected"
    if unavailable_reason is not None:
        if connection_status == "connected":
            connection_status = "not_connected"
    elif "connected" in binding_statuses or (not personal_binding_enabled and connectable):
        # Any active workspace keeps this provider connected. Local mode routes
        # directly to the default user as soon as the runtime is ready.
        connection_status = "connected"
    credential_values = _credential_values(provider, channels_config)
    if provider == "telegram" and not credential_values.get("bot_username"):
        bot_username = str(_provider_config(config, provider).bot_username or "").strip()
        if bot_username:
            credential_values["bot_username"] = bot_username
    return ChannelProviderResponse(
        provider=provider,
        display_name=meta["display_name"],
        enabled=status["enabled"],
        configured=status["configured"],
        connectable=connectable,
        personal_binding_enabled=personal_binding_enabled,
        unavailable_reason=unavailable_reason,
        auth_mode=meta["auth_mode"],
        connection_status=connection_status,
        credential_fields=_credential_fields(provider),
        credential_values=credential_values,
        proactive_notifications=supports_proactive_notifications(provider),
        proactive_group_notifications=supports_proactive_group_notifications(provider),
    )


def _required_runtime_values(
    provider: str,
    values: dict[str, str],
    existing_config: dict[str, Any] | None = None,
) -> dict[str, str]:
    fields = _credential_fields(provider)
    cleaned: dict[str, str] = {}
    missing: list[str] = []
    existing_config = existing_config or {}
    for field in fields:
        raw_value = values.get(field.name, "")
        if field.type == "password" and raw_value == _MASKED_CREDENTIAL_VALUE:
            raw_value = str(existing_config.get(field.name) or "")
        value = raw_value.strip() if isinstance(raw_value, str) else str(raw_value or "").strip()
        if field.required and not value:
            missing.append(field.label)
        cleaned[field.name] = value
    if missing:
        raise HTTPException(status_code=400, detail=f"Missing required channel configuration: {', '.join(missing)}")
    return cleaned


async def _restart_runtime_channel_if_available(provider: str, runtime_config: dict[str, Any]) -> bool | None:
    try:
        from app.channels.service import get_channel_service
    except Exception:
        logger.exception("Failed to import channel service while configuring a runtime channel")
        return None

    service = get_channel_service()
    if service is None:
        return None
    return await service.configure_channel(provider, runtime_config)


async def _remove_runtime_channel_if_available(provider: str) -> bool | None:
    try:
        from app.channels.service import get_channel_service
    except Exception:
        logger.exception("Failed to import channel service while disconnecting a runtime channel")
        return None

    service = get_channel_service()
    if service is None:
        return None

    return await service.remove_channel(provider)


async def _reconcile_runtime_channel(request: Request, provider: str) -> None:
    from app.channels.service import ChannelService, get_channel_service

    service = get_channel_service()
    if not isinstance(service, ChannelService):
        return
    config = (await _get_channels_config(request)).get(provider)
    if isinstance(config, dict) and config.get("enabled", False):
        restored = await service.configure_channel(provider, config, reconcile=True)
    else:
        restored = await service.remove_channel(provider)
    if not restored:
        raise RuntimeError(f"Failed to reconcile {provider} transport with restored configuration")


@router.get("/providers", response_model=ChannelProvidersResponse)
async def get_channel_providers(request: Request) -> ChannelProvidersResponse:
    owner_user_id = _get_user_id(request)
    config = await _get_channel_connections_config(request)
    repo = None
    if config.enabled:
        try:
            repo = _get_repository(request, config)
        except HTTPException as exc:
            if exc.status_code != 503:
                raise
    connections = await repo.list_connections(owner_user_id) if repo is not None else []
    # list_connections returns newest first, including the most recent inactive status.
    binding_statuses: dict[str, list[str]] = {}
    for connection in connections:
        binding_statuses.setdefault(connection["provider"], []).append(connection["status"])

    enabled_providers = [provider for provider in _PROVIDER_META if config.provider_status(provider)["enabled"]]
    store = await _get_runtime_config_store(request) if enabled_providers else None
    # A SQL catalog is already shared and authoritative. Query and decrypt it
    # once for the listing. JSON readiness must read inside the provider lock.
    shared_channels = await _load_channels_config(request, config) if store is not None and not isinstance(store, ChannelRuntimeConfigStore) else None

    async def describe_provider(provider: str) -> ChannelProviderResponse:
        async with _runtime_config_mutation(request, provider):
            current = config
            channels_config = shared_channels
            if channels_config is None:
                if provider == "telegram":
                    current = await _get_channel_connections_config(request)
                channels_config = await _load_channels_config(request, current)
            if _runtime_channel_configured(provider, channels_config):
                await _ensure_runtime_channel_ready_if_available(provider, channels_config)
            return _provider_response(current, channels_config, provider, _PROVIDER_META[provider], binding_statuses.get(provider, ()))

    providers = await asyncio.gather(*(describe_provider(provider) for provider in enabled_providers))
    return ChannelProvidersResponse(enabled=config.enabled, providers=providers)


@router.get("/connections", response_model=ChannelConnectionsResponse)
async def get_channel_connections(request: Request) -> ChannelConnectionsResponse:
    config = await _get_channel_connections_config(request)
    if not config.enabled:
        return ChannelConnectionsResponse(connections=[])
    repo = _get_repository(request, config)
    rows = await repo.list_connections(_get_user_id(request))
    connections = []
    for row in rows:
        if row.get("provider") == "wechat":
            # Old bindings stored this private routing token in metadata. New
            # workers keep it encrypted; never return legacy tokens to browsers.
            row = {**row, "metadata": {key: value for key, value in (row.get("metadata") or {}).items() if key != "context_token"}}
        connections.append(ChannelConnectionResponse(**row))
    return ChannelConnectionsResponse(connections=connections)


@router.delete("/connections/{connection_id}", status_code=204)
async def disconnect_channel_connection(connection_id: str, request: Request) -> Response:
    config = await _get_channel_connections_config(request)
    if not config.enabled:
        raise HTTPException(status_code=400, detail="Channel connections are disabled")

    repo = _get_repository(request, config)
    disconnected = await repo.disconnect_connection(
        connection_id=connection_id,
        owner_user_id=_get_user_id(request),
    )
    if not disconnected:
        raise HTTPException(status_code=404, detail="Channel connection not found")
    return Response(status_code=204)


@router.delete("/{provider}/runtime-config", response_model=ChannelProviderResponse)
async def disconnect_channel_provider_runtime(provider: str, request: Request) -> ChannelProviderResponse:
    await require_admin_user(request, detail=_ADMIN_REQUIRED_DETAIL)
    if provider == "wechat":
        async with _get_wechat_qr_login(request).mutation(), _runtime_config_mutation(request, provider):
            return await _disconnect_channel_provider_runtime(provider, request)
    async with _runtime_config_mutation(request, provider):
        return await _disconnect_channel_provider_runtime(provider, request)


async def _disconnect_channel_provider_runtime(provider: str, request: Request) -> ChannelProviderResponse:
    config = await _get_channel_connections_config(request)
    if not config.enabled:
        raise HTTPException(status_code=400, detail="Channel connections are disabled")

    provider_config = _provider_config(config, provider)
    if not provider_config.enabled:
        raise HTTPException(status_code=400, detail="Channel provider is not enabled")

    try:
        repo = _get_repository(request, config)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        repo = None

    async def disconnect(_published: dict[str, Any] | None) -> None:
        if await _remove_runtime_channel_if_available(provider) is False:
            display_name = _PROVIDER_META[provider]["display_name"]
            raise HTTPException(status_code=400, detail=f"Failed to stop {display_name} channel. Try again.")
        if repo is not None:
            await repo.disconnect_provider_connections(provider=provider)

    live_channels_config = await _change_runtime_channel_config(request, provider, None, disconnect)

    return _provider_response(config, live_channels_config, provider, _PROVIDER_META[provider])


@router.post("/{provider}/connect", response_model=ChannelConnectResponse)
async def connect_channel_provider(provider: str, request: Request, response: Response, body: ChannelConnectRequest | None = None) -> ChannelConnectResponse:
    async with _runtime_config_mutation(request, provider):
        return await _connect_channel_provider(provider, request, response, body)


async def _connect_channel_provider(provider: str, request: Request, response: Response, body: ChannelConnectRequest | None = None) -> ChannelConnectResponse:
    config = await _get_channel_connections_config(request)
    channels_config = await _get_channels_config(request)
    if not config.enabled:
        raise HTTPException(status_code=400, detail="Channel connections are disabled")

    provider_config = _provider_config(config, provider)
    if provider_config.enabled and _runtime_channel_configured(provider, channels_config):
        await _ensure_runtime_channel_ready_if_available(provider, channels_config)

    status, unavailable_reason = _provider_status(config, channels_config, provider)
    if not status["enabled"]:
        raise HTTPException(status_code=400, detail="Channel provider is not enabled")
    if unavailable_reason:
        raise HTTPException(status_code=400, detail=unavailable_reason)
    if not status["configured"]:
        raise HTTPException(status_code=400, detail="Channel provider is not configured")

    repo = _get_repository(request, config)
    group_name = body.group_name.strip() if body and body.group_name else ""
    if group_name and not supports_proactive_group_notifications(provider):
        raise HTTPException(status_code=422, detail="This channel does not support notification group names.")
    code = await _create_state(
        repo,
        owner_user_id=_get_user_id(request),
        provider=provider,
        metadata={"notification_group_name": group_name} if group_name else None,
    )
    response.headers["Cache-Control"] = "no-store"
    return ChannelConnectResponse(
        provider=provider,
        mode=_PROVIDER_META[provider]["auth_mode"],
        url=_connect_url(config, provider, code),
        code=code,
        attempt_id=repo.hash_state(code),
        instruction=_connect_instruction(provider, code),
        expires_in=_STATE_TTL_SECONDS,
    )


@router.get("/{provider}/connect/{attempt_id}", response_model=ChannelConnectStatusResponse)
async def get_channel_connect_status(provider: str, attempt_id: str, request: Request, response: Response) -> ChannelConnectStatusResponse:
    owner_user_id = _get_user_id(request)
    config = await _get_channel_connections_config(request)
    response.headers["Cache-Control"] = "no-store"
    if not config.enabled:
        return ChannelConnectStatusResponse(connection_id=None)
    repo = _get_repository(request, config)
    connection_id = await repo.get_binding_connection_id(owner_user_id=owner_user_id, provider=provider, attempt_id=attempt_id)
    return ChannelConnectStatusResponse(connection_id=connection_id)


@router.post("/{provider}/runtime-config", response_model=ChannelProviderResponse)
async def configure_channel_provider_runtime(
    provider: str,
    body: ChannelRuntimeConfigRequest,
    request: Request,
) -> ChannelProviderResponse:
    await require_admin_user(request, detail=_ADMIN_REQUIRED_DETAIL)
    if provider == "wechat":
        async with _get_wechat_qr_login(request).mutation(), _runtime_config_mutation(request, provider):
            return await _configure_channel_provider_runtime(provider, body, request)
    async with _runtime_config_mutation(request, provider):
        return await _configure_channel_provider_runtime(provider, body, request)


async def _configure_channel_provider_runtime(provider: str, body: ChannelRuntimeConfigRequest, request: Request) -> ChannelProviderResponse:
    config = await _get_channel_connections_config(request)
    if not config.enabled:
        raise HTTPException(status_code=400, detail="Channel connections are disabled")

    provider_config = _provider_config(config, provider)
    if not provider_config.enabled:
        raise HTTPException(status_code=400, detail="Channel provider is not enabled")

    def edit(existing: dict[str, Any] | None) -> dict[str, Any]:
        runtime_config = dict(existing) if isinstance(existing, dict) else {}
        values = _required_runtime_values(provider, body.values, runtime_config)
        runtime_config.update({key: values[key] for key in _RUNTIME_REQUIREMENTS[provider]})
        runtime_config["enabled"] = True
        if provider == "telegram":
            # Persist the deep-link username for future requests.
            runtime_config["bot_username"] = values["bot_username"]
        return runtime_config

    return await _apply_runtime_channel_config(request, config, provider, edit)


async def _commit_runtime_channel_config(
    request: Request,
    provider: str,
    runtime_config: dict[str, Any] | None,
) -> dict[str, Any]:
    """Persist one runtime config change, owned across cancellation, and return the config as now stored.

    The write bumps the provider's version in a database store, which is how
    the instance holding the provider's leader lease learns about it.
    """

    async def _commit() -> dict[str, Any]:
        store = await _get_runtime_config_store(request)
        if runtime_config is None:
            await run_drained_write("Disconnect channel runtime config", store.set_provider_disconnected, (), provider)
        else:
            await run_drained_write("Save channel runtime config", store.set_provider_config, (), provider, runtime_config)
        # Read back, so the response also reflects sibling providers saved
        # meanwhile (on this or another instance).
        return await _get_channels_config(request)

    return await await_drained(_commit())


async def _change_runtime_channel_config(
    request: Request,
    provider: str,
    edit: RuntimeConfigEdit | None,
    apply_live: Callable[[dict[str, Any] | None], Awaitable[None]],
    *,
    connections_config: ChannelConnectionsConfig | None = None,
) -> dict[str, Any]:
    async def change() -> dict[str, Any]:
        store = await _get_runtime_config_store(request)
        if edit is not None and not store.can_store_credentials:
            raise HTTPException(
                status_code=503,
                detail="Channel credentials cannot be stored: the credentials encryption key (DEER_FLOW_CREDENTIALS_KEY) is unavailable. Check the Gateway logs, or configure the channel in config.yaml.",
            )
        if not isinstance(store, ChannelRuntimeConfigStore):
            # SQL peers discover published versions independently. Publish only
            # after local lifecycle checks and connection revocation succeed.
            runtime_config = edit((await _get_channels_config(request)).get(provider)) if edit is not None else None
            await apply_live(runtime_config)
            return await _commit_runtime_channel_config(request, provider, runtime_config)

        selected_edit = None
        if edit is not None:
            assert connections_config is not None
            base = await _get_base_channels_config()

            def selected_edit(existing: dict[str, Any] | None) -> dict[str, Any]:
                effective = dict(base)
                if existing is not None:
                    overlay_runtime_channel_configs(effective, connections_config, {provider: existing})
                return edit(effective.get(provider))

        try:
            publication = await run_drained_write("Publish channel runtime config", store.publish_for_live_update, (HTTPException,), provider, selected_edit)
        except ChannelRuntimeConfigRecoveryRequired:
            logger.warning("Channel runtime configuration needs recovery after a failed publication", exc_info=True)
            raise HTTPException(status_code=503, detail="Channel runtime configuration needs reconciliation. Check the Gateway logs.") from None
        except (OSError, RuntimeError, ValueError):
            logger.warning("Cannot publish the channel runtime configuration", exc_info=True)
            raise HTTPException(status_code=503, detail="Channel runtime configuration is unavailable. Check the Gateway logs.") from None

        try:
            await apply_live(publication.config)
        except Exception:
            recovery_detail = "Channel runtime configuration needs reconciliation. Check the Gateway logs."
            try:
                recovery = await run_drained_write("Restore channel runtime config", publication.restore)
                if not recovery.all_restored:
                    logger.warning("Channel runtime config changed before %s could be restored", provider)
                if recovery.active != "unconfirmed":
                    await _reconcile_runtime_channel(request, provider)
            except Exception:
                logger.exception("Could not restore channel runtime configuration for %s", provider)
            else:
                if recovery.active != "unconfirmed":
                    if recovery.all_restored:
                        raise
                    if recovery.active == "restored":
                        recovery_detail = "A retired channel configuration file changed during recovery. Check the Gateway logs."
                    else:
                        recovery_detail = "The active channel configuration changed during recovery. Check the Gateway logs."
            raise HTTPException(status_code=503, detail=recovery_detail) from None
        # The transport change (and any binding revocation) completed. If
        # another destination took over, honor it and report the conflict.
        try:
            still_selected = await asyncio.to_thread(store.refresh_after_live_update, provider, publication.config)
            if not still_selected:
                await _reconcile_runtime_channel(request, provider)
        except (OSError, RuntimeError, ValueError):
            logger.warning("Could not reconcile the effective channel configuration for %s", provider, exc_info=True)
            still_selected = False
        if not still_selected:
            logger.warning("Channel runtime config changed after applying %s", provider)
            raise HTTPException(status_code=503, detail="Channel runtime configuration changed while applying it. Check the Gateway logs and retry.")
        return await _get_channels_config(request)

    async with _runtime_config_mutation(request):
        return await await_drained(change())


async def _apply_runtime_channel_config(request: Request, config: ChannelConnectionsConfig, provider: str, edit: RuntimeConfigEdit) -> ChannelProviderResponse:
    async def start(runtime_config: dict[str, Any] | None) -> None:
        assert runtime_config is not None
        if await _restart_runtime_channel_if_available(provider, runtime_config) is False:
            display_name = _PROVIDER_META[provider]["display_name"]
            raise HTTPException(status_code=400, detail=f"Failed to start {display_name} channel. Check the values and try again.")

    live_channels_config = await _change_runtime_channel_config(request, provider, edit, start, connections_config=config)

    return _provider_response(config, live_channels_config, provider, _PROVIDER_META[provider])


def _get_wechat_qr_login(request: Request) -> WechatQRLogin:
    manager = getattr(request.app.state, "wechat_qr_login", None)
    if manager is None:
        manager = WechatQRLogin()
        request.app.state.wechat_qr_login = manager
    return manager


async def _require_wechat_qr_login(request: Request) -> ChannelConnectionsConfig:
    await require_admin_user(request, detail=_ADMIN_REQUIRED_DETAIL)
    config = await _get_channel_connections_config(request)
    if not config.enabled or not config.wechat.enabled:
        raise HTTPException(status_code=400, detail="WeChat channel connections are disabled")
    # QR sessions and mutation locks live in one process. Reject every QR route
    # before session access when requests could land on different workers.
    # WEB_CONCURRENCY is Uvicorn's fallback when no worker count is supplied.
    # A blank value means "unset", as the compose command's ${GATEWAY_WORKERS:-1} treats it.
    try:
        workers = int(os.environ.get("GATEWAY_WORKERS") or os.environ.get("WEB_CONCURRENCY") or "1")
    except ValueError:
        workers = 0
    # Kubernetes replicas run one worker each; they declare their peers instead.
    if workers != 1 or multi_instance_declaration(await asyncio.to_thread(_get_app_config)) is not None:
        raise HTTPException(
            status_code=503,
            detail=(
                "WeChat QR login requires a single Gateway worker. Set GATEWAY_WORKERS=1 (or WEB_CONCURRENCY=1 when using Uvicorn directly), "
                "run one Gateway instance without deployment.multi_instance / DEER_FLOW_MULTI_INSTANCE, or enter a bot token manually."
            ),
        )
    return config


@router.post("/wechat/qr-login", response_model=WechatQRLoginResponse)
async def start_wechat_qr_login(request: Request, response: Response) -> dict[str, Any]:
    await _require_wechat_qr_login(request)
    channels = await _get_channels_config(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        return await _get_wechat_qr_login(request).start(str(_get_user_id(request)), channels.get("wechat") or {})
    except QRLoginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None


@router.post("/wechat/qr-login/{session_id}/poll", response_model=WechatQRLoginResponse)
async def poll_wechat_qr_login(session_id: str, request: Request, response: Response, body: WechatQRLoginPollRequest | None = None) -> dict[str, Any]:
    config = await _require_wechat_qr_login(request)
    response.headers["Cache-Control"] = "no-store"

    async def apply(credentials: dict[str, str]) -> dict[str, Any]:
        async with _runtime_config_mutation(request, "wechat"):

            def edit(existing: dict[str, Any] | None) -> dict[str, Any]:
                base = existing if isinstance(existing, dict) else {}
                return {**base, **credentials, "enabled": True}

            provider = await _apply_runtime_channel_config(request, config, "wechat", edit)
            return provider.model_dump()

    try:
        return await _get_wechat_qr_login(request).poll(str(_get_user_id(request)), session_id, apply, verify_code=body.verify_code if body else None)
    except QRLoginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None


@router.delete("/wechat/qr-login/{session_id}", status_code=204)
async def cancel_wechat_qr_login(session_id: str, request: Request) -> Response:
    await _require_wechat_qr_login(request)
    try:
        await _get_wechat_qr_login(request).cancel(str(_get_user_id(request)), session_id)
    except QRLoginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
