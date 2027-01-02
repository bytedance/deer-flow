"""Tests for RunManager."""

import asyncio
import itertools
import logging
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.exc import DatabaseError as SQLAlchemyDatabaseError

from deerflow.config.run_ownership_config import RunOwnershipConfig
from deerflow.runtime import AdmissionState, DisconnectMode, RunAdmissionClosedError, RunManager, RunStatus, ThreadOperationKind
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.runs.manager import CancelOutcome, ConflictError, PersistenceRetryPolicy, RunIdempotencyKeyMismatch, RunStartOutcome
from deerflow.runtime.runs.store.memory import MemoryRunStore

ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


@pytest.fixture
def manager() -> RunManager:
    return RunManager()


class GatedAdmissionStore(MemoryRunStore):
    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def create_thread_operation_atomic(self, run_id, **kwargs):
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        return await super().create_thread_operation_atomic(run_id, **kwargs)


@pytest.mark.anyio
async def test_drain_tracks_store_pending_attachment_and_terminal_tail():
    store = GatedAdmissionStore()
    manager = RunManager(store=store)
    submit = asyncio.create_task(manager.create_or_reject("thread"))
    finish_tail = asyncio.Event()
    tasks = [submit]
    try:
        await asyncio.wait_for(store.entered.wait(), timeout=2)
        snapshot = manager.begin_drain()
        assert snapshot.admitting_runs == snapshot.inflight_runs == 1
        assert manager.begin_drain() == snapshot
        assert not await manager.wait_runs_drained(timeout=0)
        waiter = asyncio.create_task(manager.wait_runs_drained())
        tasks.append(waiter)
        store.release.set()
        record = await submit
        assert record.task is None
        assert manager.drain_snapshot().admitting_runs == 0
        assert manager.drain_snapshot().active_run_ids == (record.run_id,)
        assert not await manager.wait_runs_drained(timeout=0)
        worker = asyncio.create_task(finish_tail.wait())
        tasks.append(worker)
        manager.attach_task(record.run_id, worker)
        await manager.set_status(record.run_id, RunStatus.success)
        assert not await manager.wait_runs_drained(timeout=0)
        assert not waiter.done()
        finish_tail.set()
        assert await asyncio.wait_for(waiter, timeout=2)
        assert manager.drain_snapshot().inflight_runs == 0
    finally:
        store.release.set()
        finish_tail.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("store_backed", [False, True])
@pytest.mark.parametrize("strategy", ["interrupt", "rollback"])
async def test_replaced_pending_worker_does_not_block_drain(store_backed, strategy):
    manager = RunManager(store=MemoryRunStore() if store_backed else None)
    original = await manager.create_or_reject("thread")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def before_agent():
        entered.set()
        await release.wait()

    worker = asyncio.create_task(before_agent())
    manager.attach_task(original.run_id, worker)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert original.status == RunStatus.pending
        replacement = await manager.create_or_reject("thread", multitask_strategy=strategy)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(worker), 2)
        assert worker.cancelled() and original.status == RunStatus.interrupted
        await manager.set_status(replacement.run_id, RunStatus.success)
        manager.begin_drain()
        assert await manager.wait_runs_drained(timeout=0)
        assert manager.drain_snapshot().active_run_ids == ()
    finally:
        release.set()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("finish_before_scan", [False, True])
async def test_shutdown_cancels_worker_attached_after_store_admission(monkeypatch, finish_before_scan):
    from deerflow.persistence.coordination.workers import RUN_GRANT_METADATA, WORKER_SHUTDOWN

    store = GatedAdmissionStore()
    manager = RunManager(store=store)
    resume_scan = asyncio.Event()
    if finish_before_scan:
        stop_heartbeat = manager.stop_heartbeat

        async def pause_shutdown(*, timeout):
            await stop_heartbeat(timeout=timeout)
            await resume_scan.wait()

        monkeypatch.setattr(manager, "stop_heartbeat", pause_shutdown)

    submit = asyncio.create_task(manager.create_or_reject("thread", metadata={RUN_GRANT_METADATA: "grant"}))
    tasks = [submit]
    blocked = asyncio.Event()
    try:
        await asyncio.wait_for(store.entered.wait(), timeout=2)
        shutdown = asyncio.create_task(manager.shutdown(timeout=2))
        tasks.append(shutdown)
        async with asyncio.timeout(2):
            await manager._drain_changed.wait()
        assert manager.drain_snapshot().admission_state == AdmissionState.closed
        assert not shutdown.done()
        store.release.set()
        record = await submit
        assert not shutdown.done()
        worker = asyncio.create_task(blocked.wait())
        tasks.append(worker)
        manager.attach_task(record.run_id, worker)
        if finish_before_scan:
            assert await manager.wait_runs_drained(timeout=1)
            assert worker.cancelled()
            resume_scan.set()
        await asyncio.wait_for(shutdown, timeout=3)
        assert worker.cancelled()
        assert record.coordination_shutdown and record.abort_action == "interrupt"
        assert (await store.get(record.run_id))["stop_reason"] == WORKER_SHUTDOWN
        assert record.status == RunStatus.interrupted
        assert (await store.get(record.run_id))["status"] == "interrupted"
        assert manager.begin_drain().admission_state == AdmissionState.closed
        assert manager.drain_snapshot().inflight_runs == 0
    finally:
        resume_scan.set()
        store.release.set()
        blocked.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("coordination", [False, True])
async def test_run_attached_during_or_after_shutdown_is_stored_as_interrupted(coordination):
    """The second start uses up the budget, so shutdown cannot store the first one either."""
    from deerflow.persistence.coordination.workers import RUN_GRANT_METADATA, WORKER_SHUTDOWN

    store = MemoryRunStore()
    manager = RunManager(store=store)
    metadata = {RUN_GRANT_METADATA: "grant"} if coordination else None
    records = [await manager.create(thread, metadata=metadata) for thread in ("during", "after")]
    for record in records:
        manager.expect_worker(record.run_id)
    workers = []

    def attach(record):
        workers.append(asyncio.create_task(asyncio.Event().wait()))
        manager.attach_task(record.run_id, workers[-1])

    shutdown = asyncio.create_task(manager.shutdown(timeout=0.1))
    async with asyncio.timeout(5):
        while not manager.is_draining:
            await asyncio.sleep(0)
        # Past the first scan of shutdown(), before its last one.
        await asyncio.sleep(0.01)
    attach(records[0])
    await asyncio.wait_for(shutdown, 5)
    assert records[1].status == RunStatus.pending and not records[1].abort_event.is_set()
    attach(records[1])
    assert await manager.wait_runs_drained(timeout=5)
    assert all(worker.cancelled() for worker in workers)
    for record in records:
        row = await store.get(record.run_id)
        assert (row["status"], row.get("stop_reason")) == ("interrupted", WORKER_SHUTDOWN if coordination else None)


@pytest.mark.anyio
@pytest.mark.parametrize("attaches", [True, False])
async def test_shutdown_waits_for_expected_worker_of_cancelled_run(attaches):
    manager = RunManager(store=MemoryRunStore())
    manager.expect_worker("run")
    record = await manager.create_or_reject("thread", run_id="run")
    assert await manager.cancel("run") == CancelOutcome.cancelled
    assert record.status == RunStatus.interrupted and record.task is None
    assert manager.drain_snapshot().active_run_ids == ("run",)
    shutdown = asyncio.create_task(manager.shutdown(timeout=5))
    tasks = [shutdown]
    try:
        settled, _ = await asyncio.wait({shutdown}, timeout=0.1)
        assert not settled, "shutdown must wait while a worker may still attach"
        if attaches:
            worker = asyncio.create_task(asyncio.Event().wait())
            tasks.append(worker)
            manager.attach_task("run", worker)
        else:
            manager.abandon_worker("run")
        await asyncio.wait_for(shutdown, timeout=2)
        assert not attaches or worker.cancelled()
        assert manager.drain_snapshot().inflight_runs == 0
        assert record.status == RunStatus.interrupted
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.anyio
async def test_drain_rejects_creation_and_replay_but_allows_thread_operations():
    manager = RunManager(store=MemoryRunStore())
    original = await manager.create_or_reject("thread", idempotency_key="same")
    manager.begin_drain()
    with pytest.raises(RunAdmissionClosedError):
        await manager.create("other")
    with pytest.raises(RunAdmissionClosedError):
        await manager.create_or_reject("thread", idempotency_key="same")
    with pytest.raises(RunAdmissionClosedError):
        await manager.create_or_reject("thread", multitask_strategy="interrupt")
    assert not original.abort_event.is_set()
    async with manager.reserve_thread_operation("other", kind=ThreadOperationKind.checkpoint_write):
        assert manager.drain_snapshot().active_run_ids == (original.run_id,)
    await manager.fail_start_if_pending(original.run_id, error="no worker")
    assert await manager.wait_runs_drained(timeout=0)


@pytest.mark.anyio
@pytest.mark.parametrize("cut", range(1, 41, 2))
async def test_drain_admission_race(cut):
    store = GatedAdmissionStore()
    manager = RunManager(store=store)
    loop = asyncio.get_running_loop()
    submissions = []
    drained = asyncio.Event()

    def close_gate():
        manager.begin_drain()
        drained.set()

    try:
        for index in range(50):
            if index == cut:
                loop.call_soon(close_gate)
            submissions.append(asyncio.create_task(manager.create_or_reject(f"thread-{index}")))
        await asyncio.wait_for(drained.wait(), timeout=2)
        assert manager.drain_snapshot().admitting_runs == cut
        store.release.set()
        results = await asyncio.gather(*submissions, return_exceptions=True)
        assert all(isinstance(result, RunAdmissionClosedError) for result in results[cut:])
        assert store.calls == cut
        assert manager.drain_snapshot().active_run_ids == tuple(record.run_id for record in results[:cut])
        assert {row["run_id"] for row in await store.list_inflight()} == set(manager.drain_snapshot().active_run_ids)
        for record in results[:cut]:
            await manager.set_status(record.run_id, RunStatus.success)
        assert await manager.wait_runs_drained(timeout=0)
    finally:
        store.release.set()
        for task in submissions:
            task.cancel()
        await asyncio.gather(*submissions, return_exceptions=True)


