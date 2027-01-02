"""Regression tests for graceful run-task drain on Gateway shutdown.

Guards bytedance/deer-flow issue #3373:

    psycopg_pool.PoolClosed: the pool 'pool-1' is already closed

Root cause: chat runs are fire-and-forget background ``asyncio`` tasks
(``app/gateway/services.py`` -> ``asyncio.create_task(run_agent(...))``) owned
by nobody. On shutdown, ``langgraph_runtime``'s ``AsyncExitStack`` tore down the
checkpointer's postgres pool while those tasks were still mid-graph. langgraph's
``AsyncPregelLoop._checkpointer_put_after_previous`` then ran its
``finally: await checkpointer.aput(...)`` against the already-closed pool.

Fix: ``RunManager.shutdown()`` cancels and *bounded*-awaits every in-flight run,
and ``langgraph_runtime`` calls it BEFORE the ``AsyncExitStack`` closes the
checkpointer — so the final checkpoint write lands while the pool is still open.
The drain must stay bounded (a stuck run must not hang the worker, the
precondition for the signal-reentrancy deadlock guarded by
``app.gateway.app._SHUTDOWN_HOOK_TIMEOUT_SECONDS``).
"""

from __future__ import annotations

import asyncio
import logging
import operator
from contextlib import asynccontextmanager, suppress
from types import SimpleNamespace
from typing import Annotated, TypedDict
from unittest.mock import AsyncMock

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from deerflow.runtime import RunManager, RunStatus
from deerflow.runtime.runs.store.memory import MemoryRunStore


# Module-level so langgraph's get_type_hints (which resolves annotations against
# module globals under `from __future__ import annotations`) can see Annotated.
class _CountState(TypedDict):
    count: Annotated[int, operator.add]


class _CloseableSaver(InMemorySaver):
    """InMemorySaver that fails writes once closed, like a closed pool."""

    def __init__(self) -> None:
        super().__init__()
        self._closed = False
        self.writes_after_close: list[str] = []

    def close(self) -> None:
        self._closed = True

    async def aput(self, *args, **kwargs):
        if self._closed:
            self.writes_after_close.append("aput")
            raise RuntimeError("checkpointer is closed")
        return await super().aput(*args, **kwargs)

    async def aput_writes(self, *args, **kwargs):
        if self._closed:
            self.writes_after_close.append("aput_writes")
            raise RuntimeError("checkpointer is closed")
        return await super().aput_writes(*args, **kwargs)


@pytest.mark.asyncio
async def test_shutdown_cancels_and_awaits_inflight_run():
    """shutdown() cancels the in-flight task, waits for it, marks it interrupted."""
    rm = RunManager()
    record = await rm.create("t-drain")
    await rm.set_status(record.run_id, RunStatus.running)

    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def worker() -> None:
        try:
            started.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    record.task = asyncio.create_task(worker())
    try:
        await asyncio.wait_for(started.wait(), timeout=10)

        await rm.shutdown(timeout=5.0)

        assert record.task.done()
        assert cancelled.is_set()
        assert record.status == RunStatus.interrupted
    finally:
        if not record.task.done():
            record.task.cancel()
            with suppress(asyncio.CancelledError):
                await record.task


@pytest.mark.asyncio
async def test_shutdown_is_bounded_when_run_ignores_cancellation():
    """A run that swallows cancellation must not make shutdown() hang."""
    rm = RunManager()
    record = await rm.create("t-stubborn")
    await rm.set_status(record.run_id, RunStatus.running)

    started = asyncio.Event()
    stop = asyncio.Event()

    async def stubborn() -> None:
        started.set()
        while not stop.is_set():
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                if stop.is_set():
                    raise
                # else: swallow — simulates a run stuck in slow cleanup

    record.task = asyncio.create_task(stubborn())
    try:
        await asyncio.wait_for(started.wait(), timeout=10)

        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await rm.shutdown(timeout=0.3)
        elapsed = loop.time() - t0

        assert elapsed < 2.0, f"shutdown took {elapsed:.2f}s; drain is not bounded"
    finally:
        # cleanup the deliberately-stubborn task
        stop.set()
        record.task.cancel()
        with suppress(asyncio.CancelledError):
            await record.task


@pytest.mark.asyncio
async def test_shutdown_is_noop_without_inflight_runs():
    """shutdown() on an idle manager completes cleanly and is idempotent."""
    rm = RunManager()
    # already-finished runs must not be re-cancelled or error out
    record = await rm.create("t-done")
    await rm.set_status(record.run_id, RunStatus.success)
    await rm.shutdown(timeout=1.0)
    await rm.shutdown(timeout=1.0)
    assert record.status == RunStatus.success


@pytest.mark.asyncio
async def test_shutdown_rejects_admission_during_drain(monkeypatch):
    """Another thread cannot admit a Run while a cancelled worker is cleaning up."""
    from uuid import uuid4

    import httpx
    from _router_auth_helpers import make_authed_test_app
    from langgraph.store.memory import InMemoryStore

    from app.gateway.auth.models import User
    from app.gateway.routers.thread_runs import router
    from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
    from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore
    from deerflow.runtime import MemoryStreamBridge
    from deerflow.runtime.events.store.memory import MemoryRunEventStore

    user = User(id=uuid4(), email="drain@example.com", password_hash="unused")
    app = make_authed_test_app(user_factory=lambda: user, bind_current_user=True)
    app.include_router(router)
    manager = app.state.run_manager = RunManager(store=MemoryRunStore())
    app.state.checkpointer = InMemorySaver()
    app.state.stream_bridge = MemoryStreamBridge()
    app.state.run_event_store = MemoryRunEventStore()
    app.state.store = InMemoryStore()
    app.state.thread_store = MemoryThreadMetaStore(app.state.store)
    await app.state.thread_store.create("new-thread", user_id=str(user.id))
    monkeypatch.setattr("app.gateway.services.resolve_agent_factory", lambda *args, **kwargs: object())
    monkeypatch.setattr("app.gateway.services.run_agent", AsyncMock())
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def worker():
        started.set()
        try:
            await release.wait()
        finally:
            cleaning.set()
            await release.wait()

    record = await manager.create("old-thread")
    await manager.set_status(record.run_id, RunStatus.running)
    set_app_config(AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}}))
    record.task = asyncio.create_task(worker())
    shutdown = asyncio.create_task(manager.shutdown(timeout=5.0))
    try:
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await asyncio.wait_for(cleaning.wait(), timeout=2.0)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/threads/new-thread/runs", json={"input": {"messages": [{"role": "user", "content": "hello"}]}})
        assert not shutdown.done()
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "gateway_draining"
        assert response.headers["Retry-After"] == "5"
        assert not await manager.list_by_thread("new-thread", user_id=str(user.id))
    finally:
        release.set()
        await asyncio.gather(record.task, shutdown, return_exceptions=True)
        for late in await manager.list_by_thread("new-thread", user_id=str(user.id)):
            if late.task is not None:
                await asyncio.gather(late.task, return_exceptions=True)
        reset_app_config()


