"""Tests for framework-agnostic web tool singleflight and deterministic SQLite replay cache."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import sqlite3
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from deerflow.config.app_config import AppConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.config.tool_config import ToolConfig
from deerflow.config.web_cache_config import (
    ENV_WEB_CACHE_DB,
    ENV_WEB_CACHE_MODE,
    ENV_WEB_CACHE_PAYLOAD_CLASS,
    ENV_WEB_CACHE_SCOPE,
    ENV_WEB_CACHE_SINGLEFLIGHT,
    ENV_WEB_CACHE_TTL_SECONDS,
    WebCacheConfig,
    resolve_effective_web_cache_config,
)
from deerflow.runtime.user_context import reset_current_user, set_current_user
from deerflow.tools.tool_provenance import resolve_tool_provenance
from deerflow.tools.tools import get_available_tools
from deerflow.tools.web_cache import (
    WEB_CACHE_FORMAT_ID,
    WEB_CACHE_SCHEMA_VERSION,
    WebCacheMode,
    WebCachePayloadClass,
    WebReplayCacheMissError,
    WebReplaySchemaMismatchError,
    WebToolReplayCache,
    aweb_replay_session,
    canonicalize_url,
    is_error_tool_result,
    normalize_web_cache_key,
    reset_shared_web_caches,
    sanitize_cache_params,
    web_replay_session,
)


@pytest.fixture(autouse=True)
def _cleanup_shared_web_caches():
    reset_shared_web_caches()
    yield
    reset_shared_web_caches()


def test_web_cache_module_is_framework_agnostic() -> None:
    """Core web_cache module must not import LangChain, LangGraph, or app layers (RFC #10115)."""
    module_path = Path(__file__).resolve().parents[1] / "packages" / "harness" / "deerflow" / "tools" / "web_cache.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))

    banned = ("langchain", "langgraph", "app")
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in banned:
                    violations.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            if root in banned:
                violations.append(f"line {node.lineno}: from {node.module} import ...")

    assert not violations, "deerflow.tools.web_cache must remain framework-agnostic:\n" + "\n".join(violations)


def test_web_cache_config_defaults_and_guards() -> None:
    default_cfg = WebCacheConfig()
    assert default_cfg.mode == "live"
    assert default_cfg.singleflight is False
    assert default_cfg.scope is None
    assert default_cfg.payload_class == "recorded"
    assert default_cfg.db_path == "web_replay_cache.db"
    assert default_cfg.ttl_seconds is None
    assert default_cfg.is_active is False

    parsed = WebCacheConfig(
        mode=" RECORD_OR_REPLAY ",
        singleflight=True,
        scope="  candle-exp-01 ",
        payload_class=" SANITIZED ",
        ttl_seconds="300",
    )
    assert parsed.mode == "record_or_replay"
    assert parsed.scope == "candle-exp-01"
    assert parsed.payload_class == "sanitized"
    assert parsed.ttl_seconds == 300.0
    assert parsed.is_active is True
    assert WebCacheConfig(ttl_seconds="null").ttl_seconds is None
    assert WebCacheConfig(scope="   ").scope is None

    for bad_ttl in (True, False, 0, -1, -0.5, float("inf"), float("-inf"), float("nan")):
        with pytest.raises(ValidationError):
            WebCacheConfig(ttl_seconds=bad_ttl)

    with pytest.raises(ValidationError):
        WebCacheConfig(db_path="   ")
    with pytest.raises(ValidationError):
        WebCacheConfig(scope="bad\nscope")
    with pytest.raises(ValidationError):
        WebCacheConfig(scope="x" * 129)


def test_resolve_effective_web_cache_config_honors_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db_file = tmp_path / "ab_snapshot.db"
    monkeypatch.setenv(ENV_WEB_CACHE_MODE, "replay_only")
    monkeypatch.setenv(ENV_WEB_CACHE_SINGLEFLIGHT, "true")
    monkeypatch.setenv(ENV_WEB_CACHE_SCOPE, "candle-run-42")
    monkeypatch.setenv(ENV_WEB_CACHE_PAYLOAD_CLASS, "synthetic")
    monkeypatch.setenv(ENV_WEB_CACHE_DB, str(db_file))
    monkeypatch.setenv(ENV_WEB_CACHE_TTL_SECONDS, "120")

    effective = resolve_effective_web_cache_config(WebCacheConfig())
    assert effective.mode == "replay_only"
    assert effective.singleflight is True
    assert effective.scope == "candle-run-42"
    assert effective.payload_class == "synthetic"
    assert effective.resolved_db_path() == str(db_file)
    assert effective.ttl_seconds == 120.0

    monkeypatch.setenv(ENV_WEB_CACHE_TTL_SECONDS, "null")
    cleared = resolve_effective_web_cache_config(WebCacheConfig(ttl_seconds=60.0))
    assert cleared.ttl_seconds is None


def test_canonicalize_url_key_normalization_and_config_invalidation() -> None:
    assert canonicalize_url("HTTPS://Example.COM:443/docs/guide/?b=2&a=1#section") == "https://example.com/docs/guide?a=1&b=2"
    assert canonicalize_url("http://example.com:80/") == "http://example.com"
    # Preserves www. because apex and www hosts may serve different content.
    assert canonicalize_url("https://www.example.com/page") != canonicalize_url("https://example.com/page")

    base = normalize_web_cache_key("web_search", "provider.a", "  DeepSeek   KV Cache ", {"max_results": 5}, scope="exp-1")
    same = normalize_web_cache_key("web_search", "provider.a", "deepseek kv cache", {"max_results": 5}, scope="exp-1")
    diff_provider = normalize_web_cache_key("web_search", "provider.b", "deepseek kv cache", {"max_results": 5}, scope="exp-1")
    diff_scope = normalize_web_cache_key("web_search", "provider.a", "deepseek kv cache", {"max_results": 5}, scope="exp-2")
    diff_max_results = normalize_web_cache_key("web_search", "provider.a", "deepseek kv cache", {"max_results": 10}, scope="exp-1")
    diff_time_range = normalize_web_cache_key("web_search", "provider.a", "deepseek kv cache", {"max_results": 5, "time_range": "week"}, scope="exp-1")
    diff_header = normalize_web_cache_key(
        "web_fetch",
        "jina",
        "https://example.com/page",
        {"headers": {"Accept-Language": "zh-CN"}},
        scope="exp-1",
    )
    en_header = normalize_web_cache_key(
        "web_fetch",
        "jina",
        "https://example.com/page",
        {"headers": {"Accept-Language": "en-US"}},
        scope="exp-1",
    )

    assert base == same
    assert len({base, diff_provider, diff_scope, diff_max_results, diff_time_range}) == 5
    assert diff_header != en_header

    with pytest.raises(ValueError, match="isolation scope"):
        normalize_web_cache_key("web_search", "p", "q", scope="   ")


def test_secret_redaction_and_response_header_preservation(tmp_path: Path) -> None:
    params_with_secrets = {
        "max_results": 5,
        "author": "alice",
        "api_key": "sk-secret-111",
        "tavily_api_key": "tvly-secret-222",
        "headers": {"Authorization": "Bearer top-secret", "Accept-Language": "en-US"},
        "proxy": "http://user:pass@proxy.local:8080",
        "timeout": 10,
        "nested": {"access_token": "tok-abc", "region": "us-en"},
    }

    sanitized = sanitize_cache_params(params_with_secrets)
    assert sanitized == {
        "max_results": 5,
        "author": "alice",
        "headers": {"accept-language": "en-US"},
        "nested": {"region": "us-en"},
    }

    db_path = tmp_path / "redacted.db"
    cache = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.RECORD, scope="exp-redact")
    try:
        cache.put_sync("web_search", "p", "q", '{"results": []}', params=params_with_secrets)
    finally:
        cache.close()

    if os.name == "posix" and os.geteuid() != 0:
        file_mode = stat.S_IMODE(db_path.stat().st_mode)
        assert file_mode == 0o600

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("SELECT scope, params_json, response_json FROM web_replay_entries").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "exp-redact"
    dumped = rows[0][1]
    for secret in ("sk-secret-111", "tvly-secret-222", "top-secret", "proxy.local", "tok-abc"):
        assert secret not in dumped
    assert '"author":"alice"' in dumped
    assert '"accept-language":"en-US"' in dumped


