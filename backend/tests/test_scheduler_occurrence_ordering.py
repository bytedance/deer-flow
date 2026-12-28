"""Late launches must preserve the latest occurrence's parent projection.

The scheduler and repositories are real. Only the external run lifecycle and
barriers between its launch return and scheduler bookkeeping are controlled.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from app.scheduler.service import ScheduledTaskService
from deerflow.persistence.base import Base
from deerflow.persistence.run import RunRepository
from deerflow.persistence.run.model import RunChangeClockRow, RunRow
from deerflow.persistence.scheduled_task_runs import ScheduledTaskRunRepository
from deerflow.persistence.scheduled_task_runs.model import ScheduledTaskRunRow
from deerflow.persistence.scheduled_tasks import ScheduledTaskRepository
from deerflow.persistence.scheduled_tasks.model import ScheduledTaskRow
from deerflow.runtime import ConflictError
from deerflow.runtime.runs.manager import RunRecord
from deerflow.runtime.runs.schemas import DisconnectMode, RunStatus
from deerflow.scheduler import schedules

pytestmark = pytest.mark.asyncio


def _asyncpg_url(url: str | None) -> str | None:
    """CI passes a sync ``postgresql://...?sslmode=disable`` URL; use asyncpg and drop libpq-only keys."""
    if not url:
        return url
    parts = urlsplit(url)
    scheme = "postgresql+asyncpg" if parts.scheme in {"postgres", "postgresql"} else parts.scheme
    query = urlencode([(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key not in {"sslmode", "channel_binding"}])
    return urlunsplit(parts._replace(scheme=scheme, query=query))


@pytest_asyncio.fixture(params=["sqlite", "postgres-single", "postgres-multi"])
async def occurrence_databases(request, tmp_path):
    backend = request.param
    postgres_uri = _asyncpg_url(os.environ.get("TEST_POSTGRES_URI"))
    if backend != "sqlite" and not postgres_uri:
        pytest.skip("TEST_POSTGRES_URI is not set")
    schema = "scheduler_order_" + uuid.uuid4().hex
    admin = None
    engines = []
    try:
        if backend != "sqlite":
            admin = create_async_engine(postgres_uri)
            async with admin.begin() as connection:
                await connection.execute(CreateSchema(schema))
        for _ in range(3):
            if backend == "sqlite":
                engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scheduler.db'}")

                @event.listens_for(engine.sync_engine, "connect")
                def configure_sqlite(connection, _record):
                    cursor = connection.cursor()
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA busy_timeout=10000")
                    cursor.execute("PRAGMA foreign_keys=ON")
                    cursor.close()
            else:
                engine = create_async_engine(postgres_uri, connect_args={"server_settings": {"search_path": schema}})
            engines.append(engine)
        async with engines[0].begin() as connection:
            await connection.run_sync(
                lambda sync: Base.metadata.create_all(
                    sync,
                    tables=[
                        ScheduledTaskRow.__table__,
                        ScheduledTaskRunRow.__table__,
                        RunRow.__table__,
                        RunChangeClockRow.__table__,
                    ],
                )
            )
        yield [async_sessionmaker(engine, expire_on_commit=False) for engine in engines], backend == "postgres-multi"
    finally:
        for engine in engines:
            await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True, if_exists=True))
            await admin.dispose()


class _RevivalBarrierRepository(ScheduledTaskRunRepository):
    def __init__(self, factory, durable, revived, resume):
        super().__init__(factory, run_repository=durable)
        self.revived = revived
        self.resume = resume

    async def reconcile_launched_run(self, *args, **kwargs):
        result = await super().reconcile_launched_run(*args, **kwargs)
        assert result is True
        self.revived.set()
        await self.resume.wait()
        return result


def _service(tasks, occurrences, launcher, multi):
    return ScheduledTaskService(
        task_repo=tasks,
        task_run_repo=occurrences,
        launch_run=launcher,
        poll_interval_seconds=3600,
        lease_seconds=5,
        max_concurrent_runs=3,
        queue_timeout_seconds=10,
        multi_instance=multi,
        run_lease_grace_seconds=0,
        own_stop_available=False,
    )