@pytest.fixture
def runtime_probes(monkeypatch):
    """Observe resource teardown around a real runtime with in-memory persistence."""
    from fastapi import FastAPI

    from deerflow.extensions.registry import ExtensionRegistry

    events: list[str] = []

    @asynccontextmanager
    async def probe_checkpointer(_config):
        try:
            yield object()
        finally:
            events.append("checkpointer_closed")

    @asynccontextmanager
    async def fake_stream_bridge(_config):
        try:
            yield object()
        finally:
            events.append("stream_bridge_closed")

    @asynccontextmanager
    async def fake_store(_config):
        try:
            yield object()
        finally:
            events.append("store_closed")

    async def fake_init_engine(_db):
        events.append("engine_initialized")

    def fake_session_factory():
        events.append("session_factory_resolved")
        return None

    async def fake_close_engine():
        events.append("engine_closed")

    def spy_set_extension_notify_loop(loop):  # noqa: ANN001
        assert loop is asyncio.get_running_loop()
        events.append("extension_loop_set")

    def spy_reset_extension_notify_loop():
        events.append("extension_loop_reset")

    monkeypatch.setattr("deerflow.runtime.checkpointer.async_provider.make_checkpointer", probe_checkpointer)
    monkeypatch.setattr("deerflow.runtime.make_stream_bridge", fake_stream_bridge)
    monkeypatch.setattr("deerflow.runtime.make_store", fake_store)
    monkeypatch.setattr("deerflow.persistence.engine.init_engine_from_config", fake_init_engine)
    monkeypatch.setattr("deerflow.persistence.engine.close_engine", fake_close_engine)
    monkeypatch.setattr("deerflow.persistence.engine.get_session_factory", fake_session_factory)
    monkeypatch.setattr("deerflow.runtime.events.store.make_run_event_store", lambda _cfg, **_kwargs: object())
    monkeypatch.setattr("deerflow.persistence.thread_meta.make_thread_store", lambda _sf, _store: object())
    monkeypatch.setattr("deerflow.extensions.notify.set_extension_notify_loop", spy_set_extension_notify_loop)
    monkeypatch.setattr("deerflow.extensions.notify.reset_extension_notify_loop", spy_reset_extension_notify_loop)

    app = FastAPI()
    registry = ExtensionRegistry()

    class _Service:
        async def start(self, _deps):
            events.append("service_started")

        async def stop(self):
            events.append("service_stopped")

    with registry.attributed_to("service:install"):
        registry.service(_Service())
    app.state.extensions = registry.build()
    startup_config = SimpleNamespace(database=SimpleNamespace(backend="memory", checkpoint_channel_mode="full", checkpoint_delta=SimpleNamespace(snapshot_frequency=10)), run_events=None)

    return app, startup_config, events


@pytest.mark.asyncio
async def test_langgraph_runtime_yielded_drain_runs_is_idempotent_before_exit(runtime_probes, monkeypatch):
    from app.gateway.deps import langgraph_runtime

    app, startup_config, events = runtime_probes
    started = asyncio.Event()
    release = asyncio.Event()

    async def worker():
        started.set()
        await asyncio.wait_for(release.wait(), timeout=10.0)

    async with langgraph_runtime(app, startup_config) as drain_runs:
        manager = app.state.run_manager
        shutdown = AsyncMock(wraps=manager.shutdown)
        monkeypatch.setattr(manager, "shutdown", shutdown)
        record = await manager.create("t-explicit-drain")
        await manager.set_status(record.run_id, RunStatus.running)
        task = record.task = asyncio.create_task(worker())
        try:
            await asyncio.wait_for(started.wait(), timeout=10)
            assert app.state.agent_runs_host.active is True
            await drain_runs()
            assert app.state.agent_runs_host.active is False
            assert task.cancelled()
            assert record.status == RunStatus.interrupted
            shutdown.assert_awaited_once()

            await drain_runs()
            shutdown.assert_awaited_once()
            assert "checkpointer_closed" not in events
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    shutdown.assert_awaited_once()
    assert "checkpointer_closed" in events