def test_is_error_tool_result_covers_deerflow_provider_conventions() -> None:
    assert is_error_tool_result("Error: timeout") is True
    assert is_error_tool_result("  Error: Rate limited") is True
    assert is_error_tool_result(json.dumps({"error": "DuckDuckGo search failed: 429", "query": "q"})) is True
    assert is_error_tool_result(("HTTP 429 Too Many Requests", {"deerflow_http_response": {"status_code": 429}})) is True
    assert is_error_tool_result(("Error: blocked", None)) is True

    assert is_error_tool_result(json.dumps({"query": "q", "total_results": 1, "results": [{"title": "ok"}]})) is False
    assert is_error_tool_result(("# Page Title\nBody", {"deerflow_fetch_signals": {"truncated": False}})) is False
    assert is_error_tool_result(("# Page Title\nBody", None)) is False


def test_fail_closed_replay_manifest_schema_invalidation_and_result_shapes(tmp_path: Path) -> None:
    now = [1000.0]
    missing_db = tmp_path / "does_not_exist.db"

    # 1. replay_only fails closed on missing DB without creating an empty file or calling fetcher.
    called = False

    def forbidden_fetch() -> str:
        nonlocal called
        called = True
        return "live-leak"

    missing_replay = WebToolReplayCache(db_path=missing_db, mode=WebCacheMode.REPLAY_ONLY, scope="exp-1", clock=lambda: now[0])
    try:
        with pytest.raises(WebReplayCacheMissError, match="not found"):
            missing_replay.get_or_fetch_sync("web_search", "ddg", "q", forbidden_fetch)
        assert not called
        assert not missing_db.exists()
    finally:
        missing_replay.close()

    # 2. Record rich result shapes + verify manifest & payload_class CI policy.
    db_path = tmp_path / "frozen.db"
    recorder = WebToolReplayCache(
        db_path=db_path,
        mode=WebCacheMode.RECORD_OR_REPLAY,
        scope="exp-1",
        payload_class=WebCachePayloadClass.SANITIZED,
        experiment_id="candle-pair-01",
        ttl_seconds=60.0,
        clock=lambda: now[0],
    )
    try:
        # Provider error payloads and raised exceptions are never persisted.
        recorder.get_or_fetch_sync("web_search", "ddg", "err", lambda: '{"error": "429"}')
        with pytest.raises(RuntimeError, match="provider down"):
            recorder.get_or_fetch_sync("web_search", "ddg", "boom", lambda: (_ for _ in ()).throw(RuntimeError("provider down")))
        assert recorder.stats()["errors_skipped"] == 1
        assert recorder.stats()["stored_entries"] == 0

        # Preserve full result shapes: tuple[str, dict], tuple[str, None], unicode str, dict.
        shapes = [
            ("web_fetch", "jina", "https://example.com/1", ("# 中文标题\nBody", {"deerflow_fetch_signals": {"truncated": True}})),
            ("web_fetch", "jina", "https://example.com/2", ("Plain body", None)),
            ("web_search", "ddg", "query json", json.dumps({"query": "query json", "results": [{"title": "T"}]})),
            ("web_search", "custom", "dict payload", {"items": [1, 2], "meta": {"ok": True}}),
        ]
        for tool_name, provider, primary, expected in shapes:
            out, hit, _ = recorder.get_or_fetch_sync(tool_name, provider, primary, lambda e=expected: e)
            assert hit is False
            assert out == expected
            assert type(out) is type(expected)

        manifest = recorder.manifest()
        assert manifest["schema_version"] == WEB_CACHE_SCHEMA_VERSION
        assert manifest["format_id"] == WEB_CACHE_FORMAT_ID
        assert manifest["payload_class"] == "sanitized"
        assert manifest["is_ci_shareable"] is True
        assert manifest["experiment_id"] == "candle-pair-01"
        assert recorder.stats()["stored_entries"] == 4
    finally:
        recorder.close()

    # 3. replay_only opens read-only, preserves exact shapes, fails closed on miss or wrong scope.
    replayer = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.REPLAY_ONLY, scope="exp-1", clock=lambda: now[0])
    try:
        r_tuple, hit, _ = replayer.get_or_fetch_sync("web_fetch", "jina", "https://example.com/1", forbidden_fetch)
        assert hit is True
        assert isinstance(r_tuple, tuple)
        assert r_tuple == ("# 中文标题\nBody", {"deerflow_fetch_signals": {"truncated": True}})
        # Mutating returned artifact must not corrupt subsequent replays.
        r_tuple[1]["deerflow_fetch_signals"]["truncated"] = False
        r_tuple_again, _, _ = replayer.get_or_fetch_sync("web_fetch", "jina", "https://example.com/1", forbidden_fetch)
        assert r_tuple_again[1]["deerflow_fetch_signals"]["truncated"] is True

        r_none, _, _ = replayer.get_or_fetch_sync("web_fetch", "jina", "https://example.com/2", forbidden_fetch)
        assert isinstance(r_none, tuple) and r_none == ("Plain body", None)

        assert replayer.manifest()["payload_class"] == "sanitized"
        assert replayer.manifest()["is_ci_shareable"] is True

        with pytest.raises(RuntimeError, match="replay_only"):
            replayer.put_sync("web_search", "ddg", "x", "y")
        with pytest.raises(WebReplayCacheMissError):
            replayer.get_or_fetch_sync("web_fetch", "jina", "https://example.com/missing", forbidden_fetch)
        with pytest.raises(WebReplayCacheMissError):
            replayer.get_or_fetch_sync("web_fetch", "jina", "https://example.com/1", forbidden_fetch, scope="other-scope")
        assert not called
    finally:
        replayer.close()

    # 4. Controlled clock TTL expiry + explicit retention purge.
    now[0] += 61.0
    purger = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.RECORD_OR_REPLAY, scope="exp-1", ttl_seconds=60.0, clock=lambda: now[0])
    try:
        deleted = purger.purge_expired_sync()
        assert deleted == 4
        assert purger.stats()["stored_entries"] == 0
    finally:
        purger.close()

    # 5. Schema version mismatch fails closed in both replay_only and record_or_replay.
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE web_replay_manifest SET schema_version = 999 WHERE id = 1")
        conn.commit()

    bad_replay = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.REPLAY_ONLY, scope="exp-1")
    bad_record = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.RECORD_OR_REPLAY, scope="exp-1")
    try:
        with pytest.raises(WebReplaySchemaMismatchError):
            bad_replay.get_or_fetch_sync("web_fetch", "jina", "https://example.com/1", forbidden_fetch)
        with pytest.raises(WebReplaySchemaMismatchError):
            bad_record.get_or_fetch_sync("web_fetch", "jina", "https://example.com/1", forbidden_fetch)
        assert not called
    finally:
        bad_replay.close()
        bad_record.close()


