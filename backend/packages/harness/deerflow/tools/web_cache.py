"""Framework-agnostic web tool replay cache and sync/async singleflight coalescer.

Design goals (aligned with RFC #9534 and RFC #10115):
- Zero LangChain / LangGraph / third-party dependencies in this module.
- Supports both synchronous and asynchronous tool execution paths.
- Async SQLite reads/writes run off the event loop via ``run_file_io`` so the
  strict blocking-I/O gate stays green.
- Strips credentials and transport-only knobs before hashing or persisting so
  recorded SQLite replay snapshots are safe to share in CI A/B artifacts.
- Never caches exceptions or provider error payloads (429 / 401 / Error: ...).
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import copy
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from deerflow.utils.file_io import run_file_io

_ENVELOPE_MARKER = "__deerflow_web_cache_type__"
_ENVELOPE_CONTENT_AND_ARTIFACT = "content_and_artifact"

_KEY_SEGMENT_SPLIT_RE = re.compile(r"[^a-z0-9]+")

# Keys excluded from cache hashing and persisted metadata because they carry
# secrets or transport-only operational settings that must not fragment keys or
# leak into shared replay snapshots.
_EXACT_EXCLUDED_PARAM_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "api_token",
        "access_token",
        "auth_token",
        "authorization",
        "cookie",
        "cookies",
        "credentials",
        "headers",
        "password",
        "passwd",
        "private_key",
        "proxy",
        "proxy_url",
        "request_admission",
        "request_timeout",
        "retry_budget_seconds",
        "max_retries",
        "secret",
        "secret_key",
        "timeout",
        "token",
        "trust_env",
        "network_isolation_confirmed",
        "runtime",
        "config",
        "tool_call_id",
        "state",
        "store",
    }
)

_SENSITIVE_KEY_SEGMENTS = frozenset(
    {
        "apikey",
        "auth",
        "authorization",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "header",
        "headers",
        "passwd",
        "password",
        "proxy",
        "secret",
        "secrets",
        "token",
        "tokens",
    }
)


class WebCacheMode(StrEnum):
    """Persistence mode for :class:`WebToolReplayCache`."""

    LIVE = "live"
    RECORD = "record"
    RECORD_OR_REPLAY = "record_or_replay"
    REPLAY_ONLY = "replay_only"


class WebReplayCacheMissError(KeyError):
    """Raised in ``replay_only`` mode when no valid cached entry exists."""


def _is_excluded_param_key(key: str) -> bool:
    lower = key.strip().lower()
    if lower in _EXACT_EXCLUDED_PARAM_KEYS:
        return True
    if "api_key" in lower or "private_key" in lower:
        return True
    segments = [seg for seg in _KEY_SEGMENT_SPLIT_RE.split(lower) if seg]
    return any(seg in _SENSITIVE_KEY_SEGMENTS for seg in segments)


def _sanitize_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return sanitize_cache_params(value)
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_sanitize_value(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False, default=str))
    return str(value)


def sanitize_cache_params(params: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a JSON-safe copy of *params* with secrets and transport knobs stripped."""
    if not params:
        return {}
    cleaned: dict[str, Any] = {}
    for raw_key, value in params.items():
        key = str(raw_key)
        if _is_excluded_param_key(key):
            continue
        if value is None:
            continue
        cleaned[key] = _sanitize_value(value)
    return cleaned