async def _parent_projection(factory, task_id):
    async with factory() as session:
        parent = await session.get(ScheduledTaskRow, task_id)
        return {key: getattr(parent, key) for key in ("status", "last_error", "last_run_id", "last_thread_id", "last_run_at", "next_run_at", "lease_owner", "lease_expires_at", "run_count")}


def _completion(run_id, launch_args, status, error=None):
    return RunRecord(
        run_id=run_id,
        thread_id=launch_args["thread_id"],
        assistant_id=None,
        status=status,
        on_disconnect=DisconnectMode.continue_,
        user_id="user-order",
        metadata=launch_args["metadata"],
        error=error,
    )


@pytest.mark.parametrize(("old_offset", "scenario"), [(1, "legacy-long-running"), (13, "early-completion"), (1, "recovery"), (0, "recovery")])
async def test_fixed_cron_keeps_one_occurrence_after_timezone_rule_change(occurrence_databases, monkeypatch, set_launch_db_time, run_lease_clock, old_offset, scenario):
    factories, multi = occurrence_databases
    # Two versions of the same zone, independent of the host timezone database.
    # With +13 the UTC cursor falls on the preceding date and the old
    # local date cannot be recovered by choosing the nearest 09:30.
    zone = timezone(timedelta(hours=old_offset))
    monkeypatch.setattr(schedules, "ZoneInfo", lambda name: zone)
    spec = {"cron": "30 9 * * *"}
    later = datetime(2027, 7, 15, 9, 30, tzinfo=UTC)
    tomorrow = later + timedelta(days=1)
    due = later - timedelta(hours=old_offset)
    run_lease_clock.current = due - timedelta(hours=2)
    for module in ("app.scheduler.service", "deerflow.persistence.scheduled_task_runs.sql", "deerflow.persistence.scheduled_tasks.sql"):
        monkeypatch.setattr(f"{module}.datetime", run_lease_clock)
    await ScheduledTaskRepository(factories[0]).create(
        task_id="daily",
        user_id="user-order",
        thread_id="thread-order",
        context_mode="reuse_thread",
        assistant_id=None,
        title="Morning report",
        prompt="test",
        schedule_type="cron",
        schedule_spec=spec,
        timezone="Test/Shift",
        next_run_at=schedules.next_run_at("cron", spec, "Test/Shift", now=run_lease_clock.current),
        max_runs=2,
    )
    if scenario == "legacy-long-running":
        # An in-place upgrade leaves existing UTC cursors without an offset.
        async with factories[0].begin() as session:
            row = await session.get(ScheduledTaskRow, "daily")
            row.cron_cursor_local = None

    zone = UTC
    tasks = ScheduledTaskRepository(factories[1])
    runs = ScheduledTaskRunRepository(factories[1])
    launches = []
    completed_cursors = []
    reported_start = due - timedelta(seconds=1)

    async def launch(**kwargs):
        record = _completion(f"run-{len(launches)}", kwargs, RunStatus.success)
        launches.append(record)
        if scenario == "recovery" and len(launches) == 1:
            # The run was admitted on a different clock. Lose the launch
            # response after persisting it, before the scheduler accounts it.
            durable = RunRepository(factories[2])
            await durable.put(record.run_id, thread_id=record.thread_id, user_id=record.user_id, status="success", metadata=record.metadata, created_at=reported_start.isoformat())
            raise asyncio.CancelledError
        if scenario == "early-completion":
            await service.handle_run_completion(record)
            completed_cursors.append((await tasks.get_internal("daily"))["next_run_at"])
        return {"run_id": record.run_id, "thread_id": record.thread_id}

    service = _service(tasks, runs, launch, multi)

    async def poll(now):
        run_lease_clock.current = now
        set_launch_db_time(now)
        await service.run_once(now=now)

    await poll(due - timedelta(seconds=1))
    assert not launches
    admitted = due if scenario == "recovery" else due + timedelta(minutes=5)
    if scenario == "recovery":
        with pytest.raises(asyncio.CancelledError):
            await poll(admitted)
        await poll(admitted + timedelta(seconds=6))
        assert datetime.fromisoformat((await tasks.get_internal("daily"))["last_run_at"]) == reported_start
    else:
        await poll(admitted)
    assert len(launches) == 1
    if scenario == "early-completion":
        assert completed_cursors == [tomorrow.isoformat()]
    elif scenario == "legacy-long-running":
        run_lease_clock.current = later + timedelta(seconds=1)
        await service.handle_run_completion(launches[0])
    await poll(later + timedelta(minutes=1))
    assert len(launches) == 1
    first = await tasks.get("daily", user_id="user-order")
    assert first["run_count"] == 1 and first["status"] == "enabled"
    assert datetime.fromisoformat(first["next_run_at"]) == tomorrow
    assert await tasks.automatic_runs_used_for(["daily"]) == {"daily": 1}

    await poll(tomorrow)
    assert len(launches) == 2
    if scenario != "early-completion":
        await service.handle_run_completion(launches[1])
    history = await runs.list_by_task("daily")
    assert sorted((row["status"], datetime.fromisoformat(row["scheduled_for"])) for row in history) == [("success", admitted), ("success", tomorrow)]
    final = await tasks.get("daily", user_id="user-order")
    assert final["status"] == "completed" and final["run_count"] == 2 and final["next_run_at"] is None
    assert (await tasks.get_internal("daily"))["cron_cursor_local"] == "2027-07-17"