def test_isolation_boundaries_bypass_unscoped_auth_headers_and_cross_credentials(tmp_path: Path) -> None:
    db_path = tmp_path / "isolation.db"

    # 1. Recorded payload_class defaults to non-CI-shareable.
    recorded_cache = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.RECORD_OR_REPLAY, scope="tenant-a", singleflight=True)
    assert recorded_cache.manifest()["payload_class"] == "recorded"
    assert recorded_cache.manifest()["is_ci_shareable"] is False

    # 2. Unscoped calls bypass caching/singleflight in live/record modes and fail closed in replay_only.
    unscoped_cache = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.RECORD_OR_REPLAY, scope=None, singleflight=True)
    calls = 0

    def next_val() -> str:
        nonlocal calls
        calls += 1
        return f"val-{calls}"

    try:
        r1, h1, c1 = unscoped_cache.get_or_fetch_sync("web_search", "tavily", "q", next_val)
        r2, h2, c2 = unscoped_cache.get_or_fetch_sync("web_search", "tavily", "q", next_val)
        assert (r1, h1, c1) == ("val-1", False, False)
        assert (r2, h2, c2) == ("val-2", False, False)
        assert unscoped_cache.stats()["bypassed_isolation"] == 2
        assert not db_path.exists()

        # 3. Same scope with differing credentials never share replay entries.
        out_a, hit_a, _ = recorded_cache.get_or_fetch_sync("web_search", "tavily", "same-q", lambda: "res-for-key-A", params={"api_key": "key-A"})
        out_a2, hit_a2, _ = recorded_cache.get_or_fetch_sync("web_search", "tavily", "same-q", lambda: "unexpected", params={"api_key": "key-A"})
        out_b, hit_b, _ = recorded_cache.get_or_fetch_sync("web_search", "tavily", "same-q", lambda: "res-for-key-B", params={"api_key": "key-B"})
        assert (out_a, hit_a) == ("res-for-key-A", False)
        assert (out_a2, hit_a2) == ("res-for-key-A", True)
        assert (out_b, hit_b) == ("res-for-key-B", False)
        assert recorded_cache.stats()["bypassed_isolation"] == 1

        # 4. Per-request Authorization/Cookie headers bypass persistence and never leak into SQLite.
        auth_calls = 0

        def auth_fetch() -> str:
            nonlocal auth_calls
            auth_calls += 1
            return f"private-{auth_calls}"

        p1, ph1, _ = recorded_cache.get_or_fetch_sync(
            "web_fetch",
            "jina",
            "https://example.com/private",
            auth_fetch,
            params={"headers": {"Authorization": "Bearer user-tok-1"}},
        )
        p2, ph2, _ = recorded_cache.get_or_fetch_sync(
            "web_fetch",
            "jina",
            "https://example.com/private",
            auth_fetch,
            params={"headers": {"Authorization": "Bearer user-tok-1"}},
        )
        assert (p1, ph1) == ("private-1", False)
        assert (p2, ph2) == ("private-2", False)
        assert auth_calls == 2

        # 5. replay_only fails closed on unscoped calls and per-request auth headers.
        unscoped_replay = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.REPLAY_ONLY, scope=None)
        try:
            with pytest.raises(WebReplayCacheMissError, match="isolation scope"):
                unscoped_replay.get_or_fetch_sync("web_search", "tavily", "same-q", lambda: "never")
        finally:
            unscoped_replay.close()

        auth_replay = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.REPLAY_ONLY, scope="tenant-a")
        try:
            with pytest.raises(WebReplayCacheMissError, match="per-request auth"):
                auth_replay.get_or_fetch_sync(
                    "web_fetch",
                    "jina",
                    "https://example.com/private",
                    lambda: "never",
                    params={"headers": {"Cookie": "sid=abc"}},
                )
        finally:
            auth_replay.close()
    finally:
        recorded_cache.close()
        unscoped_cache.close()


