"""Deterministic terminal attribution and independent lease deadline regressions."""

import asyncio
import sqlite3
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from deerflow.config.run_ownership_config import RunOwnershipConfig
from deerflow.runtime import RunManager, RunStatus
from deerflow.runtime.runs.manager import RunStartupError
from deerflow.runtime.runs.store.base import RunStore, StatusFinalization
from deerflow.runtime.runs.store.memory import MemoryRunStore


def manager_for(store):
    return RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=0))


async def staged(manager, thread="thread"):
    record = await manager.create_or_reject(thread)
    record.terminal_commit_pending = True
    await manager.set_status(record.run_id, RunStatus.success, persist=False)
    return record


async def finish(*tasks):
    for task in tasks:
        if not task.done():
            task.cancel()
    for task in tasks:
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)


@pytest.mark.anyio
@pytest.mark.parametrize("status", [RunStatus.success, RunStatus.error])
async def test_identical_peer_terminal_row_is_not_own_ack(status):
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    await manager.set_status(record.run_id, status, persist=False)
    assert (await store.finalize_if_not_cancelled(record.run_id, status=status.value)).finalized
    await manager._renew_leases()
    assert record.ownership_lost, "an externally committed identical row must fence the unconfirmed writer"


@pytest.mark.anyio
async def test_rejected_cas_has_no_status_or_completion_fallback():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    store.finalize_if_not_cancelled = AsyncMock(return_value=StatusFinalization(finalized=False))
    store.update_status = AsyncMock(wraps=store.update_status)
    store.update_run_completion = AsyncMock(wraps=store.update_run_completion)
    await manager.set_status_if_not_cancelled(record.run_id, RunStatus.success)
    await manager.update_run_completion(record.run_id, status="success", total_tokens=7)
    assert (await store.get(record.run_id))["status"] == "pending"
    store.update_status.assert_not_awaited()
    store.update_run_completion.assert_not_awaited()
    assert record.ownership_lost


@pytest.mark.anyio
async def test_unacknowledged_completion_cannot_terminalize_or_recreate():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    await manager.update_run_completion(record.run_id, status="success", total_tokens=7)
    assert (await store.get(record.run_id))["status"] == "pending"
    assert not record.terminal_status_persisted
    await store.delete(record.run_id)
    await manager.update_run_completion(record.run_id, status="success")
    assert await store.get(record.run_id) is None


@pytest.mark.anyio
async def test_metadata_persistence_retains_idempotency_without_store_io_under_lock():
    store = MemoryRunStore()
    manager = RunManager(store=store)
    record = await manager.create_or_reject("thread", idempotency_key="admission-key", idempotency_request={"input": "same"})
    record.metadata["hitl_approval"] = {"request_id": "approval-1"}
    original_put = store.put

    async def checked_put(*args, **kwargs):
        assert not manager._lock.locked()
        return await original_put(*args, **kwargs)

    store.put = checked_put

    assert await manager.persist_metadata(record.run_id) is True
    row = await store.get(record.run_id)
    assert row["idempotency_key"] == "admission-key"
    assert row["idempotency_request"] == {"input": "same"}
    assert row["metadata"]["hitl_approval"] == {"request_id": "approval-1"}


@pytest.mark.anyio
async def test_mark_approval_answered_retries_and_updates_memory_and_store():
    import sqlite3

    from deerflow.runtime.runs.manager import PersistenceRetryPolicy

    store = MemoryRunStore()
    manager = RunManager(
        store=store,
        persistence_retry_policy=PersistenceRetryPolicy(max_attempts=2, initial_delay=0, max_delay=0),
    )
    identity = {"version": 1, "kind": "resume", "sha256": "a" * 64}
    paused = await manager.create_or_reject(
        "thread",
        metadata={"hitl_approval": {"request_id": "approval-1"}, "retained": True},
        idempotency_key="admission-key",
        idempotency_request=identity,
    )
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input)
    original_answer = store.answer_approval
    attempts = 0

    async def fail_once(run_id, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.OperationalError("database is locked")
        return await original_answer(run_id, **kwargs)

    store.answer_approval = fail_once
    assert await manager.mark_approval_answered("thread") is not None

    assert attempts == 2
    assert paused.status == RunStatus.success
    assert paused.metadata == {"retained": True}
    answered = await store.get(paused.run_id)
    assert answered["status"] == "success"
    assert answered["metadata"] == {"retained": True}
    assert answered["idempotency_key"] == "admission-key"
    assert answered["idempotency_request"] == identity


@pytest.mark.anyio
async def test_mark_approval_answered_has_single_cross_manager_winner():
    store = MemoryRunStore()
    first = RunManager(store=store, worker_id="worker-a")
    second = RunManager(store=store, worker_id="worker-b")
    paused = await first.create_or_reject(
        "thread",
        metadata={"hitl_approval": {"request_id": "approval-1"}, "retained": True},
    )
    await first.set_status(paused.run_id, RunStatus.waiting_for_input)
    original_answer = store.answer_approval
    both_answer_attempts = asyncio.Event()
    attempts = 0

    async def synchronized_answer(run_id, *, metadata, answered_updated_at, expected_request_id=None):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            both_answer_attempts.set()
        await asyncio.wait_for(both_answer_attempts.wait(), 10)
        return await original_answer(
            run_id,
            metadata=metadata,
            answered_updated_at=answered_updated_at,
            expected_request_id=expected_request_id,
        )

    store.answer_approval = synchronized_answer

    results = await asyncio.gather(
        first.mark_approval_answered("thread"),
        second.mark_approval_answered("thread"),
    )

    assert sorted(result is not None for result in results) == [False, True]
    answered = await store.get(paused.run_id)
    assert answered["status"] == "success"
    assert answered["metadata"] == {"retained": True}


@pytest.mark.anyio
async def test_stale_response_cannot_consume_newer_pause_across_managers():
    store = MemoryRunStore()
    owner = RunManager(store=store, worker_id="worker-a")
    peer = RunManager(store=store, worker_id="worker-b")

    def metadata(request_id):
        return {
            "hitl_approval": {
                "kind": "hitl_approval",
                "request_id": request_id,
                "pending_tool_call_ids": ["call-1"],
                "actions": [{"tool_call_id": "call-1", "request_id": request_id}],
            },
            "retained": True,
        }

    first = await owner.create_or_reject("thread", metadata=metadata("approval-1"))
    await owner.set_status(first.run_id, RunStatus.waiting_for_input)
    first_answer = await owner.mark_approval_answered("thread", expected_request_ids={"call-1": "approval-1"})
    assert first_answer is not None

    second = await owner.create_or_reject("thread", metadata=metadata("approval-2"))
    await owner.set_status(second.run_id, RunStatus.waiting_for_input)

    # The peer has no process-local record or lock in common with the owner.
    # Its response was validated against P1, but the newest durable pause is P2.
    assert await peer.mark_approval_answered("thread", expected_request_ids={"call-1": "approval-1"}) is None
    assert (await store.get(second.run_id))["status"] == "waiting_for_input"
    assert (await store.get(second.run_id))["metadata"] == metadata("approval-2")

    second_answer = await peer.mark_approval_answered("thread", expected_request_ids={"call-1": "approval-2"})
    assert second_answer is not None
    assert second_answer.record.store_only
    assert (await store.get(second.run_id))["status"] == "success"

    assert await peer.restore_approval_answer(second_answer) is True
    restored = await store.get(second.run_id)
    assert restored["metadata"] == metadata("approval-2")
    assert await peer.restore_approval_answer(second_answer) is False


@pytest.mark.anyio
async def test_restore_approval_answer_rejects_stale_committed_version(run_lease_clock):
    store = MemoryRunStore()
    manager = RunManager(store=store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}, "retained": True})
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input)

    answer = await manager.mark_approval_answered("thread")
    assert answer is not None
    committed = await store.get(paused.run_id)
    assert answer.answered_updated_at == committed["updated_at"]

    run_lease_clock.current += timedelta(seconds=1)
    await store.put(paused.run_id, thread_id="thread", status="success", metadata={"retained": True})
    assert (await store.get(paused.run_id))["updated_at"] != answer.answered_updated_at
    assert await manager.restore_approval_answer(answer) is False
    assert (await store.get(paused.run_id))["status"] == "success"


