"""Interrupted finalizing cleanup must still publish the stream end frame."""

import asyncio
from unittest.mock import AsyncMock

import pytest

import deerflow.runtime.runs.worker as worker_module
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.runs.manager import RunManager
from deerflow.runtime.runs.store.memory import MemoryRunStore
from deerflow.runtime.runs.worker import RunContext, run_agent
from deerflow.runtime.stream_bridge import MemoryStreamBridge


class DummyAgent:
    async def astream(self, graph_input, config=None, stream_mode=None, subgraphs=False):
        yield {
            "type": "task_started",
            "task_id": "verification-subtask",
            "description": "offline verification",
        }


@pytest.mark.asyncio
async def test_interrupted_finalizing_clear_still_publishes_stream_end(monkeypatch):
    manager = RunManager(store=MemoryRunStore())
    record = await manager.create_or_reject("verify-9919")
    await manager.set_finalizing(record.run_id, True)

    bridge = MemoryStreamBridge()
    publish_end_calls = []
    original_publish_end = bridge.publish_end

    async def tracked_publish_end(run_id):
        publish_end_calls.append(run_id)
        await original_publish_end(run_id)

    monkeypatch.setattr(bridge, "publish_end", tracked_publish_end)

    original_set_finalizing = manager.set_finalizing

    async def interrupt_clearing(run_id, finalizing):
        await original_set_finalizing(run_id, finalizing)
        if not finalizing:
            raise asyncio.CancelledError("second finalization cancellation")

    monkeypatch.setattr(manager, "set_finalizing", interrupt_clearing)

    cleanup_tasks = []
    original_create = worker_module._create_contextless_task

    def track_cleanup(coro):
        task = original_create(coro)
        cleanup_tasks.append(task)
        return task

    monkeypatch.setattr(worker_module, "_create_contextless_task", track_cleanup)

    worker = asyncio.create_task(
        run_agent(
            bridge,
            manager,
            record,
            ctx=RunContext(
                checkpointer=None,
                event_store=MemoryRunEventStore(),
                thread_store=None,
                on_run_completed=AsyncMock(),
            ),
            agent_factory=lambda *, config: DummyAgent(),
            graph_input={},
            config={},
            stream_modes=["custom"],
        )
    )
    record.task = worker

    try:
        done, _ = await asyncio.wait({worker}, timeout=5)
        assert done, "worker did not settle after interrupted finalization"
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert publish_end_calls == [record.run_id], "stream end was not published after finalization interruption"
    finally:
        if not worker.done():
            worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        for task in cleanup_tasks:
            task.cancel()
        await asyncio.gather(*cleanup_tasks, return_exceptions=True)
