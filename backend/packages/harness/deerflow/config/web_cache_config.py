"""Configuration for opt-in web_search / web_fetch singleflight and replay caching."""

from __future__ import annotations

import math
import os
from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator

from deerflow.config._boolean_guards import reject_boolean
from deerflow.config.paths import resolve_path

WebCacheModeLiteral = Literal["live", "record", "record_or_replay", "replay_only"]
WebCachePayloadClassLiteral = Literal["recorded", "sanitized", "synthetic"]

ENV_WEB_CACHE_MODE = "DEER_FLOW_WEB_CACHE_MODE"
ENV_WEB_CACHE_SINGLEFLIGHT = "DEER_FLOW_WEB_CACHE_SINGLEFLIGHT"
ENV_WEB_CACHE_DB = "DEER_FLOW_WEB_CACHE_DB"
ENV_WEB_CACHE_TTL_SECONDS = "DEER_FLOW_WEB_CACHE_TTL_SECONDS"
ENV_WEB_CACHE_SCOPE = "DEER_FLOW_WEB_CACHE_SCOPE"
ENV_WEB_CACHE_PAYLOAD_CLASS = "DEER_FLOW_WEB_CACHE_PAYLOAD_CLASS"

_TRUE_STRINGS = frozenset({"1", "true", "yes", "on"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off"})


def _parse_env_bool(raw: str, env_name: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in _TRUE_STRINGS:
        return True
    if normalized in _FALSE_STRINGS:
        return False
    raise ValueError(f"{env_name} must be a boolean value (true/false/1/0), got {raw!r}")


class WebCacheConfig(BaseModel):
    """Opt-in caching and in-flight request coalescing for ``group: web`` tools.

    Defaults to ``mode="live"`` and ``singleflight=False`` so existing
    deployments experience zero behavior or filesystem changes unless opted in
    via ``config.yaml``, ``DEER_FLOW_WEB_CACHE_*`` environment overrides, or an
    explicit programmatic ``web_replay_session(...)`` context.

    Isolation & payload security:
    - Caching and singleflight require an explicit non-secret isolation
      ``scope`` (or a verified host user identity). Calls without an
      established scope bypass caching/coalescing in live/record modes and
      fail closed in ``replay_only`` mode.
    - Real ``recorded`` payloads (queries, URLs, fetched HTML/text, provider
      artifacts) may contain sensitive or identifying data even with API keys
      stripped from keys/metadata. Never auto-publish ``recorded`` snapshots as
      public CI artifacts; use ``synthetic`` or explicitly ``sanitized``
      fixtures in CI, and apply local access controls and bounded retention
      (``ttl_seconds``) for real recordings.
    """

    mode: WebCacheModeLiteral = Field(
        default="live",
        description=(
            "Web tool replay cache mode: 'live' disables disk caching, 'record' always fetches and updates "
            "snapshots, 'record_or_replay' serves cached hits and records misses, and 'replay_only' enforces "
            "strict read-only offline replay that fails closed on missing entries, scopes, or schema mismatches."
        ),
    )
    singleflight: bool = Field(
        default=False,
        description=("Opt-in in-flight coalescing for identical concurrent web_search / web_fetch calls within the same isolation scope and credential/header boundary. Disabled by default."),
    )
    scope: str | None = Field(
        default=None,
        description=(
            "Explicit non-secret isolation namespace (for example an experiment ID or workspace/tenant label). "
            "When neither an explicit scope nor a verified runtime owner is available, caching and singleflight "
            "are bypassed (or fail closed in replay_only mode)."
        ),
    )
    payload_class: WebCachePayloadClassLiteral = Field(
        default="recorded",
        description=("Classification written to the snapshot manifest: 'recorded' (default for real web payloads; not CI-shareable), 'sanitized', or 'synthetic'."),
    )
    db_path: str = Field(
        default="web_replay_cache.db",
        description=("SQLite database path for recorded web tool snapshots. Relative paths resolve under DEER_FLOW_HOME (default `.deer-flow`). Use ':memory:' for an ephemeral in-process store."),
    )
    ttl_seconds: float | None = Field(
        default=None,
        gt=0,
        description=("Optional expiration window (in seconds) for persisted snapshots. Leave null for frozen deterministic replay suites; set a finite positive TTL for bounded local retention."),
    )

    @field_validator("mode", "payload_class", mode="before")
    @classmethod
    def _normalize_enum_strings(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("scope", mode="before")
    @classmethod
    def _normalize_scope(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("scope must be a non-empty string or null")
        stripped = value.strip()
        if not stripped:
            return None
        if len(stripped) > 128 or any(ord(ch) < 32 for ch in stripped):
            raise ValueError("scope must be a printable non-secret identifier of at most 128 characters")
        return stripped

    @field_validator("db_path")
    @classmethod
    def _validate_db_path(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("db_path must be a non-empty path or ':memory:'")
        return stripped

    @field_validator("ttl_seconds", mode="before")
    @classmethod
    def _reject_boolean_ttl(cls, value: object, info: ValidationInfo) -> object:
        if value is None:
            return None
        if isinstance(value, str) and value.strip().lower() in {"", "none", "null"}:
            return None
        return reject_boolean(value, info, kind="a positive number of seconds or null")

    @field_validator("ttl_seconds", mode="after")
    @classmethod
    def _validate_finite_ttl(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("ttl_seconds must be a finite positive number or null")
        return value

    @property
    def is_active(self) -> bool:
        """Return True when either persistent replay caching or singleflight is enabled."""
        return self.mode != "live" or self.singleflight

    def resolved_db_path(self) -> str:
        """Resolve ``db_path`` under ``DEER_FLOW_HOME`` unless absolute or ``:memory:``."""
        if self.db_path == ":memory:":
            return ":memory:"
        return str(resolve_path(self.db_path))


def resolve_effective_web_cache_config(config: WebCacheConfig | None = None) -> WebCacheConfig:
    """Merge optional ``DEER_FLOW_WEB_CACHE_*`` environment overrides onto *config*.

    Environment overrides allow A/B evaluation harnesses (e.g. Candle) to lock a
    shared replay snapshot database and isolation scope across control and
    treatment runs without mutating ``config.yaml``.
    """
    base = config if config is not None else WebCacheConfig()
    overrides: dict[str, object] = {}

    if (raw_mode := os.getenv(ENV_WEB_CACHE_MODE)) is not None and raw_mode.strip():
        overrides["mode"] = raw_mode.strip().lower()
    if (raw_sf := os.getenv(ENV_WEB_CACHE_SINGLEFLIGHT)) is not None and raw_sf.strip():
        overrides["singleflight"] = _parse_env_bool(raw_sf, ENV_WEB_CACHE_SINGLEFLIGHT)
    if (raw_db := os.getenv(ENV_WEB_CACHE_DB)) is not None and raw_db.strip():
        overrides["db_path"] = raw_db.strip()
    if (raw_scope := os.getenv(ENV_WEB_CACHE_SCOPE)) is not None:
        stripped_scope = raw_scope.strip()
        overrides["scope"] = stripped_scope or None
    if (raw_payload_class := os.getenv(ENV_WEB_CACHE_PAYLOAD_CLASS)) is not None and raw_payload_class.strip():
        overrides["payload_class"] = raw_payload_class.strip().lower()
    if (raw_ttl := os.getenv(ENV_WEB_CACHE_TTL_SECONDS)) is not None:
        stripped_ttl = raw_ttl.strip()
        if stripped_ttl.lower() in {"none", "null"}:
            overrides["ttl_seconds"] = None
        elif stripped_ttl:
            overrides["ttl_seconds"] = stripped_ttl

    if not overrides:
        return base
    merged = base.model_dump()
    merged.update(overrides)
    return WebCacheConfig.model_validate(merged)
