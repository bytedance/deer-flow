"""Framework-agnostic web tool replay cache and sync/async singleflight coalescer.

Design goals (aligned with RFC #10190, #9534 / Candle, #6037, and #10115):
- Zero LangChain / LangGraph / ``app.*`` / third-party dependencies in this module.
- Explicit non-secret isolation namespace (``scope``) + process-ephemeral HMAC
  separation for credentials/proxies/auth headers; calls with unestablished
  scope or cross-credential conflicts bypass sharing (and fail closed in
  ``replay_only`` mode).
- Response-affecting non-secret headers (e.g. ``Accept-Language``) remain in
  the canonical key, while auth/secret headers bypass persistent caching so
  authenticated responses are never leaked across scopes or written to disk.
- Frozen snapshots carry a versioned ``web_replay_manifest`` table (including
  ``schema_version`` and ``payload_class``); ``replay_only`` opens SQLite in
  read-only URI mode and fails closed on missing files, missing entries,
  missing scopes, or schema version mismatches.
- Async SQLite operations run off the event loop via ``run_file_io`` and
  ``stats()`` / ``manifest()`` perform zero I/O, keeping the Blockbuster gate
  green.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import copy
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from deerflow.utils.file_io import run_file_io

__all__ = [
    "WEB_CACHE_FORMAT_ID",
    "WEB_CACHE_SCHEMA_VERSION",
    "WebCacheMode",
    "WebCachePayloadClass",
    "WebReplayCacheMissError",
    "WebReplaySchemaMismatchError",
    "WebToolReplayCache",
    "aweb_replay_session",
    "canonicalize_url",
    "get_active_web_cache",
    "get_shared_web_cache",
    "is_error_tool_result",
    "normalize_web_cache_key",
    "reset_shared_web_caches",
    "sanitize_cache_params",
    "web_cache_context",
    "web_replay_session",
]

WEB_CACHE_SCHEMA_VERSION = 1
WEB_CACHE_FORMAT_ID = "deerflow.web_replay_cache.v1"

_ENVELOPE_MARKER = "__deerflow_web_cache_type__"
_ENVELOPE_CONTENT_AND_ARTIFACT = "content_and_artifact"

# Ephemeral per-process key used solely for in-memory HMAC separation of
# credentials/auth/proxy material across concurrent calls. Never persisted.
_PROCESS_ISOLATION_KEY = os.urandom(32)

_KEY_SEGMENT_SPLIT_RE = re.compile(r"[^a-z0-9]+")

# Transport-only operational knobs and LangChain runtime internals that do not
# alter response semantics and need not fragment cache keys or isolation.
_TRANSPORT_ONLY_KEYS = frozenset(
    {
        "config",
        "max_retries",
        "network_isolation_confirmed",
        "request_admission",
        "request_timeout",
        "retry_budget_seconds",
        "runtime",
        "state",
        "store",
        "timeout",
        "tool_call_id",
        "trust_env",
    }
)

# Exact parameter keys that carry credentials, auth scopes, or egress routing
# that can change responses and must never be persisted to SQLite.
_CREDENTIAL_AND_AUTH_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "api_token",
        "apikey",
        "auth_token",
        "authorization",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "passwd",
        "password",
        "private_key",
        "proxy",
        "proxy_authorization",
        "proxy_url",
        "secret",
        "secret_key",
        "token",
    }
)

# Header/param key segments indicating per-request auth or secret material.
_SENSITIVE_KEY_SEGMENTS = frozenset(
    {
        "apikey",
        "auth",
        "authorization",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "passwd",
        "password",
        "proxy",
        "secret",
        "secrets",
        "token",
        "tokens",
    }
)

# Exact keys representing per-request authenticated headers / session cookies
# whose responses must never be persisted to shared replay tables.
_PER_REQUEST_AUTH_KEYS = frozenset(
    {
        "authorization",
        "cookie",
        "cookies",
        "proxy_authorization",
        "proxy-authorization",
    }
)


class WebCacheMode(StrEnum):
    """Persistence mode for :class:`WebToolReplayCache`."""

    LIVE = "live"
    RECORD = "record"
    RECORD_OR_REPLAY = "record_or_replay"
    REPLAY_ONLY = "replay_only"


class WebCachePayloadClass(StrEnum):
    """Security classification for recorded web tool snapshots."""

    RECORDED = "recorded"
    SANITIZED = "sanitized"
    SYNTHETIC = "synthetic"

    @property
    def is_ci_shareable(self) -> bool:
        """Only synthetic or explicitly sanitized fixtures may be shared as CI artifacts."""
        return self in (WebCachePayloadClass.SANITIZED, WebCachePayloadClass.SYNTHETIC)


class WebReplayCacheMissError(KeyError):
    """Raised in ``replay_only`` mode when replay fails closed (miss, missing DB/scope, or isolation conflict)."""


class WebReplaySchemaMismatchError(WebReplayCacheMissError):
    """Raised when an existing snapshot database's manifest or schema version is incompatible."""


