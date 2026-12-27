"""Execute the terminal/lease contract against memory and real SQL backends."""

import inspect
import os
import uuid
from datetime import UTC, datetime, timedelta
from functools import wraps

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from support.postgres import asyncpg_test_url

from deerflow.persistence.run import RunRepository
from deerflow.persistence.run.model import CompletedRunSnapshotRow, RunChangeClockRow, RunRow
from deerflow.runtime import RunManager, RunStatus
from deerflow.runtime.runs.store.base import RunStore
from deerflow.runtime.runs.store.memory import MemoryRunStore


@pytest.fixture(params=["memory", "sqlite", "postgresql"])
async def store(request, tmp_path):
    if request.param == "memory":
        yield MemoryRunStore()
        return
    schema = None
    if request.param == "postgresql":
        uri = os.getenv("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("set TEST_POSTGRES_URI for real PostgreSQL terminal/lease contracts")
        schema = f"r2_{uuid.uuid4().hex}"
        engine = create_async_engine(asyncpg_test_url(uri), connect_args={"server_settings": {"search_path": schema}})
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'r2.db'}")
    try:
        async with engine.begin() as conn:
            if schema:
                await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.run_sync(lambda c: RunRow.metadata.create_all(c, tables=[RunRow.__table__, RunChangeClockRow.__table__, CompletedRunSnapshotRow.__table__]))
        yield RunRepository(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()


async def put(store, *, expired=False):
    expiry = (datetime.now(UTC) + timedelta(seconds=-1 if expired else 30)).isoformat()
    await store.put("run", thread_id="thread", status="running", owner_worker_id="owner", lease_expires_at=expiry)
    return expiry


@pytest.mark.anyio
async def test_expired_lease_cannot_be_resurrected(store):
    expired = await put(store, expired=True)
    renewal = await store.renew_lease("run", owner_worker_id="owner", lease_expires_at=(datetime.now(UTC) + timedelta(seconds=60)).isoformat())
    assert not renewal.renewed
    assert datetime.fromisoformat((await store.get("run"))["lease_expires_at"]) == datetime.fromisoformat(expired)


@pytest.mark.anyio
@pytest.mark.parametrize("expired,owner", [(True, "owner"), (False, "peer")])
async def test_terminal_cas_requires_live_owner(store, expired, owner):
    await put(store, expired=expired)
    result = await store.finalize_if_not_cancelled("run", status="success", owner_worker_id=owner)
    assert not result.finalized
    assert (await store.get("run"))["status"] == "running"


@pytest.mark.anyio
async def test_cancel_wins_and_metadata_cannot_bypass_cas(store):
    await put(store)
    assert await store.request_cancel("run", action="rollback") == "rollback"
    result = await store.finalize_if_not_cancelled("run", status="success", owner_worker_id="owner")
    assert not result.finalized
    assert result.cancel_action == "rollback"
    assert await store.update_run_completion("run", status="success", require_terminal=True, owner_worker_id="owner", total_tokens=5) is False
    assert (await store.get("run"))["status"] == "running"


@pytest.mark.anyio
async def test_confirmed_terminal_allows_only_matching_metadata(store):
    await put(store)
    assert (await store.finalize_if_not_cancelled("run", status="success", owner_worker_id="owner")).finalized
    assert await store.update_run_completion("run", status="error", require_terminal=True, owner_worker_id="owner") is False
    assert await store.update_run_completion("run", status="success", require_terminal=True, owner_worker_id="peer") is False
    assert await store.update_run_completion("run", status="success", require_terminal=True, owner_worker_id="owner", total_tokens=5) is True
    assert (await store.get("run"))["total_tokens"] == 5


@pytest.mark.anyio
async def test_terminal_metadata_needs_matching_owner_and_outcome_but_not_live_lease(store, run_lease_clock):
    expired = (run_lease_clock.current - timedelta(seconds=1)).isoformat()
    await store.put("run", thread_id="thread", status="success", owner_worker_id="owner", lease_expires_at=expired)
    finished_at = run_lease_clock.current.isoformat()
    change_seq = (await store.get("run"))["change_seq"]
    run_lease_clock.current += timedelta(hours=2)
    assert await store.update_run_completion("run", status="success", require_terminal=True, owner_worker_id="owner", total_tokens=5)
    assert await store.update_run_completion("run", status="success", require_terminal=True, owner_worker_id="peer", total_tokens=10) is False
    assert await store.update_run_completion("run", status="error", require_terminal=True, owner_worker_id="owner", total_tokens=10) is False
    row = await store.get("run")
    assert row["status"] == "success"
    assert row["total_tokens"] == 5
    assert datetime.fromisoformat(row["lease_expires_at"]) == datetime.fromisoformat(expired)
    assert row["change_seq"] > change_seq
    assert row["updated_at"] == finished_at


@pytest.mark.anyio
@pytest.mark.no_auto_user
@pytest.mark.parametrize("row", ["existing", "recreate_on_completion", "recreate_on_status"])
@pytest.mark.parametrize("user_id", ["alice", None])
async def test_single_worker_completion_stats_preserve_terminal_time(store, run_lease_clock, row, user_id):
    manager = RunManager(store=store)
    record = await manager.create_or_reject("thread", user_id=user_id)
    await manager.set_status(record.run_id, RunStatus.running)
    run_lease_clock.current += timedelta(seconds=35)
    await manager.set_status_if_not_cancelled(record.run_id, RunStatus.success)
    finished_at = run_lease_clock.current.isoformat()
    assert record.terminal_status_persisted
    assert (await store.get(record.run_id, user_id=user_id))["updated_at"] == finished_at
    if row != "existing":
        await store.delete(record.run_id, user_id=user_id)
        assert await store.get(record.run_id, user_id=user_id) is None

    run_lease_clock.current += timedelta(hours=2)
    if row == "recreate_on_status":
        assert await manager.persist_current_status(record.run_id)
        assert (await store.get(record.run_id, user_id=user_id))["updated_at"] == finished_at
    await manager.update_run_completion(record.run_id, status="success", total_tokens=17, message_count=2)
    await manager.cleanup(record.run_id, delay=0)
    restored = await manager.get(record.run_id, user_id=user_id)
    assert restored is not None
    assert restored.user_id == user_id
    assert restored.store_only and restored.status == RunStatus.success
    assert restored.total_tokens == record.total_tokens == 17
    assert restored.message_count == record.message_count == 2
    assert restored.created_at == record.created_at
    assert restored.updated_at == record.updated_at == finished_at


@pytest.mark.anyio
@pytest.mark.no_auto_user
@pytest.mark.parametrize("confirmed", [False, True], ids=["staged", "confirmed"])
@pytest.mark.parametrize(
    ("when", "status", "owner"),
    [
        ("lookup", "success", "other"),
        ("lookup", "success", "worker"),
        ("insert", "success", "other"),
        ("retry", "running", "worker"),
        ("retry", "success", "other"),
        ("retry", "success", "worker"),
    ],
)
async def test_completion_recovery_leaves_a_replacement_row_alone(store, run_lease_clock, monkeypatch, confirmed, when, status, owner):
    manager = RunManager(store=store, worker_id="worker")
    record = await manager.create_or_reject("thread", user_id="alice")
    await manager.set_status(record.run_id, RunStatus.success, persist=confirmed)
    await store.delete(record.run_id, user_id="alice")
    get, put_row = store.get, store.put
    restore_attempts = []

    async def replace(run_id):
        run_lease_clock.current += timedelta(seconds=5)
        # Isolate a change of status, owner or creation time.
        created_at = None if owner == "worker" and status == "success" else record.created_at
        await put_row(run_id, thread_id="thread", user_id="alice", owner_worker_id=owner, status=status, created_at=created_at, metadata={"new": True})

    async def lookup(run_id, **kwargs):
        if when == "lookup":
            await replace(run_id)
        return await get(run_id, **kwargs)

    @wraps(put_row)
    async def restore(run_id, **kwargs):
        restore_attempts.append(run_id)
        if when == "insert":
            await replace(run_id)
        result = await put_row(run_id, **kwargs)
        if when == "retry":
            await store.delete(run_id, user_id="alice")
            await replace(run_id)
        return result

    monkeypatch.setattr(store, "get", lookup)
    monkeypatch.setattr(store, "put", restore)
    await manager.update_run_completion(record.run_id, status="success", total_tokens=17)
    assert restore_attempts == ([] if when == "lookup" else [record.run_id])
    replacement = await get(record.run_id, user_id="alice")
    assert replacement is not None
    assert replacement["owner_worker_id"] == owner
    assert replacement["status"] == status
    assert replacement["metadata"] == {"new": True}
    assert replacement.get("total_tokens", 0) == 0
    assert replacement["updated_at"] == run_lease_clock.current.isoformat()
    assert record.terminal_status_persisted is confirmed


@pytest.mark.anyio
async def test_postgres_recovery_handles_insert_after_lookup(store, monkeypatch):
    if not isinstance(store, RunRepository) or store._sf.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires a concurrent PostgreSQL writer")
    from deerflow.runtime.runs.store.base import RunRecovery

    get = AsyncSession.get

    async def insert_after_miss(session, model, key, **kwargs):
        row = await get(session, model, key, **kwargs)
        if model is RunRow and row is None:
            # Repository writers serialize on the change clock. A direct
            # writer can still commit between the lookup and flush.
            async with store._sf() as peer, peer.begin():
                peer.add(RunRow(run_id=key, thread_id="thread", user_id="alice", status="running", owner_worker_id="peer"))
        return row

    monkeypatch.setattr(AsyncSession, "get", insert_after_miss)
    recovery = RunRecovery("thread", "alice", "owner", datetime.now(UTC).isoformat(), "success", None)
    row = await store.put("run", thread_id="thread", user_id="alice", status="success", owner_worker_id="owner", recovery=recovery)
    assert (row["owner_worker_id"], row["status"]) == ("peer", "running")
    async with store._sf() as session:
        assert await session.get(RunChangeClockRow, 1) is None


@pytest.mark.anyio
async def test_recovery_rejects_unrelated_unique_conflict(store):
    if not isinstance(store, RunRepository):
        pytest.skip("requires SQL unique constraints")
    from deerflow.runtime.runs.store.base import RunRecovery

    await store.put("other", thread_id="other", user_id="alice", status="success", idempotency_key="taken")
    recovery = RunRecovery("thread", "alice", "owner", datetime.now(UTC).isoformat(), "success", None)
    with pytest.raises(IntegrityError):
        await store.put("run", thread_id="thread", user_id="alice", status="success", owner_worker_id="owner", idempotency_key="taken", recovery=recovery)


@pytest.mark.anyio
async def test_recovery_respects_instance_completion_signature(store, monkeypatch):
    manager = RunManager(store=store)
    record = await manager.create_or_reject("thread")
    await manager.set_status(record.run_id, RunStatus.success)
    await store.delete(record.run_id)
    complete = store.update_run_completion

    async def legacy_completion(run_id, *, status, total_tokens):
        return await complete(run_id, status=status, total_tokens=total_tokens)

    monkeypatch.setattr(store, "update_run_completion", legacy_completion)
    await manager.update_run_completion(record.run_id, status="success", total_tokens=17)
    assert (await store.get(record.run_id))["total_tokens"] == 17


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["put", "update_run_completion"])
async def test_recovery_warns_when_wrapper_rejects_keyword(method, monkeypatch, caplog):
    store = MemoryRunStore()
    manager = RunManager(store=store)
    record = await manager.create_or_reject("thread")
    await manager.set_status(record.run_id, RunStatus.success)
    await store.delete(record.run_id)
    original = getattr(store, method)
    legacy = inspect.signature(getattr(RunStore, method))
    attempts = []

    async def wrapper(run_id, **kwargs):
        attempts.append("recovery" in kwargs)
        # The wrapper accepts arbitrary keywords, but its delegate only accepts the base contract.
        legacy.bind(store, run_id, **kwargs)
        return await original(run_id, **kwargs)

    monkeypatch.setattr(store, method, wrapper)
    await manager.update_run_completion(record.run_id, status="success", total_tokens=17)

    assert attempts == ([True] if method == "put" else [False, True])
    (warning,) = [entry for entry in caplog.records if entry.name == "deerflow.runtime.runs.manager" and entry.levelname == "WARNING"]
    assert warning.exc_info and warning.exc_info[0] is TypeError
    assert f"MemoryRunStore.{method}" in warning.message
    assert "recovery" in warning.message and record.run_id in warning.message