class FlakyStatusRunStore(MemoryRunStore):
    """Memory run store that simulates transient SQLite status-write failures."""

    def __init__(self, *, status_failures: int) -> None:
        super().__init__()
        self.status_failures = status_failures
        self.status_update_attempts = 0

    async def update_status(self, run_id, status, *, error=None, stop_reason=None):
        self.status_update_attempts += 1
        if self.status_failures > 0:
            self.status_failures -= 1
            raise sqlite3.OperationalError("database is locked")
        return await super().update_status(run_id, status, error=error, stop_reason=stop_reason)


class MissingRowStatusRunStore(MemoryRunStore):
    """Memory run store that reports a missing row for status updates."""

    async def update_status(self, run_id, status, *, error=None, stop_reason=None):
        await super().update_status(run_id, status, error=error, stop_reason=stop_reason)
        return False


class PermanentStatusRunStore(MemoryRunStore):
    """Memory run store that simulates a permanent SQLAlchemy write failure."""

    def __init__(self) -> None:
        super().__init__()
        self.status_update_attempts = 0

    async def update_status(self, run_id, status, *, error=None, stop_reason=None):
        self.status_update_attempts += 1
        raise SQLAlchemyDatabaseError(
            "UPDATE runs SET status = :status WHERE run_id = :run_id",
            {"status": status, "run_id": run_id},
            sqlite3.DatabaseError("no such table: runs"),
        )


class FailingTakeoverRunStore(MemoryRunStore):
    """Memory run store that always fails takeover claims."""

    def __init__(self) -> None:
        super().__init__()
        self.takeover_attempts = 0

    async def claim_for_takeover(self, run_id, *, grace_seconds, error, stop_reason=None):
        self.takeover_attempts += 1
        raise sqlite3.OperationalError("database is locked")


class MissingCompletionRunStore(MemoryRunStore):
    """Memory run store that reports one missing row for completion updates."""

    def __init__(self) -> None:
        super().__init__()
        self.completion_update_attempts = 0

    async def update_run_completion(self, run_id, *, status, **kwargs):
        self.completion_update_attempts += 1
        if self.completion_update_attempts == 1:
            return False
        return await super().update_run_completion(run_id, status=status, **kwargs)


class AlwaysMissingCompletionRunStore(MemoryRunStore):
    """Memory run store that keeps reporting missing rows for completion updates."""

    def __init__(self) -> None:
        super().__init__()
        self.completion_update_attempts = 0

    async def update_run_completion(self, run_id, *, status, **kwargs):
        self.completion_update_attempts += 1
        return False


class FailingDeleteRunStore(MemoryRunStore):
    """Run store that cannot release a persisted thread-operation row."""

    async def delete(self, run_id, *, user_id=None):
        raise RuntimeError("delete failed")


class LostLeaseRunStore(MemoryRunStore):
    """Run store that reports a reservation was taken over."""

    async def update_lease(self, run_id, *, owner_worker_id, lease_expires_at):
        return False


class PausedLostLeaseRunStore(MemoryRunStore):
    """Run store whose failed renewal can be released after reservation cleanup."""

    def __init__(self) -> None:
        super().__init__()
        self.renewal_started = asyncio.Event()
        self.finish_renewal = asyncio.Event()

    async def update_lease(self, run_id, *, owner_worker_id, lease_expires_at):
        self.renewal_started.set()
        await self.finish_renewal.wait()
        return False


async def _stored_statuses(store: MemoryRunStore, *run_ids: str) -> dict[str, Any]:
    rows = {}
    for run_id in run_ids:
        row = await store.get(run_id)
        rows[run_id] = row["status"] if row else None
    return rows


@pytest.mark.anyio
async def test_reservation_delete_failure_preserves_body_error_and_clears_local_record(caplog):
    store = FailingDeleteRunStore()
    manager = RunManager(
        store=store,
        persistence_retry_policy=PersistenceRetryPolicy(max_attempts=1, initial_delay=0),
    )

    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="body failed"):
        async with manager.reserve_thread_operation(
            "thread-1",
            kind=ThreadOperationKind.checkpoint_write,
        ):
            raise ValueError("body failed")

    assert not await manager.has_inflight("thread-1")
    assert manager._runs == {}
    assert manager._runs_by_thread == {}
    assert len(await store.list_inflight()) == 1
    assert "leaving it for orphan reconciliation" in caplog.text


@pytest.mark.anyio
async def test_reservation_lease_loss_surfaces_as_conflict_after_cancelling_body():
    store = LostLeaseRunStore()
    manager = RunManager(
        store=store,
        run_ownership_config=RunOwnershipConfig(
            lease_seconds=30,
            grace_seconds=10,
            heartbeat_enabled=True,
        ),
    )
    entered = asyncio.Event()

    async def hold_reservation() -> None:
        async with manager.reserve_thread_operation(
            "thread-1",
            kind=ThreadOperationKind.checkpoint_write,
        ):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(hold_reservation())
    await entered.wait()

    await manager._renew_leases()

    with pytest.raises(ConflictError, match="reservation lease was lost"):
        await task
    assert not await manager.has_inflight("thread-1")
    assert await store.list_inflight() == []


@pytest.mark.anyio
async def test_reservation_cancelled_while_attaching_task_is_released(monkeypatch):
    store = MemoryRunStore()
    manager = RunManager(store=store)
    admitted = asyncio.Event()
    return_from_admission = asyncio.Event()
    original_admit = manager._admit_thread_operation

    async def pause_after_admission(*args, **kwargs):
        record = await original_admit(*args, **kwargs)
        admitted.set()
        await return_from_admission.wait()
        return record

    monkeypatch.setattr(manager, "_admit_thread_operation", pause_after_admission)

    async def reserve() -> None:
        async with manager.reserve_thread_operation(
            "thread-1",
            kind=ThreadOperationKind.checkpoint_write,
        ):
            raise AssertionError("cancelled reservation must not enter its body")

    task = asyncio.create_task(reserve())
    await admitted.wait()
    await manager._lock.acquire()
    return_from_admission.set()
    await asyncio.sleep(0)
    task.cancel()
    manager._lock.release()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert not await manager.has_inflight("thread-1")
    assert manager._runs == {}
    assert manager._runs_by_thread == {}
    assert await store.list_inflight() == []


@pytest.mark.anyio
async def test_late_failed_renewal_does_not_cancel_released_reservation():
    store = PausedLostLeaseRunStore()
    manager = RunManager(
        store=store,
        run_ownership_config=RunOwnershipConfig(
            lease_seconds=30,
            grace_seconds=10,
            heartbeat_enabled=True,
        ),
    )
    entered = asyncio.Event()
    leave_body = asyncio.Event()
    context_exited = asyncio.Event()
    finish_request = asyncio.Event()

    async def request() -> None:
        async with manager.reserve_thread_operation(
            "thread-1",
            kind=ThreadOperationKind.checkpoint_write,
        ):
            entered.set()
            await leave_body.wait()
        context_exited.set()
        await finish_request.wait()

    request_task = asyncio.create_task(request())
    await entered.wait()
    renewal_task = asyncio.create_task(manager._renew_leases())
    await store.renewal_started.wait()

    leave_body.set()
    await context_exited.wait()
    assert not await manager.has_inflight("thread-1")

    store.finish_renewal.set()
    await renewal_task
    assert not request_task.done()

    finish_request.set()
    await request_task


@pytest.mark.anyio
async def test_create_and_get(manager: RunManager):
    """Created run should be retrievable with new fields."""
    record = await manager.create(
        "thread-1",
        "lead_agent",
        metadata={"key": "val"},
        kwargs={"input": {}},
        multitask_strategy="reject",
    )
    assert record.status == RunStatus.pending
    assert record.thread_id == "thread-1"
    assert record.assistant_id == "lead_agent"
    assert record.metadata == {"key": "val"}
    assert record.kwargs == {"input": {}}
    assert record.multitask_strategy == "reject"
    assert ISO_RE.match(record.created_at)
    assert ISO_RE.match(record.updated_at)

    fetched = await manager.get(record.run_id)
    assert fetched is record


@pytest.mark.anyio
async def test_create_or_reject_uses_preallocated_run_id():
    store = MemoryRunStore()
    manager = RunManager(store=store)

    record = await manager.create_or_reject(
        "thread-preallocated",
        run_id="preallocated-run",
    )

    assert record.run_id == "preallocated-run"
    assert (await store.get("preallocated-run"))["thread_id"] == "thread-preallocated"


@pytest.mark.anyio
async def test_status_transitions(manager: RunManager):
    """Status should transition pending -> running -> success."""
    record = await manager.create("thread-1")
    assert record.status == RunStatus.pending

    await manager.set_status(record.run_id, RunStatus.running)
    assert record.status == RunStatus.running
    assert ISO_RE.match(record.updated_at)

    await manager.set_status(record.run_id, RunStatus.success)
    assert record.status == RunStatus.success


@pytest.mark.anyio
async def test_cancel(manager: RunManager):
    """Cancel should set abort_event and transition to interrupted."""
    record = await manager.create("thread-1")
    await manager.set_status(record.run_id, RunStatus.running)

    cancelled = await manager.cancel(record.run_id)
    assert cancelled == CancelOutcome.cancelled
    assert record.abort_event.is_set()
    assert record.status == RunStatus.interrupted