@pytest.mark.parametrize("order", ["completion-first", "response-first", "recovery"])
async def test_queued_cron_crossing_next_slot_advances_from_launch(occurrence_databases, monkeypatch, set_launch_db_time, run_lease_clock, order):
    factories, multi = occurrence_databases
    durable = RunRepository(factories[2])
    tasks = ScheduledTaskRepository(factories[0], run_repository=durable)
    runs = ScheduledTaskRunRepository(factories[0], run_repository=durable)
    monkeypatch.setattr(schedules, "ZoneInfo", lambda _: UTC)
    for module in ("app.scheduler.service", "deerflow.persistence.scheduled_task_runs.sql", "deerflow.persistence.scheduled_tasks.sql"):
        monkeypatch.setattr(f"{module}.datetime", run_lease_clock)
    today = datetime(2027, 7, 15, 9, 30, tzinfo=UTC)
    admitted = today - timedelta(seconds=2)
    retry = today - timedelta(seconds=1)
    started = today + timedelta(seconds=1)
    tomorrow = today + timedelta(days=1)
    run_lease_clock.current = admitted
    await tasks.create(
        task_id="daily",
        user_id="user-order",
        thread_id="thread-order",
        context_mode="reuse_thread",
        assistant_id=None,
        title="Daily",
        prompt="test",
        schedule_type="cron",
        schedule_spec={"cron": "30 9 * * *"},
        timezone="UTC",
        next_run_at=today - timedelta(days=1),
        max_runs=2,
    )
    launches = []
    early_cursors = []
    peer = ScheduledTaskRepository(factories[1])

    async def launch(**kwargs):
        if run_lease_clock.current < started:
            raise ConflictError("Thread thread-order already has an active run")
        record = _completion(f"run-{len(launches)}", kwargs, RunStatus.success)
        launches.append(record)
        if order == "recovery" and len(launches) == 1:
            # The run store's clock is two seconds behind the scheduler.
            await durable.put(record.run_id, thread_id=record.thread_id, user_id=record.user_id, status="running", metadata=record.metadata, created_at=retry.isoformat(), lease_expires_at=tomorrow.isoformat())
            raise asyncio.CancelledError
        if order == "completion-first":
            await service.handle_run_completion(record)
            # Another worker can see the completed occurrence before the
            # launch response gets a chance to update its parent.
            early_cursors.append((await peer.get_internal("daily"))["next_run_at"])
        return {"run_id": record.run_id, "thread_id": record.thread_id}

    service = _service(tasks, runs, launch, multi)

    async def poll(now):
        run_lease_clock.current = now
        set_launch_db_time(now)
        await service.run_once(now=now)

    for attempt, now in enumerate((admitted, retry), start=1):
        await poll(now)
        queued = await runs.get_active_run("daily")
        assert queued["status"] == "queued" and queued["attempt_count"] == attempt and queued["started_at"] is None
    if order == "recovery":
        with pytest.raises(asyncio.CancelledError):
            await poll(started)
        await poll(started + timedelta(seconds=6))
        await durable.update_status(launches[0].run_id, "success")
    else:
        await poll(started)
    if order == "completion-first":
        assert early_cursors == [tomorrow.isoformat()]
    else:
        await service.handle_run_completion(launches[0])
    first = await tasks.get_internal("daily")
    assert len(launches) == first["run_count"] == 1
    assert first["status"] == "enabled" and datetime.fromisoformat(first["next_run_at"]) == tomorrow
    assert await tasks.automatic_runs_used_for(["daily"]) == {"daily": 1}
    (row,) = await runs.list_by_task("daily")
    assert datetime.fromisoformat(row["started_at"]) == started
    await poll(tomorrow)
    if order != "completion-first":
        await service.handle_run_completion(launches[1])
    final = await tasks.get_internal("daily")
    assert final["status"] == "completed" and len(launches) == final["run_count"] == 2
    assert await tasks.automatic_runs_used_for(["daily"]) == {"daily": 2}
    assert sorted((row["status"], datetime.fromisoformat(row["scheduled_for"])) for row in await runs.list_by_task("daily")) == [("success", admitted), ("success", tomorrow)]