@pytest.mark.asyncio
async def test_langgraph_runtime_drains_runs_before_closing_checkpointer(runtime_probes, monkeypatch):
    """Without an explicit drain, exit drains runs before tearing down services."""
    from app.gateway.deps import langgraph_runtime

    app, startup_config, events = runtime_probes

    async def spy_shutdown(self, *, timeout):  # noqa: ANN001
        events.append("runs_drained")

    monkeypatch.setattr(RunManager, "shutdown", spy_shutdown)
    async with langgraph_runtime(app, startup_config):
        pass

    assert "runs_drained" in events, "langgraph_runtime never drained in-flight runs on shutdown"
    assert "service_started" in events
    assert "service_stopped" in events
    assert "checkpointer_closed" in events
    assert events.index("engine_initialized") < events.index("session_factory_resolved")
    assert events.index("session_factory_resolved") < events.index("service_started")
    assert events.index("runs_drained") < events.index("service_stopped")
    assert events.index("service_stopped") < events.index("store_closed")
    assert events.index("store_closed") < events.index("checkpointer_closed")
    assert events.index("checkpointer_closed") < events.index("engine_closed")
    assert events.index("engine_closed") < events.index("stream_bridge_closed")
    assert events[0] == "extension_loop_set"
    assert events.index("stream_bridge_closed") < events.index("extension_loop_reset"), f"extension loop reset must be the final runtime teardown; got order {events}"


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_error", [RuntimeError("startup failed"), asyncio.CancelledError()])
async def test_langgraph_runtime_resets_extension_loop_when_startup_exits_early(monkeypatch, startup_error):
    """A partial startup must not leave a stale process-wide loop binding."""
    from fastapi import FastAPI

    from app.gateway.deps import langgraph_runtime

    events: list[str] = []

    @asynccontextmanager
    async def failing_stream_bridge(_config):
        raise startup_error
        yield  # pragma: no cover - makes this an async context manager

    def spy_set_extension_notify_loop(loop):  # noqa: ANN001
        assert loop is asyncio.get_running_loop()
        events.append("extension_loop_set")

    def spy_reset_extension_notify_loop():
        events.append("extension_loop_reset")

    monkeypatch.setattr("deerflow.runtime.make_stream_bridge", failing_stream_bridge)
    monkeypatch.setattr("deerflow.extensions.notify.set_extension_notify_loop", spy_set_extension_notify_loop)
    monkeypatch.setattr("deerflow.extensions.notify.reset_extension_notify_loop", spy_reset_extension_notify_loop)

    app = FastAPI()
    startup_config = SimpleNamespace(
        database=SimpleNamespace(
            backend="memory",
            checkpoint_channel_mode="full",
            checkpoint_delta=SimpleNamespace(snapshot_frequency=10),
        ),
    )

    with pytest.raises(type(startup_error)):
        async with langgraph_runtime(app, startup_config):
            pass

    assert events == ["extension_loop_set", "extension_loop_reset"]


@pytest.mark.asyncio
async def test_drain_flushes_real_graph_checkpoint_before_close():
    """End-to-end #3373 guard with a REAL langgraph graph + checkpointer.

    A real run is driven through ``graph.astream`` in a background task, then
    ``RunManager.shutdown()`` drains it. The checkpointer raises once closed
    (mirroring ``psycopg_pool.PoolClosed``). Closing only happens AFTER the
    drain — as the gateway's AsyncExitStack does. The drain must let langgraph
    flush its final checkpoint while the checkpointer is still open, so no write
    lands against a closed checkpointer.

    Unlike the unit/spy tests above, this exercises the real langgraph
    checkpoint-put machinery, so a future langgraph change that cancels (rather
    than awaits) its checkpoint-put task on executor exit would fail this test
    instead of silently regressing #3373.
    """
    from langgraph.graph import END, START, StateGraph

    async def slow(_state: _CountState) -> dict:
        await asyncio.sleep(0.1)
        return {"count": 1}

    saver = _CloseableSaver()
    builder = StateGraph(_CountState)
    for name in ("a", "b", "c"):
        builder.add_node(name, slow)
    builder.add_edge(START, "a")
    builder.add_edge("a", "b")
    builder.add_edge("b", "c")
    builder.add_edge("c", END)
    graph = builder.compile(checkpointer=saver)

    rm = RunManager()
    record = await rm.create("t-e2e")
    await rm.set_status(record.run_id, RunStatus.running)
    thread_cfg = {"configurable": {"thread_id": "t-e2e"}}

    started = asyncio.Event()

    async def run() -> None:
        started.set()
        async for _ in graph.astream({"count": 0}, config=thread_cfg):
            pass

    record.task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(started.wait(), timeout=10)

        # Deterministically wait until the run is genuinely in-flight — poll for
        # the first persisted checkpoint instead of a fixed sleep (avoids CI
        # flakiness on slow runners / under event-loop contention).
        async def _await_first_checkpoint() -> None:
            while (await saver.aget_tuple(thread_cfg)) is None:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(_await_first_checkpoint(), timeout=5.0)

        # The fix: drain while the checkpointer is still open ...
        await rm.shutdown(timeout=5.0)
        # ... and only then close it (mirrors langgraph_runtime's ExitStack).
        saver.close()

        assert saver.writes_after_close == [], f"a checkpoint write raced a closed checkpointer: {saver.writes_after_close}"
        # The final checkpoint landed before close.
        snapshot = await saver.aget_tuple(thread_cfg)
        assert snapshot is not None
    finally:
        if not record.task.done():
            record.task.cancel()
            with suppress(asyncio.CancelledError):
                await record.task


@pytest.mark.asyncio
async def test_shutdown_preserves_status_of_run_completed_during_drain():
    """A run that finishes (e.g. success) during the drain window must keep its
    real terminal status — shutdown must not blanket-overwrite it to
    ``interrupted`` in memory or in the store (Copilot review on PR #3381)."""
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    rm = RunManager(store=store)
    record = await rm.create("t-complete")
    await rm.set_status(record.run_id, RunStatus.running)

    async def worker() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # The run had effectively finished; swallow the cancellation and
            # record success, like a run that completed in the same tick the
            # shutdown cancelled it.
            pass
        await rm.set_status(record.run_id, RunStatus.success)

    record.task = asyncio.create_task(worker())
    try:
        await asyncio.sleep(0)  # let the task reach its await point

        await rm.shutdown(timeout=5.0)

        assert record.status == RunStatus.success, f"shutdown overwrote in-memory status: {record.status}"
        persisted = await store.get(record.run_id)
        assert persisted is not None and persisted["status"] == "success", f"shutdown overwrote persisted status: {persisted}"
    finally:
        if not record.task.done():
            record.task.cancel()
            with suppress(asyncio.CancelledError):
                await record.task