@pytest.mark.anyio
async def test_mark_approval_answered_acknowledges_worker_finalization_before_store_io(run_lease_clock):
    store = MemoryRunStore()
    manager = manager_for(store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}})
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input)
    previous_revision = paused.terminal_status_revision
    original_answer = store.answer_approval
    answered_cas_started, release_answered_cas = asyncio.Event(), asyncio.Event()

    async def hold_answered_cas(run_id, **kwargs):
        answered_cas_started.set()
        await release_answered_cas.wait()
        return await original_answer(run_id, **kwargs)

    store.answer_approval = hold_answered_cas
    answered = asyncio.create_task(manager.mark_approval_answered("thread"))
    try:
        await asyncio.wait_for(answered_cas_started.wait(), 10)
        assert paused.terminal_status_revision == previous_revision + 1
        assert paused.terminal_commit_proof is not None
        assert paused.terminal_commit_proof.status == RunStatus.success
        assert manager.terminal_event_status(paused) == "success"
        assert not paused.terminal_status_persisted
        release_answered_cas.set()
        answer = await asyncio.wait_for(answered, 1)
        assert answer is not None
    finally:
        release_answered_cas.set()
        await finish(answered)

    receipt = object()
    seal_evidence = AsyncMock(return_value=True)
    store.seal_evidence = seal_evidence
    assert await manager.seal_completed_evidence(paused.run_id, receipt) is True
    seal_evidence.assert_awaited_once_with(paused.run_id, owner_worker_id="owner", receipt=receipt)
    run_lease_clock.current += timedelta(hours=2)
    await manager.update_run_completion(paused.run_id, status="success", total_tokens=17, message_count=2)
    completed = await store.get(paused.run_id)
    assert completed["total_tokens"] == 17
    assert completed["message_count"] == 2
    assert paused.terminal_status_persisted
    assert manager.terminal_event_status(paused) == "success"
    assert paused.updated_at == completed["updated_at"] == answer.answered_updated_at
    assert await manager.restore_approval_answer(answer)


@pytest.mark.anyio
async def test_stale_paused_status_ack_cannot_replace_answered_proof():
    store = MemoryRunStore()
    manager = manager_for(store)
    paused = await manager.create_or_reject("thread", metadata={"retained": True})
    paused.metadata = {**paused.metadata, "hitl_approval": {"request_id": "approval-1"}}
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input, persist=False)
    paused_revision = paused.terminal_status_revision
    original_finalize = store.finalize_if_not_cancelled
    committed, release_ack = asyncio.Event(), asyncio.Event()

    async def commit_then_hold_ack(*args, **kwargs):
        result = await original_finalize(*args, **kwargs)
        committed.set()
        await release_ack.wait()
        return result

    store.finalize_if_not_cancelled = commit_then_hold_ack
    worker_commit = asyncio.create_task(manager.set_status_if_not_cancelled(paused.run_id, RunStatus.waiting_for_input))
    try:
        await asyncio.wait_for(committed.wait(), 10)
        assert (await store.get(paused.run_id))["metadata"] == paused.metadata
        assert await manager.mark_approval_answered("thread") is not None
        assert paused.terminal_status_revision == paused_revision + 1
        assert paused.terminal_commit_proof is not None
        assert paused.terminal_commit_proof.status == RunStatus.success
        assert paused.terminal_status_persisted
        release_ack.set()
        await asyncio.wait_for(worker_commit, 1)
    finally:
        release_ack.set()
        await finish(worker_commit)

    answered = await store.get(paused.run_id)
    assert answered["status"] == RunStatus.success.value
    assert paused.status == RunStatus.success
    assert paused.terminal_commit_proof.status == RunStatus.success
    assert paused.terminal_status_revision == paused_revision + 1
    assert manager.terminal_event_status(paused) == "success"


@pytest.mark.anyio
async def test_worker_waiting_metadata_put_cannot_resurrect_answered_run():
    store = MemoryRunStore()
    manager = RunManager(store=store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}, "retained": True})
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input)
    original_put = store.put
    stale_put_started, release_stale_put = asyncio.Event(), asyncio.Event()

    async def hold_worker_waiting_put(run_id, **kwargs):
        if kwargs["status"] == RunStatus.waiting_for_input.value:
            stale_put_started.set()
            await release_stale_put.wait()
        await original_put(run_id, **kwargs)

    store.put = hold_worker_waiting_put
    worker_persist = asyncio.create_task(manager.persist_metadata(paused.run_id))
    try:
        await asyncio.wait_for(stale_put_started.wait(), 10)
        assert await manager.mark_approval_answered("thread") is not None
        assert (await store.get(paused.run_id))["status"] == RunStatus.success.value
        release_stale_put.set()
        assert await asyncio.wait_for(worker_persist, 1) is True
    finally:
        release_stale_put.set()
        await finish(worker_persist)

    assert paused.status == RunStatus.success
    assert paused.metadata == {"retained": True}
    answered = await store.get(paused.run_id)
    assert answered["status"] == RunStatus.success.value
    assert answered["metadata"] == {"retained": True}


@pytest.mark.anyio
async def test_mark_approval_answered_reconciles_newer_local_state():
    store = MemoryRunStore()
    manager = RunManager(store=store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}})
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input)
    original_answer = store.answer_approval
    answered_cas_started, release_answered_cas = asyncio.Event(), asyncio.Event()

    async def hold_answered_cas(run_id, **kwargs):
        answered_cas_started.set()
        await release_answered_cas.wait()
        return await original_answer(run_id, **kwargs)

    store.answer_approval = hold_answered_cas
    answered = asyncio.create_task(manager.mark_approval_answered("thread"))
    try:
        await asyncio.wait_for(answered_cas_started.wait(), 10)
        await manager.set_status(paused.run_id, RunStatus.error, error="newer terminal state", persist=False)
        release_answered_cas.set()
        assert await asyncio.wait_for(answered, 1) is not None
    finally:
        release_answered_cas.set()
        await finish(answered)

    assert paused.status == RunStatus.error
    assert paused.error == "newer terminal state"
    latest = await store.get(paused.run_id)
    assert latest["status"] == RunStatus.error.value
    assert latest["error"] == "newer terminal state"


