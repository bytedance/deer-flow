"""Tests for framework-agnostic web tool singleflight and deterministic SQLite replay cache."""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from pydantic import ValidationError

from deerflow.config.app_config import AppConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.config.tool_config import ToolConfig
from deerflow.config.web_cache_config import (
    ENV_WEB_CACHE_DB,
    ENV_WEB_CACHE_MODE,
    ENV_WEB_CACHE_SINGLEFLIGHT,
    ENV_WEB_CACHE_TTL_SECONDS,
    WebCacheConfig,
    resolve_effective_web_cache_config,
)
from deerflow.tools.tool_provenance import resolve_tool_provenance
from deerflow.tools.tools import get_available_tools
from deerflow.tools.web_cache import (
    WebCacheMode,
    WebReplayCacheMissError,
    WebToolReplayCache,
    canonicalize_url,
    is_error_tool_result,
    normalize_web_cache_key,
    reset_shared_web_caches,
    sanitize_cache_params,
    web_cache_context,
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


def test_web_cache_config_defaults_and_numeric_guards() -> None:
    default_cfg = WebCacheConfig()
    assert default_cfg.mode == "live"
    assert default_cfg.singleflight is False
    assert default_cfg.db_path == "web_replay_cache.db"
    assert default_cfg.ttl_seconds is None
    assert default_cfg.is_active is False

    # Accepts numeric strings (as resolved from $ENV) and clears null strings.
    parsed = WebCacheConfig(mode=" RECORD_OR_REPLAY ", singleflight=True, ttl_seconds="300")
    assert parsed.mode == "record_or_replay"
    assert parsed.ttl_seconds == 300.0
    assert parsed.is_active is True
    assert WebCacheConfig(ttl_seconds="null").ttl_seconds is None

    for bad_ttl in (True, False, 0, -1, -0.5, float("inf"), float("-inf"), float("nan")):
        with pytest.raises(ValidationError):
            WebCacheConfig(ttl_seconds=bad_ttl)

    with pytest.raises(ValidationError):
        WebCacheConfig(db_path="   ")


def test_resolve_effective_web_cache_config_honors_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db_file = tmp_path / "ab_snapshot.db"
    monkeypatch.setenv(ENV_WEB_CACHE_MODE, "replay_only")
    monkeypatch.setenv(ENV_WEB_CACHE_SINGLEFLIGHT, "true")
    monkeypatch.setenv(ENV_WEB_CACHE_DB, str(db_file))
    monkeypatch.setenv(ENV_WEB_CACHE_TTL_SECONDS, "120")

    effective = resolve_effective_web_cache_config(WebCacheConfig())
    assert effective.mode == "replay_only"
    assert effective.singleflight is True
    assert effective.resolved_db_path() == str(db_file)
    assert effective.ttl_seconds == 120.0

    monkeypatch.setenv(ENV_WEB_CACHE_TTL_SECONDS, "null")
    cleared = resolve_effective_web_cache_config(WebCacheConfig(ttl_seconds=60.0))
    assert cleared.ttl_seconds is None


def test_canonicalize_url_and_key_normalization() -> None:
    assert canonicalize_url("HTTPS://Example.COM:443/docs/guide/?b=2&a=1#section") == "https://example.com/docs/guide?a=1&b=2"
    assert canonicalize_url("http://example.com:80/") == "http://example.com"
    # Preserves www. because apex and www hosts may serve different content.
    assert canonicalize_url("https://www.example.com/page") != canonicalize_url("https://example.com/page")

    k1 = normalize_web_cache_key("web_search", "provider.a", "  DeepSeek   KV Cache ", {"max_results": 5})
    k2 = normalize_web_cache_key("web_search", "provider.a", "deepseek kv cache", {"max_results": 5})
    k3 = normalize_web_cache_key("web_search", "provider.b", "deepseek kv cache", {"max_results": 5})
    assert k1 == k2
    assert k1 != k3


def test_secret_redaction_excludes_credentials_from_keys_and_sqlite(tmp_path: Path) -> None:
    params_a = {
        "max_results": 5,
        "author": "alice",
        "api_key": "sk-secret-111",
        "tavily_api_key": "tvly-secret-222",
        "headers": {"Authorization": "Bearer top-secret"},
        "proxy": "http://user:pass@proxy.local:8080",
        "timeout": 10,
        "nested": {"access_token": "tok-abc", "region": "us-en"},
    }
    params_b = {
        "max_results": 5,
        "author": "alice",
        "api_key": "sk-different-999",
        "headers": {"Authorization": "Bearer rotated-secret"},
        "timeout": 30,
        "nested": {"access_token": "tok-xyz", "region": "us-en"},
    }

    sanitized = sanitize_cache_params(params_a)
    assert sanitized == {"max_results": 5, "author": "alice", "nested": {"region": "us-en"}}
    assert normalize_web_cache_key("web_search", "p", "q", params_a) == normalize_web_cache_key("web_search", "p", "q", params_b)

    db_path = tmp_path / "redacted.db"
    cache = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.RECORD)
    try:
        cache.put_sync("web_search", "p", "q", '{"results": []}', params=params_a)
    finally:
        cache.close()

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("SELECT params_json, response_json FROM web_replay_entries").fetchall()
    assert len(rows) == 1
    dumped = rows[0][0]
    for secret in ("sk-secret-111", "tvly-secret-222", "top-secret", "proxy.local", "tok-abc"):
        assert secret not in dumped
    assert '"author":"alice"' in dumped