@pytest.mark.asyncio
async def test_shutdown_awaits_staged_terminal_finalization_without_cancelling():
    """shutdown() must drain runs whose terminal status is staged in memory.

    With an event store the worker stages its terminal status (in memory,
    ``terminal_commit_pending=True``) and keeps finalizing: journal flush,
    delivery receipt, workspace scan, the duration checkpoint write and the
    deferred terminal commit. ``langgraph_runtime`` closes the checkpointer
    right after ``shutdown()``, so a finalizing run that is not drained can
    still write its duration checkpoint against a closed pool (#3373 class).
    The run must be awaited — never cancelled, which would skip the terminal
    tail (#5542) — and its staged status must survive the drain.
    """
    rm = RunManager()
    record = await rm.create("t-finalizing")
    await rm.set_status(record.run_id, RunStatus.running)

    finalizer_started = asyncio.Event()
    allow_finish = asyncio.Event()

    async def finalizer() -> None:
        finalizer_started.set()
        await allow_finish.wait()
        record.terminal_commit_pending = False

    record.task = asyncio.create_task(finalizer())
    try:
        await asyncio.wait_for(finalizer_started.wait(), timeout=10)
        # The worker stages the terminal status before the deferred commit.
        record.status = RunStatus.success
        record.terminal_commit_pending = True

        shutdown_task = asyncio.create_task(rm.shutdown(timeout=5.0))
        # The idle-manager shutdown path has no suspension points, so one
        # scheduler turn is enough for the unfixed code to run to completion;
        # the fixed path parks in ``asyncio.wait`` on the finalizer.
        for _ in range(3):
            await asyncio.sleep(0)
        assert not shutdown_task.done(), "shutdown() returned without awaiting the staged-terminal finalizer"

        allow_finish.set()
        await asyncio.wait_for(shutdown_task, timeout=5.0)

        assert not record.task.cancelled(), "shutdown() cancelled a staged-terminal finalizer"
        assert record.terminal_commit_pending is False
        assert record.status == RunStatus.success, f"shutdown overwrote the staged terminal status: {record.status}"
    finally:
        if not record.task.done():
            record.task.cancel()
            with suppress(asyncio.CancelledError):
                await record.task


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [RunStatus.success, RunStatus.error])
@pytest.mark.parametrize("barrier", ["terminal_commit_pending", "scheduled_goal_cleanup_pending"])
async def test_shutdown_preserves_staged_terminal_status_after_drain_timeout(monkeypatch, caplog, status, barrier):
    """A blocked terminal tail must survive shutdown's bounded drain untouched."""
    store = MemoryRunStore()
    rm = RunManager(store=store)
    record = await rm.create("t-finalizing-timeout")
    await rm.set_status(record.run_id, RunStatus.running)
    await rm.set_status(record.run_id, status, persist=False)
    setattr(record, barrier, True)
    persist_status = AsyncMock(wraps=rm._persist_status)
    monkeypatch.setattr(rm, "_persist_status", persist_status)

    started = asyncio.Event()
    allow_finish = asyncio.Event()

    async def finalizer() -> None:
        started.set()
        await allow_finish.wait()

    record.task = asyncio.create_task(finalizer())
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        with caplog.at_level(logging.WARNING, logger="deerflow.runtime.runs.manager"):
            await asyncio.wait_for(rm.shutdown(timeout=0.01), timeout=1.0)

        assert not record.task.done()
        assert record.task.cancelling() == 0
        assert not record.abort_event.is_set()
        assert record.status == status
        assert getattr(record, barrier) is True
        persist_status.assert_not_awaited()
        assert (await store.get(record.run_id))["status"] == "running"
        assert "run task(s) still active" in caplog.text
        # Without the finalizing skip, shutdown incorrectly queues this staged
        # record for interrupted persistence, even though the budget is spent.
        assert "before persisting" not in caplog.text
    finally:
        allow_finish.set()
        await asyncio.gather(record.task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [RunStatus.success, RunStatus.error])
async def test_shutdown_warns_when_staged_terminal_finalization_fails(monkeypatch, caplog, status):
    """Surface a lost terminal tail without changing its status or aborting drain."""
    store = MemoryRunStore()
    rm = RunManager(store=store)
    failed = await rm.create("t-finalizing-failed")
    healthy = await rm.create("t-finalizing-healthy")
    for record in (failed, healthy):
        await rm.set_status(record.run_id, RunStatus.running)
        await rm.set_status(record.run_id, status, persist=False)
        record.terminal_commit_pending = True
    persist_status = AsyncMock(wraps=rm._persist_status)
    monkeypatch.setattr(rm, "_persist_status", persist_status)

    drain_started = asyncio.Event()
    allow_finish = asyncio.Event()
    failure = RuntimeError("terminal commit failed")
    stop_heartbeat = rm.stop_heartbeat

    async def observed_stop_heartbeat(*, timeout):
        await stop_heartbeat(timeout=timeout)
        drain_started.set()

    monkeypatch.setattr(rm, "stop_heartbeat", observed_stop_heartbeat)

    async def finalizer(record) -> None:
        await allow_finish.wait()
        if record is failed:
            raise failure
        record.terminal_commit_pending = False

    failed.task = asyncio.create_task(finalizer(failed))
    healthy.task = asyncio.create_task(finalizer(healthy))
    shutdown_task = None
    try:
        with caplog.at_level(logging.WARNING, logger="deerflow.runtime.runs.manager"):
            shutdown_task = asyncio.create_task(rm.shutdown(timeout=1.0))
            await asyncio.wait_for(drain_started.wait(), timeout=10)
            allow_finish.set()
            await asyncio.wait_for(shutdown_task, timeout=1.0)

        assert failed.task.exception() is failure
        assert failed.status == status
        assert failed.terminal_commit_pending is True
        assert (await store.get(failed.run_id))["status"] == "running"
        assert healthy.task.done() and not healthy.task.cancelled()
        assert healthy.terminal_commit_pending is False
        assert healthy.status == status
        persist_status.assert_not_awaited()
        warnings = [entry for entry in caplog.records if entry.levelno == logging.WARNING]
        assert len(warnings) == 1
        warning = warnings[0]
        assert failed.run_id in warning.getMessage()
        assert healthy.run_id not in warning.getMessage()
        assert status.value in warning.getMessage()
        assert warning.exc_info is not None and warning.exc_info[1] is failure
    finally:
        allow_finish.set()
        tasks = [failed.task, healthy.task]
        if shutdown_task is not None:
            tasks.append(shutdown_task)
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_shutdown_surfaces_failed_interrupted_persist(caplog):
    """A failed interrupted-status persist during the drain must be surfaced (with
    the run_id), not silently swallowed by the gather (maintainer review on
    PR #3381)."""
    import logging

    from deerflow.runtime.runs.store.memory import MemoryRunStore

    class _FailingStore(MemoryRunStore):
        async def update_status(self, *args, **kwargs):
            raise RuntimeError("store unavailable")

    rm = RunManager(store=_FailingStore())
    record = await rm.create("t-failpersist")
    record.status = RunStatus.running  # set in memory; the failing store is exercised by the drain

    started = asyncio.Event()

    async def worker() -> None:
        started.set()
        await asyncio.Event().wait()  # blocks until cancelled by the drain

    record.task = asyncio.create_task(worker())
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        with caplog.at_level(logging.WARNING, logger="deerflow.runtime.runs.manager"):
            await rm.shutdown(timeout=5.0)
        assert "Could not persist interrupted status for run" in caplog.text, caplog.text
    finally:
        if not record.task.done():
            record.task.cancel()
            with suppress(asyncio.CancelledError):
                await record.task