@pytest.mark.asyncio
async def test_concurrent_cross_scope_and_cross_header_calls_never_coalesce() -> None:
    cache = WebToolReplayCache(db_path=":memory:", mode=WebCacheMode.LIVE, singleflight=True)
    both_entered = asyncio.Event()
    entered_count = 0

    async def barrier_fetch(label: str) -> str:
        nonlocal entered_count
        entered_count += 1
        if entered_count >= 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        return f"result-{label}"

    try:
        # 1. Cross-scope concurrent calls: both must enter upstream independently (barrier proves concurrency).
        t_a = asyncio.create_task(cache.get_or_fetch_async("web_search", "tavily", "same query", lambda: barrier_fetch("A"), scope="tenant-a"))
        t_b = asyncio.create_task(cache.get_or_fetch_async("web_search", "tavily", "same query", lambda: barrier_fetch("B"), scope="tenant-b"))
        (res_a, h_a, c_a), (res_b, h_b, c_b) = await asyncio.gather(t_a, t_b)
        assert (res_a, h_a, c_a) == ("result-A", False, False)
        assert (res_b, h_b, c_b) == ("result-B", False, False)
        assert cache.stats()["coalesced"] == 0

        # 2. Same scope, differing response-affecting headers: never coalesce.
        entered_count = 0
        both_entered = asyncio.Event()
        t_en = asyncio.create_task(
            cache.get_or_fetch_async(
                "web_fetch",
                "jina",
                "https://example.org/doc",
                lambda: barrier_fetch("en"),
                params={"headers": {"Accept-Language": "en-US"}},
                scope="tenant-a",
            )
        )
        t_zh = asyncio.create_task(
            cache.get_or_fetch_async(
                "web_fetch",
                "jina",
                "https://example.org/doc",
                lambda: barrier_fetch("zh"),
                params={"headers": {"Accept-Language": "zh-CN"}},
                scope="tenant-a",
            )
        )
        (res_en, _, c_en), (res_zh, _, c_zh) = await asyncio.gather(t_en, t_zh)
        assert (res_en, c_en) == ("result-en", False)
        assert (res_zh, c_zh) == ("result-zh", False)
        assert cache.stats()["coalesced"] == 0

        # 3. Same scope, differing credentials: never coalesce.
        entered_count = 0
        both_entered = asyncio.Event()
        t_k1 = asyncio.create_task(
            cache.get_or_fetch_async(
                "web_search",
                "tavily",
                "q-cred",
                lambda: barrier_fetch("k1"),
                params={"api_key": "cred-1"},
                scope="shared-scope",
            )
        )
        t_k2 = asyncio.create_task(
            cache.get_or_fetch_async(
                "web_search",
                "tavily",
                "q-cred",
                lambda: barrier_fetch("k2"),
                params={"api_key": "cred-2"},
                scope="shared-scope",
            )
        )
        (res_k1, _, c_k1), (res_k2, _, c_k2) = await asyncio.gather(t_k1, t_k2)
        assert (res_k1, c_k1) == ("result-k1", False)
        assert (res_k2, c_k2) == ("result-k2", False)
        assert cache.stats()["coalesced"] == 0
    finally:
        await cache.aclose()