def canonicalize_url(url: str) -> str:
    """Canonicalize an HTTP(S) URL without altering hostname identity (e.g. keeps ``www.``)."""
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
) -> str:
    """Compute a deterministic SHA-256 cache key for a web tool invocation."""
    normalized_tool = (tool_name or "").strip().lower()
    normalized_provider = (provider or "").strip()
    if normalized_tool == "web_fetch":
        normalized_primary = canonicalize_url(primary)
    else:
        normalized_primary = " ".join((primary or "").strip().lower().split())

    payload = {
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


@dataclass
class _SyncFlight:
    event: threading.Event = field(default_factory=threading.Event)
    value: Any = None
    error: BaseException | None = None


class WebToolReplayCache:
    """SQLite-backed deterministic replay cache with sync and async singleflight."""

    def __init__(
        self,
        db_path: str | Path = "web_replay_cache.db",
        mode: WebCacheMode | str = WebCacheMode.LIVE,
        *,
        singleflight: bool = False,
        ttl_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.db_path: str = str(db_path)
        self.mode: WebCacheMode = mode if isinstance(mode, WebCacheMode) else WebCacheMode(mode)
        self.singleflight: bool = bool(singleflight)
        self.ttl_seconds: float | None = ttl_seconds
        self._clock: Callable[[], float] = clock or time.time

        self._db_lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

        self._flight_lock = threading.Lock()
        self._sync_inflight: dict[str, _SyncFlight] = {}
        self._async_inflight: dict[tuple[int, str], asyncio.Future[Any]] = {}

        self._stats_lock = threading.Lock()
        self._stored_entries: int = 0
        self.hits: int = 0
        self.misses: int = 0
        self.coalesced: int = 0
        self.errors_skipped: int = 0
        self.expired: int = 0

    def _inc_stat(self, name: str) -> None:
        with self._stats_lock:
            setattr(self, name, getattr(self, name) + 1)

    def _ensure_db_locked(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=5.0)
        if self.db_path != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS web_replay_entries (
                cache_key TEXT PRIMARY KEY,
                tool_name TEXT NOT NULL,
                provider TEXT NOT NULL,
                primary_arg TEXT NOT NULL,
                params_json TEXT NOT NULL,
                response_json TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_web_replay_lookup ON web_replay_entries(tool_name, provider, primary_arg)")
        conn.commit()
        row = conn.execute("SELECT COUNT(*) FROM web_replay_entries").fetchone()
        with self._stats_lock:
            self._stored_entries = int(row[0]) if row is not None else 0
        self._conn = conn
        return conn

    def get_sync(
        self,
        tool_name: str,
        provider: str,
        primary: str,
        params: Mapping[str, Any] | None = None,
    ) -> tuple[bool, Any]:
        """Synchronously look up a cached entry, honoring ``ttl_seconds`` when set."""
        key = normalize_web_cache_key(tool_name, provider, primary, params)
        with self._db_lock:
            conn = self._ensure_db_locked()
            row = conn.execute(
                "SELECT response_json, created_at FROM web_replay_entries WHERE cache_key = ?",
                (key,),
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
    ) -> str:
        """Synchronously persist *response* with secret-redacted parameter metadata."""
        clean_params = sanitize_cache_params(params)
        key = normalize_web_cache_key(tool_name, provider, primary, clean_params)
        params_json = json.dumps(clean_params, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        response_json = _encode_result(response)
        now = float(self._clock())
        with self._db_lock:
            conn = self._ensure_db_locked()
            conn.execute(
                """
                INSERT OR REPLACE INTO web_replay_entries
                    (cache_key, tool_name, provider, primary_arg, params_json, response_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (key, tool_name.strip().lower(), provider.strip(), primary, params_json, response_json, now),
            )
            conn.commit()
            row = conn.execute("SELECT COUNT(*) FROM web_replay_entries").fetchone()
            with self._stats_lock:
                self._stored_entries = int(row[0]) if row is not None else 0
        return key

    def get_or_fetch_sync(
        self,
        tool_name: str,
        provider: str,
        primary: str,
        fetcher: Callable[[], Any],
        params: Mapping[str, Any] | None = None,
    ) -> tuple[Any, bool, bool]:
        """Execute *fetcher* with optional SQLite replay caching and thread-safe singleflight.

        Returns:
            ``(result, cache_hit, coalesced)``
        """
        if self.mode in (WebCacheMode.RECORD_OR_REPLAY, WebCacheMode.REPLAY_ONLY):
            found, cached = self.get_sync(tool_name, provider, primary, params)
            if found:
                self._inc_stat("hits")
                return copy.deepcopy(cached), True, False
            if self.mode == WebCacheMode.REPLAY_ONLY:
                self._inc_stat("misses")
                raise WebReplayCacheMissError(f"Web replay cache miss for tool={tool_name!r}, provider={provider!r}, primary={primary!r}")

        key = normalize_web_cache_key(tool_name, provider, primary, params)

        if not self.singleflight:
            self._inc_stat("misses")
            result = fetcher()
            self._persist_if_eligible_sync(tool_name, provider, primary, result, params)
            return copy.deepcopy(result), False, False

        with self._flight_lock:
            existing = self._sync_inflight.get(key)
            if existing is not None:
                is_owner = False
                flight = existing
            else:
                is_owner = True
                flight = _SyncFlight()
                self._sync_inflight[key] = flight

        if not is_owner:
            self._inc_stat("coalesced")
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            return copy.deepcopy(flight.value), False, True

        self._inc_stat("misses")
        try:
            result = fetcher()
            self._persist_if_eligible_sync(tool_name, provider, primary, result, params)
            flight.value = result
            return copy.deepcopy(result), False, False
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._flight_lock:
                if self._sync_inflight.get(key) is flight:
                    self._sync_inflight.pop(key, None)
            flight.event.set()

    async def get_or_fetch_async(
        self,
        tool_name: str,
        provider: str,
        primary: str,
        fetcher: Callable[[], Awaitable[Any]],
        params: Mapping[str, Any] | None = None,
    ) -> tuple[Any, bool, bool]:
        """Execute async *fetcher* with off-loop SQLite replay caching and asyncio singleflight.

        Returns:
            ``(result, cache_hit, coalesced)``
        """
        if self.mode in (WebCacheMode.RECORD_OR_REPLAY, WebCacheMode.REPLAY_ONLY):
            found, cached = await run_file_io(self.get_sync, tool_name, provider, primary, params)
            if found:
                self._inc_stat("hits")
                return copy.deepcopy(cached), True, False
            if self.mode == WebCacheMode.REPLAY_ONLY:
                self._inc_stat("misses")
                raise WebReplayCacheMissError(f"Web replay cache miss for tool={tool_name!r}, provider={provider!r}, primary={primary!r}")

        key = normalize_web_cache_key(tool_name, provider, primary, params)

        if not self.singleflight:
            self._inc_stat("misses")
            result = await fetcher()
            await self._persist_if_eligible_async(tool_name, provider, primary, result, params)
            return copy.deepcopy(result), False, False

        loop = asyncio.get_running_loop()
        flight_key = (id(loop), key)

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
            await self._persist_if_eligible_async(tool_name, provider, primary, result, params)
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
    ) -> None:
        if self.mode not in (WebCacheMode.RECORD, WebCacheMode.RECORD_OR_REPLAY):
            return
        if is_error_tool_result(result):
            self._inc_stat("errors_skipped")
            return
        self.put_sync(tool_name, provider, primary, result, params)

    async def _persist_if_eligible_async(
        self,
        tool_name: str,
        provider: str,
        primary: str,
        result: Any,
        params: Mapping[str, Any] | None,
    ) -> None:
        if self.mode not in (WebCacheMode.RECORD, WebCacheMode.RECORD_OR_REPLAY):
            return
        if is_error_tool_result(result):
            self._inc_stat("errors_skipped")
            return
        await run_file_io(self.put_sync, tool_name, provider, primary, result, params)

    def stats(self) -> dict[str, Any]:
        """Return cache and singleflight metrics without performing any disk or SQLite I/O."""
        with self._stats_lock:
            stored_entries = self._stored_entries
            hits = self.hits
            misses = self.misses
            coalesced = self.coalesced
            errors_skipped = self.errors_skipped
            expired = self.expired
        total = hits + misses + coalesced
        return {
            "mode": self.mode.value,
            "singleflight": self.singleflight,
            "db_path": self.db_path,
            "stored_entries": stored_entries,
            "hits": hits,
            "misses": misses,
            "coalesced": coalesced,
            "errors_skipped": errors_skipped,
            "expired": expired,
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
_SHARED_CACHES: dict[tuple[str, str, bool, float | None], WebToolReplayCache] = {}


def get_active_web_cache() -> WebToolReplayCache | None:
    """Return the context-scoped :class:`WebToolReplayCache`, if one is bound."""
    return _ACTIVE_WEB_CACHE.get()


@contextlib.contextmanager
def web_cache_context(cache: WebToolReplayCache) -> Iterator[WebToolReplayCache]:
    """Bind *cache* for the current async/thread execution context."""
    token = _ACTIVE_WEB_CACHE.set(cache)
    try:
        yield cache
    finally:
        _ACTIVE_WEB_CACHE.reset(token)


def get_shared_web_cache(
    *,
    db_path: str | Path,
    mode: WebCacheMode | str,
    singleflight: bool,
    ttl_seconds: float | None = None,
) -> WebToolReplayCache:
    """Return a process-shared cache instance for identical resolved settings."""
    normalized_mode = mode.value if isinstance(mode, WebCacheMode) else str(mode).strip().lower()
    key = (normalized_mode, str(db_path), bool(singleflight), ttl_seconds)
    with _SHARED_CACHES_LOCK:
        cache = _SHARED_CACHES.get(key)
        if cache is None:
            cache = WebToolReplayCache(
                db_path=db_path,
                mode=normalized_mode,
                singleflight=singleflight,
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