@pytest.mark.anyio
async def test_committed_cas_waits_for_its_ack_after_renewal_rejection():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    committed, release, rejected = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_finalize, original_renew = store.finalize_if_not_cancelled, store.renew_lease

    async def commit_then_hold_ack(*args, **kwargs):
        result = await original_finalize(*args, **kwargs)
        committed.set()
        await release.wait()
        return result

    async def reject_terminal_renewal(*args, **kwargs):
        result = await original_renew(*args, **kwargs)
        rejected.set()
        return result

    store.finalize_if_not_cancelled = commit_then_hold_ack
    store.renew_lease = reject_terminal_renewal
    commit = asyncio.create_task(manager.set_status_if_not_cancelled(record.run_id, RunStatus.success))
    renewal = None
    try:
        await asyncio.wait_for(committed.wait(), 10)
        renewal = asyncio.create_task(manager._renew_leases())
        await asyncio.wait_for(rejected.wait(), 10)
        assert record.terminal_commit_pending
        assert not renewal.done(), "the matching durable row cannot replace the held acknowledgment"
        release.set()
        await asyncio.wait_for(asyncio.gather(commit, renewal), 1)
        assert not record.ownership_lost
        assert not record.terminal_commit_pending
        assert record.terminal_status_persisted
    finally:
        release.set()
        await finish(commit, *([renewal] if renewal else []))


@pytest.mark.anyio
async def test_uncancellable_renewal_does_not_delay_peer_cancel_or_deadline():
    store = MemoryRunStore()
    manager = manager_for(store)
    slow = await manager.create_or_reject("slow")
    fast = await manager.create_or_reject("fast")
    deadline = (datetime.now(UTC) + timedelta(milliseconds=100)).isoformat()
    slow.lease_expires_at = deadline
    store._runs[slow.run_id]["lease_expires_at"] = deadline
    entered, release, fast_renewed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = store.renew_lease
    calls = 0

    async def blocked(*args, **kwargs):
        nonlocal calls
        if args[0] == slow.run_id:
            calls += 1
            entered.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass
            return await original(*args, **kwargs)
        result = await original(*args, **kwargs)
        fast_renewed.set()
        return result

    store.renew_lease = blocked
    await store.request_cancel(fast.run_id, action="rollback")
    cycle = asyncio.create_task(manager._renew_leases())
    try:
        await asyncio.wait_for(entered.wait(), 10)
        await asyncio.wait_for(fast_renewed.wait(), 10)
        await asyncio.wait_for(asyncio.shield(cycle), 0.4)
        assert slow.ownership_lost
        assert fast.abort_event.is_set()
        assert fast.abort_action == "rollback"
        assert not fast.ownership_lost
        await manager._renew_leases()
        assert calls == 1
        release.set()
        await manager.stop_heartbeat(timeout=0.1)
        assert slow.ownership_lost
        assert slow.lease_expires_at == deadline
    finally:
        release.set()
        await finish(cycle)
        await manager.stop_heartbeat(timeout=0.1)


@pytest.mark.anyio
async def test_caller_cancelled_cas_has_no_positive_proof():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    entered, release = asyncio.Event(), asyncio.Event()
    original = store.finalize_if_not_cancelled

    async def commit_without_ack(*args, **kwargs):
        await original(*args, **kwargs)
        entered.set()
        await release.wait()
        return StatusFinalization(finalized=True)

    store.finalize_if_not_cancelled = commit_without_ack
    commit = asyncio.create_task(manager.set_status_if_not_cancelled(record.run_id, RunStatus.success))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        commit.cancel()
        with pytest.raises(asyncio.CancelledError):
            await commit
        await manager._renew_leases()
        assert record.ownership_lost
        assert not record.terminal_status_persisted
    finally:
        release.set()
        await finish(commit)


@pytest.mark.anyio
async def test_different_attempts_settle_without_borrowing_another_status_ack():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    committed, rejected, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = store.finalize_if_not_cancelled

    async def hold_success(*args, **kwargs):
        result = await original(*args, **kwargs)
        if result.finalized:
            committed.set()
            await release.wait()
        else:
            rejected.set()
        return result

    store.finalize_if_not_cancelled = hold_success
    success = asyncio.create_task(manager.set_status_if_not_cancelled(record.run_id, RunStatus.success))
    failure = None
    try:
        await asyncio.wait_for(committed.wait(), 10)
        failure = asyncio.create_task(manager.set_status_if_not_cancelled(record.run_id, RunStatus.error, error="losing attempt"))
        await asyncio.wait_for(rejected.wait(), 10)
        assert record.terminal_commit_pending
        assert not record.terminal_status_persisted
        release.set()
        await asyncio.wait_for(asyncio.gather(success, failure), 1)
        assert record.status == RunStatus.success
        assert not record.ownership_lost
        assert record.terminal_status_persisted
        assert manager._terminal_attempts == {}
    finally:
        release.set()
        await finish(success, *([failure] if failure else []))


@pytest.mark.anyio
async def test_unknown_commit_fences_at_deadline_and_late_ack_cannot_revive():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    expiry = (datetime.now(UTC) + timedelta(milliseconds=100)).isoformat()
    record.lease_expires_at = expiry
    store._runs[record.run_id]["lease_expires_at"] = expiry
    committed, release = asyncio.Event(), asyncio.Event()
    original = store.finalize_if_not_cancelled

    async def hold_ack(*args, **kwargs):
        result = await original(*args, **kwargs)
        committed.set()
        await release.wait()
        return result

    store.finalize_if_not_cancelled = hold_ack
    commit = asyncio.create_task(manager.set_status_if_not_cancelled(record.run_id, RunStatus.success))
    try:
        await asyncio.wait_for(committed.wait(), 10)
        await asyncio.wait_for(manager._renew_leases(), 0.5)
        assert record.ownership_lost
        assert not record.terminal_status_persisted
        release.set()
        await asyncio.wait_for(commit, 1)
        assert record.ownership_lost
        assert record.status == RunStatus.error
        assert not record.terminal_status_persisted
        assert manager._terminal_attempts == {}
    finally:
        release.set()
        await finish(commit)