def test_sync_singleflight_coalesces_within_same_scope_only() -> None:
    cache = WebToolReplayCache(db_path=":memory:", mode=WebCacheMode.LIVE, singleflight=True, scope="exp-sync")
    started = threading.Event()
    release = threading.Event()
    upstream_calls = 0
    calls_lock = threading.Lock()

    def slow_fetch() -> str:
        nonlocal upstream_calls
        with calls_lock:
            upstream_calls += 1
        started.set()
        assert release.wait(timeout=5.0)
        return '{"results": ["shared"]}'

    def worker(is_first: bool) -> tuple[str, bool, bool]:
        if not is_first:
            assert started.wait(timeout=5.0)
        return cache.get_or_fetch_sync("web_search", "ddg", "shared query", slow_fetch)

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(worker, i == 0) for i in range(4)]
            assert started.wait(timeout=5.0)
            waiter = threading.Event()
            for _ in range(500):
                if cache.stats()["coalesced"] == 3:
                    break
                waiter.wait(0.002)
            release.set()
            outcomes = [f.result(timeout=5.0) for f in futs]

        assert upstream_calls == 1
        assert all(result == '{"results": ["shared"]}' for result, _h, _c in outcomes)
        assert sum(1 for _r, _h, coalesced in outcomes if coalesced) == 3
    finally:
        release.set()
        cache.close()