@pytest.mark.anyio
async def test_cancel_persists_interrupted_status_to_store():
    """Cancel should persist interrupted status to the backing store."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    record = await manager.create("thread-1")
    await manager.set_status(record.run_id, RunStatus.running)

    cancelled = await manager.cancel(record.run_id)

    stored = await store.get(record.run_id)
    assert cancelled == CancelOutcome.cancelled
    assert stored is not None
    assert stored["status"] == "interrupted"


@pytest.mark.anyio
async def test_status_persistence_retries_transient_sqlite_lock():
    """Transient SQLite lock errors should not leave a final status stale."""
    store = FlakyStatusRunStore(status_failures=2)
    manager = RunManager(store=store)
    record = await manager.create("thread-1")
    await manager.set_status(record.run_id, RunStatus.running)

    await manager.set_status(record.run_id, RunStatus.success)

    stored = await store.get(record.run_id)
    assert stored is not None
    assert stored["status"] == "success"
    assert store.status_update_attempts >= 4


@pytest.mark.anyio
async def test_status_persistence_recreates_missing_store_row():
    """A final status update should recreate a run row if initial persistence was lost."""
    store = MissingRowStatusRunStore()
    manager = RunManager(store=store)
    record = await manager.create("thread-1")
    await store.delete(record.run_id)

    await manager.set_status(record.run_id, RunStatus.error, error="boom")

    stored = await store.get(record.run_id)
    assert stored is not None
    assert stored["status"] == "error"
    assert stored["error"] == "boom"


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["missing", "lost_ack"])
async def test_status_retry_preserves_output_without_a_completion_journal(failure, monkeypatch):
    store = MemoryRunStore()
    manager = RunManager(store=store)
    identity = {"kind": "input", "schema_sha256": "b" * 64}
    record = await manager.create_or_reject("thread-1", idempotency_key="first", idempotency_request=identity)
    if failure == "missing":
        await store.delete(record.run_id)
    else:
        commit = store.update_status

        async def lose_ack(*args, **kwargs):
            if await commit(*args, **kwargs):
                raise sqlite3.OperationalError("database is locked")
            return False

        monkeypatch.setattr(store, "update_status", lose_ack)

    output = {"output_status": "invalid"}
    await manager.set_status_if_not_cancelled(record.run_id, RunStatus.success, final_output=output)
    assert record.terminal_status_persisted and record.final_output == output
    replay = await RunManager(store=store).create_or_reject("thread-1", idempotency_key="first", idempotency_request=identity)
    assert replay.idempotency_reused and replay.run_id == record.run_id
    assert replay.status == RunStatus.success and replay.final_output == output


@pytest.mark.anyio
@pytest.mark.parametrize("structured", [True, False])
async def test_heartbeat_lost_commit_ack_reads_structured_output_without_restoring_ownership(structured, monkeypatch):
    store = MemoryRunStore()
    owner = RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True))
    peer = RunManager(store=store, worker_id="peer")
    identity = {"kind": "input", "schema_sha256": "b" * 64} if structured else None
    request = {"user_id": "alice", "idempotency_key": "submit", "idempotency_request": identity}
    record = await owner.create_or_reject("thread", **request)
    commit = store.finalize_if_not_cancelled
    committed = []

    async def lose_ack(*args, **kwargs):
        result = await commit(*args, **kwargs)
        committed.append(result.finalized)
        raise OSError("lost terminal acknowledgement")

    monkeypatch.setattr(store, "finalize_if_not_cancelled", lose_ack)
    output = {"output_status": "ready", "structured_response": {"id": 1}} if structured else None
    await owner.set_status_if_not_cancelled(record.run_id, RunStatus.success, persist=False)
    await owner.set_status_if_not_cancelled(record.run_id, RunStatus.success, final_output=output)
    assert committed == [True]
    durable = await peer.get(record.run_id, user_id="alice")
    assert durable.status == RunStatus.success and durable.final_output == output
    stored = dict(await store.get(record.run_id))

    detail = await owner.get(record.run_id, user_id="alice")
    replay = await owner.create_or_reject("thread", **request)
    assert replay.idempotency_reused
    if structured:
        (listed,) = await owner.list_by_thread("thread", user_id="alice")
        batch = await owner.get_many_by_thread("thread", {record.run_id}, user_id="alice")
        for snapshot in (detail, replay, listed, batch[record.run_id]):
            assert snapshot.store_only and snapshot.run_id == record.run_id
            assert snapshot.status == durable.status and snapshot.final_output == durable.final_output
        assert await owner.get(record.run_id, user_id="bob") is None
    else:
        assert detail is replay is record
    assert record.ownership_lost and record.status == RunStatus.error and record.final_output is None
    assert owner.terminal_event_status(record) is None
    assert await store.get(record.run_id) == stored


@pytest.mark.anyio
async def test_final_output_does_not_outlive_a_thread_deleted_by_a_peer():
    store = MemoryRunStore()
    first = RunManager(store=store, worker_id="first")
    peer = RunManager(store=store, worker_id="peer")
    request = {"user_id": "owner", "idempotency_key": "submit", "idempotency_request": {"kind": "input", "schema_sha256": "b" * 64}}
    old = await first.create_or_reject("thread", **request)
    await first.set_status_if_not_cancelled(old.run_id, RunStatus.success, final_output={"output_status": "ready", "structured_response": {"id": 1}})
    await store.delete_by_thread("thread", user_id="owner")
    with pytest.raises(RunIdempotencyKeyMismatch):
        await first.create_or_reject("thread", **request)
    current = await peer.create_or_reject("thread", **request)
    await peer.set_status_if_not_cancelled(current.run_id, RunStatus.success, final_output={"output_status": "invalid"})

    retry = await first.create_or_reject("thread", **request)
    assert retry.idempotency_reused and retry.run_id == current.run_id
    assert retry.final_output == {"output_status": "invalid"}
    assert await first.get(old.run_id, user_id="owner") is None


@pytest.mark.anyio
async def test_status_persistence_does_not_retry_permanent_sqlalchemy_errors():
    """Permanent SQLAlchemy failures should not be retried as SQLite pressure."""
    store = PermanentStatusRunStore()
    manager = RunManager(
        store=store,
        persistence_retry_policy=PersistenceRetryPolicy(max_attempts=5, initial_delay=0),
    )
    record = await manager.create("thread-1")

    await manager.set_status(record.run_id, RunStatus.error, error="boom")

    assert store.status_update_attempts == 1


@pytest.mark.anyio
async def test_try_start_respects_durable_and_racing_cancels():
    """Startup must not resurrect durable or locally racing cancels."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    record = await manager.create_or_reject("thread-1")
    await store.update_status(record.run_id, RunStatus.interrupted.value)

    assert await manager.try_start(record.run_id) == RunStartOutcome.cancelled
    assert record.status == RunStatus.interrupted
    assert (await store.get(record.run_id))["status"] == RunStatus.interrupted.value

    record = await manager.create_or_reject("thread-2")
    original_start_run = store.start_run

    async def start_then_cancel(run_id):
        updated = await original_start_run(run_id)
        await manager.cancel(record.run_id)
        return updated

    store.start_run = start_then_cancel

    assert await manager.try_start(record.run_id) == RunStartOutcome.cancelled
    assert record.status == RunStatus.interrupted
    assert (await store.get(record.run_id))["status"] == RunStatus.interrupted.value


