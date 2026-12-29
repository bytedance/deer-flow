"""Admission, readiness and status stay responsive during a synchronous flush."""

import asyncio
import threading

import httpx
import pytest

from app.gateway.app import create_app
from app.gateway.lifecycle import DrainOutcome, GatewayLifecycle
from deerflow.agents.memory.manager import MemoryDrainReport, MemoryDrainSnapshot
from deerflow.runtime import RunManager


@pytest.mark.asyncio
async def test_lifecycle_drain_and_status_do_not_block_event_loop(monkeypatch):
    app = await asyncio.to_thread(create_app)
    app.state.run_manager = RunManager()
    lifecycle = app.state.lifecycle = GatewayLifecycle(app.state.run_manager)
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    entered = asyncio.Event()
    release = threading.Event()
    workers = []

    class MemoryBackend:
        supports_online_drain = True

        def begin_drain(self):
            pass

        def drain_snapshot(self):
            return MemoryDrainSnapshot(is_processing=entered.is_set() and not release.is_set())

        def drain_pending(self, timeout):
            workers.append(threading.get_ident())
            loop.call_soon_threadsafe(entered.set)
            return MemoryDrainReport(completed=release.wait(timeout))

    backend = MemoryBackend()
    monkeypatch.setattr("app.gateway.lifecycle.peek_memory_manager", lambda: backend)
    assert not lifecycle.begin_drain().accepting
    waiter = asyncio.create_task(lifecycle.wait_drained(timeout=5))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert len(workers) == 1 and workers[0] != loop_thread
        assert lifecycle.drain_status().memory.is_processing
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/health/ready")
        assert response.status_code == 503
        assert response.json()["status"] == "draining"
        assert not waiter.done()
    finally:
        release.set()
        result = await waiter
    assert result.outcome == DrainOutcome.DRAINED