@pytest.mark.asyncio
async def test_async_singleflight_coalesces_propagates_errors_and_survives_cancellation() -> None:
    cache = WebToolReplayCache(db_path=":memory:", mode=WebCacheMode.LIVE, singleflight=True, scope="exp-async")
    started = asyncio.Event()
    release = asyncio.Event()
    upstream_calls = 0

    async def shared_fetch() -> tuple[str, dict[str, str]]:
        nonlocal upstream_calls
        upstream_calls += 1
        started.set()
        await release.wait()
        return ("# Body", {"source": "upstream"})

    try:
        # 1. Normal coalescing within the same scope.
        owner = asyncio.create_task(cache.get_or_fetch_async("web_fetch", "jina", "https://example.com/1", shared_fetch))
        await started.wait()
        peers = [asyncio.create_task(cache.get_or_fetch_async("web_fetch", "jina", "https://example.com/1", shared_fetch)) for _ in range(3)]
        while cache.stats()["coalesced"] < 3:
            await asyncio.sleep(0)
        release.set()
        outcomes = await asyncio.gather(owner, *peers)
        assert upstream_calls == 1
        assert all(res == ("# Body", {"source": "upstream"}) for res, _h, _c in outcomes)
        assert sum(1 for _r, _h, c in outcomes if c) == 3

        # 2. Upstream provider failure propagates cleanly to both owner and peer without poisoning state.
        err_started = asyncio.Event()
        err_release = asyncio.Event()

        async def failing_fetch() -> str:
            err_started.set()
            await err_release.wait()
            raise ConnectionError("upstream 503")

        err_owner = asyncio.create_task(cache.get_or_fetch_async("web_fetch", "jina", "https://example.com/fail", failing_fetch))
        await err_started.wait()
        err_peer = asyncio.create_task(cache.get_or_fetch_async("web_fetch", "jina", "https://example.com/fail", failing_fetch))
        while cache.stats()["coalesced"] < 4:
            await asyncio.sleep(0)
        err_release.set()
        with pytest.raises(ConnectionError, match="upstream 503"):
            await err_owner
        with pytest.raises(ConnectionError, match="upstream 503"):
            await err_peer

        # 3. Owner cancellation releases coalesced peer with TimeoutError instead of cancelling peer.
        started2 = asyncio.Event()
        never_finish = asyncio.Event()

        async def hung_fetch() -> str:
            started2.set()
            await never_finish.wait()
            return "unreachable"

        owner2 = asyncio.create_task(cache.get_or_fetch_async("web_fetch", "jina", "https://example.com/2", hung_fetch))
        await started2.wait()
        peer2 = asyncio.create_task(cache.get_or_fetch_async("web_fetch", "jina", "https://example.com/2", hung_fetch))
        while cache.stats()["coalesced"] < 5:
            await asyncio.sleep(0)

        owner2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner2
        with pytest.raises(TimeoutError, match="cancelled"):
            await peer2
        assert not peer2.cancelled()

        recovered, hit, coalesced = await cache.get_or_fetch_async(
            "web_fetch",
            "jina",
            "https://example.com/2",
            lambda: asyncio.sleep(0, result="recovered"),
        )
        assert (recovered, hit, coalesced) == ("recovered", False, False)
    finally:
        await cache.aclose()