@pytest.mark.asyncio
async def test_shutdown_executes_a_durable_rollback_accepted_before_drain():
    """A rollback the store accepted before shutdown must be executed by the
    draining worker, not overwritten with interrupt: the durable row would
    otherwise advertise an accepted rollback that nobody ever performs, and
    owner/peer retries would disagree on the same run."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from deerflow.config.run_ownership_config import RunOwnershipConfig
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.manager import CancelOutcome
    from deerflow.runtime.runs.worker import RunContext, run_agent

    store = MemoryRunStore()
    ownership = RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=10)
    owner = RunManager(store=store, worker_id="worker-a", run_ownership_config=ownership)
    peer = RunManager(store=store, worker_id="worker-b", run_ownership_config=ownership)
    record = await owner.create_or_reject("t-shutdown-rollback")
    bridge = SimpleNamespace(publish=AsyncMock(), publish_end=AsyncMock(), cleanup=AsyncMock())
    started = asyncio.Event()
    release = asyncio.Event()

    class _BlockingAgent:
        async def astream(self, graph_input, config=None, stream_mode=None, subgraphs=False):
            del graph_input, config, stream_mode, subgraphs
            started.set()
            await release.wait()
            yield {"messages": []}

    task = asyncio.create_task(
        run_agent(
            bridge,
            owner,
            record,
            ctx=RunContext(checkpointer=None, event_store=MemoryRunEventStore()),
            agent_factory=lambda **_kwargs: _BlockingAgent(),
            graph_input={},
            config={},
        )
    )
    record.task = task
    await asyncio.wait_for(started.wait(), timeout=5)

    # A peer's rollback is durably accepted; the owner's heartbeat has not
    # delivered it when shutdown begins.
    assert await peer.cancel(record.run_id, action="rollback") == CancelOutcome.requested
    shutdown_task = asyncio.create_task(owner.shutdown(timeout=5))
    await asyncio.sleep(0.1)
    release.set()
    await asyncio.wait_for(task, timeout=10)
    await asyncio.wait_for(shutdown_task, timeout=15)

    assert record.abort_action == "rollback"
    stored = await store.get(record.run_id)
    assert stored["cancel_action"] == "rollback"
    # The accepted rollback was executed: the run finalized as error.
    assert stored["status"] == "error"
    assert stored["error"] == "Rolled back by user"
    assert record.status == RunStatus.error
    # Both workers agree the rollback is finished, not pending forever.
    assert await peer.cancel(record.run_id, action="rollback") == CancelOutcome.not_cancellable
    assert await owner.cancel(record.run_id, action="rollback") == CancelOutcome.not_cancellable


@pytest.mark.asyncio
async def test_shutdown_keeps_a_locally_delivered_rollback_action():
    """shutdown() must not rewrite abort_action on a run whose rollback was
    already delivered locally: the worker's cancellation handler restores the
    checkpoint from that field."""
    store = MemoryRunStore()
    rm = RunManager(store=store)
    record = await rm.create("t-delivered-rollback")
    await rm.set_status(record.run_id, RunStatus.running)
    await rm.cancel(record.run_id, action="rollback")
    assert record.abort_action == "rollback"

    async def worker() -> None:
        with suppress(asyncio.CancelledError):
            await asyncio.Event().wait()

    record.task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    # The delivered cancel is not signalled again, so shutdown waits out this budget.
    await rm.shutdown(timeout=0.1)
    assert record.abort_action == "rollback"


@pytest.mark.asyncio
async def test_shutdown_slow_winner_lookup_still_signals_and_drains_workers():
    """A store slower than the drain budget must not starve cancellation:
    the winner lookup gets a bounded slice, and the worker still receives its
    signal and finishes cleanup before shutdown returns. The read hangs past
    every budget in play, so an uncapped lookup consumes the whole drain
    window before signalling."""
    from deerflow.config.run_ownership_config import RunOwnershipConfig

    class _HangingReadStore(MemoryRunStore):
        async def get(self, run_id, **kwargs):
            await asyncio.sleep(3600)
            return await super().get(run_id, **kwargs)

    store = _HangingReadStore()
    rm = RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=0))
    record = await rm.create_or_reject("t-slow-lookup")
    await rm.set_status(record.run_id, RunStatus.running)
    signalled = asyncio.Event()
    cleaned = asyncio.Event()

    async def worker() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            signalled.set()
            await asyncio.sleep(0.03)  # cleanup the gateway must not cut off
            cleaned.set()
            raise

    record.task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    await rm.shutdown(timeout=0.5)
    assert signalled.is_set(), "slow store lookup consumed the budget before signalling"
    assert cleaned.is_set(), "shutdown returned while worker cleanup was still running"
    assert record.status == RunStatus.interrupted


@pytest.mark.asyncio
async def test_shutdown_drains_worker_that_staged_terminal_during_winner_lookup():
    """A worker staging its terminal status while shutdown awaits the store
    must be reclassified as finalizing under the lock: drained, not cancelled
    from the stale pre-read snapshot, and its staged result must survive.
    The worker keeps finalizing past the lookup, so a pre-await classification
    still sees it as running and cancels it."""
    from deerflow.config.run_ownership_config import RunOwnershipConfig

    lookup_entered = asyncio.Event()

    class _PausedReadStore(MemoryRunStore):
        async def get(self, run_id, **kwargs):
            lookup_entered.set()
            await asyncio.sleep(0.12)
            return await super().get(run_id, **kwargs)

    store = _PausedReadStore()
    rm = RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=0))
    record = await rm.create_or_reject("t-stage-during-lookup")
    await rm.set_status(record.run_id, RunStatus.running)

    async def worker() -> None:
        await lookup_entered.wait()
        # Stage success while shutdown is awaiting the store, then keep
        # finalizing (duration/receipt writes) well past the lookup so the
        # post-await reclassification is the only thing that can spare it.
        await rm.set_status(record.run_id, RunStatus.success)
        await asyncio.sleep(0.3)

    record.task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    await rm.shutdown(timeout=2.0)
    assert record.status == RunStatus.success, f"staged success was overwritten: {record.status}"
    assert not record.task.cancelled(), "newly finalizing worker was cancelled from the stale snapshot"
    persisted = await store.get(record.run_id)
    assert persisted["status"] == "success"


@pytest.mark.asyncio
async def test_shutdown_signals_the_winner_when_peer_rollback_races_the_lookup():
    """A peer cancel accepted while shutdown's winner read is parked must
    still reach the draining worker end to end: the worker executes the
    durable rollback, the row records it, and retries fail closed. This pins
    the delivery path, not the read's snapshot timing — a rollback committed
    after the read's snapshot but before signalling is a pre-existing narrow
    window (identical on the pre-fix code) bounded by lease recovery."""
    from deerflow.config.run_ownership_config import RunOwnershipConfig
    from deerflow.runtime.runs.manager import CancelOutcome

    lookup_entered = asyncio.Event()
    peer_starting = asyncio.Event()
    peer_accepted = asyncio.Event()

    class _PausedReadStore(MemoryRunStore):
        async def get(self, run_id, **kwargs):
            # Pause shutdown's winner read only; once the peer begins its
            # cancel (which also reads the row), reads pass through so the
            # peer can accept the rollback while shutdown's read is parked.
            if not peer_starting.is_set():
                lookup_entered.set()
                await peer_accepted.wait()
            return await super().get(run_id, **kwargs)

    store = _PausedReadStore()
    cfg = RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=0)
    owner = RunManager(store=store, worker_id="owner", run_ownership_config=cfg)
    peer = RunManager(store=store, worker_id="peer", run_ownership_config=cfg)
    record = await owner.create_or_reject("t-race-lookup")
    await owner.set_status(record.run_id, RunStatus.running)

    async def worker() -> None:
        with suppress(asyncio.CancelledError):
            await asyncio.Event().wait()

    record.task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    shutdown_task = asyncio.create_task(owner.shutdown(timeout=2))
    try:
        await asyncio.wait_for(lookup_entered.wait(), timeout=10)
        # The peer's rollback lands while shutdown's read is in flight.
        peer_starting.set()
        assert await peer.cancel(record.run_id, action="rollback") == CancelOutcome.requested
        peer_accepted.set()
        await asyncio.wait_for(shutdown_task, timeout=5)
    finally:
        peer_starting.set()
        peer_accepted.set()
        if not shutdown_task.done():
            await asyncio.wait_for(shutdown_task, timeout=5)
    assert record.abort_action == "rollback", "shutdown signalled interrupt over the durable rollback winner"
    row = await store.get(record.run_id)
    assert row["cancel_action"] == "rollback"


@pytest.mark.asyncio
async def test_shutdown_timeout_keeps_winners_that_already_returned():
    """One hanging row must not discard the winners other reads already
    returned: a run whose durable rollback was read before the lookup timeout
    still executes rollback, while the unread run falls back to interrupt."""
    from deerflow.config.run_ownership_config import RunOwnershipConfig
    from deerflow.runtime.runs.manager import CancelOutcome

    class _OneSlowReadStore(MemoryRunStore):
        async def get(self, run_id, **kwargs):
            if run_id == "t-slow-row":
                await asyncio.sleep(3600)
            return await super().get(run_id, **kwargs)

    store = _OneSlowReadStore()
    cfg = RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=0)
    owner = RunManager(store=store, worker_id="owner", run_ownership_config=cfg)
    peer = RunManager(store=store, worker_id="peer", run_ownership_config=cfg)
    fast = await owner.create_or_reject("t-fast-row", run_id="t-fast-row")
    slow = await owner.create_or_reject("t-slow-row", run_id="t-slow-row")
    await owner.set_status(fast.run_id, RunStatus.running)
    await owner.set_status(slow.run_id, RunStatus.running)
    # The fast run's rollback is durably accepted before the drain begins.
    assert await peer.cancel(fast.run_id, action="rollback") == CancelOutcome.requested

    async def worker() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Mirror run_agent's cancellation handler: re-raise so the drain
            # attributes the interrupted outcome instead of a natural exit.
            raise

    fast.task = asyncio.create_task(worker())
    slow.task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    await owner.shutdown(timeout=0.5)
    assert fast.abort_action == "rollback", "the already-read rollback winner was discarded by the lookup timeout"
    assert slow.abort_action == "interrupt"
    assert fast.status == RunStatus.interrupted
    assert slow.status == RunStatus.interrupted


@pytest.mark.asyncio
async def test_shutdown_does_not_poison_completion_of_run_finishing_inside_drain():
    """Graceful shutdown must not claim the cancel slot: a run whose terminal
    tail (receipt/duration writes, deferred commit) overlaps the drain keeps
    its real success. The worker mirrors the production finalizer shape — a
    named shielded task whose completion CAS runs after shutdown signalled
    the host — with heartbeat enabled so the owner-guarded CAS is live."""
    from deerflow.config.run_ownership_config import RunOwnershipConfig

    store = MemoryRunStore()
    cfg = RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=0)
    rm = RunManager(store=store, worker_id="owner", run_ownership_config=cfg)
    record = await rm.create_or_reject("t-finishing-inside-drain")
    await rm.set_status(record.run_id, RunStatus.running)
    finishing = asyncio.Event()

    async def finalize() -> None:
        # The graph already completed; the terminal tail is still writing.
        await asyncio.sleep(0.05)
        action = await rm.set_status_if_not_cancelled(record.run_id, RunStatus.success)
        if action is not None:
            await rm.set_status(record.run_id, RunStatus.interrupted)

    async def host() -> None:
        await finishing.wait()
        finalizer = asyncio.create_task(finalize(), name=f"run-finalization-{record.run_id}")
        deferred = None
        while True:  # mirror _drain_run_finalization
            try:
                await asyncio.shield(finalizer)
                break
            except asyncio.CancelledError as exc:
                deferred = exc
        if deferred is not None:
            raise deferred

    record.task = asyncio.create_task(host())
    await asyncio.sleep(0)
    finishing.set()
    await asyncio.sleep(0)  # host parks on the shield; shutdown lands mid-tail
    await rm.shutdown(timeout=2.0)
    row = await store.get(record.run_id)
    assert row["cancel_action"] is None, "graceful shutdown claimed the first-action cancel slot"
    assert row["status"] == "success", f"completion inside the drain was poisoned: {row['status']}"
    assert record.status == RunStatus.success


@pytest.mark.asyncio
async def test_shutdown_reads_a_winner_slower_than_a_fixed_cap_but_within_budget():
    """A store slower than a fixed sub-second cap but faster than the drain
    budget must still deliver its durable winner: degrading an accepted
    rollback to interrupt here re-opens the false-acceptance window — the row
    would advertise a rollback nobody executes while peer retries keep
    getting 202. The worker is still mid-graph when shutdown signals, so the
    CancelledError handler (not the completion CAS) decides the outcome."""
    from deerflow.config.run_ownership_config import RunOwnershipConfig
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.manager import CancelOutcome
    from deerflow.runtime.runs.worker import RunContext, run_agent

    class _SlowReadStore(MemoryRunStore):
        async def get(self, run_id, **kwargs):
            await asyncio.sleep(0.4)
            return await super().get(run_id, **kwargs)

    store = _SlowReadStore()
    ownership = RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=10)
    owner = RunManager(store=store, worker_id="worker-a", run_ownership_config=ownership)
    peer = RunManager(store=store, worker_id="worker-b", run_ownership_config=ownership)
    record = await owner.create_or_reject("t-slow-winner")
    bridge = SimpleNamespace(publish=AsyncMock(), publish_end=AsyncMock(), cleanup=AsyncMock())
    started = asyncio.Event()
    release = asyncio.Event()

    class _BlockingAgent:
        async def astream(self, graph_input, config=None, stream_mode=None, subgraphs=False):
            del graph_input, config, stream_mode, subgraphs
            started.set()
            await release.wait()
            yield {"messages": []}

    task = asyncio.create_task(
        run_agent(
            bridge,
            owner,
            record,
            ctx=RunContext(checkpointer=None, event_store=MemoryRunEventStore()),
            agent_factory=lambda **_kwargs: _BlockingAgent(),
            graph_input={},
            config={},
        )
    )
    record.task = task
    await asyncio.wait_for(started.wait(), timeout=5)

    # The rollback is durably accepted before the drain; the winner read
    # takes 0.4s — over any fixed 0.25s cap, inside the 1s drain budget
    # (whose lookup slice is 0.5s). The worker stays blocked past the whole
    # drain, so the CancelledError handler, not the completion CAS, decides
    # the outcome — the path that trusts abort_action without re-arbitrating.
    assert await peer.cancel(record.run_id, action="rollback") == CancelOutcome.requested
    await owner.shutdown(timeout=1.0)
    release.set()
    await asyncio.wait_for(task, timeout=10)

    assert record.abort_action == "rollback", "the readable rollback winner was degraded to interrupt"
    stored = await store.get(record.run_id)
    assert stored["cancel_action"] == "rollback"
    assert stored["status"] == "error", f"accepted rollback was never executed: {stored['status']}"
    assert stored["error"] == "Rolled back by user"
    # The retry must not keep advertising an acceptance nobody can execute.
    assert await peer.cancel(record.run_id, action="rollback") == CancelOutcome.not_cancellable


@pytest.mark.asyncio
async def test_shutdown_retrieves_exception_of_tail_that_crashed_during_lookup(caplog):
    """A terminal tail that stages its status and then crashes while shutdown
    awaits the winner read must stay in the drain: its exception is retrieved
    and warned with the run_id instead of surfacing as a bare 'Task exception
    was never retrieved' at loop teardown."""
    from deerflow.config.run_ownership_config import RunOwnershipConfig

    lookup_entered = asyncio.Event()

    class _PausedReadStore(MemoryRunStore):
        async def get(self, run_id, **kwargs):
            lookup_entered.set()
            await asyncio.sleep(0.12)
            return await super().get(run_id, **kwargs)

    store = _PausedReadStore()
    rm = RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=0))
    record = await rm.create_or_reject("t-crashed-tail")
    await rm.set_status(record.run_id, RunStatus.running)

    async def worker() -> None:
        await lookup_entered.wait()
        await rm.set_status(record.run_id, RunStatus.success)
        await asyncio.sleep(0.01)
        raise RuntimeError("terminal tail crashed")

    record.task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    with caplog.at_level(logging.WARNING, logger="deerflow.runtime.runs.manager"):
        await rm.shutdown(timeout=2.0)
    assert record.task.done() and not record.task.cancelled()
    assert record.task.exception() is not None, "shutdown dropped the crashed tail from the drain"
    assert "failed during terminal finalization on shutdown" in caplog.text, caplog.text
    assert record.run_id in caplog.text