def test_is_error_tool_result_covers_deerflow_provider_conventions() -> None:
    assert is_error_tool_result("Error: timeout") is True
    assert is_error_tool_result("  Error: Rate limited") is True
    assert is_error_tool_result(json.dumps({"error": "DuckDuckGo search failed: 429", "query": "q"})) is True
    assert is_error_tool_result(("HTTP 429 Too Many Requests", {"deerflow_http_response": {"status_code": 429}})) is True
    assert is_error_tool_result(("Error: blocked", None)) is True

    assert is_error_tool_result(json.dumps({"query": "q", "total_results": 1, "results": [{"title": "ok"}]})) is False
    assert is_error_tool_result(("# Page Title\nBody", {"deerflow_fetch_signals": {"truncated": False}})) is False
    assert is_error_tool_result(("# Page Title\nBody", None)) is False


def test_replay_modes_error_non_poisoning_and_ttl_expiry(tmp_path: Path) -> None:
    now = [1000.0]
    db_path = tmp_path / "modes.db"

    # 1. LIVE mode never touches disk.
    live_cache = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.LIVE, singleflight=False, clock=lambda: now[0])
    try:
        calls = 0

        def fetch_live() -> str:
            nonlocal calls
            calls += 1
            return f"live-{calls}"

        r1, h1, c1 = live_cache.get_or_fetch_sync("web_search", "p", "q", fetch_live)
        r2, h2, c2 = live_cache.get_or_fetch_sync("web_search", "p", "q", fetch_live)
        assert (r1, h1, c1) == ("live-1", False, False)
        assert (r2, h2, c2) == ("live-2", False, False)
        assert not db_path.exists()
    finally:
        live_cache.close()

    # 2. RECORD_OR_REPLAY skips errors, caches healthy responses, honors TTL with controlled clock.
    cache = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.RECORD_OR_REPLAY, ttl_seconds=60.0, clock=lambda: now[0])
    try:
        err_res, err_hit, _ = cache.get_or_fetch_sync("web_search", "p", "q", lambda: '{"error": "429 rate limit"}')
        assert err_hit is False
        assert "429" in err_res
        assert cache.stats()["errors_skipped"] == 1
        assert cache.stats()["stored_entries"] == 0

        ok_calls = 0

        def fetch_ok() -> tuple[str, dict[str, object]]:
            nonlocal ok_calls
            ok_calls += 1
            return (f"# Title {ok_calls}", {"deerflow_fetch_signals": {"truncated": False}})

        res1, hit1, _ = cache.get_or_fetch_sync("web_fetch", "jina", "https://example.com/a", fetch_ok)
        assert isinstance(res1, tuple)
        assert hit1 is False
        assert ok_calls == 1

        # Mutate returned artifact to verify deepcopy isolation.
        res1[1]["deerflow_fetch_signals"]["truncated"] = True

        res2, hit2, _ = cache.get_or_fetch_sync("web_fetch", "jina", "https://example.com/a/", fetch_ok)
        assert isinstance(res2, tuple)
        assert hit2 is True
        assert ok_calls == 1
        assert res2[1]["deerflow_fetch_signals"]["truncated"] is False

        # Advance controlled clock beyond TTL -> expires cleanly and refreshes.
        now[0] += 61.0
        res3, hit3, _ = cache.get_or_fetch_sync("web_fetch", "jina", "https://example.com/a", fetch_ok)
        assert hit3 is False
        assert ok_calls == 2
        assert res3[0] == "# Title 2"
        assert cache.stats()["expired"] == 1
    finally:
        cache.close()

    # 3. REPLAY_ONLY serves stored entry offline and raises WebReplayCacheMissError on miss.
    replay_cache = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.REPLAY_ONLY, clock=lambda: now[0])
    try:
        replayed, hit, _ = replay_cache.get_or_fetch_sync(
            "web_fetch",
            "jina",
            "https://example.com/a",
            lambda: (_ for _ in ()).throw(AssertionError("must not fetch in replay_only")),
        )
        assert hit is True
        assert replayed == ("# Title 2", {"deerflow_fetch_signals": {"truncated": False}})

        with pytest.raises(WebReplayCacheMissError):
            replay_cache.get_or_fetch_sync("web_fetch", "jina", "https://example.com/missing", lambda: "never")
    finally:
        replay_cache.close()