@pytest.mark.anyio
async def test_fail_start_if_pending_marks_pending_run_error_and_persists():
    """Worker attach failures should finalize only runs still pending startup."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    record = await manager.create_or_reject("thread-1")
    error = "Failed to attach run worker: boom"

    assert await manager.fail_start_if_pending(record.run_id, error=error) is True

    stored = await store.get(record.run_id)
    assert record.status == RunStatus.error
    assert record.error == error
    assert record.abort_event.is_set()
    assert stored is not None
    assert stored["status"] == RunStatus.error.value
    assert stored["error"] == error

    running = await manager.create_or_reject("thread-2")
    assert await manager.try_start(running.run_id) == RunStartOutcome.started

    assert await manager.fail_start_if_pending(running.run_id, error="late") is False

    stored_running = await store.get(running.run_id)
    assert running.status == RunStatus.running
    assert running.error is None
    assert stored_running is not None
    assert stored_running["status"] == RunStatus.running.value
    assert stored_running["error"] is None


@pytest.mark.anyio
async def test_completion_persistence_recreates_missing_store_row():
    """Completion updates should recreate a missing row and persist final counters."""
    store = MissingCompletionRunStore()
    manager = RunManager(store=store)
    record = await manager.create("thread-1")
    await manager.set_status(record.run_id, RunStatus.running)
    await manager.set_status(record.run_id, RunStatus.success)
    await store.delete(record.run_id)

    await manager.update_run_completion(
        record.run_id,
        status="success",
        total_tokens=42,
        llm_call_count=2,
        last_ai_message="done",
    )

    stored = await store.get(record.run_id)
    assert stored is not None
    assert stored["status"] == "success"
    assert stored["total_tokens"] == 42
    assert stored["llm_call_count"] == 2
    assert stored["last_ai_message"] == "done"
    assert store.completion_update_attempts == 2


@pytest.mark.anyio
async def test_completion_persistence_warns_when_recreated_row_still_missing(caplog):
    """A second zero-row completion update after recreation should not be silent."""
    store = AlwaysMissingCompletionRunStore()
    manager = RunManager(store=store)
    record = await manager.create("thread-1")
    await manager.set_status(record.run_id, RunStatus.success)
    caplog.set_level(logging.WARNING, logger="deerflow.runtime.runs.manager")

    await manager.update_run_completion(record.run_id, status="success", total_tokens=42)

    assert store.completion_update_attempts == 2
    assert "affected no rows after row recreation" in caplog.text


@pytest.mark.anyio
async def test_reconcile_orphaned_inflight_runs_marks_stale_rows_error():
    """Startup recovery should turn persisted active rows into explicit errors."""
    store = MemoryRunStore()
    await store.put("pending-run", thread_id="thread-1", status="pending", created_at="2026-01-01T00:00:00+00:00")
    await store.put("running-run", thread_id="thread-1", status="running", created_at="2026-01-01T00:00:01+00:00")
    await store.put("success-run", thread_id="thread-1", status="success", created_at="2026-01-01T00:00:02+00:00")
    manager = RunManager(store=store)

    recovered = await manager.reconcile_orphaned_inflight_runs(
        error="Gateway restarted before this run reached a durable final state.",
        before="2026-01-01T00:00:02+00:00",
    )

    assert {record.run_id for record in recovered} == {"pending-run", "running-run"}
    assert await _stored_statuses(store, "pending-run", "running-run", "success-run") == {
        "pending-run": "error",
        "running-run": "error",
        "success-run": "success",
    }


@pytest.mark.anyio
async def test_reconcile_orphaned_run_backfills_delivery_after_atomic_takeover():
    """Lease recovery must durably backfill the terminal receipt exactly once."""
    store = MemoryRunStore()
    events = MemoryRunEventStore()
    await store.put("running-run", thread_id="thread-1", status="running", created_at="2026-01-01T00:00:00+00:00")
    manager = RunManager(store=store, event_store=events)

    first = await manager.reconcile_orphaned_inflight_runs(error="worker crashed", before="2026-01-01T00:00:01+00:00")
    second = await manager.reconcile_orphaned_inflight_runs(error="worker crashed", before="2026-01-01T00:00:01+00:00")

    assert [record.run_id for record in first] == ["running-run"]
    assert second == []
    delivery = await events.list_events("thread-1", "running-run", event_types=["run.delivery"])
    assert len(delivery) == 1
    assert delivery[0]["content"] == {"presented": 0, "paths": [], "by_tool": {}}
    assert (await store.get("running-run"))["status"] == "error"


@pytest.mark.anyio
async def test_reconcile_preserves_delivery_written_before_worker_crash():
    """A crash after the receipt but before status persistence keeps its facts."""
    store = MemoryRunStore()
    events = MemoryRunEventStore()
    await store.put("running-run", thread_id="thread-1", status="running", created_at="2026-01-01T00:00:00+00:00")
    await events.put_if_absent(
        thread_id="thread-1",
        run_id="running-run",
        event_type="run.delivery",
        category="outputs",
        content={"presented": 1, "paths": ["report.md"], "by_tool": {"present_files": ["report.md"]}},
    )
    manager = RunManager(store=store, event_store=events)

    recovered = await manager.reconcile_orphaned_inflight_runs(error="worker crashed", before="2026-01-01T00:00:01+00:00")

    assert [record.run_id for record in recovered] == ["running-run"]
    delivery = await events.list_events("thread-1", "running-run", event_types=["run.delivery"])
    assert len(delivery) == 1
    assert delivery[0]["content"]["presented"] == 1


@pytest.mark.anyio
async def test_reconcile_preserves_terminal_takeover_when_delivery_backfill_fails():
    """A receipt-store outage must not undo an atomically claimed orphan."""

    class FailingReceiptStore(MemoryRunEventStore):
        async def put_if_absent(self, **kwargs):
            raise RuntimeError("event store unavailable")

    store = MemoryRunStore()
    await store.put("running-run", thread_id="thread-1", status="running", created_at="2026-01-01T00:00:00+00:00")
    manager = RunManager(store=store, event_store=FailingReceiptStore())

    recovered = await manager.reconcile_orphaned_inflight_runs(error="worker crashed", before="2026-01-01T00:00:01+00:00")

    assert [record.run_id for record in recovered] == ["running-run"]
    assert (await store.get("running-run"))["status"] == "error"


@pytest.mark.anyio
async def test_reconcile_orphaned_inflight_runs_skips_live_local_run():
    """Startup recovery should not mark an active row orphaned when this worker owns it."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    record = await manager.create("thread-1")
    await manager.set_status(record.run_id, RunStatus.running)

    recovered = await manager.reconcile_orphaned_inflight_runs(
        error="Gateway restarted before this run reached a durable final state.",
    )

    stored = await store.get(record.run_id)
    assert recovered == []
    assert stored["status"] == "running"


@pytest.mark.anyio
async def test_reconcile_orphaned_inflight_runs_skips_rows_when_takeover_claim_fails():
    """Startup recovery must not report a row as recovered if the takeover claim failed."""
    store = FailingTakeoverRunStore()
    await store.put("running-run", thread_id="thread-1", status="running", created_at="2026-01-01T00:00:00+00:00")
    manager = RunManager(
        store=store,
        persistence_retry_policy=PersistenceRetryPolicy(max_attempts=2, initial_delay=0),
    )

    recovered = await manager.reconcile_orphaned_inflight_runs(
        error="Gateway restarted before this run reached a durable final state.",
        before="2026-01-01T00:00:01+00:00",
    )

    stored = await store.get("running-run")
    assert recovered == []
    assert stored["status"] == "running"
    assert store.takeover_attempts == 2


@pytest.mark.anyio
async def test_cancel_not_inflight(manager: RunManager):
    """Cancelling a completed run should return not_cancellable."""
    record = await manager.create("thread-1")
    await manager.set_status(record.run_id, RunStatus.success)

    cancelled = await manager.cancel(record.run_id)
    assert cancelled == CancelOutcome.not_cancellable


@pytest.mark.anyio
async def test_list_by_thread(manager: RunManager, monkeypatch: pytest.MonkeyPatch):
    """Same thread should return multiple runs."""
    # Advance the fake clock 1ms per call so r2 gets a strictly newer
    # created_at than r1 even on hosts with coarse wall-clock granularity
    # (Windows timestamps can repeat across consecutive creates).
    base = datetime.now(UTC)
    calls = itertools.count()
    monkeypatch.setattr(
        "deerflow.runtime.runs.manager._now_iso",
        lambda: (base + timedelta(milliseconds=next(calls))).isoformat(),
    )

    r1 = await manager.create("thread-1")
    r2 = await manager.create("thread-1")
    await manager.create("thread-2")

    runs = await manager.list_by_thread("thread-1")
    assert len(runs) == 2
    # Newest first: r2 was created after r1.
    assert runs[0].run_id == r2.run_id
    assert runs[1].run_id == r1.run_id


@pytest.mark.anyio
async def test_list_by_thread_is_stable_when_timestamps_tie(manager: RunManager, monkeypatch: pytest.MonkeyPatch):
    """Timestamp ties break on run_id so keyset pagination has a total order."""
    monkeypatch.setattr("deerflow.runtime.runs.manager._now_iso", lambda: "2026-01-01T00:00:00+00:00")

    r1 = await manager.create("thread-1")
    r2 = await manager.create("thread-1")

    runs = await manager.list_by_thread("thread-1")
    assert [run.run_id for run in runs] == sorted([r1.run_id, r2.run_id], reverse=True)


@pytest.mark.anyio
async def test_has_inflight(manager: RunManager):
    """has_inflight should be True when a run is pending or running."""
    record = await manager.create("thread-1")
    assert await manager.has_inflight("thread-1") is True

    await manager.set_status(record.run_id, RunStatus.success)
    assert await manager.has_inflight("thread-1") is False


@pytest.mark.anyio
async def test_has_inflight_ignores_checkpoint_write_reservation(manager: RunManager):
    """Internal checkpoint writers are not user-visible runs."""
    async with manager.reserve_thread_operation(
        "thread-1",
        kind=ThreadOperationKind.checkpoint_write,
    ):
        assert await manager.has_inflight("thread-1") is False


@pytest.mark.anyio
async def test_cleanup_evicts_with_store(manager_with_store: RunManager):
    """With a store, cleanup releases the record and history stays readable."""
    mgr = manager_with_store
    record = await mgr.create("thread-1")
    run_id = record.run_id
    # Mirrors the production sequence: run_agent only schedules cleanup once
    # the run is terminal and its store row has been finalized.
    await mgr.set_status(run_id, RunStatus.success)

    await mgr.cleanup(run_id, delay=0)
    assert run_id not in mgr._runs
    hydrated = await mgr.get(run_id, user_id=record.user_id)
    assert hydrated is not None
    assert hydrated.run_id == run_id
    assert hydrated.status is RunStatus.success


@pytest.mark.anyio
async def test_cleanup_without_store_preserves_history(manager: RunManager):
    """Without a store there is no fallback, so cleanup must not erase history.

    ``run_agent`` schedules cleanup for every terminal run. Evicting in
    memory-only mode would drop the record from ``_runs`` with nothing left to
    hydrate it from, making completed runs disappear from history instead of
    being released from a durable copy.
    """
    record = await manager.create("thread-1")
    run_id = record.run_id
    await manager.set_status(run_id, RunStatus.success)

    await manager.cleanup(run_id, delay=0)

    assert await manager.get(run_id) is record
    assert [r.run_id for r in await manager.list_by_thread("thread-1")] == [run_id]


@pytest.mark.anyio
async def test_discard_thread_runs_keeps_internal_operation_rows(manager_with_store: RunManager):
    """Only the thread's historical runs go; the release path owns the rest.

    The deletion that calls this holds a ``delete`` reservation, and a
    checkpoint write or a branch operation may be indexed for the same thread.
    Inverting the ``operation_kind`` guard must fail here rather than being
    absorbed by a later release: the reservation's own ``finally`` would prune
    its bucket anyway, which is why the router-level tests cannot pin it.
    """
    mgr = manager_with_store
    thread_id = "thread-1"
    finished = await mgr.create(thread_id, kwargs={"input": "keep me out of memory"})
    await mgr.set_status(finished.run_id, RunStatus.success)

    async with mgr.reserve_thread_operation(thread_id, kind=ThreadOperationKind.delete):
        dropped = await mgr.discard_thread_runs(thread_id)

        assert dropped == 1
        assert finished.run_id not in mgr._runs
        assert finished.run_id not in mgr._runs_by_thread.get(thread_id, {})
        internal = [record for record in mgr._runs.values() if record.thread_id == thread_id]
        assert [record.operation_kind for record in internal] == [ThreadOperationKind.delete]
        # The reservation still protects the request that is running.
        assert [record.run_id for record in internal] == [next(iter(mgr._runs_by_thread[thread_id]))]

    # Its own release path removes it once the reservation exits.
    assert thread_id not in mgr._runs_by_thread
    # The run's history survives through the store fallback.
    hydrated = await mgr.get(finished.run_id, user_id=finished.user_id)
    assert hydrated is not None
    assert hydrated.status is RunStatus.success