@pytest.mark.parametrize("interrupt_before_parent", [True, False], ids=["restart", "late-response"])
async def test_recovery_keeps_the_cron_cursor_already_advanced_by_queue_expiry(occurrence_databases, monkeypatch, set_launch_db_time, run_lease_clock, interrupt_before_parent):
    factories, multi = occurrence_databases
    # On a rolling update the launching Gateway still has the old rules.
    zone = UTC if interrupt_before_parent else timezone(timedelta(hours=1))
    monkeypatch.setattr(schedules, "ZoneInfo", lambda _: zone)
    for module in ("app.scheduler.service", "deerflow.persistence.scheduled_task_runs.sql", "deerflow.persistence.scheduled_tasks.sql"):
        monkeypatch.setattr(f"{module}.datetime", run_lease_clock)
    due = datetime(2027, 7, 15, 9, 30, tzinfo=zone).astimezone(UTC)
    tomorrow = datetime(2027, 7, 16, 9, 30, tzinfo=UTC)
    expired = due + timedelta(seconds=30)
    durable = RunRepository(factories[0])
    tasks = ScheduledTaskRepository(factories[0], run_repository=durable)
    runs = ScheduledTaskRunRepository(factories[0], run_repository=durable)
    launches = []

    async def poll(service, now):
        run_lease_clock.current = now
        set_launch_db_time(now)
        await service.run_once(now=now)

    async def launch(**kwargs):
        record = _completion(f"run-{len(launches)}", kwargs, RunStatus.success)
        launches.append(record)
        if len(launches) == 1:
            # The queue times out before the slow Gateway returns a durable run.
            with monkeypatch.context() as peer_rules:
                peer_rules.setattr(schedules, "ZoneInfo", lambda _: UTC)
                await poll(peer, expired)
            assert (await runs.list_by_task("daily"))[0]["status"] == "failed"
            assert (await tasks.get_internal("daily"))["next_run_at"] == tomorrow.isoformat()
            # Exercise live association on a peer and terminal repair on a singleton.
            await durable.put(
                record.run_id,
                thread_id=record.thread_id,
                user_id=record.user_id,
                metadata=record.metadata,
                status="running" if multi else "success",
                lease_expires_at=(expired + timedelta(minutes=1)).isoformat() if multi else None,
            )
        return {"run_id": record.run_id, "thread_id": record.thread_id}

    async def interrupt_parent_write(*args, **kwargs):
        raise asyncio.CancelledError

    service = _service(tasks, runs, launch, multi)
    peer = _service(ScheduledTaskRepository(factories[1], run_repository=durable), ScheduledTaskRunRepository(factories[1], run_repository=durable), launch, multi)
    run_lease_clock.current = due
    await tasks.create(
        task_id="daily",
        user_id="user-order",
        thread_id="thread-order",
        context_mode="reuse_thread",
        assistant_id=None,
        title="Daily",
        prompt="test",
        schedule_type="cron",
        schedule_spec={"cron": "30 9 * * *"},
        timezone="Test/Shift",
        next_run_at=due,
        max_runs=2,
    )

    if interrupt_before_parent:
        # Stop after reviving the occurrence but before accounting the launch.
        monkeypatch.setattr(tasks, "update_after_launch", interrupt_parent_write)
        with pytest.raises(asyncio.CancelledError):
            await poll(service, due)
        assert (await runs.list_by_task("daily"))[0]["status"] == "running"
        assert (await tasks.get_internal("daily"))["run_count"] == 0
    else:
        await poll(service, due)
        zone = UTC

    await poll(peer, expired + timedelta(seconds=1))
    repaired = await tasks.get_internal("daily")
    assert repaired["last_run_id"] == launches[0].run_id
    assert repaired["run_count"] == 1
    assert repaired["next_run_at"] == repaired["cron_cursor_local"] == tomorrow.isoformat()
    if multi:
        await durable.update_status(launches[0].run_id, "success")
        await peer.handle_run_completion(launches[0])

    await poll(peer, tomorrow - timedelta(hours=1))
    assert len(launches) == 1
    await poll(peer, tomorrow)
    assert len(launches) == 2
    await peer.handle_run_completion(launches[1])
    assert await tasks.automatic_runs_used_for(["daily"]) == {"daily": 2}
    final = await tasks.get_internal("daily")
    assert final["run_count"] == 2 and final["status"] == "completed" and final["next_run_at"] is None
    assert [row["status"] for row in await runs.list_by_task("daily")] == ["success", "success"]