@pytest.mark.asyncio
async def test_shutdown_drains_timed_out_read_cleanup_before_returning():
    """A winner read cancelled by the lookup timeout still owns store
    resources (an async SQL session). Shutdown must keep it in the bounded
    drain so Gateway teardown cannot dispose the persistence engine while
    the session is closing — even when the run worker finishes early and
    budget remains."""
    from deerflow.config.run_ownership_config import RunOwnershipConfig

    read_cancelled = asyncio.Event()
    read_cleanup_done = asyncio.Event()

    class _CleanupAfterCancelStore(MemoryRunStore):
        async def get(self, run_id, **kwargs):
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                read_cancelled.set()
                # Mirror an async session closing after the read was cancelled.
                await asyncio.sleep(0.1)
                read_cleanup_done.set()
                raise
            return await super().get(run_id, **kwargs)

    store = _CleanupAfterCancelStore()
    rm = RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=0))
    record = await rm.create_or_reject("t-read-cleanup")
    await rm.set_status(record.run_id, RunStatus.running)

    async def worker() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise

    record.task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    # Lookup slice is 0.25s of the 0.5s budget; the read is cancelled there,
    # the worker settles immediately, and 0.1s of read cleanup remains —
    # inside the budget, so shutdown must wait for it.
    await rm.shutdown(timeout=0.5)
    assert read_cancelled.is_set(), "the timed-out read was never cancelled"
    assert read_cleanup_done.is_set(), "shutdown returned while the cancelled read was still closing its store session"
    assert record.status == RunStatus.interrupted