@pytest.mark.anyio
async def test_legacy_none_status_result_is_unconfirmed_in_heartbeat_mode():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    original = store.update_status

    async def no_rowcount(*args, **kwargs):
        await original(*args, **kwargs)

    store.update_status = no_rowcount
    assert await manager.persist_current_status(record.run_id) is False
    assert record.ownership_lost
    assert not record.terminal_status_persisted


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["update_status", "legacy_finalization", "default_finalization"])
async def test_unsupported_owned_store_contract_fails_closed_with_diagnostic(method, caplog):
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    calls = []

    async def legacy_write(run_id, status, *, error=None, stop_reason=None, goal_verdict=None):
        calls.append(run_id)
        return True

    if method == "update_status":
        store.update_status = legacy_write
        assert await manager.persist_current_status(record.run_id) is False
    else:
        store.finalize_if_not_cancelled = legacy_write if method == "legacy_finalization" else RunStore.finalize_if_not_cancelled.__get__(store)
        await manager.set_status_if_not_cancelled(record.run_id, RunStatus.success)

    assert calls == []
    assert (await store.get(record.run_id))["status"] == "pending"
    assert record.ownership_lost
    assert record.terminal_commit_proof is None
    assert not record.terminal_status_persisted
    assert manager._terminal_attempts == {}
    assert "owner_worker_id" in caplog.text


@pytest.mark.anyio
async def test_legacy_completion_cannot_bypass_strict_contract(caplog):
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    await manager.set_status_if_not_cancelled(record.run_id, RunStatus.success)
    proof = record.terminal_commit_proof
    assert proof is not None
    calls = []

    async def legacy_completion(run_id, *, status, total_tokens=0):
        calls.append(run_id)
        return True

    store.update_run_completion = legacy_completion
    await manager.update_run_completion(record.run_id, status="success", total_tokens=5)
    assert calls == []
    assert (await store.get(record.run_id)).get("total_tokens", 0) == 0
    assert record.terminal_commit_proof is proof
    assert not record.ownership_lost
    assert "require_terminal" in caplog.text


@pytest.mark.anyio
async def test_subsequent_ticks_renew_fast_run_while_slow_check_is_pending():
    store = MemoryRunStore()
    manager = manager_for(store)
    slow = await manager.create_or_reject("slow")
    fast = await manager.create_or_reject("fast")
    entered, release, twice = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = store.renew_lease
    slow_calls, fast_calls = 0, 0

    async def renew(run_id, **kwargs):
        nonlocal slow_calls, fast_calls
        if run_id == slow.run_id:
            slow_calls += 1
            entered.set()
            await release.wait()
        result = await original(run_id, **kwargs)
        if run_id == fast.run_id:
            fast_calls += 1
            if fast_calls == 2:
                twice.set()
        return result

    store.renew_lease = renew
    try:
        await manager._renew_leases(wait=False)
        await asyncio.wait_for(entered.wait(), 10)
        async with asyncio.timeout(1):
            while fast_calls < 1:
                await asyncio.sleep(0)
        await asyncio.wait_for(asyncio.shield(manager._lease_checks[fast.run_id]), 1)
        await manager._renew_leases(wait=False)
        await asyncio.wait_for(twice.wait(), 10)
        assert slow_calls == 1
        assert not manager._lease_checks[slow.run_id].done()
        assert not fast.ownership_lost
    finally:
        release.set()
        await manager.stop_heartbeat(timeout=1)


@pytest.mark.anyio
async def test_shutdown_bounds_uncancellable_io_and_observes_late_exception(caplog):
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await manager.create_or_reject("thread")
    entered, release = asyncio.Event(), asyncio.Event()

    async def resistant(*args, **kwargs):
        entered.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass
        raise RuntimeError("late Store failure")

    store.renew_lease = resistant
    try:
        await manager._renew_leases(wait=False)
        await asyncio.wait_for(entered.wait(), 10)
        await asyncio.wait_for(manager.stop_heartbeat(timeout=0.01), 0.3)
        assert record.run_id in manager._lease_operations
        assert "still draining" in caplog.text
        release.set()
        async with asyncio.timeout(1):
            while manager._lease_operations:
                await asyncio.sleep(0)
        assert "RuntimeError" in caplog.text
    finally:
        release.set()
        await manager.stop_heartbeat(timeout=1)


@pytest.mark.anyio
async def test_staged_terminal_still_receives_durable_cancellation():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    assert await store.request_cancel(record.run_id, action="rollback") == "rollback"
    await manager._renew_leases()
    assert record.abort_event.is_set()
    assert record.abort_action == "rollback"
    assert not record.ownership_lost


@pytest.mark.anyio
async def test_completion_cannot_mutate_an_acknowledged_outcome():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    await manager.set_status_if_not_cancelled(record.run_id, RunStatus.success)
    await manager.update_run_completion(record.run_id, status="success", error="different outcome")
    assert record.error is None
    assert (await store.get(record.run_id)).get("error") is None
    assert manager._has_terminal_ack(record)


@pytest.mark.anyio
async def test_exited_unconfirmed_worker_does_not_keep_renewing_forever():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    record.task = asyncio.create_task(asyncio.sleep(0))
    await record.task
    await manager._renew_leases()
    assert record.ownership_lost
    assert not record.terminal_commit_pending


@pytest.mark.anyio
async def test_barrier_requires_own_ack_only_for_durable_heartbeat_mode():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    assert not manager.can_release_terminal_barrier(record)
    memory_only = RunManager(run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True))
    assert memory_only.can_release_terminal_barrier(record)
    await manager.set_status_if_not_cancelled(record.run_id, RunStatus.success)
    assert manager.can_release_terminal_barrier(record)


@pytest.mark.anyio
async def test_restaged_interrupt_reuses_confirmed_ack_without_another_write():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await manager.create_or_reject("thread")
    await manager.cancel(record.run_id)
    assert record.status == RunStatus.interrupted
    assert record.terminal_status_persisted

    store.update_status = AsyncMock(wraps=store.update_status)
    await manager.set_status(record.run_id, RunStatus.interrupted, persist=False)
    assert await manager.persist_current_status(record.run_id)
    store.update_status.assert_not_awaited()
    assert record.terminal_status_persisted
    assert manager.can_release_terminal_barrier(record)


@pytest.mark.anyio
async def test_older_interrupted_ack_cannot_overwrite_newer_error_commit():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await manager.create_or_reject("thread")
    committed, release = asyncio.Event(), asyncio.Event()
    original = store.update_status

    async def hold_interrupted(*args, **kwargs):
        result = await original(*args, **kwargs)
        if args[1] == "interrupted":
            committed.set()
            await release.wait()
        return result

    store.update_status = hold_interrupted
    first = asyncio.create_task(manager.set_status(record.run_id, RunStatus.interrupted))
    try:
        await asyncio.wait_for(committed.wait(), 10)
        await manager.set_status(record.run_id, RunStatus.error, error="Rolled back by user")
        assert record.status == RunStatus.error
        release.set()
        await asyncio.wait_for(first, 1)
        assert record.status == RunStatus.error
        assert (await store.get(record.run_id))["status"] == "error"
        assert record.error == "Rolled back by user"
        assert record.terminal_status_persisted
        assert manager._has_terminal_ack(record)
        assert not manager._has_terminal_ack(record, manager._terminal_outcome(record, RunStatus.interrupted, error="Rolled back by user"))
        assert not record.ownership_lost
        assert manager._terminal_attempts == {}
    finally:
        release.set()
        await finish(first)