@pytest.mark.anyio
@pytest.mark.parametrize("missing", [False, True], ids=["existing", "missing"])
async def test_completion_stamps_rollback_error_only_once(store, run_lease_clock, missing):
    manager = RunManager(store=store)
    record = await manager.create_or_reject("thread")
    await manager.set_status(record.run_id, RunStatus.interrupted)
    await manager.set_status(record.run_id, RunStatus.error, error="rollback failed", persist=False)
    assert (await store.get(record.run_id))["status"] == "interrupted"
    if missing:
        await store.delete(record.run_id)
    run_lease_clock.current += timedelta(seconds=5)
    await manager.update_run_completion(record.run_id, status="error", error="rollback failed")
    finished_at = run_lease_clock.current.isoformat()
    assert (await store.get(record.run_id))["updated_at"] == record.updated_at == finished_at
    run_lease_clock.current += timedelta(minutes=1)
    await manager.update_run_completion(record.run_id, status="error", total_tokens=23)
    row = await store.get(record.run_id)
    assert row["status"] == "error"
    assert row["error"] == "rollback failed"
    assert row["total_tokens"] == 23
    assert row["updated_at"] == record.updated_at == finished_at


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["renew_lease", "update_lease", "finalize_if_not_cancelled", "update_status"])
async def test_postgres_checks_database_time_after_row_lock(store, monkeypatch, method):
    """A transaction begun before expiry cannot write after waiting past it."""
    if not isinstance(store, RunRepository) or store._sf.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL row locks and clock_timestamp")
    import asyncio

    from sqlalchemy import func, select, update

    expiry = datetime.now(UTC) + timedelta(hours=1)
    await store.put("locked", thread_id="locked-thread", status="running", owner_worker_id="owner", lease_expires_at=expiry.isoformat())
    entered = asyncio.get_running_loop().create_future()
    lock = store._lock_owned_row

    async def observe_transaction_start(session, run_id):
        pid, transaction_started_at = (await session.execute(select(func.pg_backend_pid(), func.transaction_timestamp()))).one()
        entered.set_result((pid, transaction_started_at))
        await lock(session, run_id)

    monkeypatch.setattr(store, "_lock_owned_row", observe_transaction_start)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with store._sf() as blocker:
            await blocker.execute(select(RunRow.run_id).where(RunRow.run_id == "locked").with_for_update())
            blocker_pid = await blocker.scalar(select(func.pg_backend_pid()))
            if method in ("renew_lease", "update_lease"):
                operation = tasks.create_task(getattr(store, method)("locked", owner_worker_id="owner", lease_expires_at=(expiry + timedelta(seconds=30)).isoformat()))
            elif method == "update_status":
                operation = tasks.create_task(store.update_status("locked", "error", owner_worker_id="owner"))
            else:
                operation = tasks.create_task(store.finalize_if_not_cancelled("locked", status="success", owner_worker_id="owner"))
            pid, transaction_started_at = await entered
            while blocker_pid not in await blocker.scalar(select(func.pg_blocking_pids(pid))):
                await asyncio.sleep(0.01)
            # Expire the lease while the writer is blocked. Its transaction clock
            # still sees a live lease, but the database clock has reached expiry.
            expired_at = await blocker.scalar(update(RunRow).where(RunRow.run_id == "locked").values(lease_expires_at=func.clock_timestamp()).returning(RunRow.lease_expires_at))
            assert transaction_started_at < expired_at < expiry
            await blocker.commit()
        result = await operation
    if method == "renew_lease":
        assert not result.renewed
    elif method == "finalize_if_not_cancelled":
        assert not result.finalized
    else:
        assert result is False
    row = await store.get("locked")
    assert row["status"] == "running"
    assert datetime.fromisoformat(row["lease_expires_at"]) == expired_at


