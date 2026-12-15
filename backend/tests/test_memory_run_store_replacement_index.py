"""MemoryRunStore secondary-index invariants: atomic replacement and indexed atomic creation."""

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from deerflow.persistence.base import Base
from deerflow.persistence.run import RunRepository
from deerflow.runtime.runs.manager import ConflictError, RunManager
from deerflow.runtime.runs.store.base import RunIdempotencyConflict
from deerflow.runtime.runs.store.memory import MemoryRunStore

USER = "replacement-owner"
CREATED = "2026-01-01T00:00:00+00:00"


@pytest_asyncio.fixture(params=["memory", "sqlite"])
async def store(request, tmp_path):
    if request.param == "memory":
        yield MemoryRunStore()
        return
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runs.sqlite'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield RunRepository(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()


async def put(store, run_id="moved", thread="old"):
    await store.put(run_id, thread_id=thread, user_id=USER, status="success", created_at=CREATED, metadata={"replay_kind": "edit", "regenerate_from_run_id": "source"})


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["list", "many", "at-time", "edit", "regenerate", "usage"])
async def test_replaced_snapshot_belongs_only_to_its_current_thread(store, query):
    await put(store)
    await put(store, thread="new")

    async def read(thread):
        if query == "list":
            return {row["run_id"] for row in await store.list_by_thread(thread, user_id=USER)}
        if query == "many":
            return set(await store.get_many_by_thread(thread, {"moved"}, user_id=USER))
        if query == "at-time":
            return {row["run_id"] for row in await store.list_by_thread_created_at(thread, user_id=USER, created_at=CREATED)}
        if query == "edit":
            return {row["run_id"] for row in await store.list_edit_regenerate_runs(thread, user_id=USER)}
        if query == "regenerate":
            return await store.list_successful_regenerate_sources(thread, user_id=USER)
        return (await store.aggregate_tokens_by_thread(thread, user_id=USER))["total_runs"]

    assert await read("old") == (0 if query == "usage" else set())
    assert await read("new") == (1 if query == "usage" else {"source"} if query == "regenerate" else {"moved"})


@pytest.mark.asyncio
async def test_run_manager_hydration_does_not_return_a_reassigned_snapshot(store):
    await put(store)
    await put(store, thread="new")
    manager = RunManager(store=store)
    assert await manager.list_by_thread("old", user_id=USER) == []
    rows = await manager.list_by_thread("new", user_id=USER)
    assert [(row.run_id, row.thread_id) for row in rows] == [("moved", "new")]


@pytest.mark.asyncio
async def test_deleting_old_thread_keeps_reassigned_run_and_new_thread_neighbors(store):
    await put(store)
    await put(store, run_id="old-neighbor")
    await put(store, run_id="new-neighbor", thread="new")
    await put(store, thread="new")

    removed = await store.delete_by_thread("old", user_id=USER)
    assert await store.get("moved", user_id=USER) is not None
    assert removed == 1
    assert await store.list_by_thread("old", user_id=USER) == []
    assert {row["run_id"] for row in await store.list_by_thread("new", user_id=USER)} == {"moved", "new-neighbor"}
    assert await store.delete_by_thread("new", user_id=USER) == 2
    assert await store.get("moved", user_id=USER) is None


@pytest.mark.asyncio
async def test_repeated_replacements_release_empty_thread_buckets():
    store = MemoryRunStore()
    for index in range(16):
        await put(store, thread=f"thread-{index}")
    for index in range(15):
        assert await store.list_by_thread(f"thread-{index}", user_id=USER) == []
    assert set(store._runs_by_thread) == {"thread-15"}
    await store.delete("moved")
    assert store._runs_by_thread == {}


@pytest.mark.asyncio
async def test_same_thread_retry_preserves_index_order():
    store = MemoryRunStore()
    for run in ["first", "second", "third"]:
        await put(store, run_id=run)
    await put(store, run_id="first")
    assert list(store._runs_by_thread["old"]) == ["first", "second", "third"]


@pytest.mark.asyncio
async def test_failed_replacement_keeps_prior_row_and_index():
    store = MemoryRunStore()
    await put(store)
    before = dict(await store.get("moved"))

    class BadCopy:
        def __deepcopy__(self, memo):
            raise ValueError("snapshot copy failed")

    with pytest.raises(ValueError, match="snapshot copy failed"):
        await store.put("moved", thread_id="new", user_id=USER, goal_verdict={"verdict": BadCopy()})
    assert await store.get("moved") == before
    assert [row["run_id"] for row in await store.list_by_thread("old", user_id=USER)] == ["moved"]
    assert set(store._runs_by_thread) == {"old"}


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


@pytest.mark.asyncio
async def test_create_thread_operation_atomic_replacement_moves_indexes():
    store = MemoryRunStore()
    lease = _future_lease()

    await store.put("r1", thread_id="t-old", status="success", idempotency_key="k-old")
    assert set(store._runs_by_thread) == {"t-old"}
    assert set(store._runs_by_idempotency_key) == {"k-old"}

    # Replacing an existing run_id under a different thread and idempotency key
    # must move both secondary indexes and drop the emptied old buckets.
    created, claimed = await store.create_thread_operation_atomic(
        "r1",
        thread_id="t-new",
        owner_worker_id="w1",
        lease_expires_at=lease,
        idempotency_key="k-new",
    )
    assert created["run_id"] == "r1"
    assert created["thread_id"] == "t-new"
    assert claimed == []
    assert "t-old" not in store._runs_by_thread
    assert set(store._runs_by_thread["t-new"]) == {"r1"}
    assert await store.list_by_thread("t-old") == []
    assert [row["run_id"] for row in await store.list_by_thread("t-new")] == ["r1"]
    assert "k-old" not in store._runs_by_idempotency_key
    assert set(store._runs_by_idempotency_key["k-new"]) == {"r1"}

    # The new idempotency key still conflicts against the replaced run.
    with pytest.raises(RunIdempotencyConflict) as exc_info:
        await store.create_thread_operation_atomic(
            "r-dup",
            thread_id="t-other",
            owner_worker_id="w1",
            lease_expires_at=lease,
            idempotency_key="k-new",
        )
    assert exc_info.value.existing["run_id"] == "r1"

    # Both the old thread and the old idempotency key are now reusable.
    reused, _ = await store.create_thread_operation_atomic(
        "r-reused",
        thread_id="t-old",
        owner_worker_id="w1",
        lease_expires_at=lease,
        idempotency_key="k-old",
    )
    assert reused["run_id"] == "r-reused"
    assert set(store._runs_by_thread["t-old"]) == {"r-reused"}
    assert set(store._runs_by_idempotency_key["k-old"]) == {"r-reused"}

    # Replacing the same run_id on the same thread with idempotency_key=None
    # clears the old idempotency bucket without losing its thread bucket entry.
    await store.put("r1", thread_id="t-new", status="success", idempotency_key="k-new")
    cleared, _ = await store.create_thread_operation_atomic(
        "r1",
        thread_id="t-new",
        owner_worker_id="w1",
        lease_expires_at=lease,
        idempotency_key=None,
    )
    assert cleared["idempotency_key"] is None
    assert set(store._runs_by_thread["t-new"]) == {"r1"}
    assert "k-new" not in store._runs_by_idempotency_key

    reused_new, _ = await store.create_thread_operation_atomic(
        "r-reused-new",
        thread_id="t-other",
        owner_worker_id="w1",
        lease_expires_at=lease,
        idempotency_key="k-new",
    )
    assert reused_new["run_id"] == "r-reused-new"