def test_sync_singleflight_coalesces_concurrent_threads() -> None:
    cache = WebToolReplayCache(db_path=":memory:", mode=WebCacheMode.LIVE, singleflight=True)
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
            # Wait until all 3 peer threads have entered singleflight wait before releasing.
            deadline = threading.Event()
            for _ in range(500):
                if cache.stats()["coalesced"] == 3:
                    break
                deadline.wait(0.002)
            release.set()
            outcomes = [f.result(timeout=5.0) for f in futs]

        assert upstream_calls == 1
        assert all(result == '{"results": ["shared"]}' for result, _h, _c in outcomes)
        assert sum(1 for _r, _h, coalesced in outcomes if coalesced) == 3
        assert cache.stats()["coalesced"] == 3
        assert cache.stats()["misses"] == 1
    finally:
        release.set()
        cache.close()


@pytest.mark.asyncio
async def test_async_singleflight_coalesces_and_survives_owner_cancellation() -> None:
    cache = WebToolReplayCache(db_path=":memory:", mode=WebCacheMode.LIVE, singleflight=True)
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
        # 1. Normal coalescing across 4 concurrent tasks.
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

        # 2. Owner cancellation releases coalesced peer with TimeoutError instead of cancelling the peer.
        started2 = asyncio.Event()
        never_finish = asyncio.Event()

        async def hung_fetch() -> str:
            started2.set()
            await never_finish.wait()
            return "unreachable"

        owner2 = asyncio.create_task(cache.get_or_fetch_async("web_fetch", "jina", "https://example.com/2", hung_fetch))
        await started2.wait()
        peer2 = asyncio.create_task(cache.get_or_fetch_async("web_fetch", "jina", "https://example.com/2", hung_fetch))
        while cache.stats()["coalesced"] < 4:
            await asyncio.sleep(0)

        owner2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner2
        with pytest.raises(TimeoutError, match="cancelled"):
            await peer2
        assert not peer2.cancelled()

        # In-flight table is clean; a subsequent retry succeeds normally.
        recovered, hit, coalesced = await cache.get_or_fetch_async(
            "web_fetch",
            "jina",
            "https://example.com/2",
            lambda: asyncio.sleep(0, result="recovered"),
        )
        assert (recovered, hit, coalesced) == ("recovered", False, False)
    finally:
        cache.close()


