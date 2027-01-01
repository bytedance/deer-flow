"""Configuration for opt-in web_search / web_fetch singleflight and replay caching."""

from __future__ import annotations

import math
import os
from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator

from deerflow.config._boolean_guards import reject_boolean
from deerflow.config.paths import resolve_path

WebCacheModeLiteral = Literal["live", "record", "record_or_replay", "replay_only"]

ENV_WEB_CACHE_MODE = "DEER_FLOW_WEB_CACHE_MODE"
ENV_WEB_CACHE_SINGLEFLIGHT = "DEER_FLOW_WEB_CACHE_SINGLEFLIGHT"
ENV_WEB_CACHE_DB = "DEER_FLOW_WEB_CACHE_DB"
ENV_WEB_CACHE_TTL_SECONDS = "DEER_FLOW_WEB_CACHE_TTL_SECONDS"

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
    via ``config.yaml`` or ``DEER_FLOW_WEB_CACHE_*`` environment overrides.
    """

    mode: WebCacheModeLiteral = Field(
        default="live",
        description=(
            "Web tool replay cache mode: 'live' disables disk caching, 'record' always fetches and updates "
            "snapshots, 'record_or_replay' serves cached hits and records misses, and 'replay_only' enforces "
            "strict offline replay for deterministic A/B harness evaluation."
        ),
    )
    singleflight: bool = Field(
        default=False,
        description=("Coalesce identical concurrent in-flight web_search / web_fetch calls across parallel subagents so only one upstream provider request executes per key."),
    )
    db_path: str = Field(
        default="web_replay_cache.db",
        description=("SQLite database path for recorded web tool snapshots. Relative paths resolve under DEER_FLOW_HOME (default `.deer-flow`). Use ':memory:' for an ephemeral in-process store."),
    )
    ttl_seconds: float | None = Field(
        default=None,
        gt=0,
        description=("Optional expiration window (in seconds) for persisted snapshots. Leave null for frozen deterministic replay suites."),
    )

    @field_validator("mode", mode="before")
    @classmethod
    def _normalize_mode(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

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

    Environment overrides allow A/B evaluation harnesses (RFC #9534) to lock a
    shared replay snapshot database across control and treatment runs without
    mutating ``config.yaml``.
    """
    base = config if config is not None else WebCacheConfig()
    overrides: dict[str, object] = {}

    if (raw_mode := os.getenv(ENV_WEB_CACHE_MODE)) is not None and raw_mode.strip():
        overrides["mode"] = raw_mode.strip().lower()
    if (raw_sf := os.getenv(ENV_WEB_CACHE_SINGLEFLIGHT)) is not None and raw_sf.strip():
        overrides["singleflight"] = _parse_env_bool(raw_sf, ENV_WEB_CACHE_SINGLEFLIGHT)
    if (raw_db := os.getenv(ENV_WEB_CACHE_DB)) is not None and raw_db.strip():
        overrides["db_path"] = raw_db.strip()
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
