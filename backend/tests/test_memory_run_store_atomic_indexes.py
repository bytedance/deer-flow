"""MemoryRunStore.create_thread_operation_atomic uses secondary indexes instead of full-table scans."""

from datetime import UTC, datetime, timedelta

import pytest

from deerflow.runtime.runs.manager import ConflictError
from deerflow.runtime.runs.store.base import RunIdempotencyConflict
from deerflow.runtime.runs.store.memory import MemoryRunStore


class _NoScanDict(dict):
    """Dict subclass that fails if code iterates over every stored run."""

    def __iter__(self):
        raise AssertionError("MemoryRunStore scanned all runs via __iter__")

    def values(self):
        raise AssertionError("MemoryRunStore scanned all runs via values()")

    def items(self):
        raise AssertionError("MemoryRunStore scanned all runs via items()")


def _future_lease() -> str:
    return (datetime.now(UTC) + timedelta(minutes=5)).isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["reject", "interrupt", "rollback"])
@pytest.mark.parametrize("with_idempotency_key", [False, True])
async def test_create_thread_operation_atomic_uses_indexes_without_scanning_all_runs(strategy: str, with_idempotency_key: bool):
    store = MemoryRunStore()
    lease = _future_lease()

    # Populate an unrelated thread with an active run and idempotency key.
    await store.create_thread_operation_atomic(
        "other-run",
        thread_id="other-thread",
        owner_worker_id="worker-a",
        lease_expires_at=lease,
        idempotency_key="other-idem",
    )
    # Populate the target thread with a completed historical run and an active run.
    await store.put("target-done", thread_id="target-thread", status="success", idempotency_key="done-idem")
    await store.create_thread_operation_atomic(
        "target-active",
        thread_id="target-thread",
        owner_worker_id="worker-a",
        lease_expires_at=lease,
        idempotency_key="active-idem",
    )

    store._runs = _NoScanDict(store._runs)

    # Duplicate idempotency key (even from another thread) must raise without scanning _runs.
    if with_idempotency_key:
        with pytest.raises(RunIdempotencyConflict) as exc_info:
            await store.create_thread_operation_atomic(
                "dup-run",
                thread_id="target-thread",
                owner_worker_id="worker-a",
                lease_expires_at=lease,
                multitask_strategy=strategy,
                idempotency_key="other-idem",
            )
        assert exc_info.value.existing["run_id"] == "other-run"

    idem_key = f"fresh-{strategy}" if with_idempotency_key else None
    if strategy == "reject":
        with pytest.raises(ConflictError):
            await store.create_thread_operation_atomic(
                "rejected-run",
                thread_id="target-thread",
                owner_worker_id="worker-a",
                lease_expires_at=lease,
                multitask_strategy="reject",
                idempotency_key=idem_key,
            )
        # Creating on an idle thread succeeds without scanning _runs.
        created, claimed = await store.create_thread_operation_atomic(
            "idle-run",
            thread_id="idle-thread",
            owner_worker_id="worker-a",
            lease_expires_at=lease,
            multitask_strategy="reject",
            idempotency_key=idem_key,
        )
        assert created["run_id"] == "idle-run"
        assert claimed == []
    else:
        created, claimed = await store.create_thread_operation_atomic(
            f"new-{strategy}",
            thread_id="target-thread",
            owner_worker_id="worker-a",
            lease_expires_at=lease,
            multitask_strategy=strategy,
            idempotency_key=idem_key,
        )
        assert created["run_id"] == f"new-{strategy}"
        assert [row["run_id"] for row in claimed] == ["target-active"]
        assert claimed[0]["status"] == "interrupted"
        assert claimed[0]["cancel_action"] == strategy
        # The unrelated thread's active run must remain untouched.
        other = await store.get("other-run")
        assert other is not None and other["status"] == "pending"