@pytest.mark.anyio
async def test_durable_cancel_does_not_authorize_expired_terminal_writer(store):
    await put(store, expired=True)
    assert await store.request_cancel("run", action="rollback") == "rollback"
    result = await store.finalize_if_not_cancelled("run", status="success", owner_worker_id="owner")
    assert not result.finalized
    assert result.cancel_action is None


@pytest.mark.anyio
async def test_renewal_cannot_write_an_already_expired_target(store):
    original = await put(store)
    renewal = await store.renew_lease("run", owner_worker_id="owner", lease_expires_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat())
    assert not renewal.renewed
    assert datetime.fromisoformat((await store.get("run"))["lease_expires_at"]) == datetime.fromisoformat(original)


@pytest.mark.anyio
async def test_strict_completion_cannot_rewrite_terminal_outcome_fields(store):
    await put(store)
    verdict = {"satisfied": True}
    assert (await store.finalize_if_not_cancelled("run", status="success", owner_worker_id="owner", goal_verdict=verdict)).finalized
    assert await store.update_run_completion("run", status="success", require_terminal=True, owner_worker_id="owner", error="changed", goal_verdict={"satisfied": False}, total_tokens=5)
    row = await store.get("run")
    assert row.get("error") is None
    assert row["goal_verdict"] == verdict
    assert row["total_tokens"] == 5


@pytest.mark.anyio
async def test_terminal_cancel_row_does_not_report_active_cancellation_win(store):
    await put(store)
    assert await store.request_cancel("run", action="interrupt") == "interrupt"
    assert await store.update_status("run", "interrupted", owner_worker_id="owner")
    result = await store.finalize_if_not_cancelled("run", status="success", owner_worker_id="owner")
    assert not result.finalized
    assert result.cancel_action is None


@pytest.mark.anyio
async def test_owned_status_success_cannot_bypass_durable_cancel(store):
    await put(store)
    assert await store.request_cancel("run", action="interrupt") == "interrupt"
    assert await store.update_status("run", "success", owner_worker_id="owner") is False
    assert (await store.get("run"))["status"] == "running"