@pytest.mark.parametrize("interrupt_before_parent", [True, False], ids=["restart-after-revival", "late-completion-callback"])
@pytest.mark.parametrize("newer_occurrence", [True, False], ids=["newer-failed-occurrence", "single-occurrence-control"])
async def test_late_launch_preserves_newer_result_and_counts_once(occurrence_databases, interrupt_before_parent, newer_occurrence, set_launch_db_time):
    factories, multi = occurrence_databases
    durable_a, durable_b, durable_recovery = [RunRepository(factory) for factory in factories]
    tasks_a, tasks_b, tasks_recovery = [ScheduledTaskRepository(factory, run_repository=durable) for factory, durable in zip(factories, (durable_a, durable_b, durable_recovery), strict=True)]
    entered, release, revived, resume = [asyncio.Event() for _ in range(4)]
    occurrences_a = _RevivalBarrierRepository(factories[0], durable_a, revived, resume)
    occurrences_b = ScheduledTaskRunRepository(factories[1], run_repository=durable_b)
    occurrences_recovery = ScheduledTaskRunRepository(factories[2], run_repository=durable_recovery)
    now = datetime.now(UTC)
    set_launch_db_time(now)
    task_id, run_a, run_b = "task-order", "run-order-a", "run-order-b"
    launches = {}

    async def launch_a(**kwargs):
        launches["a"] = kwargs
        entered.set()
        await release.wait()
        # Model a real run becoming terminal before its slow launch call
        # returns. Scheduled occurrence states are only changed by the service.
        await durable_a.put(run_a, thread_id=kwargs["thread_id"], user_id="user-order", status="running", metadata=kwargs["metadata"])
        await durable_a.update_status(run_a, "success")
        return {"run_id": run_a, "thread_id": kwargs["thread_id"]}

    async def launch_b(**kwargs):
        launches["b"] = kwargs
        await durable_b.put(run_b, thread_id=kwargs["thread_id"], user_id="user-order", status="running", metadata=kwargs["metadata"])
        return {"run_id": run_b, "thread_id": kwargs["thread_id"]}

    async def singleton_launcher(**kwargs):
        if "a" not in launches:
            return await launch_a(**kwargs)
        assert "b" not in launches
        return await launch_b(**kwargs)

    async def unexpected_launch(**_kwargs):
        pytest.fail("recovery must not launch another occurrence")

    service_a = _service(tasks_a, occurrences_a, launch_a if multi else singleton_launcher, multi)
    service_b = _service(tasks_b, occurrences_b, launch_b, multi) if multi else service_a
    peer = _service(tasks_recovery, occurrences_recovery, unexpected_launch, multi) if multi else service_a
    scheduled_at = now - timedelta(seconds=1) if multi else now + timedelta(days=1)
    # SQLite drives manual trials ahead of the run time so its poller cannot
    # claim the task; such trials leave the once task enabled. Postgres
    # launches the due run itself, so its outcome finalizes the task.
    success_status, failure_status = ("completed", "failed") if multi else ("enabled", "enabled")
    await tasks_a.create(
        task_id=task_id,
        user_id="user-order",
        thread_id=None,
        context_mode="fresh_thread_per_run",
        assistant_id=None,
        title="occurrence order",
        prompt="test",
        schedule_type="once",
        schedule_spec={"run_at": scheduled_at.isoformat()},
        timezone="UTC",
        next_run_at=scheduled_at,
    )
    initial_task = await tasks_a.get(task_id, user_id="user-order")
    dispatch = asyncio.create_task(service_a.run_once(now=now) if multi else service_a.dispatch_task(initial_task, now=now, trigger="manual"))
    restarted = _service(tasks_recovery, occurrences_recovery, unexpected_launch, multi)

    async def parked_poll_loop():
        await restarted._stop.wait()

    restarted._run_loop = parked_poll_loop
    try:
        await asyncio.wait_for(entered.wait(), 10)
        assert (await occurrences_b.list_by_task(task_id))[0]["status"] == "launching"
        # Advance both clocks so the launch lease and queue timeout have elapsed.
        poll_time = now + timedelta(seconds=30)
        set_launch_db_time(poll_time)
        await peer.run_once(now=poll_time)
        expired = (await occurrences_b.list_by_task(task_id))[0]
        assert expired["status"] == "failed"
        assert expired["run_id"] is None

        if newer_occurrence:
            result = await service_b.dispatch_task(await tasks_b.get(task_id, user_id="user-order"), now=now + timedelta(seconds=31), trigger="manual")
            assert result["outcome"] == "launched"
            await durable_b.update_status(run_b, "error", error="newer run failed")
            await service_b.handle_run_completion(_completion(run_b, launches["b"], RunStatus.error, "newer run failed"))
            expected = await _parent_projection(factories[1], task_id)
            assert expected["status"] == failure_status
            assert expected["last_run_id"] == run_b
            assert expected["run_count"] == 1
            expected["run_count"] = 2

        release.set()
        await asyncio.wait_for(revived.wait(), 10)
        if interrupt_before_parent:
            # The revival transaction committed, but dispatch has not yet
            # performed the parent launch accounting.
            dispatch.cancel()
            with suppress(asyncio.CancelledError):
                await dispatch
        else:
            resume.set()
            await asyncio.wait_for(dispatch, 10)
            await service_a.handle_run_completion(_completion(run_a, launches["a"], RunStatus.success))
            if newer_occurrence:
                assert await _parent_projection(factories[1], task_id) == expected

        await restarted.start()
        await restarted.stop()
        after = await _parent_projection(factories[1], task_id)
        if newer_occurrence:
            assert after == expected
        else:
            assert after["status"] == success_status
            assert after["last_run_id"] == run_a
            assert after["run_count"] == 1
        async with factories[1]() as session:
            statuses = dict((await session.execute(select(ScheduledTaskRunRow.run_id, ScheduledTaskRunRow.status).where(ScheduledTaskRunRow.task_id == task_id))).all())
        assert statuses == ({run_a: "success", run_b: "failed"} if newer_occurrence else {run_a: "success"})

        # Repeated completion and recovery must neither re-project old state
        # nor account either successful launch a second time.
        await service_a.handle_run_completion(_completion(run_a, launches["a"], RunStatus.success))
        assert await _parent_projection(factories[1], task_id) == after
        if newer_occurrence:
            await service_b.handle_run_completion(_completion(run_b, launches["b"], RunStatus.error, "newer run failed"))
            assert await _parent_projection(factories[1], task_id) == after
        await restarted.start()
        await restarted.stop()
        assert await _parent_projection(factories[1], task_id) == after
    finally:
        release.set()
        resume.set()
        if not dispatch.done():
            dispatch.cancel()
        with suppress(asyncio.CancelledError):
            await dispatch
        await restarted.stop()