@pytest.mark.anyio
async def test_attempt_uses_immutable_verdict_snapshot_for_store_and_proof():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    entered, release = asyncio.Event(), asyncio.Event()
    original = store.finalize_if_not_cancelled
    verdict = {"satisfied": True}

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    store.finalize_if_not_cancelled = delayed
    commit = asyncio.create_task(manager.set_status_if_not_cancelled(record.run_id, RunStatus.success, goal_verdict=verdict))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        verdict["satisfied"] = False
        release.set()
        await asyncio.wait_for(commit, 1)
        assert (await store.get(record.run_id))["goal_verdict"] == {"satisfied": True}
        assert record.goal_verdict == {"satisfied": True}
        assert manager._has_terminal_ack(record)
    finally:
        release.set()
        await finish(commit)


@pytest.mark.anyio
async def test_intermediate_ack_cannot_confirm_newer_pending_error():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await manager.create_or_reject("thread")
    first_committed, second_committed = asyncio.Event(), asyncio.Event()
    release_first, release_second = asyncio.Event(), asyncio.Event()
    original = store.update_status

    async def hold_ack(run_id, status, **kwargs):
        result = await original(run_id, status, **kwargs)
        if status == "interrupted":
            first_committed.set()
            await release_first.wait()
        elif status == "error":
            second_committed.set()
            await release_second.wait()
        return result

    store.update_status = hold_ack
    first = asyncio.create_task(manager.set_status(record.run_id, RunStatus.interrupted))
    second = None
    try:
        await asyncio.wait_for(first_committed.wait(), 10)
        second = asyncio.create_task(manager.set_status(record.run_id, RunStatus.error, error="Rolled back by user"))
        await asyncio.wait_for(second_committed.wait(), 10)
        release_first.set()
        await asyncio.wait_for(first, 1)
        assert record.status == RunStatus.error
        assert not record.terminal_status_persisted
        assert record.terminal_commit_pending
        release_second.set()
        await asyncio.wait_for(second, 1)
        assert record.status == RunStatus.error
        assert record.terminal_status_persisted
        assert not record.terminal_commit_pending
        assert not record.ownership_lost
    finally:
        release_first.set()
        release_second.set()
        await finish(first, *([second] if second else []))


@pytest.mark.anyio
async def test_acknowledged_final_outcome_rejects_late_conflicting_local_status():
    store = MemoryRunStore()
    manager = manager_for(store)
    record = await staged(manager)
    await manager.set_status_if_not_cancelled(record.run_id, RunStatus.success)
    await manager.set_status(record.run_id, RunStatus.error, error="late cancellation")
    await manager.set_status_if_not_cancelled(record.run_id, RunStatus.error, error="late failure")
    assert record.status == RunStatus.success
    assert (await store.get(record.run_id))["status"] == "success"
    assert manager._has_terminal_ack(record)
    assert not record.ownership_lost


@pytest.mark.anyio
async def test_mark_approval_answered_preserves_pending_commit_and_lease_deadline_until_confirmed():
    store = MemoryRunStore()
    manager = manager_for(store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}})
    paused.terminal_commit_pending = True
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input, persist=False)
    await store.update_status(paused.run_id, "waiting_for_input")
    assert paused.terminal_commit_proof is None
    assert paused.run_id in manager._lease_deadlines
    original_answer = store.answer_approval
    started, release = asyncio.Event(), asyncio.Event()

    async def hold_answer(run_id, **kwargs):
        started.set()
        await release.wait()
        return await original_answer(run_id, **kwargs)

    store.answer_approval = hold_answer
    answered = asyncio.create_task(manager.mark_approval_answered("thread"))
    try:
        await asyncio.wait_for(started.wait(), 10)
        assert paused.terminal_commit_pending is True
        assert paused.run_id in manager._lease_deadlines
        assert not manager._lease_deadlines[paused.run_id].cancelled()
        assert not paused.terminal_status_persisted
        assert manager.terminal_event_status(paused) == "success"
        release.set()
        answer = await asyncio.wait_for(answered, 1)
        assert answer is not None
        assert paused.terminal_status_persisted is True
        assert paused.terminal_commit_pending is False
        assert paused.run_id not in manager._lease_deadlines
    finally:
        release.set()
        await finish(answered)
        manager._clear_lease_deadline(paused.run_id)


@pytest.mark.anyio
@pytest.mark.parametrize("failure_mode", ["cas_false", "exception", "cancelled"])
async def test_mark_approval_answered_failure_restores_pending_commit_and_rearms_lease_deadline(failure_mode):
    store = MemoryRunStore()
    manager = manager_for(store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}})
    paused.terminal_commit_pending = True
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input, persist=False)
    await store.update_status(paused.run_id, "waiting_for_input")
    previous_handle = manager._lease_deadlines[paused.run_id]
    started, release = asyncio.Event(), asyncio.Event()

    async def failing_answer(run_id, **kwargs):
        # Simulate the prior deadline handle having already fired/been removed
        # before the rollback path restores the unconfirmed pause state.
        manager._clear_lease_deadline(run_id)
        if failure_mode == "cas_false":
            return False
        if failure_mode == "exception":
            raise RuntimeError("store unavailable")
        started.set()
        await release.wait()
        return False

    store.answer_approval = failing_answer
    task = None
    try:
        if failure_mode == "cas_false":
            assert await manager.mark_approval_answered("thread") is None
        elif failure_mode == "exception":
            with pytest.raises(RunStartupError):
                await manager.mark_approval_answered("thread")
        else:
            task = asyncio.create_task(manager.mark_approval_answered("thread"))
            await asyncio.wait_for(started.wait(), 10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert paused.status == RunStatus.waiting_for_input
        assert paused.terminal_commit_proof is None
        assert paused.terminal_commit_pending is True
        assert paused.run_id in manager._lease_deadlines
        rearmed_handle = manager._lease_deadlines[paused.run_id]
        assert rearmed_handle is not previous_handle
        assert not rearmed_handle.cancelled()
    finally:
        release.set()
        if task is not None:
            await finish(task)
        manager._clear_lease_deadline(paused.run_id)


@pytest.mark.anyio
async def test_mark_approval_answered_waits_through_renewal_rejection_until_confirmed():
    store = MemoryRunStore()
    manager = manager_for(store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}})
    paused.terminal_commit_pending = True
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input, persist=False)
    await store.update_status(paused.run_id, "waiting_for_input")
    original_answer, original_renew = store.answer_approval, store.renew_lease
    answer_started, release_answer, renewal_rejected = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold_answer(run_id, **kwargs):
        answer_started.set()
        await release_answer.wait()
        return await original_answer(run_id, **kwargs)

    async def observe_rejected_renewal(*args, **kwargs):
        result = await original_renew(*args, **kwargs)
        renewal_rejected.set()
        return result

    store.answer_approval = hold_answer
    store.renew_lease = observe_rejected_renewal
    answered = asyncio.create_task(manager.mark_approval_answered("thread"))
    renewal = None
    try:
        await asyncio.wait_for(answer_started.wait(), 10)
        renewal = asyncio.create_task(manager._renew_leases())
        await asyncio.wait_for(renewal_rejected.wait(), 10)
        assert paused.terminal_commit_pending is True
        assert paused.run_id in manager._lease_deadlines
        assert not manager._lease_deadlines[paused.run_id].cancelled()
        assert not paused.terminal_status_persisted
        assert not paused.ownership_lost
        assert not renewal.done(), "provisional answered proof must not release the lease barrier before CAS confirmation"
        release_answer.set()
        answer, _ = await asyncio.wait_for(asyncio.gather(answered, renewal), 1)
        assert answer is not None
        assert not paused.ownership_lost
        assert paused.terminal_status_persisted is True
        assert paused.terminal_commit_pending is False
        assert paused.run_id not in manager._lease_deadlines
        assert manager._terminal_attempts == {}
    finally:
        release_answer.set()
        await finish(answered, *([renewal] if renewal else []))
        manager._clear_lease_deadline(paused.run_id)