@pytest.mark.anyio
async def test_discard_thread_runs_leaves_a_live_finalize_tail_attached(manager: RunManager):
    """A finished record whose task is mid-tail is not severed.

    ``worker.py`` clears ``finalizing`` before publishing the terminal frame and
    releasing the sandbox lease, so popping here would turn the tail's
    manager-mediated writes into ``set_status called for unknown run`` warnings.
    """
    record = await manager.create("thread-1")
    await manager.set_status(record.run_id, RunStatus.success)

    async def tail() -> None:
        await asyncio.sleep(0)

    tail_task = asyncio.create_task(tail())
    record.task = tail_task
    try:
        assert await manager.discard_thread_runs("thread-1") == 0
        assert manager._runs.get(record.run_id) is record
    finally:
        await tail_task

    # Once the tail finishes, the next pass drops it.
    assert await manager.discard_thread_runs("thread-1") == 1
    assert record.run_id not in manager._runs


@pytest.mark.anyio
async def test_discard_thread_runs_hides_a_live_finalize_tail_from_reads(manager_with_store: RunManager):
    """A delete during the finalize tail must not leave the run readable.

    ``discard_thread_runs`` cannot pop the record while ``worker.py``'s tail is
    still running, so the record stays registered as its write target. Every
    public read must treat it as deleted anyway: the durable row is gone and the
    user only sees a 404 for the thread they just deleted.
    """
    mgr = manager_with_store
    record = await mgr.create("thread-1", kwargs={"input": "the user's prompt"})
    await mgr.set_status(record.run_id, RunStatus.success)

    async def tail() -> None:
        await asyncio.sleep(0.05)

    tail_task = asyncio.create_task(tail())
    record.task = tail_task
    # The router deletes the durable rows before evicting this worker's copies.
    await mgr._store.delete_by_thread("thread-1")
    try:
        assert await mgr.discard_thread_runs("thread-1") == 0

        assert await mgr.get(record.run_id, user_id=record.user_id) is None
        assert await mgr.list_by_thread("thread-1", user_id=record.user_id) == []
        assert await mgr.get_many_by_thread("thread-1", {record.run_id}) == {}
    finally:
        await tail_task

    # The tail's completion evicts it; no second delete pass and no 300s wait.
    await asyncio.wait_for(_wait_for_eviction(mgr, record.run_id), timeout=1)
    assert record.run_id not in mgr._runs
    assert "thread-1" not in mgr._runs_by_thread


async def _wait_for_eviction(manager: RunManager, run_id: str) -> None:
    while run_id in manager._runs:
        await asyncio.sleep(0.01)


@pytest.mark.anyio
async def test_hidden_record_read_stays_quiet_without_a_store(manager: RunManager, caplog: pytest.LogCaptureFixture):
    """A store-less manager must not reach for a store it does not have.

    The hidden record is authoritative for "this run is deleted", so ``get``
    settles on it before any store call. Narrowing that to a missing record let
    a store-less read fall through to ``None.get`` and log a hydration warning
    with a traceback, misattributing a local invariant to a store failure.
    """
    record = await manager.create("thread-1")
    await manager.set_status(record.run_id, RunStatus.success)

    async def tail() -> None:
        await asyncio.sleep(0.05)

    record.task = asyncio.create_task(tail())
    try:
        assert await manager.discard_thread_runs("thread-1") == 0
        assert record.evicted

        with caplog.at_level(logging.WARNING):
            assert await manager.get(record.run_id) is None
            assert await manager.aget(record.run_id) is None
        assert [r.message for r in caplog.records if "Failed to hydrate" in r.message] == []
    finally:
        await record.task


@pytest.mark.anyio
async def test_get_many_by_thread_never_rebuilds_a_hidden_record(manager_with_store: RunManager):
    """Batch reads skip evicted runs even when the store still has a row.

    ``list_by_thread`` already refuses to rebuild a hidden record from a store
    row, because the durable row is deleted before the flag is set and anything
    left is a stale or partial read. The batch reader must keep that invariant
    uniform, or a stale row resurrects a run the user just deleted.
    """
    mgr = manager_with_store
    record = await mgr.create("thread-1", kwargs={"input": "the user's prompt"})
    await mgr.set_status(record.run_id, RunStatus.success)

    async def tail() -> None:
        await asyncio.sleep(0.05)

    record.task = asyncio.create_task(tail())
    try:
        assert await mgr.discard_thread_runs("thread-1") == 0
        # A stale row surviving the delete must not satisfy the batch read.
        await mgr._store.put(
            record.run_id,
            thread_id="thread-1",
            assistant_id=record.assistant_id,
            status="success",
            multitask_strategy=record.multitask_strategy,
            metadata={},
            user_id=record.user_id,
        )
        assert await mgr.get_many_by_thread("thread-1", {record.run_id}) == {}
    finally:
        await record.task


@pytest.mark.anyio
async def test_discard_thread_runs_ignores_other_threads(manager: RunManager):
    mine = await manager.create("thread-1")
    theirs = await manager.create("thread-2")

    assert await manager.discard_thread_runs("thread-1") == 1

    assert mine.run_id not in manager._runs
    assert manager._runs.get(theirs.run_id) is theirs
    assert [r.run_id for r in await manager.list_by_thread("thread-2")] == [theirs.run_id]


@pytest.mark.anyio
async def test_set_status_with_error(manager: RunManager):
    """Error message should be stored on the record."""
    record = await manager.create("thread-1")
    await manager.set_status(record.run_id, RunStatus.error, error="Something went wrong")
    assert record.status == RunStatus.error
    assert record.error == "Something went wrong"


@pytest.mark.anyio
async def test_get_nonexistent(manager: RunManager):
    """Getting a nonexistent run should return None."""
    assert await manager.get("does-not-exist") is None


@pytest.mark.anyio
async def test_get_hydrates_store_only_run():
    """Store-only runs should be readable after process restart."""
    store = MemoryRunStore()
    await store.put(
        "run-store-only",
        thread_id="thread-1",
        assistant_id="lead_agent",
        status="success",
        multitask_strategy="reject",
        metadata={"source": "store"},
        kwargs={"input": "value"},
        created_at="2026-01-01T00:00:00+00:00",
        model_name="model-a",
    )
    manager = RunManager(store=store)

    record = await manager.get("run-store-only")

    assert record is not None
    assert record.run_id == "run-store-only"
    assert record.thread_id == "thread-1"
    assert record.assistant_id == "lead_agent"
    assert record.status == RunStatus.success
    assert record.on_disconnect == DisconnectMode.cancel
    assert record.metadata == {"source": "store"}
    assert record.kwargs == {"input": "value"}
    assert record.model_name == "model-a"
    assert record.task is None
    assert record.store_only is True


@pytest.mark.anyio
async def test_get_hydrates_run_with_null_enum_fields():
    """Rows with NULL status/on_disconnect must hydrate with safe defaults, not raise."""
    store = MemoryRunStore()
    # Simulate a SQL row where the nullable status column is NULL
    await store.put(
        "run-null-status",
        thread_id="thread-1",
        status=None,
        created_at="2026-01-01T00:00:00+00:00",
    )
    manager = RunManager(store=store)

    record = await manager.get("run-null-status")

    assert record is not None
    assert record.status == RunStatus.pending
    assert record.on_disconnect == DisconnectMode.cancel
    assert record.store_only is True


@pytest.mark.anyio
async def test_list_by_thread_hydrates_run_with_null_enum_fields():
    """list_by_thread must not skip rows with NULL status; applies safe defaults."""
    store = MemoryRunStore()
    await store.put(
        "run-null-status-list",
        thread_id="thread-null",
        status=None,
        created_at="2026-01-01T00:00:00+00:00",
    )
    manager = RunManager(store=store)

    runs = await manager.list_by_thread("thread-null")

    assert len(runs) == 1
    assert runs[0].run_id == "run-null-status-list"
    assert runs[0].status == RunStatus.pending
    assert runs[0].on_disconnect == DisconnectMode.cancel


@pytest.mark.anyio
async def test_create_record_is_not_store_only(manager: RunManager):
    """In-memory records created via create() must have store_only=False."""
    record = await manager.create("thread-1")
    assert record.store_only is False


@pytest.mark.anyio
async def test_create_rolls_back_in_memory_record_on_store_failure():
    """create() must fail and hide the run when the initial store write fails."""
    from unittest.mock import AsyncMock

    store = MemoryRunStore()
    store.put = AsyncMock(side_effect=RuntimeError("db down"))
    manager = RunManager(store=store)

    with pytest.raises(RuntimeError, match="db down"):
        await manager.create("thread-1")

    assert manager._runs == {}
    assert await manager.list_by_thread("thread-1") == []


@pytest.mark.anyio
async def test_create_rolls_back_in_memory_record_on_store_cancellation():
    """create() must also roll back when cancelled during the initial store write."""
    store = MemoryRunStore()

    async def cancelled_put(run_id, **kwargs):
        raise asyncio.CancelledError

    store.put = cancelled_put
    manager = RunManager(store=store)

    with pytest.raises(asyncio.CancelledError):
        await manager.create("thread-1")

    assert manager._runs == {}
    assert await manager.list_by_thread("thread-1") == []