def _is_sensitive_key(key: str) -> bool:
    lower = key.strip().lower()
    if lower in _CREDENTIAL_AND_AUTH_KEYS:
        return True
    if "api_key" in lower or "api-key" in lower or "private_key" in lower or "private-key" in lower:
        return True
    segments = [seg for seg in _KEY_SEGMENT_SPLIT_RE.split(lower) if seg]
    return any(seg in _SENSITIVE_KEY_SEGMENTS for seg in segments)


def _is_transport_only_key(key: str) -> bool:
    return key.strip().lower() in _TRANSPORT_ONLY_KEYS


def _is_per_request_auth_key(key: str) -> bool:
    lower = key.strip().lower()
    return lower in _PER_REQUEST_AUTH_KEYS


def _normalize_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _normalize_value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(
            (_normalize_value(item) for item in value),
            key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False, default=str),
        )
    return str(value)


def _partition_params(params: Mapping[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Split *params* into ``(sanitized_semantic_params, sensitive_material, has_per_request_auth)``.

    - Transport-only knobs (``timeout``, ``max_retries``, etc.) are discarded.
    - Non-secret response-affecting headers (e.g. ``Accept-Language``) are
      preserved in ``sanitized_semantic_params["headers"]`` (normalized by
      lowercased header name) so requests with different headers never collide.
    - Credentials, proxies, and auth/secret headers move into
      ``sensitive_material`` (never persisted to SQLite) and feed an ephemeral
      process-local HMAC so distinct credentials/headers never coalesce or share
      replay entries.
    - ``has_per_request_auth`` is True whenever ``Authorization`` / ``Cookie``
      or secret request headers are present so persistent caching fails closed.
    """
    if not params:
        return {}, {}, False

    sanitized: dict[str, Any] = {}
    sensitive: dict[str, Any] = {}
    has_per_request_auth = False

    for raw_key, value in params.items():
        key = str(raw_key)
        lower = key.strip().lower()
        if value is None or _is_transport_only_key(key):
            continue

        if lower == "headers" and isinstance(value, Mapping):
            safe_headers: dict[str, Any] = {}
            secret_headers: dict[str, Any] = {}
            for h_key, h_val in value.items():
                if h_val is None:
                    continue
                h_name = str(h_key).strip().lower()
                if _is_per_request_auth_key(h_name) or _is_sensitive_key(h_name):
                    secret_headers[h_name] = _normalize_value(h_val)
                    has_per_request_auth = True
                else:
                    safe_headers[h_name] = _normalize_value(h_val)
            if safe_headers:
                sanitized["headers"] = safe_headers
            if secret_headers:
                sensitive["headers"] = secret_headers
            continue

        if _is_per_request_auth_key(key):
            sensitive[lower] = _normalize_value(value)
            has_per_request_auth = True
            continue

        if _is_sensitive_key(key):
            sensitive[lower] = _normalize_value(value)
            continue

        if isinstance(value, Mapping):
            sub_safe, sub_sens, sub_auth = _partition_params(value)
            if sub_safe:
                sanitized[key] = sub_safe
            if sub_sens:
                sensitive[key] = sub_sens
            if sub_auth:
                has_per_request_auth = True
        else:
            sanitized[key] = _normalize_value(value)

    return sanitized, sensitive, has_per_request_auth


def sanitize_cache_params(params: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a JSON-safe copy of *params* with secrets and transport knobs stripped.

    Non-secret response-affecting headers (such as ``Accept-Language``) are
    retained so callers with different response-shaping headers remain isolated.
    """
    sanitized, _sensitive, _has_auth = _partition_params(params)
    return sanitized


def _ephemeral_sensitive_hmac(sensitive: Mapping[str, Any]) -> str:
    """Compute a non-persisted process-local HMAC over credential/auth/proxy inputs."""
    if not sensitive:
        return ""
    encoded = json.dumps(sensitive, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hmac.new(_PROCESS_ISOLATION_KEY, encoded, hashlib.sha256).hexdigest()


def _normalize_scope_value(scope: str | None) -> str | None:
    if scope is None:
        return None
    stripped = scope.strip()
    return stripped or None


def canonicalize_url(url: str) -> str:
    """Canonicalize an HTTP(S) URL without altering hostname identity (preserves ``www.``)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        return raw

    hostname = parts.hostname.lower()
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        port = parts.port
    except ValueError:
        return raw
    default_port = 80 if scheme == "http" else 443
    netloc = hostname if (port is None or port == default_port) else f"{hostname}:{port}"

    path = parts.path or ""
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    elif path == "/":
        path = ""

    query = ""
    if parts.query:
        query_pairs = sorted(parse_qsl(parts.query, keep_blank_values=True))
        query = urlencode(query_pairs, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


def normalize_web_cache_key(
    tool_name: str,
    provider: str,
    primary: str,
    params: Mapping[str, Any] | None = None,
    *,
    scope: str = "default",
) -> str:
    """Compute a deterministic SHA-256 cache key scoped by schema version and isolation namespace."""
    normalized_scope = _normalize_scope_value(scope)
    if normalized_scope is None:
        raise ValueError("A non-empty isolation scope is required to build a web cache key")
    normalized_tool = (tool_name or "").strip().lower()
    normalized_provider = (provider or "").strip()
    if normalized_tool == "web_fetch":
        normalized_primary = canonicalize_url(primary)
    else:
        normalized_primary = " ".join((primary or "").strip().lower().split())

    payload = {
        "schema_version": WEB_CACHE_SCHEMA_VERSION,
        "scope": normalized_scope,
        "tool": normalized_tool,
        "provider": normalized_provider,
        "primary": normalized_primary,
        "params": sanitize_cache_params(params),
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def is_error_tool_result(result: Any) -> bool:
    """Return True if *result* represents an upstream tool failure that must not be cached.

    Covers DeerFlow community provider conventions:
    - ``(content, artifact)`` tuples with ``artifact["deerflow_http_response"]["status_code"] >= 400``
      (e.g. Jina Reader HTTP failures)
    - Plain error strings prefixed with ``"Error:"`` (Tavily, Firecrawl, Crawl4AI, Jina)
    - JSON-encoded dicts or plain mappings with a truthy ``"error"`` field (DuckDuckGo, Tavily)
    """
    if isinstance(result, tuple) and len(result) == 2:
        content, artifact = result
        if isinstance(artifact, Mapping):
            http_resp = artifact.get("deerflow_http_response")
            if isinstance(http_resp, Mapping):
                status = http_resp.get("status_code")
                if isinstance(status, int) and not isinstance(status, bool) and status >= 400:
                    return True
        return is_error_tool_result(content)

    if isinstance(result, str):
        stripped = result.lstrip()
        if stripped.startswith("Error:"):
            return True
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return False
            return isinstance(parsed, dict) and bool(parsed.get("error"))
        return False

    if isinstance(result, Mapping):
        return bool(result.get("error"))

    return False


def _encode_result(result: Any) -> str:
    if isinstance(result, tuple) and len(result) == 2:
        envelope = {
            _ENVELOPE_MARKER: _ENVELOPE_CONTENT_AND_ARTIFACT,
            "content": result[0],
            "artifact": result[1],
        }
        return json.dumps(envelope, ensure_ascii=False)
    return json.dumps(result, ensure_ascii=False)


def _decode_result(raw_json: str) -> Any:
    decoded = json.loads(raw_json)
    if isinstance(decoded, dict) and decoded.get(_ENVELOPE_MARKER) == _ENVELOPE_CONTENT_AND_ARTIFACT:
        return (decoded.get("content"), decoded.get("artifact"))
    return decoded


def _sqlite_ro_uri(path: str) -> str:
    resolved = Path(path).resolve()
    return f"file:{quote(resolved.as_posix(), safe='/:')}?mode=ro"


@dataclass
class _SyncFlight:
    event: threading.Event = field(default_factory=threading.Event)
    value: Any = None
    error: BaseException | None = None


class WebToolReplayCache:
    """SQLite-backed deterministic replay cache with sync and async singleflight.

    Every lookup, persistence write, and singleflight merge requires an
    explicit non-secret ``scope`` (either passed per call or configured as
    ``default_scope``). When no scope can be established, or when two callers in
    the same scope present differing credential material, or when per-request
    auth headers (``Authorization`` / ``Cookie``) are present, the cache fails
    closed: live/record modes bypass sharing completely and ``replay_only``
    raises :class:`WebReplayCacheMissError` without issuing a live request.
    """

    def __init__(
        self,
        db_path: str | Path = "web_replay_cache.db",
        mode: WebCacheMode | str = WebCacheMode.LIVE,
        *,
        singleflight: bool = False,
        scope: str | None = None,
        payload_class: WebCachePayloadClass | str = WebCachePayloadClass.RECORDED,
        experiment_id: str | None = None,
        ttl_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.db_path: str = str(db_path)
        self.mode: WebCacheMode = mode if isinstance(mode, WebCacheMode) else WebCacheMode(mode)
        self.singleflight: bool = bool(singleflight)
        self.default_scope: str | None = _normalize_scope_value(scope)
        self.payload_class: WebCachePayloadClass = payload_class if isinstance(payload_class, WebCachePayloadClass) else WebCachePayloadClass(payload_class)
        self.experiment_id: str | None = experiment_id.strip() if isinstance(experiment_id, str) and experiment_id.strip() else None
        self.ttl_seconds: float | None = ttl_seconds
        self._clock: Callable[[], float] = clock or time.time

        self._db_lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._manifest_snapshot: dict[str, Any] = {
            "schema_version": WEB_CACHE_SCHEMA_VERSION,
            "format_id": WEB_CACHE_FORMAT_ID,
            "payload_class": self.payload_class.value,
            "is_ci_shareable": self.payload_class.is_ci_shareable,
            "experiment_id": self.experiment_id,
            "created_at": None,
        }

        self._flight_lock = threading.Lock()
        self._sync_inflight: dict[tuple[str, str], _SyncFlight] = {}
        self._async_inflight: dict[tuple[int, str, str], asyncio.Future[Any]] = {}
        # Tracks the process-local ephemeral HMAC of credential material bound
        # to each (scope, provider) so two different API keys/proxies sharing a
        # scope label can never cross-contaminate replay entries.
        self._scope_credential_hmacs: dict[tuple[str, str], str] = {}

        self._stats_lock = threading.Lock()
        self._stored_entries: int = 0
        self.hits: int = 0
        self.misses: int = 0
        self.coalesced: int = 0
        self.errors_skipped: int = 0
        self.expired: int = 0
        self.bypassed_isolation: int = 0

    def _inc_stat(self, name: str) -> None:
        with self._stats_lock:
            setattr(self, name, getattr(self, name) + 1)

    def _resolve_scope(self, scope: str | None) -> str | None:
        return _normalize_scope_value(scope) or self.default_scope

    def _check_scope_credential_binding(self, scope: str, provider: str, sensitive_hmac: str) -> bool:
        """Return True if *sensitive_hmac* matches (or establishes) the binding for ``(scope, provider)``.

        Two calls carrying different credentials/proxies under the same scope
        label must never share a replay entry.
        """
        binding_key = (scope, provider.strip())
        with self._flight_lock:
            existing = self._scope_credential_hmacs.get(binding_key)
            if existing is None:
                self._scope_credential_hmacs[binding_key] = sensitive_hmac
                return True
            return hmac.compare_digest(existing, sensitive_hmac)

    def _read_and_validate_manifest_locked(self, conn: sqlite3.Connection) -> dict[str, Any] | None:
        table_exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'web_replay_manifest'").fetchone()
        if table_exists is None:
            entries_exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'web_replay_entries'").fetchone()
            if entries_exists is not None:
                raise WebReplaySchemaMismatchError(f"Existing web replay snapshot is missing the web_replay_manifest table (expected {WEB_CACHE_FORMAT_ID}, schema_version={WEB_CACHE_SCHEMA_VERSION})")
            return None

        row = conn.execute("SELECT schema_version, format_id, payload_class, experiment_id, created_at FROM web_replay_manifest WHERE id = 1").fetchone()
        if row is None:
            raise WebReplaySchemaMismatchError("Existing web replay snapshot has an empty web_replay_manifest table")

        schema_version, format_id, payload_class, experiment_id, created_at = row
        if int(schema_version) != WEB_CACHE_SCHEMA_VERSION or format_id != WEB_CACHE_FORMAT_ID:
            raise WebReplaySchemaMismatchError(f"Incompatible web replay snapshot schema: found format={format_id!r} version={schema_version!r}, expected format={WEB_CACHE_FORMAT_ID!r} version={WEB_CACHE_SCHEMA_VERSION}")
        resolved_class = WebCachePayloadClass(payload_class) if payload_class in {c.value for c in WebCachePayloadClass} else WebCachePayloadClass.RECORDED
        return {
            "schema_version": int(schema_version),
            "format_id": str(format_id),
            "payload_class": resolved_class.value,
            "is_ci_shareable": resolved_class.is_ci_shareable,
            "experiment_id": experiment_id,
            "created_at": float(created_at),
        }

    def _ensure_db_locked(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn

        if self.mode == WebCacheMode.REPLAY_ONLY:
            if self.db_path == ":memory:":
                raise WebReplayCacheMissError("Cannot open an unpopulated ':memory:' database in replay_only mode")
            path_obj = Path(self.db_path)
            if not path_obj.is_file():
                raise WebReplayCacheMissError(f"Frozen web replay snapshot not found at {self.db_path!r}")
            conn = sqlite3.connect(_sqlite_ro_uri(self.db_path), uri=True, check_same_thread=False, timeout=5.0)
            try:
                manifest = self._read_and_validate_manifest_locked(conn)
                if manifest is None:
                    raise WebReplaySchemaMismatchError(f"Snapshot {self.db_path!r} contains no web_replay_manifest")
                entries_exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'web_replay_entries'").fetchone()
                if entries_exists is None:
                    raise WebReplaySchemaMismatchError(f"Snapshot {self.db_path!r} contains no web_replay_entries table")
                row = conn.execute("SELECT COUNT(*) FROM web_replay_entries").fetchone()
            except Exception:
                conn.close()
                raise
            with self._stats_lock:
                self._manifest_snapshot = manifest
                self._stored_entries = int(row[0]) if row is not None else 0
            self._conn = conn
            return conn

        existed_before = self.db_path != ":memory:" and os.path.exists(self.db_path)
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=5.0)
        try:
            if self.db_path != ":memory:":
                if not existed_before and os.name == "posix":
                    try:
                        os.chmod(self.db_path, 0o600)
                    except OSError:
                        pass
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")

            existing_manifest = self._read_and_validate_manifest_locked(conn)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS web_replay_manifest (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    schema_version INTEGER NOT NULL,
                    format_id TEXT NOT NULL,
                    payload_class TEXT NOT NULL,
                    experiment_id TEXT,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS web_replay_entries (
                    cache_key TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    primary_arg TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_web_replay_lookup ON web_replay_entries(scope, tool_name, provider, primary_arg)")
            if existing_manifest is None:
                now = float(self._clock())
                conn.execute(
                    """
                    INSERT INTO web_replay_manifest (id, schema_version, format_id, payload_class, experiment_id, created_at)
                    VALUES (1, ?, ?, ?, ?, ?)
                    """,
                    (
                        WEB_CACHE_SCHEMA_VERSION,
                        WEB_CACHE_FORMAT_ID,
                        self.payload_class.value,
                        self.experiment_id,
                        now,
                    ),
                )
                existing_manifest = {
                    "schema_version": WEB_CACHE_SCHEMA_VERSION,
                    "format_id": WEB_CACHE_FORMAT_ID,
                    "payload_class": self.payload_class.value,
                    "is_ci_shareable": self.payload_class.is_ci_shareable,
                    "experiment_id": self.experiment_id,
                    "created_at": now,
                }
            conn.commit()
            row = conn.execute("SELECT COUNT(*) FROM web_replay_entries").fetchone()
        except Exception:
            conn.close()
            raise

        with self._stats_lock:
            self._manifest_snapshot = existing_manifest
            self._stored_entries = int(row[0]) if row is not None else 0
        self._conn = conn
        return conn

    def get_sync(
        self,
        tool_name: str,
        provider: str,
        primary: str,
        params: Mapping[str, Any] | None = None,
        *,
        scope: str | None = None,
    ) -> tuple[bool, Any]:
        """Synchronously look up a scoped cached entry, honoring ``ttl_seconds`` when set."""
        effective_scope = self._resolve_scope(scope)
        if effective_scope is None:
            if self.mode == WebCacheMode.REPLAY_ONLY:
                raise WebReplayCacheMissError("Cannot replay web tool call without an explicit isolation scope")
            return False, None
        key = normalize_web_cache_key(tool_name, provider, primary, params, scope=effective_scope)
        with self._db_lock:
            conn = self._ensure_db_locked()
            row = conn.execute(
                "SELECT response_json, created_at FROM web_replay_entries WHERE cache_key = ? AND scope = ?",
                (key, effective_scope),
            ).fetchone()
            if row is None:
                return False, None
            response_json, created_at = row
            if self.ttl_seconds is not None and (self._clock() - float(created_at)) > self.ttl_seconds:
                self._inc_stat("expired")
                return False, None
        return True, _decode_result(response_json)

    def put_sync(
        self,
        tool_name: str,
        provider: str,
        primary: str,
        response: Any,
        params: Mapping[str, Any] | None = None,
        *,
        scope: str | None = None,
    ) -> str:
        """Synchronously persist *response* under an explicit isolation *scope* with secrets redacted."""
        if self.mode == WebCacheMode.REPLAY_ONLY:
            raise RuntimeError("Cannot write to a frozen web replay snapshot in replay_only mode")
        effective_scope = self._resolve_scope(scope)
        if effective_scope is None:
            raise ValueError("Cannot persist a web replay entry without an explicit isolation scope")
        clean_params = sanitize_cache_params(params)
        key = normalize_web_cache_key(tool_name, provider, primary, clean_params, scope=effective_scope)
        params_json = json.dumps(clean_params, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        response_json = _encode_result(response)
        now = float(self._clock())
        with self._db_lock:
            conn = self._ensure_db_locked()
            conn.execute(
                """
                INSERT OR REPLACE INTO web_replay_entries
                    (cache_key, scope, tool_name, provider, primary_arg, params_json, response_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (key, effective_scope, tool_name.strip().lower(), provider.strip(), primary, params_json, response_json, now),
            )
            conn.commit()
            row = conn.execute("SELECT COUNT(*) FROM web_replay_entries").fetchone()
            with self._stats_lock:
                self._stored_entries = int(row[0]) if row is not None else 0
        return key

    def purge_expired_sync(self) -> int:
        """Delete expired entries from SQLite when ``ttl_seconds`` is configured."""
        if self.ttl_seconds is None or self.mode in (WebCacheMode.LIVE, WebCacheMode.REPLAY_ONLY):
            return 0
        cutoff = float(self._clock()) - self.ttl_seconds
        with self._db_lock:
            conn = self._ensure_db_locked()
            cursor = conn.execute("DELETE FROM web_replay_entries WHERE created_at < ?", (cutoff,))
            deleted = int(cursor.rowcount or 0)
            conn.commit()
            row = conn.execute("SELECT COUNT(*) FROM web_replay_entries").fetchone()
            with self._stats_lock:
                self._stored_entries = int(row[0]) if row is not None else 0
        return deleted

    async def apurge_expired(self) -> int:
        """Off-loop async wrapper for :meth:`purge_expired_sync`."""
        return await run_file_io(self.purge_expired_sync)

    def _prepare_isolation(
        self,
        tool_name: str,
        provider: str,
        primary: str,
        params: Mapping[str, Any] | None,
        scope: str | None,
    ) -> tuple[str | None, str, str, bool]:
        """Validate scope and credential/header isolation before cache/singleflight access.

        Returns ``(effective_scope, cache_key, sensitive_hmac, persist_allowed)``.
        When ``effective_scope`` is None, callers must bypass sharing (or fail
        closed in ``replay_only``).
        """
        effective_scope = self._resolve_scope(scope)
        clean_params, sensitive, has_per_request_auth = _partition_params(params)
        sensitive_hmac = _ephemeral_sensitive_hmac(sensitive)

        if effective_scope is None:
            self._inc_stat("bypassed_isolation")
            if self.mode == WebCacheMode.REPLAY_ONLY:
                raise WebReplayCacheMissError(f"Web replay failed closed: no explicit isolation scope for tool={tool_name!r}, provider={provider!r}")
            return None, "", sensitive_hmac, False

        if has_per_request_auth:
            self._inc_stat("bypassed_isolation")
            if self.mode == WebCacheMode.REPLAY_ONLY:
                raise WebReplayCacheMissError(f"Web replay failed closed: per-request auth headers/cookies cannot share replay entries (tool={tool_name!r})")
            return None, "", sensitive_hmac, False

        if not self._check_scope_credential_binding(effective_scope, provider, sensitive_hmac):
            self._inc_stat("bypassed_isolation")
            if self.mode == WebCacheMode.REPLAY_ONLY:
                raise WebReplayCacheMissError(f"Web replay failed closed: differing credentials detected inside scope={effective_scope!r} for provider={provider!r}")
            return None, "", sensitive_hmac, False

        cache_key = normalize_web_cache_key(tool_name, provider, primary, clean_params, scope=effective_scope)
        return effective_scope, cache_key, sensitive_hmac, True

    def get_or_fetch_sync(
        self,
        tool_name: str,
        provider: str,
        primary: str,
        fetcher: Callable[[], Any],
        params: Mapping[str, Any] | None = None,
        *,
        scope: str | None = None,
    ) -> tuple[Any, bool, bool]:
        """Execute *fetcher* with scoped SQLite replay caching and thread-safe singleflight.

        Returns:
            ``(result, cache_hit, coalesced)``
        """
        effective_scope, key, sensitive_hmac, persist_allowed = self._prepare_isolation(tool_name, provider, primary, params, scope)
        if effective_scope is None:
            self._inc_stat("misses")
            return copy.deepcopy(fetcher()), False, False

        if self.mode in (WebCacheMode.RECORD_OR_REPLAY, WebCacheMode.REPLAY_ONLY):
            found, cached = self.get_sync(tool_name, provider, primary, params, scope=effective_scope)
            if found:
                self._inc_stat("hits")
                return copy.deepcopy(cached), True, False
            if self.mode == WebCacheMode.REPLAY_ONLY:
                self._inc_stat("misses")
                raise WebReplayCacheMissError(f"Web replay cache miss for scope={effective_scope!r}, tool={tool_name!r}, provider={provider!r}, primary={primary!r}")

        if not self.singleflight:
            self._inc_stat("misses")
            result = fetcher()
            if persist_allowed:
                self._persist_if_eligible_sync(tool_name, provider, primary, result, params, scope=effective_scope)
            return copy.deepcopy(result), False, False

        flight_key = (key, sensitive_hmac)
        with self._flight_lock:
            existing = self._sync_inflight.get(flight_key)
            if existing is not None:
                is_owner = False
                flight = existing
            else:
                is_owner = True
                flight = _SyncFlight()
                self._sync_inflight[flight_key] = flight

        if not is_owner:
            self._inc_stat("coalesced")
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            return copy.deepcopy(flight.value), False, True

        self._inc_stat("misses")
        try:
            result = fetcher()
            if persist_allowed:
                self._persist_if_eligible_sync(tool_name, provider, primary, result, params, scope=effective_scope)
            flight.value = result
            return copy.deepcopy(result), False, False
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._flight_lock:
                if self._sync_inflight.get(flight_key) is flight:
                    self._sync_inflight.pop(flight_key, None)
            flight.event.set()

    async def get_or_fetch_async(
        self,
        tool_name: str,
        provider: str,
        primary: str,
        fetcher: Callable[[], Awaitable[Any]],
        params: Mapping[str, Any] | None = None,
        *,
        scope: str | None = None,
    ) -> tuple[Any, bool, bool]:
        """Execute async *fetcher* with off-loop SQLite replay caching and asyncio singleflight.

        Returns:
            ``(result, cache_hit, coalesced)``
        """
        effective_scope, key, sensitive_hmac, persist_allowed = self._prepare_isolation(tool_name, provider, primary, params, scope)
        if effective_scope is None:
            self._inc_stat("misses")
            return copy.deepcopy(await fetcher()), False, False

        if self.mode in (WebCacheMode.RECORD_OR_REPLAY, WebCacheMode.REPLAY_ONLY):
            found, cached = await run_file_io(self.get_sync, tool_name, provider, primary, params, scope=effective_scope)
            if found:
                self._inc_stat("hits")
                return copy.deepcopy(cached), True, False
            if self.mode == WebCacheMode.REPLAY_ONLY:
                self._inc_stat("misses")
                raise WebReplayCacheMissError(f"Web replay cache miss for scope={effective_scope!r}, tool={tool_name!r}, provider={provider!r}, primary={primary!r}")

        if not self.singleflight:
            self._inc_stat("misses")
            result = await fetcher()
            if persist_allowed:
                await self._persist_if_eligible_async(tool_name, provider, primary, result, params, scope=effective_scope)
            return copy.deepcopy(result), False, False

        loop = asyncio.get_running_loop()
        flight_key = (id(loop), key, sensitive_hmac)

        with self._flight_lock:
            existing = self._async_inflight.get(flight_key)
            if existing is not None:
                is_owner = False
                fut = existing
            else:
                is_owner = True
                fut = loop.create_future()
                self._async_inflight[flight_key] = fut

        if not is_owner:
            self._inc_stat("coalesced")
            res = await asyncio.shield(fut)
            return copy.deepcopy(res), False, True

        self._inc_stat("misses")
        try:
            result = await fetcher()
            if persist_allowed:
                await self._persist_if_eligible_async(tool_name, provider, primary, result, params, scope=effective_scope)
            if not fut.done():
                fut.set_result(result)
            return copy.deepcopy(result), False, False
        except asyncio.CancelledError:
            if not fut.done():
                # Release coalesced sibling tasks with TimeoutError rather than
                # propagating the owner's cancellation into unrelated workers.
                fut.set_exception(TimeoutError("Shared web tool fetch was cancelled by the initiating task"))
                fut.exception()
            raise
        except Exception as exc:
            if not fut.done():
                fut.set_exception(exc)
                fut.exception()
            raise
        finally:
            with self._flight_lock:
                if self._async_inflight.get(flight_key) is fut:
                    self._async_inflight.pop(flight_key, None)

    def _persist_if_eligible_sync(
        self,
        tool_name: str,
        provider: str,
        primary: str,
        result: Any,
        params: Mapping[str, Any] | None,
        *,
        scope: str,
    ) -> None:
        if self.mode not in (WebCacheMode.RECORD, WebCacheMode.RECORD_OR_REPLAY):
            return
        if is_error_tool_result(result):
            self._inc_stat("errors_skipped")
            return
        self.put_sync(tool_name, provider, primary, result, params, scope=scope)

    async def _persist_if_eligible_async(
        self,
        tool_name: str,
        provider: str,
        primary: str,
        result: Any,
        params: Mapping[str, Any] | None,
        *,
        scope: str,
    ) -> None:
        if self.mode not in (WebCacheMode.RECORD, WebCacheMode.RECORD_OR_REPLAY):
            return
        if is_error_tool_result(result):
            self._inc_stat("errors_skipped")
            return
        await run_file_io(self.put_sync, tool_name, provider, primary, result, params, scope=scope)

    def manifest(self) -> dict[str, Any]:
        """Return the in-memory snapshot manifest without performing disk or SQLite I/O."""
        with self._stats_lock:
            return dict(self._manifest_snapshot)

    def stats(self) -> dict[str, Any]:
        """Return cache and singleflight metrics without performing disk or SQLite I/O."""
        with self._stats_lock:
            stored_entries = self._stored_entries
            hits = self.hits
            misses = self.misses
            coalesced = self.coalesced
            errors_skipped = self.errors_skipped
            expired = self.expired
            bypassed_isolation = self.bypassed_isolation
        total = hits + misses + coalesced
        return {
            "mode": self.mode.value,
            "singleflight": self.singleflight,
            "scope": self.default_scope,
            "payload_class": self.payload_class.value,
            "db_path": self.db_path,
            "stored_entries": stored_entries,
            "hits": hits,
            "misses": misses,
            "coalesced": coalesced,
            "errors_skipped": errors_skipped,
            "expired": expired,
            "bypassed_isolation": bypassed_isolation,
            "hit_or_coalesce_rate": round((hits + coalesced) / total, 4) if total else 0.0,
        }

    def close(self) -> None:
        """Close the SQLite connection if opened."""
        with self._db_lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    async def aclose(self) -> None:
        """Close the SQLite connection off the event loop."""
        await run_file_io(self.close)


_ACTIVE_WEB_CACHE: contextvars.ContextVar[WebToolReplayCache | None] = contextvars.ContextVar(
    "deerflow_active_web_cache",
    default=None,
)

_SHARED_CACHES_LOCK = threading.Lock()
_SHARED_CACHES: dict[tuple[str, str, bool, str | None, str, float | None], WebToolReplayCache] = {}


def get_active_web_cache() -> WebToolReplayCache | None:
    """Return the context-scoped :class:`WebToolReplayCache`, if one is bound."""
    return _ACTIVE_WEB_CACHE.get()


@contextlib.contextmanager
def web_cache_context(cache: WebToolReplayCache) -> Iterator[WebToolReplayCache]:
    """Bind an existing *cache* for the current async/thread execution context."""
    token = _ACTIVE_WEB_CACHE.set(cache)
    try:
        yield cache
    finally:
        _ACTIVE_WEB_CACHE.reset(token)


@contextlib.contextmanager
def web_replay_session(
    *,
    db_path: str | Path,
    mode: WebCacheMode | str = WebCacheMode.REPLAY_ONLY,
    scope: str,
    singleflight: bool = False,
    payload_class: WebCachePayloadClass | str = WebCachePayloadClass.RECORDED,
    experiment_id: str | None = None,
    ttl_seconds: float | None = None,
    clock: Callable[[], float] | None = None,
) -> Iterator[WebToolReplayCache]:
    """Bind an isolated per-experiment web replay session without mutating global config.

    Intended for deterministic evaluation harnesses (such as Candle) that enter
    the context before assembling tools via ``get_available_tools()`` and want
    each experiment to pin its own snapshot database and isolation scope.
    """
    cache = WebToolReplayCache(
        db_path=db_path,
        mode=mode,
        singleflight=singleflight,
        scope=scope,
        payload_class=payload_class,
        experiment_id=experiment_id,
        ttl_seconds=ttl_seconds,
        clock=clock,
    )
    token = _ACTIVE_WEB_CACHE.set(cache)
    try:
        yield cache
    finally:
        _ACTIVE_WEB_CACHE.reset(token)
        cache.close()


@contextlib.asynccontextmanager
async def aweb_replay_session(
    *,
    db_path: str | Path,
    mode: WebCacheMode | str = WebCacheMode.REPLAY_ONLY,
    scope: str,
    singleflight: bool = False,
    payload_class: WebCachePayloadClass | str = WebCachePayloadClass.RECORDED,
    experiment_id: str | None = None,
    ttl_seconds: float | None = None,
    clock: Callable[[], float] | None = None,
) -> AsyncIterator[WebToolReplayCache]:
    """Async counterpart to :func:`web_replay_session` that closes SQLite off-loop."""
    cache = WebToolReplayCache(
        db_path=db_path,
        mode=mode,
        singleflight=singleflight,
        scope=scope,
        payload_class=payload_class,
        experiment_id=experiment_id,
        ttl_seconds=ttl_seconds,
        clock=clock,
    )
    token = _ACTIVE_WEB_CACHE.set(cache)
    try:
        yield cache
    finally:
        _ACTIVE_WEB_CACHE.reset(token)
        await cache.aclose()


def get_shared_web_cache(
    *,
    db_path: str | Path,
    mode: WebCacheMode | str,
    singleflight: bool,
    scope: str | None = None,
    payload_class: WebCachePayloadClass | str = WebCachePayloadClass.RECORDED,
    ttl_seconds: float | None = None,
) -> WebToolReplayCache:
    """Return a process-shared cache instance for identical resolved settings."""
    normalized_mode = mode.value if isinstance(mode, WebCacheMode) else str(mode).strip().lower()
    normalized_class = payload_class.value if isinstance(payload_class, WebCachePayloadClass) else str(payload_class).strip().lower()
    normalized_scope = _normalize_scope_value(scope)
    key = (normalized_mode, str(db_path), bool(singleflight), normalized_scope, normalized_class, ttl_seconds)
    with _SHARED_CACHES_LOCK:
        cache = _SHARED_CACHES.get(key)
        if cache is None:
            cache = WebToolReplayCache(
                db_path=db_path,
                mode=normalized_mode,
                singleflight=singleflight,
                scope=normalized_scope,
                payload_class=normalized_class,
                ttl_seconds=ttl_seconds,
            )
            _SHARED_CACHES[key] = cache
        return cache


def reset_shared_web_caches() -> None:
    """Close and clear all process-shared web caches (for teardown and tests)."""
    with _SHARED_CACHES_LOCK:
        caches = list(_SHARED_CACHES.values())
        _SHARED_CACHES.clear()
    for cache in caches:
        try:
            cache.close()
        except Exception:
            pass


atexit.register(reset_shared_web_caches)