@pytest.mark.anyio
async def test_mark_approval_answered_fences_when_lease_expires_before_cas_confirms(run_lease_clock):
    store = MemoryRunStore()
    manager = manager_for(store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}})
    paused.terminal_commit_pending = True
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input, persist=False)
    await store.update_status(paused.run_id, "waiting_for_input")
    expiry = run_lease_clock.current + timedelta(milliseconds=50)
    paused.lease_expires_at = expiry.isoformat()
    store._runs[paused.run_id]["lease_expires_at"] = expiry.isoformat()
    # Re-arm using a short real delay so the timer callback runs deterministically.
    manager._arm_lease_deadline(paused)
    original_answer = store.answer_approval
    original_put = store.put
    put_calls = []
    answer_started, release_answer = asyncio.Event(), asyncio.Event()

    async def hold_answer(run_id, **kwargs):
        answer_started.set()
        await release_answer.wait()
        return await original_answer(run_id, **kwargs)

    async def record_put(*args, **kwargs):
        put_calls.append((args, kwargs))
        return await original_put(*args, **kwargs)

    store.answer_approval = hold_answer
    store.put = record_put
    answered = asyncio.create_task(manager.mark_approval_answered("thread"))
    try:
        await asyncio.wait_for(answer_started.wait(), 10)
        assert paused.terminal_commit_proof is not None
        assert not paused.terminal_status_persisted
        assert paused.run_id in manager._lease_deadlines
        # Advance the lease clock past expiry and let the queued deadline callback fire.
        run_lease_clock.current = expiry + timedelta(milliseconds=50)
        await asyncio.sleep(0.1)
        assert paused.ownership_lost, "lease expiry callback must fence an unpersisted provisional answer proof"
        assert paused.status == RunStatus.error
        assert not paused.terminal_status_persisted
        assert not paused.terminal_commit_pending
        assert paused.run_id not in manager._lease_deadlines
        release_answer.set()
        answer = await asyncio.wait_for(answered, 1)
        assert answer is not None
        assert paused.ownership_lost
        assert not paused.terminal_status_persisted
        assert manager._terminal_attempts == {}
        assert put_calls == [], "post-fence reconciliation must not overwrite the durable approval answer"
        stored = await store.get(paused.run_id)
        assert stored["status"] == "success"
        assert "hitl_approval" not in stored["metadata"]
        assert stored["updated_at"] == answer.answered_updated_at
    finally:
        release_answer.set()
        await finish(answered)
        manager._clear_lease_deadline(paused.run_id)


@pytest.mark.anyio
async def test_restore_approval_answer_rearms_lease_deadline_for_unconfirmed_pause():
    store = MemoryRunStore()
    manager = manager_for(store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}})
    paused.terminal_commit_pending = True
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input, persist=False)
    await store.update_status(paused.run_id, "waiting_for_input")
    assert paused.run_id in manager._lease_deadlines

    try:
        answer = await manager.mark_approval_answered("thread")
        assert answer is not None
        assert paused.terminal_commit_pending is False
        assert paused.run_id not in manager._lease_deadlines

        assert await manager.restore_approval_answer(answer) is True
        assert paused.status == RunStatus.waiting_for_input
        assert paused.terminal_commit_proof is None
        assert paused.terminal_commit_pending is True
        assert paused.run_id in manager._lease_deadlines
        assert not manager._lease_deadlines[paused.run_id].cancelled()
    finally:
        manager._clear_lease_deadline(paused.run_id)


@pytest.mark.anyio
async def test_restore_approval_answer_does_not_arm_deadline_without_heartbeat():
    store = MemoryRunStore()
    manager = RunManager(store=store, worker_id="owner")
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}})
    paused.terminal_commit_pending = True
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input, persist=False)
    await store.update_status(paused.run_id, "waiting_for_input")
    assert paused.run_id not in manager._lease_deadlines

    answer = await manager.mark_approval_answered("thread")
    assert answer is not None
    assert await manager.restore_approval_answer(answer) is True
    assert paused.terminal_commit_pending is True
    assert paused.run_id not in manager._lease_deadlines


@pytest.fixture
async def sqlite_run_store(tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from deerflow.persistence.run import RunRepository
    from deerflow.persistence.run.model import CompletedRunSnapshotRow, RunChangeClockRow, RunRow

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'approval_lease.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: RunRow.metadata.create_all(c, tables=[RunRow.__table__, RunChangeClockRow.__table__, CompletedRunSnapshotRow.__table__]))
        yield RunRepository(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_sqlite_mark_approval_answered_skips_post_fence_reconciliation(sqlite_run_store, run_lease_clock):
    store = sqlite_run_store
    manager = manager_for(store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}, "retained": True})
    paused.terminal_commit_pending = True
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input, persist=False)
    assert await store.update_status(paused.run_id, "waiting_for_input", pause_metadata=paused.metadata) is True
    original_answer = store.answer_approval
    original_put = store.put
    put_calls = []
    answer_started, release_answer = asyncio.Event(), asyncio.Event()

    async def hold_answer(run_id, **kwargs):
        answer_started.set()
        await release_answer.wait()
        return await original_answer(run_id, **kwargs)

    async def record_put(*args, **kwargs):
        put_calls.append((args, kwargs))
        return await original_put(*args, **kwargs)

    store.answer_approval = hold_answer
    store.put = record_put
    answered = asyncio.create_task(manager.mark_approval_answered("thread"))
    try:
        await asyncio.wait_for(answer_started.wait(), 10)
        run_lease_clock.current += timedelta(seconds=31)
        manager._arm_lease_deadline(paused)
        await asyncio.wait_for(paused.abort_event.wait(), 1)
        assert paused.ownership_lost
        assert paused.status == RunStatus.error
        assert not paused.terminal_status_persisted
        assert not paused.terminal_commit_pending
        assert paused.run_id not in manager._lease_deadlines

        release_answer.set()
        answer = await asyncio.wait_for(answered, 1)
        assert answer is not None
        assert paused.ownership_lost
        assert not paused.terminal_status_persisted
        assert manager._terminal_attempts == {}
        assert put_calls == [], "fenced worker must not call put() after answer_approval CAS succeeded"
        stored = await store.get(paused.run_id)
        assert stored["status"] == "success"
        assert stored["metadata"] == {"retained": True}
        assert stored["updated_at"] == answer.answered_updated_at
        assert await manager.restore_approval_answer(answer) is True
        restored = await store.get(paused.run_id)
        assert restored["status"] == "waiting_for_input"
        assert restored["metadata"] == answer.original_metadata
        assert paused.ownership_lost is True
        assert paused.status == RunStatus.error
        assert paused.abort_event.is_set()
        assert paused.run_id not in manager._lease_deadlines
        assert put_calls == []
        assert await manager.restore_approval_answer(answer) is False
    finally:
        release_answer.set()
        await finish(answered)
        manager._clear_lease_deadline(paused.run_id)