@pytest.mark.anyio
async def test_create_does_not_expose_run_until_store_persist_completes():
    """Concurrent readers must wait until the new run has been persisted."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    original_put = store.put
    put_started = asyncio.Event()
    allow_put = asyncio.Event()

    async def blocking_put(run_id, **kwargs):
        put_started.set()
        await allow_put.wait()
        return await original_put(run_id, **kwargs)

    store.put = blocking_put
    create_task = asyncio.create_task(manager.create("thread-1"))
    list_task = None

    try:
        await put_started.wait()
        list_task = asyncio.create_task(manager.list_by_thread("thread-1"))
        await asyncio.sleep(0)
        assert not list_task.done()

        allow_put.set()
        record = await create_task
        runs = await list_task

        assert [run.run_id for run in runs] == [record.run_id]
    finally:
        allow_put.set()
        cleanup_tasks = []
        for task in (list_task, create_task):
            if task is None:
                continue
            if not task.done():
                task.cancel()
            cleanup_tasks.append(task)
        await asyncio.gather(*cleanup_tasks, return_exceptions=True)


@pytest.mark.anyio
async def test_get_prefers_in_memory_record_over_store():
    """In-memory records retain task/control state when store has same run."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    record = await manager.create("thread-1")
    await store.update_status(record.run_id, "success")

    fetched = await manager.get(record.run_id)

    assert fetched is record
    assert fetched.status == RunStatus.pending


@pytest.mark.anyio
async def test_list_by_thread_merges_store_runs_newest_first():
    """list_by_thread should merge memory and store rows with memory precedence."""
    store = MemoryRunStore()
    await store.put("old-store", thread_id="thread-1", status="success", created_at="2026-01-01T00:00:00+00:00")
    await store.put("other-thread", thread_id="thread-2", status="success", created_at="2026-01-03T00:00:00+00:00")
    manager = RunManager(store=store)
    memory_record = await manager.create("thread-1")

    runs = await manager.list_by_thread("thread-1")

    assert [run.run_id for run in runs] == [memory_record.run_id, "old-store"]
    assert runs[0] is memory_record


@pytest.mark.anyio
async def test_waiting_run_filter_precedes_limit_and_respects_local_status():
    store = MemoryRunStore()
    manager = RunManager(store=store)
    local = await manager.create("thread-1")
    # A stale persisted pause must not override the local non-waiting record.
    await store.put(local.run_id, thread_id="thread-1", status="waiting_for_input", created_at="2026-01-02T00:00:00+00:00")
    await store.put("paused", thread_id="thread-1", status="waiting_for_input", created_at="2026-01-01T00:00:00+00:00")
    for attempt in range(12):
        await store.put(f"retry-{attempt}", thread_id="thread-1", status="error", created_at="2026-01-03T00:00:00+00:00")

    runs = await manager.list_by_thread("thread-1", status=RunStatus.waiting_for_input, limit=1)
    assert [run.run_id for run in runs] == ["paused"]


@pytest.mark.anyio
async def test_list_by_thread_limit_does_not_let_old_memory_hide_new_store_run():
    """A local row must not consume the store query's newest-run limit."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    old_memory = await manager.create("thread-1")
    old_memory.created_at = "2026-01-01T00:00:00+00:00"
    await store.put(
        "new-store",
        thread_id="thread-1",
        status="success",
        created_at="2026-01-02T00:00:00+00:00",
    )

    runs = await manager.list_by_thread("thread-1", limit=1)

    assert [run.run_id for run in runs] == ["new-store"]


@pytest.mark.anyio
async def test_list_by_thread_keyset_returns_older_page():
    """A (created_at, run_id) cursor walks past the newest page."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    for run_id, created_at in (
        ("r1", "2026-01-01T00:00:00+00:00"),
        ("r2", "2026-01-02T00:00:00+00:00"),
        ("r3", "2026-01-03T00:00:00+00:00"),
    ):
        await store.put(run_id, thread_id="thread-1", status="success", created_at=created_at)

    first = await manager.list_by_thread("thread-1", limit=2)
    assert [run.run_id for run in first] == ["r3", "r2"]

    second = await manager.list_by_thread(
        "thread-1",
        limit=2,
        before_created_at=first[-1].created_at,
        before_run_id=first[-1].run_id,
    )
    assert [run.run_id for run in second] == ["r1"]


@pytest.mark.anyio
async def test_list_by_thread_keyset_is_stable_when_timestamps_tie():
    """Tied created_at values must not skip or duplicate across pages."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    tied = "2026-01-01T00:00:00+00:00"
    for run_id in ("a", "b", "c"):
        await store.put(run_id, thread_id="thread-1", status="success", created_at=tied)

    first = await manager.list_by_thread("thread-1", limit=2)
    assert [run.run_id for run in first] == ["c", "b"]
    second = await manager.list_by_thread(
        "thread-1",
        limit=2,
        before_created_at=first[-1].created_at,
        before_run_id=first[-1].run_id,
    )
    assert [run.run_id for run in second] == ["a"]


@pytest.mark.anyio
async def test_list_by_thread_rejects_one_sided_keyset_cursor():
    """A one-sided cursor would silently drop the bound; fail instead of paging from the start."""
    manager = RunManager()
    with pytest.raises(
        ValueError,
        match="before_created_at and before_run_id must be provided together",
    ):
        await manager.list_by_thread(
            "thread-1",
            before_created_at="2026-01-02T00:00:00+00:00",
        )
    with pytest.raises(
        ValueError,
        match="before_created_at and before_run_id must be provided together",
    ):
        await manager.list_by_thread("thread-1", before_run_id="r2")
    with pytest.raises(
        ValueError,
        match="before_created_at and before_run_id must be provided together",
    ):
        await manager.list_by_thread(
            "thread-1",
            before_created_at="2026-01-02T00:00:00+00:00",
            before_run_id="",
        )
    with pytest.raises(
        ValueError,
        match="before_created_at must be an ISO-8601 timestamp",
    ):
        await manager.list_by_thread(
            "thread-1",
            before_created_at="not-a-timestamp",
            before_run_id="r2",
        )


@pytest.mark.anyio
async def test_list_by_thread_keyset_accepts_space_decoded_offset():
    """Query-decoded '+00:00' (a space) must still walk to the older page."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    for run_id, created_at in (
        ("r1", "2026-01-01T00:00:00+00:00"),
        ("r2", "2026-01-02T00:00:00+00:00"),
        ("r3", "2026-01-03T00:00:00+00:00"),
    ):
        await store.put(run_id, thread_id="thread-1", status="success", created_at=created_at)

    older = await manager.list_by_thread(
        "thread-1",
        limit=2,
        before_created_at="2026-01-02T00:00:00 00:00",
        before_run_id="r2",
    )
    assert [run.run_id for run in older] == ["r1"]


@pytest.mark.anyio
async def test_create_defaults(manager: RunManager):
    """Create with no optional args should use defaults."""
    record = await manager.create("thread-1")
    assert record.metadata == {}
    assert record.kwargs == {}
    assert record.multitask_strategy == "reject"
    assert record.assistant_id is None


@pytest.mark.anyio
async def test_model_name_create_or_reject():
    """create_or_reject should accept and persist model_name."""
    from deerflow.runtime.runs.schemas import DisconnectMode

    store = MemoryRunStore()
    mgr = RunManager(store=store)

    record = await mgr.create_or_reject(
        "thread-1",
        assistant_id="lead_agent",
        on_disconnect=DisconnectMode.cancel,
        metadata={"key": "val"},
        kwargs={"input": {}},
        multitask_strategy="reject",
        model_name="anthropic.claude-sonnet-4-20250514-v1:0",
    )
    assert record.model_name == "anthropic.claude-sonnet-4-20250514-v1:0"
    assert record.status == RunStatus.pending

    # Verify model_name was persisted to store
    stored = await store.get(record.run_id)
    assert stored is not None
    assert stored["model_name"] == "anthropic.claude-sonnet-4-20250514-v1:0"

    # Verify retrieval returns the model_name via in-memory record
    fetched = await mgr.get(record.run_id)
    assert fetched is not None
    assert fetched.model_name == "anthropic.claude-sonnet-4-20250514-v1:0"


@pytest.mark.anyio
async def test_create_or_reject_interrupt_persists_interrupted_status_to_store():
    """interrupt strategy should persist interrupted status for old runs."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    old = await manager.create("thread-1")
    await manager.set_status(old.run_id, RunStatus.running)

    new = await manager.create_or_reject("thread-1", multitask_strategy="interrupt")

    stored_old = await store.get(old.run_id)
    assert new.run_id != old.run_id
    assert old.status == RunStatus.interrupted
    assert stored_old is not None
    assert stored_old["status"] == "interrupted"


@pytest.mark.anyio
async def test_create_or_reject_does_not_interrupt_old_run_when_new_run_store_write_fails():
    """A failed new-run persist must not cancel the existing inflight run."""
    from unittest.mock import AsyncMock

    store = MemoryRunStore()
    manager = RunManager(store=store)
    old = await manager.create("thread-1")
    await manager.set_status(old.run_id, RunStatus.running)
    store.create_thread_operation_atomic = AsyncMock(side_effect=RuntimeError("db down"))

    with pytest.raises(RuntimeError, match="db down"):
        await manager.create_or_reject("thread-1", multitask_strategy="interrupt")

    assert manager.drain_snapshot().admitting_runs == 0
    stored_old = await store.get(old.run_id)
    assert list(manager._runs) == [old.run_id]
    assert old.status == RunStatus.running
    assert old.abort_event.is_set() is False
    assert stored_old is not None
    assert stored_old["status"] == "running"


@pytest.mark.anyio
async def test_create_or_reject_does_not_interrupt_old_run_when_new_run_store_write_is_cancelled():
    """Cancellation during new-run persist must not cancel the existing run."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    old = await manager.create("thread-1")
    await manager.set_status(old.run_id, RunStatus.running)

    async def cancelled_create(run_id, **kwargs):
        raise asyncio.CancelledError

    store.create_thread_operation_atomic = cancelled_create

    with pytest.raises(asyncio.CancelledError):
        await manager.create_or_reject("thread-1", multitask_strategy="interrupt")

    assert manager.drain_snapshot().admitting_runs == 0
    stored_old = await store.get(old.run_id)
    assert list(manager._runs) == [old.run_id]
    assert old.status == RunStatus.running
    assert old.abort_event.is_set() is False
    assert stored_old is not None
    assert stored_old["status"] == "running"