@pytest.mark.asyncio
async def test_get_available_tools_wraps_web_tools_without_mutating_singletons(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from deerflow.community.ddg_search import tools as ddg_tools
    from deerflow.community.jina_ai import tools as jina_tools

    orig_ddg_func = ddg_tools.web_search_tool.func
    orig_jina_coro = jina_tools.web_fetch_tool.coroutine

    def _build_app_config(web_cache: WebCacheConfig) -> AppConfig:
        return AppConfig(
            sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            web_cache=web_cache,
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

    # Default inactive config leaves module singletons untouched.
    inactive_tools = get_available_tools(groups=["web"], include_mcp=False, include_upload_tool=False, app_config=_build_app_config(WebCacheConfig()))
    inactive_by_name = {t.name: t for t in inactive_tools}
    assert inactive_by_name["web_search"] is ddg_tools.web_search_tool

    # Opt-in record_or_replay + singleflight wraps clones while preserving provenance & singletons.
    db_path = tmp_path / "tools_integration.db"
    active_cfg = _build_app_config(WebCacheConfig(mode="record_or_replay", singleflight=True, db_path=str(db_path)))
    active_tools = get_available_tools(groups=["web"], include_mcp=False, include_upload_tool=False, app_config=active_cfg)
    by_name = {t.name: t for t in active_tools}

    assert by_name["web_search"] is not ddg_tools.web_search_tool
    assert by_name["web_fetch"] is not jina_tools.web_fetch_tool
    assert ddg_tools.web_search_tool.func is orig_ddg_func
    assert jina_tools.web_fetch_tool.coroutine is orig_jina_coro
    assert resolve_tool_provenance(by_name["web_search"]).source == "community"
    assert resolve_tool_provenance(by_name["web_fetch"]).source == "community"

    # 1. Sync web_search hits upstream once and replays second call from SQLite.
    ddg_calls = 0

    def fake_search_text(**kwargs):
        nonlocal ddg_calls
        ddg_calls += 1
        return [{"title": "Result 1", "href": "https://example.org/doc", "body": f"Body for {kwargs['query']}"}]

    monkeypatch.setattr(ddg_tools, "get_app_config", lambda: active_cfg)
    monkeypatch.setattr(ddg_tools, "_search_text", fake_search_text)

    s1 = by_name["web_search"].invoke({"query": "DeerFlow Replay"})
    s2 = by_name["web_search"].invoke({"query": "  deerflow   replay "})
    assert ddg_calls == 1
    assert s1 == s2
    assert "Result 1" in s1

    # 2. Async content_and_artifact web_fetch coalesces concurrent calls and preserves (content, artifact).
    jina_calls = 0
    crawl_started = asyncio.Event()
    crawl_release = asyncio.Event()

    async def fake_crawl(self, url: str, **_kwargs):
        nonlocal jina_calls
        jina_calls += 1
        crawl_started.set()
        await crawl_release.wait()
        return "<html><head><title>Doc</title></head><body><article><p>Hello DeerFlow cache.</p></article></body></html>"

    monkeypatch.setattr(jina_tools, "validate_hosted_fetch_url", lambda _url: None)
    monkeypatch.setattr(jina_tools, "get_app_config", lambda: active_cfg)
    monkeypatch.setattr(jina_tools.JinaClient, "crawl", fake_crawl)

    f1 = asyncio.create_task(by_name["web_fetch"].coroutine(url="https://example.org/doc"))
    await crawl_started.wait()
    f2 = asyncio.create_task(by_name["web_fetch"].coroutine(url="https://example.org/doc/"))
    # Let f2 join singleflight before releasing the simulated fetch.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    crawl_release.set()
    r1, r2 = await asyncio.gather(f1, f2)

    assert jina_calls == 1
    assert isinstance(r1, tuple) and isinstance(r2, tuple)
    assert r1 == r2
    assert "Hello DeerFlow cache." in r1[0]

    # 3. Context-scoped replay_only cache serves the persisted SQLite snapshot with zero network calls.
    replay_only = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.REPLAY_ONLY)
    try:
        with web_cache_context(replay_only):
            r3 = await by_name["web_fetch"].coroutine(url="https://EXAMPLE.ORG:443/doc")
        assert jina_calls == 1
        assert r3 == r1
        assert replay_only.stats()["hits"] == 1
    finally:
        replay_only.close()