@pytest.mark.anyio
async def test_sqlite_confirmed_pause_stays_out_of_lease_renewal_during_answer_cas(sqlite_run_store, run_lease_clock):
    store = sqlite_run_store
    manager = manager_for(store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}, "retained": True})
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input)
    assert paused.terminal_status_persisted is True
    assert paused.terminal_commit_pending is False
    assert paused.run_id not in manager._lease_deadlines

    # A durably acknowledged pause can legitimately wait longer than lease_seconds.
    run_lease_clock.current += timedelta(hours=1)
    original_answer = store.answer_approval
    answer_started, release_answer = asyncio.Event(), asyncio.Event()

    async def hold_answer(run_id, **kwargs):
        answer_started.set()
        await release_answer.wait()
        return await original_answer(run_id, **kwargs)

    store.answer_approval = hold_answer
    answered = asyncio.create_task(manager.mark_approval_answered("thread"))
    try:
        await asyncio.wait_for(answer_started.wait(), 10)
        assert paused.terminal_commit_pending is False
        assert paused.run_id not in manager._lease_deadlines
        assert manager._terminal_attempts == {}
        assert not paused.terminal_status_persisted
        assert paused.provisional_terminal_revision == paused.terminal_status_revision

        await manager._renew_leases()
        assert not paused.ownership_lost
        assert paused.status == RunStatus.success
        assert not paused.terminal_status_persisted

        release_answer.set()
        answer = await asyncio.wait_for(answered, 1)
        assert answer is not None
        assert not paused.ownership_lost
        assert paused.terminal_status_persisted is True
        assert paused.provisional_terminal_revision is None
        assert paused.terminal_commit_pending is False
        assert (await store.get(paused.run_id))["status"] == "success"

        assert await manager.restore_approval_answer(answer) is True
        assert paused.status == RunStatus.waiting_for_input
        assert paused.terminal_status_persisted is True
        assert paused.terminal_commit_pending is False
        assert paused.provisional_terminal_revision is None
        assert paused.run_id not in manager._lease_deadlines
        restored = await store.get(paused.run_id)
        assert restored["status"] == "waiting_for_input"
        assert restored["metadata"] == {"hitl_approval": {"request_id": "approval-1"}, "retained": True}
    finally:
        release_answer.set()
        await finish(answered)
        manager._clear_lease_deadline(paused.run_id)


@pytest.mark.anyio
@pytest.mark.parametrize("renewal_order", ["rejected", "renewed", "renewed_before_ack"])
async def test_sqlite_inflight_renewal_during_approval_answer(sqlite_run_store, run_lease_clock, renewal_order):
    store = sqlite_run_store
    manager = manager_for(store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}})
    paused.terminal_commit_pending = True
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input, persist=False)
    original_expiry = paused.lease_expires_at
    run_lease_clock.current += timedelta(seconds=1)
    original_finalize, original_renew, original_answer = store.finalize_if_not_cancelled, store.renew_lease, store.answer_approval
    pause_committed, release_pause = asyncio.Event(), asyncio.Event()
    renewal_ready, release_renewal = asyncio.Event(), asyncio.Event()
    answer_started, release_answer = asyncio.Event(), asyncio.Event()
    renewal_results = []

    async def hold_pause_ack(*args, **kwargs):
        result = await original_finalize(*args, **kwargs)
        pause_committed.set()
        await release_pause.wait()
        return result

    async def hold_renewal(*args, **kwargs):
        result = await original_renew(*args, **kwargs)
        renewal_results.append(result.renewed)
        renewal_ready.set()
        await release_renewal.wait()
        return result

    async def hold_answer(*args, **kwargs):
        answer_started.set()
        await release_answer.wait()
        return await original_answer(*args, **kwargs)

    store.finalize_if_not_cancelled = hold_pause_ack
    store.renew_lease = hold_renewal
    store.answer_approval = hold_answer
    store.put = AsyncMock(wraps=store.put)
    tasks = []

    async def start_pause():
        worker = asyncio.create_task(manager.set_status_if_not_cancelled(paused.run_id, RunStatus.waiting_for_input))
        tasks.append(worker)
        await asyncio.wait_for(pause_committed.wait(), 10)
        return worker

    try:
        if renewal_order == "rejected":
            worker = await start_pause()
        renewal = asyncio.create_task(manager._renew_leases())
        tasks.append(renewal)
        await asyncio.wait_for(renewal_ready.wait(), 10)
        assert renewal_results == [renewal_order != "rejected"]
        if renewal_order != "rejected":
            worker = await start_pause()
        assert (await store.get(paused.run_id))["status"] == "waiting_for_input"
        if renewal_order != "renewed_before_ack":
            release_pause.set()
            await asyncio.wait_for(worker, 10)
            assert paused.terminal_status_persisted is True
            assert paused.run_id not in manager._lease_deadlines

        answered = asyncio.create_task(manager.mark_approval_answered("thread"))
        tasks.append(answered)
        await asyncio.wait_for(answer_started.wait(), 10)
        release_renewal.set()
        await asyncio.wait_for(renewal, 10)
        assert paused.ownership_lost is False
        if renewal_order == "renewed_before_ack":
            assert paused.lease_expires_at != original_expiry
            assert paused.run_id in manager._lease_deadlines
            release_pause.set()
            await asyncio.wait_for(worker, 10)
        else:
            assert paused.run_id not in manager._lease_deadlines
            assert paused.lease_expires_at == original_expiry

        run_lease_clock.current += timedelta(seconds=1)
        release_answer.set()
        answer = await asyncio.wait_for(answered, 10)
        assert answer is not None
        store.put.assert_not_awaited()
        stored = await store.get(paused.run_id)
        assert stored["status"] == "success"
        assert stored["updated_at"] == answer.answered_updated_at
        assert await manager.restore_approval_answer(answer) is True
        assert paused.ownership_lost is False
        assert (await store.get(paused.run_id))["status"] == "waiting_for_input"
    finally:
        release_pause.set()
        release_renewal.set()
        release_answer.set()
        await finish(*tasks)
        manager._clear_lease_deadline(paused.run_id)