@pytest.mark.asyncio
async def test_shutdown_drains_read_cleanup_alongside_self_settling_worker():
    """A worker that stages its own terminal status during the winner lookup
    is reclassified into the drain (not cancelled from the stale snapshot),
    and the timed-out read's cleanup shares the same bounded drain budget:
    both must settle before shutdown returns."""
    from deerflow.config.run_ownership_config import RunOwnershipConfig

    read_cleanup_done = asyncio.Event()

    class _CleanupAfterCancelStore(MemoryRunStore):
        async def get(self, run_id, **kwargs):
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)
                read_cleanup_done.set()
                raise
            return await super().get(run_id, **kwargs)

    store = _CleanupAfterCancelStore()
    rm = RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=0))
    record = await rm.create_or_reject("t-read-cleanup-self-settled")
    await rm.set_status(record.run_id, RunStatus.running)

    async def worker() -> None:
        # Stages success during the lookup; the coroutine is still finishing
        # its own finalization at reclassification, so it joins the drain.
        await asyncio.sleep(0.05)
        await rm.set_status(record.run_id, RunStatus.success)

    record.task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    await rm.shutdown(timeout=0.5)
    assert read_cleanup_done.is_set(), "the drain abandoned the cancelled read's cleanup while the worker settled"
    assert record.status == RunStatus.success