@pytest.mark.asyncio
async def test_idempotency_key_index_updates_on_replacement_and_delete():
    store = MemoryRunStore()
    lease = _future_lease()

    await store.put("r1", thread_id="t1", status="success", idempotency_key="k1")
    assert set(store._runs_by_idempotency_key) == {"k1"}

    # Replacing the same run with a different idempotency key frees the old bucket.
    await store.put("r1", thread_id="t1", status="success", idempotency_key="k2")
    assert set(store._runs_by_idempotency_key) == {"k2"}

    # Reusing the old key now succeeds, while the new key still conflicts.
    with pytest.raises(RunIdempotencyConflict) as exc_info:
        await store.create_thread_operation_atomic("r-dup", thread_id="t2", owner_worker_id="w1", lease_expires_at=lease, idempotency_key="k2")
    assert exc_info.value.existing["run_id"] == "r1"

    created, _ = await store.create_thread_operation_atomic("r2", thread_id="t2", owner_worker_id="w1", lease_expires_at=lease, idempotency_key="k1")
    assert created["run_id"] == "r2"

    # Clearing idempotency_key via put drops its bucket.
    await store.put("r1", thread_id="t1", status="success", idempotency_key=None)
    assert "k2" not in store._runs_by_idempotency_key

    # Deleting via delete() and delete_by_thread() releases buckets cleanly.
    await store.put("r3", thread_id="t3", status="success", idempotency_key="k3")
    await store.delete("r2")
    assert "k1" not in store._runs_by_idempotency_key

    removed = await store.delete_by_thread("t3")
    assert removed == 1
    assert store._runs_by_idempotency_key == {}


@pytest.mark.asyncio
async def test_failed_put_replacement_keeps_prior_idempotency_index():
    store = MemoryRunStore()
    lease = _future_lease()
    await store.put("r1", thread_id="t1", status="success", idempotency_key="k-old")

    class _BadCopy:
        def __deepcopy__(self, memo):
            raise ValueError("copy failed")

    with pytest.raises(ValueError, match="copy failed"):
        await store.put("r1", thread_id="t2", status="success", idempotency_key="k-new", goal_verdict={"bad": _BadCopy()})

    assert set(store._runs_by_idempotency_key) == {"k-old"}
    assert set(store._runs_by_thread) == {"t1"}
    with pytest.raises(RunIdempotencyConflict) as exc_info:
        await store.create_thread_operation_atomic("r-dup", thread_id="t3", owner_worker_id="w1", lease_expires_at=lease, idempotency_key="k-old")
    assert exc_info.value.existing["run_id"] == "r1"


@pytest.mark.asyncio
async def test_shared_idempotency_key_survives_deleting_first_run():
    store = MemoryRunStore()
    lease = _future_lease()

    await store.put("r1", thread_id="t1", status="success", idempotency_key="shared")
    await store.put("r2", thread_id="t2", status="success", idempotency_key="shared")

    await store.delete("r1")
    with pytest.raises(RunIdempotencyConflict) as exc_info:
        await store.create_thread_operation_atomic("r3", thread_id="t3", owner_worker_id="w1", lease_expires_at=lease, idempotency_key="shared")
    assert exc_info.value.existing["run_id"] == "r2"

    await store.delete("r2")
    assert store._runs_by_idempotency_key == {}


@pytest.mark.asyncio
async def test_empty_string_idempotency_key_is_indexed_distinct_from_none():
    store = MemoryRunStore()
    lease = _future_lease()

    await store.create_thread_operation_atomic("r1", thread_id="t1", owner_worker_id="w1", lease_expires_at=lease, idempotency_key="")
    assert "" in store._runs_by_idempotency_key

    with pytest.raises(RunIdempotencyConflict) as exc_info:
        await store.create_thread_operation_atomic("r2", thread_id="t2", owner_worker_id="w1", lease_expires_at=lease, idempotency_key="")
    assert exc_info.value.existing["run_id"] == "r1"

    await store.delete("r1")
    assert store._runs_by_idempotency_key == {}