@pytest.mark.parametrize("interrupt_before_return", [True, False], ids=["crash-before-launch-return", "normal-launch-return"])
async def test_completion_before_launch_return_accounts_once(occurrence_databases, interrupt_before_return):
    factories, multi = occurrence_databases
    durable = RunRepository(factories[0])
    tasks = ScheduledTaskRepository(factories[0], run_repository=durable)
    occurrences = ScheduledTaskRunRepository(factories[0], run_repository=durable)
    completed, release = asyncio.Event(), asyncio.Event()
    run_id, task_id = "run-fast-completion", "task-fast-completion"
    now = datetime.now(UTC)
    record = None

    async def launcher(**kwargs):
        nonlocal record
        await durable.put(run_id, thread_id=kwargs["thread_id"], user_id="user-order", status="running", metadata=kwargs["metadata"])
        await durable.update_status(run_id, "success")
        record = _completion(run_id, kwargs, RunStatus.success)
        await service.handle_run_completion(record)
        completed.set()
        await release.wait()
        return {"run_id": run_id, "thread_id": kwargs["thread_id"]}

    async def unexpected_launch(**_kwargs):
        pytest.fail("completed occurrence must not launch again")

    service = _service(tasks, occurrences, launcher, multi)
    await tasks.create(
        task_id=task_id,
        user_id="user-order",
        thread_id=None,
        context_mode="fresh_thread_per_run",
        assistant_id=None,
        title="fast completion",
        prompt="test",
        schedule_type="once",
        schedule_spec={"run_at": now.isoformat()},
        timezone="UTC",
        next_run_at=now,
    )
    dispatch = asyncio.create_task(service.dispatch_task(await tasks.get(task_id, user_id="user-order"), now=now, trigger="manual"))
    recovery_durable = RunRepository(factories[1])
    restarted = _service(
        ScheduledTaskRepository(factories[1], run_repository=recovery_durable),
        ScheduledTaskRunRepository(factories[1], run_repository=recovery_durable),
        unexpected_launch,
        multi,
    )

    async def parked_poll_loop():
        await restarted._stop.wait()

    restarted._run_loop = parked_poll_loop
    try:
        await asyncio.wait_for(completed.wait(), 10)
        before_return = await _parent_projection(factories[1], task_id)
        assert before_return["status"] == "completed"
        assert before_return["run_count"] == 1
        assert before_return["last_run_id"] == run_id
        assert before_return["last_thread_id"] == record.thread_id
        if interrupt_before_return:
            dispatch.cancel()
            with suppress(asyncio.CancelledError):
                await dispatch
        else:
            release.set()
            await asyncio.wait_for(dispatch, 10)

        await restarted.start()
        await restarted.stop()
        after = await _parent_projection(factories[1], task_id)
        assert after["status"] == "completed"
        assert after["last_run_id"] == run_id
        assert after["run_count"] == 1
        assert (await occurrences.list_by_task(task_id))[0]["status"] == "success"
        await service.handle_run_completion(record)
        await restarted.start()
        await restarted.stop()
        assert await _parent_projection(factories[1], task_id) == after
    finally:
        release.set()
        if not dispatch.done():
            dispatch.cancel()
        with suppress(asyncio.CancelledError):
            await dispatch
        await restarted.stop()