@pytest.mark.asyncio
async def test_shutdown_collects_read_failure_after_drain_budget(caplog):
    """Shutdown remains bounded and logs a read failure that arrives later."""
    from deerflow.config.run_ownership_config import RunOwnershipConfig

    read_cancelled = asyncio.Event()
    allow_cleanup = asyncio.Event()
    read_finished = asyncio.Event()
    read_task = None

    class _SlowCleanupStore(MemoryRunStore):
        async def get(self, run_id, **kwargs):
            nonlocal read_task
            read_task = asyncio.current_task()
            read_task.add_done_callback(lambda _: read_finished.set())
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                read_cancelled.set()
                await allow_cleanup.wait()
                raise RuntimeError("late shutdown read cleanup failure")

    store = _SlowCleanupStore()
    rm = RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=0))
    record = await rm.create_or_reject("t-read-cleanup-overrun")
    await rm.set_status(record.run_id, RunStatus.running)
    record.task = asyncio.create_task(asyncio.Event().wait())

    with caplog.at_level(logging.INFO, logger="deerflow.runtime.runs.manager"):
        try:
            await asyncio.wait_for(rm.shutdown(timeout=0.5), timeout=2.0)
            assert read_cancelled.is_set()
            assert not read_finished.is_set()
            assert record.status == RunStatus.interrupted
            assert "still active after the drain budget" in caplog.text
            assert "run task(s) still active" not in caplog.text
            assert any("1 settled within" in rec.getMessage() for rec in caplog.records)

            allow_cleanup.set()
            await asyncio.wait_for(read_finished.wait(), timeout=10)
            assert caplog.text.count("Shutdown winner read failed during drain") == 1
            assert "late shutdown read cleanup failure" in caplog.text
        finally:
            allow_cleanup.set()
            record.task.cancel()
            await asyncio.gather(record.task, return_exceptions=True)
            if read_task is not None:
                read_task.cancel()
                await asyncio.gather(read_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_shutdown_persists_interrupted_despite_wedged_read_cleanup(caplog):
    """A cancellation-resistant read cleanup must not burn the budget the
    trailing interrupted-status persistence needs: with the rest of the
    store healthy, the durable row must still become interrupted instead of
    staying running for orphan reconciliation to reclaim as error."""
    from deerflow.config.run_ownership_config import RunOwnershipConfig

    read_cancelled = asyncio.Event()
    release_cleanup = asyncio.Event()
    get_calls = 0

    class _WedgedCleanupStore(MemoryRunStore):
        async def get(self, run_id, **kwargs):
            nonlocal get_calls
            get_calls += 1
            if get_calls == 1:
                # The shutdown winner lookup wedges on one pooled connection;
                # its post-cancel session close resists cancellation until
                # after shutdown returns. Every other store op is instant.
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    read_cancelled.set()
                    await release_cleanup.wait()
                    raise
            return await super().get(run_id, **kwargs)

    store = _WedgedCleanupStore()
    rm = RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=0))
    record = await rm.create_or_reject("t-wedged-read-cleanup")
    await rm.set_status(record.run_id, RunStatus.running)

    async def worker() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise

    record.task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    loop = asyncio.get_running_loop()
    started = loop.time()
    with caplog.at_level(logging.WARNING, logger="deerflow.runtime.runs.manager"):
        await rm.shutdown(timeout=1.0)
    elapsed = loop.time() - started
    assert read_cancelled.is_set(), "the wedged lookup read was never cancelled"
    assert elapsed < 3.0, f"shutdown hung past its budget on the wedged cleanup ({elapsed:.2f}s)"
    stored = await store.get(record.run_id)
    assert stored["status"] == "interrupted", f"the wedged read starved the interrupted-status persistence: {stored['status']}"
    assert record.terminal_status_persisted is True
    assert "budget exhausted before persisting" not in caplog.text, caplog.text
    release_cleanup.set()
    # Let the released cleanup task finish so teardown sees no stray I/O.
    for _ in range(10):
        await asyncio.sleep(0)