def cancel_after_registration(monkeypatch, manager, old):
    original_index = manager._index_run_locked

    def index_and_cancel(record):
        original_index(record)
        if record is not old:
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)

    monkeypatch.setattr(manager, "_index_run_locked", index_and_cancel)


@pytest.mark.anyio
@pytest.mark.parametrize("strategy", ["interrupt", "rollback"])
async def test_create_or_reject_cancellation_after_registration_interrupts_replacement(
    monkeypatch: pytest.MonkeyPatch,
    strategy: str,
) -> None:
    """Cancellation after admission must not leave the replacement active."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    old = await manager.create("thread-1")
    await manager.set_status(old.run_id, RunStatus.running)
    cancel_after_registration(monkeypatch, manager, old)
    create_task = asyncio.create_task(manager.create_or_reject("thread-1", multitask_strategy=strategy))

    with pytest.raises(asyncio.CancelledError):
        _ = await create_task

    records = await manager.list_by_thread("thread-1")
    replacement = next(record for record in records if record.run_id != old.run_id)
    stored_replacement = await store.get(replacement.run_id)
    assert not await manager.has_inflight("thread-1")
    assert replacement.status == RunStatus.interrupted
    assert replacement.abort_event.is_set()
    assert stored_replacement is not None
    assert stored_replacement["status"] == RunStatus.interrupted.value


@pytest.mark.anyio
async def test_create_or_reject_repeated_cancellation_drains_replacement_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated cancellation must not abandon the durable cleanup task."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    old = await manager.create("thread-1")
    await manager.set_status(old.run_id, RunStatus.running)
    replacement_persist_started = asyncio.Event()
    release_replacement_persist = asyncio.Event()
    original_persist_status = manager._persist_status

    async def staged_persist_status(record: Any, status: RunStatus, **kwargs: Any) -> bool:
        replacement_persist_started.set()
        await asyncio.wait_for(release_replacement_persist.wait(), timeout=10)
        return await original_persist_status(record, status, **kwargs)

    monkeypatch.setattr(manager, "_persist_status", staged_persist_status)
    cancel_after_registration(monkeypatch, manager, old)
    create_task = asyncio.create_task(manager.create_or_reject("thread-1", multitask_strategy="interrupt"))
    await asyncio.wait_for(replacement_persist_started.wait(), timeout=10)
    replacement = next(record for record in manager._runs.values() if record.run_id != old.run_id)
    create_task.cancel()
    await asyncio.sleep(0)
    assert not create_task.done()
    release_replacement_persist.set()
    with pytest.raises(asyncio.CancelledError):
        _ = await asyncio.wait_for(create_task, timeout=1)

    stored_replacement = await store.get(replacement.run_id)
    assert replacement.status == RunStatus.interrupted
    assert stored_replacement is not None
    assert stored_replacement["status"] == RunStatus.interrupted.value


@pytest.mark.anyio
async def test_create_or_reject_retries_replacement_when_cancel_status_cannot_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed best-effort update must get a strict durable retry."""

    class FailFirstReplacementInterruptStore(MemoryRunStore):
        failed = False

        async def get(self, run_id: str, *, user_id: str | None = None) -> dict[str, Any] | None:
            raw = await super().get(run_id)
            if raw is not None and raw.get("status") == RunStatus.pending.value and raw.get("user_id") is not None and user_id != raw.get("user_id"):
                raise RuntimeError("replacement lookup was not owner-scoped")
            return await super().get(run_id, user_id=user_id)

        async def update_status(self, run_id: str, status: str, **kwargs: Any) -> bool:
            row = await super().get(run_id)
            if not self.failed and status == RunStatus.interrupted.value and row is not None and row.get("status") == RunStatus.pending.value:
                self.failed = True
                raise RuntimeError("replacement status write failed")
            return await super().update_status(run_id, status, **kwargs)

    store = FailFirstReplacementInterruptStore()
    manager = RunManager(store=store)
    old = await manager.create("thread-1", user_id="owner-1")
    await manager.set_status(old.run_id, RunStatus.running)
    cancel_after_registration(monkeypatch, manager, old)
    create_task = asyncio.create_task(manager.create_or_reject("thread-1", multitask_strategy="interrupt", user_id="owner-1"))

    with pytest.raises(asyncio.CancelledError):
        _ = await asyncio.wait_for(create_task, timeout=1)

    replacement = next(record for record in manager._runs.values() if record.run_id != old.run_id)
    stored_replacement = await store.get(replacement.run_id, user_id="owner-1")
    assert stored_replacement is not None
    assert stored_replacement["status"] == RunStatus.interrupted.value
    assert replacement.status == RunStatus.interrupted
    assert replacement.terminal_status_persisted is True
    assert not await manager.has_inflight("thread-1")


@pytest.mark.anyio
async def test_create_or_reject_cleanup_failure_preserves_caller_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cleanup IO failure must not replace the caller's CancelledError."""

    class FailingReplacementCleanupStore(MemoryRunStore):
        replacement_update_failed = False

        async def update_status(self, run_id: str, status: str, **kwargs: Any) -> bool:
            row = await super().get(run_id)
            if status == RunStatus.interrupted.value and row is not None and row.get("status") == RunStatus.pending.value:
                self.replacement_update_failed = True
                raise RuntimeError("replacement status unavailable")
            return await super().update_status(run_id, status, **kwargs)

        async def get(self, run_id: str, *, user_id: str | None = None) -> dict[str, Any] | None:
            row = await super().get(run_id, user_id=user_id)
            if self.replacement_update_failed and row is not None and row.get("status") == RunStatus.pending.value:
                raise RuntimeError("replacement verification unavailable")
            return row

    store = FailingReplacementCleanupStore()
    manager = RunManager(store=store)
    old = await manager.create("thread-1")
    await manager.set_status(old.run_id, RunStatus.running)
    cancel_after_registration(monkeypatch, manager, old)
    create_task = asyncio.create_task(manager.create_or_reject("thread-1", multitask_strategy="interrupt"))

    with pytest.raises(asyncio.CancelledError):
        _ = await asyncio.wait_for(create_task, timeout=1)


