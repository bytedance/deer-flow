"""Gateway startup recovery for stale persisted runs."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import anyio
import pytest
from fastapi import FastAPI

import deerflow.runtime as runtime_module
from app.gateway import deps as gateway_deps
from deerflow.config.run_ownership_config import RunOwnershipConfig
from deerflow.persistence import engine as engine_module
from deerflow.persistence import thread_meta as thread_meta_module
from deerflow.runtime import END_SENTINEL, MemoryStreamBridge, RunManager, ThreadOperationKind
from deerflow.runtime.checkpointer import async_provider as checkpointer_module
from deerflow.runtime.events import store as event_store_module
from deerflow.runtime.runs.store.memory import MemoryRunStore


@asynccontextmanager
async def _fake_context(value):
    yield value


class _FakeRunManager:
    """RunManager double that records startup reconciliation calls."""

    instances: list[_FakeRunManager] = []
    recovered_runs = [
        SimpleNamespace(
            run_id="run-1",
            thread_id="thread-1",
            operation_kind=ThreadOperationKind.run,
            user_id="alice",
        )
    ]
    latest_by_thread: dict[str, list[SimpleNamespace]] = {}

    def __init__(
        self,
        *,
        store,
        run_ownership_config=None,
        event_store=None,
        recovery_terminal_publisher=None,
        on_orphans_recovered=None,
    ):
        self.store = store
        self.run_ownership_config = run_ownership_config
        self.event_store = event_store
        self.recovery_terminal_publisher = recovery_terminal_publisher
        self.on_orphans_recovered = on_orphans_recovered
        self.reconcile_calls: list[dict] = []
        self.list_by_thread_calls: list[dict] = []
        self.reserve_calls: list[dict] = []
        self.shutdown_calls: int = 0
        _FakeRunManager.instances.append(self)

    async def reconcile_orphaned_inflight_runs(
        self,
        *,
        error: str,
        before: str | None = None,
        stop_reason: str | None = None,
    ):
        self.reconcile_calls.append({"error": error, "before": before, "stop_reason": stop_reason})
        return self.recovered_runs

    async def list_by_thread(self, thread_id: str, *, user_id=None, limit: int = 100, raise_on_store_error: bool = False):
        self.list_by_thread_calls.append({"thread_id": thread_id, "user_id": user_id, "limit": limit})
        return self.latest_by_thread.get(thread_id, self.recovered_runs[:limit])

    def reserve_thread_operation(
        self,
        thread_id: str,
        *,
        kind: ThreadOperationKind,
        user_id: str | None = None,
    ):
        self.reserve_calls.append({"thread_id": thread_id, "kind": kind, "user_id": user_id})
        return _fake_context(SimpleNamespace(thread_id=thread_id, operation_kind=kind, user_id=user_id))

    async def start_heartbeat(self) -> None:
        pass

    async def stop_heartbeat(self) -> None:
        pass

    async def shutdown(self, *, timeout: float = 5.0) -> None:
        # No in-flight tasks in these startup-recovery tests; langgraph_runtime
        # drains the manager on teardown, so the double must accept the call.
        self.shutdown_calls += 1


class _FakeThreadStore:
    def __init__(self) -> None:
        self.status_updates: list[tuple[str, str, str | None]] = []
        self.records: dict[str, dict] = {}
        self.status_updated = asyncio.Event()

    async def get(self, thread_id: str, *, user_id=None) -> dict | None:
        record = self.records.get(thread_id)
        if record is None or (user_id is not None and record.get("user_id") != user_id):
            return None
        return record

    async def update_status(self, thread_id: str, status: str, *, user_id=None) -> None:
        self.status_updates.append((thread_id, status, user_id))
        record = self.records.get(thread_id)
        if record is not None and (user_id is None or record.get("user_id") == user_id):
            record["status"] = status
        self.status_updated.set()


class _FakeStreamBridge:
    def __init__(self, *, existing_streams: set[str] | None = None) -> None:
        self.publish_end_calls: list[str] = []
        self.cleanup_calls: list[tuple[str, float]] = []
        self.expired_producer_cleanup_calls: list[str] = []
        self._existing_streams: set[str] = existing_streams if existing_streams is not None else set()

    async def stream_exists(self, run_id: str) -> bool:
        return run_id in self._existing_streams

    async def publish_end(self, run_id: str) -> None:
        self.publish_end_calls.append(run_id)

    async def cleanup(self, run_id: str, *, delay: float = 0) -> None:
        self.cleanup_calls.append((run_id, delay))

    async def cleanup_expired_producer(self, run_id: str) -> bool:
        self.expired_producer_cleanup_calls.append(run_id)
        return True


class _RetainedMemoryStreamBridge(MemoryStreamBridge):
    """Memory bridge that records cleanup without deleting test history."""

    def __init__(self) -> None:
        super().__init__()
        self.cleanup_calls: list[tuple[str, float]] = []

    async def cleanup(self, run_id: str, *, delay: float = 0) -> None:
        self.cleanup_calls.append((run_id, delay))


class _DelayedCleanupStreamBridge(_FakeStreamBridge):
    def __init__(self) -> None:
        super().__init__(existing_streams={"run-1"})
        self.delayed_cleanup_started = asyncio.Event()
        self.delayed_cleanup_cancelled = asyncio.Event()

    async def cleanup(self, run_id: str, *, delay: float = 0) -> None:
        self.cleanup_calls.append((run_id, delay))
        if delay <= 0:
            return
        self.delayed_cleanup_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.delayed_cleanup_cancelled.set()
            raise


class _RetryingRecoveredStreamBridge(_FakeStreamBridge):
    producer_lease_retry_delay_seconds = 0

    def __init__(self) -> None:
        super().__init__(existing_streams={"run-1"})
        self.publish_attempts = 0

    async def publish_end(self, run_id: str) -> None:
        self.publish_attempts += 1
        if self.publish_attempts == 1:
            raise RuntimeError("producer still active")
        await super().publish_end(run_id)


class _MissingActiveRecoveredStreamBridge(_RetryingRecoveredStreamBridge):
    def __init__(self) -> None:
        super().__init__()
        self._existing_streams.clear()

    async def cleanup_expired_producer(self, run_id: str) -> bool:
        self.expired_producer_cleanup_calls.append(run_id)
        return False

    async def publish_end(self, run_id: str) -> None:
        self.publish_attempts += 1
        await _FakeStreamBridge.publish_end(self, run_id)


@pytest.mark.anyio
async def test_recovered_run_stream_end_skips_expired_stream():
    """Startup recovery should not recreate an already-expired retained stream."""
    stream_bridge = _FakeStreamBridge(existing_streams=set())

    await gateway_deps._publish_recovered_run_stream_end(
        stream_bridge,
        [SimpleNamespace(run_id="expired-run", thread_id="thread-1")],
    )

    assert stream_bridge.publish_end_calls == []
    assert stream_bridge.cleanup_calls == []
    assert stream_bridge.expired_producer_cleanup_calls == ["expired-run"]


@pytest.mark.anyio
async def test_shutdown_flushes_delayed_recovered_stream_cleanup_immediately():
    """Bridge shutdown must not abandon a delayed cleanup until the stream TTL."""
    stream_bridge = _DelayedCleanupStreamBridge()
    cleanups = await gateway_deps._publish_recovered_run_stream_end(
        stream_bridge,
        [SimpleNamespace(run_id="run-1", thread_id="thread-1")],
        cleanup_delay=60.0,
    )
    cleanup_tasks = {task: run_id for run_id, task in cleanups}
    await asyncio.wait_for(stream_bridge.delayed_cleanup_started.wait(), timeout=0.5)

    await gateway_deps._flush_recovered_stream_cleanups(
        stream_bridge,
        cleanup_tasks,
    )

    assert stream_bridge.delayed_cleanup_cancelled.is_set()
    assert stream_bridge.cleanup_calls == [("run-1", 60.0), ("run-1", 0)]


@pytest.mark.anyio
async def test_recovered_stream_end_retries_after_producer_lease_delay():
    stream_bridge = _RetryingRecoveredStreamBridge()

    cleanups = await gateway_deps._publish_recovered_run_stream_end(
        stream_bridge,
        [SimpleNamespace(run_id="run-1", thread_id="thread-1")],
        cleanup_delay=0,
    )
    await asyncio.gather(*(task for _run_id, task in cleanups))

    assert stream_bridge.publish_attempts == 2
    assert stream_bridge.publish_end_calls == ["run-1"]
    assert stream_bridge.cleanup_calls == [("run-1", 0)]


@pytest.mark.anyio
async def test_missing_recovered_stream_retries_while_producer_is_active():
    stream_bridge = _MissingActiveRecoveredStreamBridge()

    cleanups = await gateway_deps._publish_recovered_run_stream_end(
        stream_bridge,
        [SimpleNamespace(run_id="run-1", thread_id="thread-1")],
        cleanup_delay=0,
    )
    await asyncio.gather(*(task for _run_id, task in cleanups))

    assert stream_bridge.expired_producer_cleanup_calls == ["run-1"]
    assert stream_bridge.publish_attempts == 1
    assert stream_bridge.publish_end_calls == ["run-1"]
    assert stream_bridge.cleanup_calls == [("run-1", 0)]


@pytest.mark.anyio
async def test_periodic_recovery_terminalizes_stream_and_projects_thread_error():
    """Periodic recovery closes the stream and updates the latest thread state."""
    store = MemoryRunStore()
    stream_bridge = _RetainedMemoryStreamBridge()
    thread_store = _FakeThreadStore()
    thread_store.records["thread-1"] = {"status": "running", "user_id": "alice"}
    expired = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
    await store.put(
        "periodic-orphan",
        thread_id="thread-1",
        user_id="alice",
        status="running",
        owner_worker_id="dead-worker",
        lease_expires_at=expired,
        created_at=expired,
    )
    await stream_bridge.publish("periodic-orphan", "values", {"step": 1})

    projector: gateway_deps._PeriodicRecoveredThreadProjector | None = None

    async def terminalize(recovered_runs):
        await gateway_deps._terminalize_recovered_runs(
            stream_bridge,
            recovered_runs,
            cleanup_delay=60.0,
        )
        assert projector is not None
        await projector.project(recovered_runs)

    manager = RunManager(
        store=store,
        worker_id="live-worker",
        run_ownership_config=RunOwnershipConfig(
            heartbeat_enabled=True,
            lease_seconds=30,
            grace_seconds=10,
        ),
        on_orphans_recovered=terminalize,
    )
    projector = gateway_deps._PeriodicRecoveredThreadProjector(manager, thread_store)

    try:
        await manager._reconcile_orphans_periodic()
    finally:
        await projector.close()
    await anyio.sleep(0)
    received = [
        entry
        async for entry in stream_bridge.subscribe(
            "periodic-orphan",
            heartbeat_interval=0.01,
        )
    ]
    await anyio.sleep(0)

    assert received[-1] is END_SENTINEL
    assert stream_bridge.cleanup_calls == [("periodic-orphan", 60.0)]
    assert thread_store.status_updates == [("thread-1", "error", "alice")]


async def _run_periodic_thread_projection(
    store: MemoryRunStore,
    thread_store: _FakeThreadStore,
) -> None:
    projector: gateway_deps._PeriodicRecoveredThreadProjector | None = None

    async def project(recovered_runs):
        assert projector is not None
        await projector.project(recovered_runs)

    manager = RunManager(
        store=store,
        worker_id="live-worker",
        run_ownership_config=RunOwnershipConfig(
            heartbeat_enabled=True,
            lease_seconds=30,
            grace_seconds=10,
        ),
        on_orphans_recovered=project,
    )
    projector = gateway_deps._PeriodicRecoveredThreadProjector(manager, thread_store)
    try:
        await manager._reconcile_orphans_periodic()
    finally:
        await projector.close()


@pytest.mark.anyio
async def test_periodic_recovery_does_not_project_older_run_over_newer_run():
    store = MemoryRunStore()
    thread_store = _FakeThreadStore()
    thread_store.records["thread-1"] = {"status": "running", "user_id": "alice"}
    now = datetime.now(UTC)
    expired = (now - timedelta(seconds=60)).isoformat()
    newer = (now - timedelta(seconds=10)).isoformat()
    await store.put(
        "older-orphan",
        thread_id="thread-1",
        user_id="alice",
        status="running",
        owner_worker_id="dead-worker",
        lease_expires_at=expired,
        created_at=expired,
    )
    await store.put(
        "newer-success",
        thread_id="thread-1",
        user_id="alice",
        status="success",
        created_at=newer,
    )

    await _run_periodic_thread_projection(store, thread_store)

    assert thread_store.status_updates == []


@pytest.mark.anyio
async def test_periodic_recovery_preserves_non_running_thread_status():
    store = MemoryRunStore()
    thread_store = _FakeThreadStore()
    thread_store.records["thread-1"] = {"status": "idle", "user_id": "alice"}
    expired = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
    await store.put(
        "periodic-orphan",
        thread_id="thread-1",
        user_id="alice",
        status="running",
        owner_worker_id="dead-worker",
        lease_expires_at=expired,
        created_at=expired,
    )

    await _run_periodic_thread_projection(store, thread_store)

    assert thread_store.status_updates == []


@pytest.mark.anyio
async def test_periodic_recovery_does_not_overwrite_newer_active_run():
    store = MemoryRunStore()
    thread_store = _FakeThreadStore()
    thread_store.records["thread-1"] = {"status": "running", "user_id": "alice"}
    now = datetime.now(UTC)
    expired = (now - timedelta(seconds=60)).isoformat()
    older = (now - timedelta(seconds=70)).isoformat()
    live_until = (now + timedelta(seconds=60)).isoformat()
    await store.put(
        "older-orphan",
        thread_id="thread-1",
        user_id="alice",
        status="running",
        owner_worker_id="dead-worker",
        lease_expires_at=expired,
        created_at=older,
    )
    await store.put(
        "newer-active",
        thread_id="thread-1",
        user_id="alice",
        status="running",
        owner_worker_id="live-worker",
        lease_expires_at=live_until,
        created_at=expired,
    )

    await _run_periodic_thread_projection(store, thread_store)

    assert thread_store.status_updates == []


@pytest.mark.anyio
async def test_periodic_recovery_retries_after_temporary_reservation_conflict():
    store = MemoryRunStore()
    thread_store = _FakeThreadStore()
    thread_store.records["thread-1"] = {"status": "running", "user_id": "alice"}
    expired = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
    await store.put(
        "periodic-orphan",
        thread_id="thread-1",
        user_id="alice",
        status="running",
        owner_worker_id="dead-worker",
        lease_expires_at=expired,
        created_at=expired,
    )

    manager = RunManager(
        store=store,
        worker_id="live-worker",
        run_ownership_config=RunOwnershipConfig(
            heartbeat_enabled=True,
            lease_seconds=30,
            grace_seconds=10,
        ),
    )
    recovered_runs = await manager.reconcile_orphaned_inflight_runs(
        error=runtime_module.STARTUP_ORPHAN_RECOVERY_ERROR,
        stop_reason=runtime_module.ORPHAN_RECOVERY_STOP_REASON,
    )
    projector = gateway_deps._PeriodicRecoveredThreadProjector(
        manager,
        thread_store,
        retry_delay=0,
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_reservation():
        async with manager.reserve_thread_operation(
            "thread-1",
            kind=ThreadOperationKind.artifact_write,
            user_id="alice",
        ):
            entered.set()
            await release.wait()

    holder = asyncio.create_task(hold_reservation())
    await entered.wait()
    try:
        await projector.project(recovered_runs)
        assert thread_store.status_updates == []

        release.set()
        await holder
        await asyncio.wait_for(thread_store.status_updated.wait(), timeout=5)

        assert thread_store.status_updates == [("thread-1", "error", "alice")]
    finally:
        release.set()
        await asyncio.gather(holder, return_exceptions=True)
        await projector.close()


async def _recover_orphan_with_projector(thread_store: _FakeThreadStore, **projector_kwargs):
    """Reclaim one orphan and return the pieces needed to project it."""
    store = MemoryRunStore()
    thread_store.records["thread-1"] = {"status": "running", "user_id": "alice"}
    expired = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
    await store.put(
        "periodic-orphan",
        thread_id="thread-1",
        user_id="alice",
        status="running",
        owner_worker_id="dead-worker",
        lease_expires_at=expired,
        created_at=expired,
    )
    manager = RunManager(
        store=store,
        worker_id="live-worker",
        run_ownership_config=RunOwnershipConfig(
            heartbeat_enabled=True,
            lease_seconds=30,
            grace_seconds=10,
        ),
    )
    recovered_runs = await manager.reconcile_orphaned_inflight_runs(
        error=runtime_module.STARTUP_ORPHAN_RECOVERY_ERROR,
        stop_reason=runtime_module.ORPHAN_RECOVERY_STOP_REASON,
    )
    projector = gateway_deps._PeriodicRecoveredThreadProjector(manager, thread_store, **projector_kwargs)
    return store, manager, recovered_runs, projector


@pytest.mark.anyio
@pytest.mark.parametrize("failing_call", ["list_by_thread", "get", "update_status"])
async def test_periodic_recovery_retries_after_transient_store_failure(monkeypatch, failing_call):
    """The sweep reports an orphan once, so a store error must not drop its projection."""
    thread_store = _FakeThreadStore()
    store, _, recovered_runs, projector = await _recover_orphan_with_projector(thread_store, retry_delay=0)
    target = store if failing_call == "list_by_thread" else thread_store
    original = getattr(target, failing_call)
    calls = 0

    async def fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("database is locked")
        return await original(*args, **kwargs)

    monkeypatch.setattr(target, failing_call, fail_once)
    try:
        await projector.project(recovered_runs)
        assert thread_store.records["thread-1"]["status"] == "running"

        await asyncio.wait_for(thread_store.status_updated.wait(), timeout=5)

        assert thread_store.status_updates == [("thread-1", "error", "alice")]
    finally:
        await projector.close()


@pytest.mark.anyio
async def test_periodic_recovery_retries_when_conflict_recheck_cannot_read_store(monkeypatch):
    """A failed read during contention is not proof that the recovered run is gone."""
    thread_store = _FakeThreadStore()
    store, manager, recovered_runs, projector = await _recover_orphan_with_projector(thread_store, retry_delay=0)
    original = store.list_by_thread

    async def fail(*args, **kwargs):
        raise RuntimeError("database is locked")

    try:
        async with manager.reserve_thread_operation("thread-1", kind=ThreadOperationKind.artifact_write, user_id="alice"):
            monkeypatch.setattr(store, "list_by_thread", fail)
            await projector.project(recovered_runs)
            monkeypatch.setattr(store, "list_by_thread", original)
        await asyncio.wait_for(thread_store.status_updated.wait(), timeout=5)

        assert thread_store.status_updates == [("thread-1", "error", "alice")]
    finally:
        await projector.close()


@pytest.mark.anyio
async def test_periodic_recovery_store_retry_yields_to_newer_run(monkeypatch):
    """A run that finished during the outage keeps its own thread status."""
    thread_store = _FakeThreadStore()
    store, _, recovered_runs, projector = await _recover_orphan_with_projector(thread_store, retry_delay=0)
    attempts = 0

    async def fail(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("database is locked")

    monkeypatch.setattr(thread_store, "update_status", fail)
    try:
        await projector.project(recovered_runs)
        assert attempts == 1
        await store.put(
            "newer-success",
            thread_id="thread-1",
            user_id="alice",
            status="success",
            created_at=datetime.now(UTC).isoformat(),
        )
        retry_task = projector._retry_task
        assert retry_task is not None
        await asyncio.wait_for(asyncio.shield(retry_task), timeout=5)

        assert attempts == 1
        assert thread_store.records["thread-1"]["status"] == "running"
    finally:
        await projector.close()


@pytest.mark.anyio
async def test_periodic_recovery_keeps_run_added_while_retry_is_finishing(monkeypatch):
    """A recovery that arrives while a retry resolves an older run must still be projected."""
    thread_store = _FakeThreadStore()
    store, manager, recovered_runs, projector = await _recover_orphan_with_projector(thread_store, retry_delay=0)
    original_update = thread_store.update_status
    original_reserve = manager.reserve_thread_operation
    start_retry = asyncio.Event()
    retry_finishing = asyncio.Event()
    finish_retry = asyncio.Event()

    async def fail(*args, **kwargs):
        raise RuntimeError("database is locked")

    @asynccontextmanager
    async def pause_first_retry(*args, **kwargs):
        pause = asyncio.current_task() is projector._retry_task and not retry_finishing.is_set()
        if pause:
            await start_retry.wait()
        async with original_reserve(*args, **kwargs) as reservation:
            yield reservation
        if pause:
            retry_finishing.set()
            await finish_retry.wait()

    monkeypatch.setattr(manager, "reserve_thread_operation", pause_first_retry)
    monkeypatch.setattr(thread_store, "update_status", fail)
    try:
        await projector.project(recovered_runs)
        monkeypatch.setattr(thread_store, "update_status", original_update)
        now = datetime.now(UTC)
        await store.put(
            "newer-orphan",
            thread_id="thread-1",
            user_id="alice",
            status="running",
            owner_worker_id="dead-worker",
            lease_expires_at=(now - timedelta(seconds=30)).isoformat(),
            created_at=(now - timedelta(seconds=30)).isoformat(),
        )
        newer_runs = await manager.reconcile_orphaned_inflight_runs(
            error=runtime_module.STARTUP_ORPHAN_RECOVERY_ERROR,
            stop_reason=runtime_module.ORPHAN_RECOVERY_STOP_REASON,
        )
        assert [run.run_id for run in newer_runs] == ["newer-orphan"]

        start_retry.set()
        await asyncio.wait_for(retry_finishing.wait(), timeout=5)
        projection = asyncio.create_task(projector.project(newer_runs))
        await asyncio.sleep(0)
        finish_retry.set()
        await asyncio.wait_for(projection, timeout=5)

        assert thread_store.status_updates == [("thread-1", "error", "alice")]
        assert not projector._pending
    finally:
        await projector.close()


@pytest.mark.anyio
async def test_periodic_recovery_backs_off_while_store_is_unavailable(monkeypatch):
    """An outage is retried with a growing, capped delay rather than polled."""
    thread_store = _FakeThreadStore()
    _, _, recovered_runs, projector = await _recover_orphan_with_projector(thread_store, retry_delay=0.01)
    monkeypatch.setattr(gateway_deps, "_PERIODIC_RECOVERED_THREAD_MAX_RETRY_SECONDS", 0.04)
    original_update = thread_store.update_status
    real_sleep = asyncio.sleep
    delays: list[float] = []

    async def fail(*args, **kwargs):
        raise RuntimeError("database is unavailable")

    async def record_sleep(delay, *args, **kwargs):
        # The run manager yields with sleep(0) in the same task.
        if delay > 0 and asyncio.current_task() is projector._retry_task:
            delays.append(delay)
            if len(delays) == 5:
                monkeypatch.setattr(thread_store, "update_status", original_update)
        await real_sleep(0)

    monkeypatch.setattr(thread_store, "update_status", fail)
    monkeypatch.setattr(gateway_deps.asyncio, "sleep", record_sleep)
    try:
        await projector.project(recovered_runs)
        await asyncio.wait_for(thread_store.status_updated.wait(), timeout=5)

        assert delays == [0.01, 0.02, 0.04, 0.04, 0.04]
        assert thread_store.status_updates == [("thread-1", "error", "alice")]
    finally:
        await projector.close()


@pytest.mark.anyio
async def test_sqlite_runtime_reconciles_orphaned_runs_on_startup(monkeypatch):
    """SQLite startup should recover stale active runs before serving requests."""
    app = FastAPI()
    config = SimpleNamespace(
        database=SimpleNamespace(backend="sqlite", checkpoint_channel_mode="full", checkpoint_delta=SimpleNamespace(snapshot_frequency=10)),
        run_events=SimpleNamespace(backend="memory"),
        stream_bridge=SimpleNamespace(recovered_stream_cleanup_delay_seconds=60.0),
    )
    thread_store = _FakeThreadStore()
    stream_bridge = _FakeStreamBridge(existing_streams={"run-1"})
    _FakeRunManager.instances.clear()
    _FakeRunManager.recovered_runs = [
        SimpleNamespace(
            run_id="run-1",
            thread_id="thread-1",
            operation_kind=ThreadOperationKind.run,
            user_id="alice",
        )
    ]
    _FakeRunManager.latest_by_thread = {}

    async def fake_init_engine_from_config(_database):
        return None

    async def fake_close_engine():
        return None

    monkeypatch.setattr(engine_module, "init_engine_from_config", fake_init_engine_from_config)
    monkeypatch.setattr(engine_module, "get_session_factory", lambda: None)
    monkeypatch.setattr(engine_module, "close_engine", fake_close_engine)
    monkeypatch.setattr(runtime_module, "make_stream_bridge", lambda _config: _fake_context(stream_bridge))
    monkeypatch.setattr(checkpointer_module, "make_checkpointer", lambda _config: _fake_context(object()))
    monkeypatch.setattr(runtime_module, "make_store", lambda _config: _fake_context(object()))
    monkeypatch.setattr(thread_meta_module, "make_thread_store", lambda _sf, _store: thread_store)
    monkeypatch.setattr(event_store_module, "make_run_event_store", lambda _config, **_kwargs: object())
    monkeypatch.setattr(gateway_deps, "RunManager", _FakeRunManager)

    async with gateway_deps.langgraph_runtime(app, config):
        manager = _FakeRunManager.instances[0]
        assert manager.reserve_calls == []

        manager.latest_by_thread["thread-2"] = [
            SimpleNamespace(
                run_id="run-2",
                thread_id="thread-2",
                operation_kind=ThreadOperationKind.run,
                user_id="alice",
            )
        ]
        thread_store.records["thread-2"] = {"status": "running", "user_id": "alice"}
        await manager.on_orphans_recovered(manager.latest_by_thread["thread-2"])

        assert manager.reserve_calls == [
            {
                "thread_id": "thread-2",
                "kind": ThreadOperationKind.checkpoint_write,
                "user_id": "alice",
            }
        ]
    await anyio.sleep(0)

    assert len(_FakeRunManager.instances) == 1
    assert _FakeRunManager.instances[0].reconcile_calls
    assert _FakeRunManager.instances[0].reconcile_calls[0]["error"]
    assert _FakeRunManager.instances[0].reconcile_calls[0]["stop_reason"] == runtime_module.ORPHAN_RECOVERY_STOP_REASON
    assert _FakeRunManager.instances[0].recovery_terminal_publisher is app.state.recovery_terminal_publisher
    assert _FakeRunManager.instances[0].list_by_thread_calls == [
        {"thread_id": "thread-1", "user_id": None, "limit": 1},
        {"thread_id": "thread-2", "user_id": "alice", "limit": 1},
    ]
    assert thread_store.status_updates == [
        ("thread-1", "error", None),
        ("thread-2", "error", "alice"),
    ]
    assert stream_bridge.publish_end_calls == ["run-1"]
    assert stream_bridge.cleanup_calls == [("run-1", 60.0)]


@pytest.mark.anyio
async def test_sql_runtime_shares_run_repository_with_scheduler(monkeypatch):
    app = FastAPI()
    config = SimpleNamespace(
        database=SimpleNamespace(backend="sqlite", checkpoint_channel_mode="full", checkpoint_delta=SimpleNamespace(snapshot_frequency=10)),
        run_events=SimpleNamespace(backend="memory"),
        stream_bridge=SimpleNamespace(recovered_stream_cleanup_delay_seconds=60.0),
    )
    session_factory = object()
    _FakeRunManager.instances.clear()
    _FakeRunManager.recovered_runs = []

    async def noop(*_args, **_kwargs):
        return None

    # This test asserts repository identity, not SQL startup/recovery. Its
    # session factory is intentionally an opaque sentinel, not a usable DB.
    monkeypatch.setattr("deerflow.extensions.host_capabilities.HostCapabilities.start", noop)
    monkeypatch.setattr("deerflow.persistence.run.producer.validate_producer_fencing", noop)
    monkeypatch.setattr("deerflow.persistence.thread_meta.directory_upgrade.upgrade_user_thread_directories", noop)
    monkeypatch.setattr(engine_module, "init_engine_from_config", noop)
    monkeypatch.setattr(engine_module, "get_session_factory", lambda: session_factory)
    monkeypatch.setattr(engine_module, "close_engine", noop)
    monkeypatch.setattr(runtime_module, "make_stream_bridge", lambda _config: _fake_context(_FakeStreamBridge()))
    monkeypatch.setattr(checkpointer_module, "make_checkpointer", lambda _config: _fake_context(object()))
    monkeypatch.setattr(runtime_module, "make_store", lambda _config: _fake_context(object()))
    monkeypatch.setattr(thread_meta_module, "make_thread_store", lambda _sf, _store: _FakeThreadStore())
    monkeypatch.setattr(event_store_module, "make_run_event_store", lambda _config, **_kwargs: object())
    monkeypatch.setattr(gateway_deps, "RunManager", _FakeRunManager)

    async with gateway_deps.langgraph_runtime(app, config):
        assert app.state.scheduled_task_repo._run_repository is app.state.run_store
        assert app.state.scheduled_task_run_repo._run_repository is app.state.run_store
        assert app.state.scheduled_task_repo._recovery_terminal_publisher is app.state.recovery_terminal_publisher
        assert app.state.scheduled_task_run_repo._recovery_terminal_publisher is app.state.recovery_terminal_publisher
        assert _FakeRunManager.instances[-1].recovery_terminal_publisher is app.state.recovery_terminal_publisher


@pytest.mark.anyio
async def test_sqlite_runtime_does_not_mark_thread_error_when_newer_run_is_success(monkeypatch):
    """Startup recovery should not let an old orphaned run overwrite a newer terminal thread state."""
    app = FastAPI()
    config = SimpleNamespace(
        database=SimpleNamespace(backend="sqlite", checkpoint_channel_mode="full", checkpoint_delta=SimpleNamespace(snapshot_frequency=10)),
        run_events=SimpleNamespace(backend="memory"),
        stream_bridge=SimpleNamespace(recovered_stream_cleanup_delay_seconds=60.0),
    )
    thread_store = _FakeThreadStore()
    stream_bridge = _FakeStreamBridge(existing_streams={"old-running"})
    _FakeRunManager.instances.clear()
    _FakeRunManager.recovered_runs = [SimpleNamespace(run_id="old-running", thread_id="thread-1")]
    _FakeRunManager.latest_by_thread = {"thread-1": [SimpleNamespace(run_id="newer-success", thread_id="thread-1", status="success")]}

    async def fake_init_engine_from_config(_database):
        return None

    async def fake_close_engine():
        return None

    monkeypatch.setattr(engine_module, "init_engine_from_config", fake_init_engine_from_config)
    monkeypatch.setattr(engine_module, "get_session_factory", lambda: None)
    monkeypatch.setattr(engine_module, "close_engine", fake_close_engine)
    monkeypatch.setattr(runtime_module, "make_stream_bridge", lambda _config: _fake_context(stream_bridge))
    monkeypatch.setattr(checkpointer_module, "make_checkpointer", lambda _config: _fake_context(object()))
    monkeypatch.setattr(runtime_module, "make_store", lambda _config: _fake_context(object()))
    monkeypatch.setattr(thread_meta_module, "make_thread_store", lambda _sf, _store: thread_store)
    monkeypatch.setattr(event_store_module, "make_run_event_store", lambda _config, **_kwargs: object())
    monkeypatch.setattr(gateway_deps, "RunManager", _FakeRunManager)

    async with gateway_deps.langgraph_runtime(app, config):
        pass
    await anyio.sleep(0)

    assert len(_FakeRunManager.instances) == 1
    assert _FakeRunManager.instances[0].list_by_thread_calls == [{"thread_id": "thread-1", "user_id": None, "limit": 1}]
    assert thread_store.status_updates == []
    assert stream_bridge.publish_end_calls == ["old-running"]
    assert stream_bridge.cleanup_calls == [("old-running", 60.0)]


@pytest.mark.anyio
async def test_recovered_stream_end_retry_does_not_recreate_stream_cleaned_during_delay():
    stream_bridge = _RetryingRecoveredStreamBridge()

    cleanups = await gateway_deps._publish_recovered_run_stream_end(
        stream_bridge,
        [SimpleNamespace(run_id="run-1", thread_id="thread-1")],
        cleanup_delay=0,
    )
    # Model another owner/retention cleanup winning before the delayed retry.
    stream_bridge._existing_streams.clear()
    await asyncio.gather(*(task for _run_id, task in cleanups))

    assert stream_bridge.publish_attempts == 1
    assert stream_bridge.publish_end_calls == []
    assert stream_bridge.cleanup_calls == []
    assert stream_bridge.expired_producer_cleanup_calls == ["run-1"]


def _patch_startup_to_event_store(monkeypatch):
    """Stub everything langgraph_runtime builds before the run-event store."""

    async def noop(*_args, **_kwargs):
        return None

    _FakeRunManager.instances.clear()
    _FakeRunManager.recovered_runs = []
    monkeypatch.setattr(engine_module, "init_engine_from_config", noop)
    monkeypatch.setattr(engine_module, "get_session_factory", lambda: None)
    monkeypatch.setattr(engine_module, "close_engine", noop)
    monkeypatch.setattr(runtime_module, "make_stream_bridge", lambda _config: _fake_context(_FakeStreamBridge()))
    monkeypatch.setattr(checkpointer_module, "make_checkpointer", lambda _config: _fake_context(object()))
    monkeypatch.setattr(runtime_module, "make_store", lambda _config: _fake_context(object()))
    monkeypatch.setattr(thread_meta_module, "make_thread_store", lambda _sf, _store: _FakeThreadStore())
    monkeypatch.setattr(gateway_deps, "RunManager", _FakeRunManager)


def _startup_config(backend: str):
    from deerflow.config.run_events_config import RunEventsConfig

    return SimpleNamespace(
        database=SimpleNamespace(backend="memory", checkpoint_channel_mode="full", checkpoint_delta=SimpleNamespace(snapshot_frequency=10)),
        run_events=RunEventsConfig(backend=backend),
        stream_bridge=SimpleNamespace(recovered_stream_cleanup_delay_seconds=60.0),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("database", "backend", "volatile"),
    [
        ("sqlite", "memory", True),
        ("memory", "db", True),
        ("sqlite", "db", False),
        ("sqlite", "jsonl", False),
    ],
)
async def test_startup_warns_only_for_in_memory_chat_history(monkeypatch, tmp_path, caplog, database, backend, volatile):
    from deerflow.config.app_config import AppConfig
    from deerflow.config.paths import Paths

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", Paths(str(tmp_path)))
    config = AppConfig.model_validate(
        {
            "database": {"backend": database, "sqlite_dir": str(tmp_path / "db")},
            "run_events": {"backend": backend},
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        }
    )
    app = FastAPI()
    async with gateway_deps.langgraph_runtime(app, config):
        assert isinstance(app.state.run_event_store, event_store_module.MemoryRunEventStore) is volatile
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "run_events.backend" in r.getMessage()]
        if not volatile:
            assert not warnings
            return
        assert len(warnings) == 1
        assert f"run_events.backend={backend}" in warnings[0]
        assert f"database.backend={database}" in warnings[0]
        assert "chat history" in warnings[0]
        assert "restart" in warnings[0]
        assert "run_events.backend=db" in warnings[0]


@pytest.mark.anyio
async def test_startup_fails_for_unknown_backend(monkeypatch):
    from deerflow.extensions import EMPTY_EXTENSIONS

    _patch_startup_to_event_store(monkeypatch)
    app = FastAPI()
    app.state.extensions = EMPTY_EXTENSIONS
    app.state.extension_diagnostics = []

    with pytest.raises(RuntimeError, match="run_events.backend 'custom'") as exc_info:
        async with gateway_deps.langgraph_runtime(app, _startup_config("custom")):
            pytest.fail("startup must not serve with an unresolved run-event backend")
    assert "memory" in str(exc_info.value)
    assert not hasattr(app.state, "run_event_store")
    assert _FakeRunManager.instances == []


@pytest.mark.anyio
async def test_startup_names_the_extension_whose_store_factory_raised(monkeypatch):
    from deerflow.extensions.registry import ExtensionRegistry

    def factory(_config):
        raise ConnectionError("node unreachable")

    _patch_startup_to_event_store(monkeypatch)
    registry = ExtensionRegistry()
    with registry.attributed_to("custom_ext:install"):
        registry.run_event_store("custom", factory)
    app = FastAPI()
    app.state.extensions = registry.build()
    app.state.extension_diagnostics = []

    with pytest.raises(RuntimeError, match="Gateway startup stopped: .*custom_ext:install failed: node unreachable"):
        async with gateway_deps.langgraph_runtime(app, _startup_config("custom")):
            pytest.fail("startup must not serve when the store factory failed")
    assert not hasattr(app.state, "run_event_store")


@pytest.mark.anyio
async def test_startup_fails_when_optional_provider_plugin_failed(monkeypatch):
    from deerflow.extensions import load_extensions
    from deerflow.extensions.loader import ExtensionSpec

    _patch_startup_to_event_store(monkeypatch)
    # An optional (required: false) plugin that fails to load is skipped with a
    # diagnostic; the backend it would have provided must not fall back.
    loaded, diagnostics = load_extensions([ExtensionSpec(use="missing_custom_provider_pkg:install")])
    app = FastAPI()
    app.state.extensions = loaded
    app.state.extension_diagnostics = diagnostics

    with pytest.raises(RuntimeError) as exc_info:
        async with gateway_deps.langgraph_runtime(app, _startup_config("custom")):
            pytest.fail("startup must not serve with an unresolved run-event backend")
    message = str(exc_info.value)
    assert "'custom'" in message
    assert "missing_custom_provider_pkg:install" in message
    assert not hasattr(app.state, "run_event_store")
