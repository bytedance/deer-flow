"""Blocking-I/O regression gate for async WebToolReplayCache SQLite operations.

Under the strict Blockbuster context (this directory's conftest), any blocking
SQLite or filesystem syscall executed on the event loop from ``deerflow.*``
raises ``BlockingError``. This suite verifies that ``aweb_replay_session`` and
``get_or_fetch_async`` offload SQLite initialization, reads, writes, retention
purges, and teardown via ``run_file_io``, while ``stats()`` and ``manifest()``
perform zero I/O, and includes a meta-check proving direct sync access on the
loop still trips the gate.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from blockbuster import BlockingError

from deerflow.tools.web_cache import (
    WebCacheMode,
    WebCachePayloadClass,
    WebToolReplayCache,
    aweb_replay_session,
)

pytestmark = pytest.mark.asyncio


async def test_web_cache_async_session_record_replay_and_singleflight_run_off_loop(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "offloop_web_cache.db"
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fake_fetch() -> tuple[str, dict[str, str]]:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return ("# Offloop Page", {"source": "ok"})

    async with aweb_replay_session(
        db_path=db_path,
        mode=WebCacheMode.RECORD_OR_REPLAY,
        scope="offloop-exp",
        singleflight=True,
        payload_class=WebCachePayloadClass.SYNTHETIC,
        ttl_seconds=60.0,
    ) as cache:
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
        assert cache.manifest()["is_ci_shareable"] is True
        assert cache.stats()["stored_entries"] == 1
        assert await cache.apurge_expired() == 0

    # Read-only replay_only session also opens, validates manifest, reads, and closes off-loop.
    async with aweb_replay_session(
        db_path=db_path,
        mode=WebCacheMode.REPLAY_ONLY,
        scope="offloop-exp",
    ) as replay_cache:
        r3, hit3, coal3 = await replay_cache.get_or_fetch_async(
            "web_fetch",
            "jina",
            "https://example.org/offloop",
            lambda: (_ for _ in ()).throw(AssertionError("should hit replay cache")),
        )
        assert (hit3, coal3) == (True, False)
        assert r3 == ("# Offloop Page", {"source": "ok"})
        assert replay_cache.manifest()["payload_class"] == "synthetic"


async def test_web_cache_sync_db_access_on_loop_trips_blockbuster(tmp_path: Path) -> None:
    """Meta-check: direct synchronous SQLite init on the event loop must fail under Blockbuster."""
    db_path = tmp_path / "onloop_probe.db"
    cache = WebToolReplayCache(db_path=db_path, mode=WebCacheMode.RECORD_OR_REPLAY, scope="probe-scope")
    try:
        with pytest.raises(BlockingError):
            cache.get_sync("web_search", "ddg", "probe")
    finally:
        await cache.aclose()