@pytest.mark.anyio
async def test_create_or_reject_preserves_peer_terminal_status_during_cancel_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A peer terminal transition must win the strict cancellation retry."""

    class PeerWinsReplacementInterruptStore(MemoryRunStore):
        replacement_attempts = 0

        async def update_status(self, run_id: str, status: str, **kwargs: Any) -> bool:
            row = await self.get(run_id)
            if status == RunStatus.interrupted.value and row is not None and row.get("status") == RunStatus.pending.value:
                self.replacement_attempts += 1
                if self.replacement_attempts == 1:
                    raise RuntimeError("replacement status write failed")
                await super().update_status(run_id, RunStatus.error.value, error="peer takeover")
                return False
            return await super().update_status(run_id, status, **kwargs)

    store = PeerWinsReplacementInterruptStore()
    manager = RunManager(store=store)
    old = await manager.create("thread-1")
    await manager.set_status(old.run_id, RunStatus.running)
    cancel_after_registration(monkeypatch, manager, old)
    create_task = asyncio.create_task(manager.create_or_reject("thread-1", multitask_strategy="interrupt"))

    with pytest.raises(asyncio.CancelledError):
        _ = await asyncio.wait_for(create_task, timeout=1)

    replacement = next(record for record in manager._runs.values() if record.run_id != old.run_id)
    stored_replacement = await store.get(replacement.run_id)
    assert stored_replacement is not None
    assert stored_replacement["status"] == RunStatus.error.value
    assert stored_replacement["error"] == "peer takeover"
    assert replacement.status == RunStatus.error
    assert replacement.error == "peer takeover"
    assert not await manager.has_inflight("thread-1")


@pytest.mark.anyio
async def test_create_or_reject_rollback_persists_interrupted_status_to_store():
    """rollback strategy should persist interrupted status for old runs."""
    store = MemoryRunStore()
    manager = RunManager(store=store)
    old = await manager.create("thread-1")
    await manager.set_status(old.run_id, RunStatus.running)

    new = await manager.create_or_reject("thread-1", multitask_strategy="rollback")

    stored_old = await store.get(old.run_id)
    assert new.run_id != old.run_id
    assert old.status == RunStatus.interrupted
    assert stored_old is not None
    assert stored_old["status"] == "interrupted"


@pytest.mark.anyio
async def test_model_name_default_is_none():
    """create_or_reject without model_name should default to None."""
    from deerflow.runtime.runs.schemas import DisconnectMode

    store = MemoryRunStore()
    mgr = RunManager(store=store)

    record = await mgr.create_or_reject(
        "thread-1",
        on_disconnect=DisconnectMode.cancel,
        model_name=None,
    )
    assert record.model_name is None

    stored = await store.get(record.run_id)
    assert stored["model_name"] is None


# ---------------------------------------------------------------------------
# Store fallback tests (simulates gateway restart scenario)
# ---------------------------------------------------------------------------


@pytest.fixture
def manager_with_store() -> RunManager:
    """RunManager backed by a MemoryRunStore."""
    return RunManager(store=MemoryRunStore())


@pytest.mark.anyio
async def test_list_by_thread_returns_store_records_after_restart(manager_with_store: RunManager):
    """After in-memory state is cleared (simulating restart), list_by_thread
    should still return runs from the persistent store."""
    mgr = manager_with_store
    r1 = await mgr.create("thread-1", "agent-1")
    await mgr.set_status(r1.run_id, RunStatus.success)
    r2 = await mgr.create("thread-1", "agent-2")
    await mgr.set_status(r2.run_id, RunStatus.error, error="boom")

    # Clear in-memory dict to simulate a restart
    mgr._runs.clear()

    runs = await mgr.list_by_thread("thread-1")
    assert len(runs) == 2
    statuses = {r.run_id: r.status for r in runs}
    assert statuses[r1.run_id] == RunStatus.success
    assert statuses[r2.run_id] == RunStatus.error
    # Verify other fields survive the round-trip
    for r in runs:
        assert r.thread_id == "thread-1"
        assert ISO_RE.match(r.created_at)


@pytest.mark.anyio
async def test_list_by_thread_merges_in_memory_and_store(manager_with_store: RunManager):
    """In-memory runs should be included alongside store-only records."""
    mgr = manager_with_store

    # Create a run and let it complete (will be in both memory and store)
    r1 = await mgr.create("thread-1")
    await mgr.set_status(r1.run_id, RunStatus.success)

    # Simulate restart: clear memory, then create a new in-memory run
    mgr._runs.clear()
    r2 = await mgr.create("thread-1")

    runs = await mgr.list_by_thread("thread-1")
    assert len(runs) == 2
    run_ids = {r.run_id for r in runs}
    assert r1.run_id in run_ids
    assert r2.run_id in run_ids

    # r2 should be the in-memory record (has live state)
    r2_record = next(r for r in runs if r.run_id == r2.run_id)
    assert r2_record is r2  # same object reference


@pytest.mark.anyio
async def test_list_by_thread_no_store():
    """Without a store, list_by_thread should only return in-memory runs."""
    mgr = RunManager()
    await mgr.create("thread-1")

    mgr._runs.clear()
    runs = await mgr.list_by_thread("thread-1")
    assert runs == []


@pytest.mark.anyio
async def test_aget_returns_in_memory_record(manager_with_store: RunManager):
    """aget should return the in-memory record when available."""
    mgr = manager_with_store
    r1 = await mgr.create("thread-1", "agent-1")

    result = await mgr.aget(r1.run_id)
    assert result is r1  # same object


@pytest.mark.anyio
async def test_aget_falls_back_to_store(manager_with_store: RunManager):
    """aget should return a record from the store when not in memory."""
    mgr = manager_with_store
    r1 = await mgr.create("thread-1", "agent-1")
    await mgr.set_status(r1.run_id, RunStatus.success)

    mgr._runs.clear()

    result = await mgr.aget(r1.run_id)
    assert result is not None
    assert result.run_id == r1.run_id
    assert result.status == RunStatus.success
    assert result.thread_id == "thread-1"
    assert result.assistant_id == "agent-1"


@pytest.mark.anyio
async def test_aget_falls_back_to_store_with_user_filter():
    """aget should honor user_id when reading store-only records."""
    store = MemoryRunStore()
    await store.put("run-1", thread_id="thread-1", user_id="user-1", status="success")
    mgr = RunManager(store=store)

    allowed = await mgr.aget("run-1", user_id="user-1")
    denied = await mgr.aget("run-1", user_id="user-2")
    assert allowed is not None
    assert denied is None


@pytest.mark.anyio
async def test_aget_returns_none_for_unknown(manager_with_store: RunManager):
    """aget should return None for a run ID that doesn't exist anywhere."""
    result = await manager_with_store.aget("nonexistent-run-id")
    assert result is None


@pytest.mark.anyio
async def test_aget_store_failure_is_graceful():
    """If the store raises, aget should return None instead of propagating."""
    from unittest.mock import AsyncMock

    store = MemoryRunStore()
    store.get = AsyncMock(side_effect=RuntimeError("db down"))
    mgr = RunManager(store=store)

    result = await mgr.aget("some-id")
    assert result is None


@pytest.mark.anyio
async def test_get_can_surface_store_failure_for_lifecycle_callers():
    """Lifecycle code must distinguish a missing run from an unavailable store."""
    from unittest.mock import AsyncMock

    store = MemoryRunStore()
    store.get = AsyncMock(side_effect=RuntimeError("db down"))
    mgr = RunManager(store=store)

    with pytest.raises(RuntimeError, match="db down"):
        await mgr.get("some-id", raise_on_store_error=True)


@pytest.mark.anyio
async def test_list_by_thread_store_failure_is_graceful():
    """If the store raises, list_by_thread should return only in-memory runs."""
    from unittest.mock import AsyncMock

    store = MemoryRunStore()
    store.list_by_thread = AsyncMock(side_effect=RuntimeError("db down"))
    mgr = RunManager(store=store)

    r1 = await mgr.create("thread-1")
    runs = await mgr.list_by_thread("thread-1")
    assert len(runs) == 1
    assert runs[0].run_id == r1.run_id


@pytest.mark.anyio
async def test_list_by_thread_falls_back_to_store_with_user_filter():
    """list_by_thread should return only the requesting user's store records."""
    store = MemoryRunStore()
    await store.put("run-1", thread_id="thread-1", user_id="user-1", status="success")
    await store.put("run-2", thread_id="thread-1", user_id="user-2", status="success")
    mgr = RunManager(store=store)

    runs = await mgr.list_by_thread("thread-1", user_id="user-1")
    assert [r.run_id for r in runs] == ["run-1"]


# ---------------------------------------------------------------------------
# Per-thread index (thread_id -> run_ids): keeps per-thread queries
# O(runs-in-thread) instead of scanning every in-memory run, and stays
# consistent with ``_runs`` across create / cleanup / rollback.
# ---------------------------------------------------------------------------


class _FailingPutRunStore(MemoryRunStore):
    """Memory run store whose every ``put`` and atomic operation create fails."""

    async def put(self, run_id, **kwargs):
        raise ValueError("simulated persist failure")

    async def create_thread_operation_atomic(self, run_id, **kwargs):
        raise ValueError("simulated persist failure")


@pytest.mark.anyio
async def test_thread_index_scopes_runs_per_thread(manager: RunManager):
    a1 = await manager.create("thread-a")
    a2 = await manager.create("thread-a")
    b1 = await manager.create("thread-b")

    # The index mirrors _runs membership, bucketed by thread.
    assert set(manager._runs_by_thread["thread-a"]) == {a1.run_id, a2.run_id}
    assert set(manager._runs_by_thread["thread-b"]) == {b1.run_id}

    # Per-thread queries return only that thread's runs (no cross-thread leak).
    assert {r.run_id for r in await manager.list_by_thread("thread-a")} == {a1.run_id, a2.run_id}
    assert {r.run_id for r in await manager.list_by_thread("thread-b")} == {b1.run_id}
    assert await manager.list_by_thread("thread-missing") == []


@pytest.mark.anyio
async def test_thread_index_preserves_insertion_order(manager: RunManager):
    # The index is insertion-ordered (dict-as-ordered-set) so list_by_thread
    # keeps the stable tie-breaking the full-scan implementation guaranteed.
    first = await manager.create("thread-a")
    second = await manager.create("thread-a")
    assert list(manager._runs_by_thread["thread-a"]) == [first.run_id, second.run_id]


@pytest.mark.anyio
async def test_thread_index_cleanup_prunes_run_and_empty_bucket(manager_with_store: RunManager):
    mgr = manager_with_store
    a1 = await mgr.create("thread-a")
    a2 = await mgr.create("thread-a")

    await mgr.cleanup(a1.run_id, delay=0)
    assert a1.run_id not in mgr._runs
    assert set(mgr._runs_by_thread["thread-a"]) == {a2.run_id}

    await mgr.cleanup(a2.run_id, delay=0)
    # Empty buckets are pruned so the index cannot grow without bound.
    assert "thread-a" not in mgr._runs_by_thread
    # Both records survive as store-only history; the store does not promise
    # to preserve the in-memory insertion order.
    assert {r.run_id for r in await mgr.list_by_thread("thread-a")} == {a1.run_id, a2.run_id}


@pytest.mark.anyio
async def test_has_inflight_reflects_index(manager: RunManager):
    record = await manager.create("thread-a")
    assert await manager.has_inflight("thread-a") is True
    assert await manager.has_inflight("thread-b") is False

    await manager.set_status(record.run_id, RunStatus.success)
    assert await manager.has_inflight("thread-a") is False


@pytest.mark.anyio
async def test_create_or_reject_inflight_is_thread_scoped(manager: RunManager):
    await manager.create_or_reject("thread-a", multitask_strategy="reject")
    # A different thread is unaffected by thread-a's active run.
    await manager.create_or_reject("thread-b", multitask_strategy="reject")
    # A second active run on the same thread is rejected.
    with pytest.raises(ConflictError):
        await manager.create_or_reject("thread-a", multitask_strategy="reject")


@pytest.mark.anyio
async def test_failed_create_unindexes_run():
    manager = RunManager(store=_FailingPutRunStore())
    with pytest.raises(ValueError):
        await manager.create("thread-a")
    # A rolled-back run must leave no trace in either _runs or the index.
    assert manager._runs == {}
    assert "thread-a" not in manager._runs_by_thread


@pytest.mark.anyio
async def test_failed_create_or_reject_unindexes_run():
    # Symmetric to test_failed_create_unindexes_run: create_or_reject has its own
    # insert + rollback-unindex site, so a persist failure there must also leave
    # neither _runs nor the index holding the rolled-back run. This closes the last
    # mutation path not exercised by an index-consistency test.
    manager = RunManager(store=_FailingPutRunStore())
    with pytest.raises(ValueError):
        await manager.create_or_reject("thread-a", multitask_strategy="reject")
    assert manager._runs == {}
    assert "thread-a" not in manager._runs_by_thread
