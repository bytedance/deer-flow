"""Blocking-I/O regression gate for async WebToolReplayCache SQLite operations.

Under the strict Blockbuster context (this directory's conftest), any blocking
SQLite or filesystem syscall executed on the event loop from ``deerflow.*``
raises ``BlockingError``. This suite verifies that ``get_or_fetch_async``
offloads SQLite initialization, reads, and writes via ``run_file_io``, and
includes a meta-check proving direct sync access on the loop still trips the
gate.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from blockbuster import BlockingError

from deerflow.tools.web_cache import WebCacheMode, WebToolReplayCache

pytestmark = pytest.mark.asyncio


async def test_web_cache_async_record_replay_and_singleflight_run_off_loop(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "offloop_web_cache.db"
    cache = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.RECORD_OR_REPLAY, singleflight=True)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fake_fetch() -> tuple[str, dict[str, str]]:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return ("# Offloop Page", {"source": "ok"})

    try:
        owner = asyncio.create_task(cache.get_or_fetch_async("web_fetch", "jina", "https://example.org/offloop", fake_fetch))
        await started.wait()
        peer = asyncio.create_task(cache.get_or_fetch_async("web_fetch", "jina", "https://example.org/offloop/", fake_fetch))
        while cache.stats()["coalesced"] < 1:
            await asyncio.sleep(0)
        release.set()
        (r1, hit1, coal1), (r2, hit2, coal2) = await asyncio.gather(owner, peer)

        assert calls == 1
        assert (hit1, coal1) == (False, False)
        assert (hit2, coal2) == (False, True)
        assert r1 == r2 == ("# Offloop Page", {"source": "ok"})

        # Subsequent call hits SQLite off the event loop without tripping Blockbuster.
        r3, hit3, coal3 = await cache.get_or_fetch_async(
            "web_fetch",
            "jina",
            "https://example.org/offloop",
            lambda: (_ for _ in ()).throw(AssertionError("should hit replay cache")),
        )
        assert (hit3, coal3) == (True, False)
        assert r3 == ("# Offloop Page", {"source": "ok"})
        assert cache.stats()["stored_entries"] == 1
    finally:
        await cache.aclose()


async def test_web_cache_sync_db_access_on_loop_trips_blockbuster(tmp_path: Path) -> None:
    """Meta-check: direct synchronous SQLite init on the event loop must fail under Blockbuster."""
    db_path = tmp_path / "onloop_probe.db"
    cache = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.RECORD_OR_REPLAY)
    try:
        with pytest.raises(BlockingError):
            cache.get_sync("web_search", "ddg", "probe")
    finally:
        await cache.aclose()