@pytest.mark.asyncio
async def test_candle_programmatic_session_and_user_isolation_via_get_available_tools(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify programmatic web_replay_session (without mutating global config) and multi-user isolation."""
    from deerflow.community.ddg_search import tools as ddg_tools
    from deerflow.community.jina_ai import tools as jina_tools

    orig_ddg_func = ddg_tools.web_search_tool.func
    orig_jina_coro = jina_tools.web_fetch_tool.coroutine

    def _build_app_config(web_cache: WebCacheConfig | None = None) -> AppConfig:
        return AppConfig(
            sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            web_cache=web_cache or WebCacheConfig(),
            tools=[
                ToolConfig(
                    name="web_search",
                    group="web",
                    use="deerflow.community.ddg_search.tools:web_search_tool",
                    max_results=3,
                    api_key="should-be-redacted",
                ),
                ToolConfig(
                    name="web_fetch",
                    group="web",
                    use="deerflow.community.jina_ai.tools:web_fetch_tool",
                    timeout=5,
                ),
            ],
        )

    # Default inactive global config leaves module singletons untouched.
    default_app_cfg = _build_app_config()
    inactive_tools = get_available_tools(groups=["web"], include_mcp=False, include_upload_tool=False, app_config=default_app_cfg)
    assert {t.name: t for t in inactive_tools}["web_search"] is ddg_tools.web_search_tool

    # 1. Candle workflow: freeze web fixture once via aweb_replay_session without mutating global AppConfig.
    fixture_db = tmp_path / "candle_fixture.db"
    ddg_calls = 0
    jina_calls = 0

    def fake_search_text(**kwargs):
        nonlocal ddg_calls
        ddg_calls += 1
        return [{"title": f"Result {ddg_calls}", "href": "https://example.org/doc", "body": f"Body for {kwargs['query']}"}]

    async def fake_crawl(self, url: str, **_kwargs):
        nonlocal jina_calls
        jina_calls += 1
        return f"<html><head><title>Doc {jina_calls}</title></head><body><article><p>Hello Candle replay.</p></article></body></html>"

    monkeypatch.setattr(ddg_tools, "get_app_config", lambda: default_app_cfg)
    monkeypatch.setattr(ddg_tools, "_search_text", fake_search_text)
    monkeypatch.setattr(jina_tools, "validate_hosted_fetch_url", lambda _url: None)
    monkeypatch.setattr(jina_tools, "get_app_config", lambda: default_app_cfg)
    monkeypatch.setattr(jina_tools.JinaClient, "crawl", fake_crawl)

    async with aweb_replay_session(
        db_path=fixture_db,
        mode=WebCacheMode.RECORD_OR_REPLAY,
        scope="candle-exp-01",
        payload_class=WebCachePayloadClass.SANITIZED,
        experiment_id="candle-pair-1",
    ) as rec_session:
        rec_tools = {t.name: t for t in get_available_tools(groups=["web"], include_mcp=False, include_upload_tool=False, app_config=default_app_cfg)}
        assert rec_tools["web_search"] is not ddg_tools.web_search_tool
        assert rec_tools["web_fetch"] is not jina_tools.web_fetch_tool
        assert ddg_tools.web_search_tool.func is orig_ddg_func
        assert jina_tools.web_fetch_tool.coroutine is orig_jina_coro
        assert resolve_tool_provenance(rec_tools["web_search"]).source == "community"
        assert resolve_tool_provenance(rec_tools["web_fetch"]).source == "community"

        recorded_search = rec_tools["web_search"].invoke({"query": "DeerFlow Candle Replay"})
        recorded_fetch = await rec_tools["web_fetch"].coroutine(url="https://example.org/doc")
        assert rec_session.manifest()["experiment_id"] == "candle-pair-1"
        assert rec_session.manifest()["is_ci_shareable"] is True

    assert (ddg_calls, jina_calls) == (1, 1)

    # 2. Replay the exact frozen fixture across two independent harness variants (0 upstream calls).
    for _variant in ("control", "treatment"):
        async with aweb_replay_session(db_path=fixture_db, mode=WebCacheMode.REPLAY_ONLY, scope="candle-exp-01") as rep_session:
            rep_tools = {t.name: t for t in get_available_tools(groups=["web"], include_mcp=False, include_upload_tool=False, app_config=default_app_cfg)}
            assert rep_tools["web_search"].invoke({"query": "  deerflow candle replay "}) == recorded_search
            assert await rep_tools["web_fetch"].coroutine(url="https://EXAMPLE.ORG:443/doc/") == recorded_fetch
            assert rep_session.stats()["hits"] == 2
    assert (ddg_calls, jina_calls) == (1, 1)

    # 3. Different experiment scope on the same DB fails closed (zero cross-experiment leakage).
    with web_replay_session(db_path=fixture_db, mode=WebCacheMode.REPLAY_ONLY, scope="candle-exp-02"):
        iso_tools = {t.name: t for t in get_available_tools(groups=["web"], include_mcp=False, include_upload_tool=False, app_config=default_app_cfg)}
        with pytest.raises(WebReplayCacheMissError):
            iso_tools["web_search"].invoke({"query": "DeerFlow Candle Replay"})
    assert ddg_calls == 1

    # 4. Multi-user runtime isolation on a shared AppConfig web_cache (Alice and Bob never share entries).
    shared_db = tmp_path / "gateway_shared.db"
    shared_cfg = _build_app_config(WebCacheConfig(mode="record_or_replay", scope="gateway", db_path=str(shared_db)))
    monkeypatch.setattr(ddg_tools, "get_app_config", lambda: shared_cfg)
    shared_tools = {t.name: t for t in get_available_tools(groups=["web"], include_mcp=False, include_upload_tool=False, app_config=shared_cfg)}

    tok_alice = set_current_user(SimpleNamespace(id="alice"))
    try:
        alice_1 = shared_tools["web_search"].invoke({"query": "tenant query"})
        alice_2 = shared_tools["web_search"].invoke({"query": "tenant query"})
    finally:
        reset_current_user(tok_alice)
    assert alice_1 == alice_2
    assert ddg_calls == 2

    tok_bob = set_current_user(SimpleNamespace(id="bob"))
    try:
        bob_1 = shared_tools["web_search"].invoke({"query": "tenant query"})
    finally:
        reset_current_user(tok_bob)
    assert ddg_calls == 3
    assert bob_1 != alice_1