@pytest.mark.anyio
async def test_sqlite_snapshot_retry_stops_after_lease_fence(sqlite_run_store, run_lease_clock, monkeypatch):
    store = sqlite_run_store
    manager = manager_for(store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}})
    paused.terminal_commit_pending = True
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input, persist=False)
    assert await store.update_status(paused.run_id, "waiting_for_input", pause_metadata=paused.metadata)
    original_put, original_sleep, original_answer = store.put, asyncio.sleep, store.answer_approval
    retry_started, release_retry = asyncio.Event(), asyncio.Event()
    answer_started, release_answer = asyncio.Event(), asyncio.Event()
    put_calls = []

    async def fail_first_put(*args, **kwargs):
        put_calls.append((paused.ownership_lost, kwargs["status"]))
        if len(put_calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return await original_put(*args, **kwargs)

    async def hold_retry(delay, *args, **kwargs):
        if asyncio.current_task() is snapshot:
            retry_started.set()
            await release_retry.wait()
        else:
            return await original_sleep(delay, *args, **kwargs)

    async def hold_answer(*args, **kwargs):
        answer_started.set()
        await release_answer.wait()
        return await original_answer(*args, **kwargs)

    store.put = fail_first_put
    store.answer_approval = hold_answer
    monkeypatch.setattr(asyncio, "sleep", hold_retry)
    snapshot = asyncio.create_task(manager.persist_metadata(paused.run_id))
    answered = None
    try:
        await asyncio.wait_for(retry_started.wait(), 10)
        answered = asyncio.create_task(manager.mark_approval_answered("thread"))
        await asyncio.wait_for(answer_started.wait(), 10)
        run_lease_clock.current += timedelta(seconds=31)
        manager._arm_lease_deadline(paused)
        await asyncio.wait_for(paused.abort_event.wait(), 1)
        assert paused.ownership_lost is True
        release_answer.set()
        answer = await asyncio.wait_for(answered, 10)
        assert answer is not None
        assert (await store.get(paused.run_id))["status"] == "success"
        release_retry.set()
        persisted = await asyncio.wait_for(snapshot, 10)
        assert put_calls == [(False, "waiting_for_input")]
        assert persisted is False
        stored = await store.get(paused.run_id)
        assert stored["status"] == "success"
        assert stored["updated_at"] == answer.answered_updated_at
    finally:
        release_retry.set()
        release_answer.set()
        await finish(snapshot, *([answered] if answered is not None else []))
        manager._clear_lease_deadline(paused.run_id)


@pytest.mark.anyio
@pytest.mark.parametrize("answer_succeeds", [False, True])
async def test_sqlite_persist_current_status_cannot_promote_provisional_answer_proof(sqlite_run_store, answer_succeeds):
    store = sqlite_run_store
    manager = manager_for(store)
    paused = await manager.create_or_reject("thread", metadata={"hitl_approval": {"request_id": "approval-1"}, "retained": True})
    paused.terminal_commit_pending = True
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input, persist=False)
    assert paused.run_id in manager._lease_deadlines

    original_finalize = store.finalize_if_not_cancelled
    original_answer = store.answer_approval
    original_renew = store.renew_lease
    pause_committed, release_pause_ack = asyncio.Event(), asyncio.Event()
    answer_started, release_answer = asyncio.Event(), asyncio.Event()
    renewal_rejected = asyncio.Event()

    async def commit_pause_then_hold_ack(*args, **kwargs):
        result = await original_finalize(*args, **kwargs)
        pause_committed.set()
        await release_pause_ack.wait()
        return result

    async def hold_answer(run_id, **kwargs):
        answer_started.set()
        await release_answer.wait()
        if not answer_succeeds:
            return False
        return await original_answer(run_id, **kwargs)

    async def observe_rejected_renewal(*args, **kwargs):
        result = await original_renew(*args, **kwargs)
        renewal_rejected.set()
        return result

    store.finalize_if_not_cancelled = commit_pause_then_hold_ack
    store.answer_approval = hold_answer
    store.renew_lease = observe_rejected_renewal

    worker_commit = asyncio.create_task(manager.set_status_if_not_cancelled(paused.run_id, RunStatus.waiting_for_input))
    answered = None
    renewal = None
    try:
        await asyncio.wait_for(pause_committed.wait(), 10)
        assert (await store.get(paused.run_id))["status"] == "waiting_for_input"

        answered = asyncio.create_task(manager.mark_approval_answered("thread"))
        await asyncio.wait_for(answer_started.wait(), 10)

        release_pause_ack.set()
        await asyncio.wait_for(worker_commit, 1)

        assert paused.terminal_commit_proof is not None
        assert paused.terminal_commit_proof.status == RunStatus.success
        assert paused.provisional_terminal_revision == paused.terminal_status_revision
        assert not paused.terminal_status_persisted
        assert paused.terminal_commit_pending is True
        assert paused.run_id in manager._lease_deadlines

        # Worker fallback must not promote the in-flight provisional answer proof.
        assert await manager.persist_current_status(paused.run_id) is False
        await manager.set_status(paused.run_id, RunStatus.success)
        assert not paused.terminal_status_persisted
        assert paused.provisional_terminal_revision == paused.terminal_status_revision
        assert paused.terminal_commit_pending is True
        assert paused.run_id in manager._lease_deadlines
        assert not manager._lease_deadlines[paused.run_id].cancelled()
        assert not paused.ownership_lost
        assert (await store.get(paused.run_id))["status"] == "waiting_for_input"

        renewal = asyncio.create_task(manager._renew_leases())
        await asyncio.wait_for(renewal_rejected.wait(), 10)
        assert not renewal.done()
        assert paused.run_id in manager._lease_deadlines
        assert not manager._lease_deadlines[paused.run_id].cancelled()
        assert not paused.ownership_lost
        assert (await store.get(paused.run_id))["status"] == "waiting_for_input"

        release_answer.set()
        answer, _ = await asyncio.wait_for(asyncio.gather(answered, renewal), 1)
        if answer_succeeds:
            assert answer is not None
            assert not paused.ownership_lost
            assert paused.terminal_status_persisted is True
            assert paused.provisional_terminal_revision is None
            assert paused.terminal_commit_pending is False
            assert paused.run_id not in manager._lease_deadlines
            assert (await store.get(paused.run_id))["status"] == "success"
            assert await manager.restore_approval_answer(answer) is True
        else:
            assert answer is None
        assert paused.status == RunStatus.waiting_for_input
        assert paused.terminal_commit_proof is not None
        assert paused.terminal_commit_proof.status == RunStatus.waiting_for_input
        assert paused.terminal_status_persisted is True
        assert paused.provisional_terminal_revision is None
        assert paused.terminal_commit_pending is False
        assert paused.run_id not in manager._lease_deadlines
        assert manager._terminal_attempts == {}
        renewal_rejected.clear()
        await manager._renew_leases()
        assert not renewal_rejected.is_set()
        assert paused.ownership_lost is False
        assert (await store.get(paused.run_id))["status"] == "waiting_for_input"
    finally:
        release_pause_ack.set()
        release_answer.set()
        await finish(worker_commit, *([t for t in (answered, renewal) if t is not None]))
        manager._clear_lease_deadline(paused.run_id)
