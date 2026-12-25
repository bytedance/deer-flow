from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.scheduler.service import ScheduledTaskService
from deerflow.persistence.base import Base
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.scheduled_task_runs import ScheduledTaskRunRepository
from deerflow.persistence.scheduled_task_runs.model import ScheduledTaskRunRow
from deerflow.persistence.scheduled_tasks import ScheduledTaskRepository
from deerflow.persistence.scheduled_tasks.model import ScheduledTaskRow
from deerflow.runtime import RunStatus
from deerflow.runtime.runs.manager import RunRecord
from deerflow.runtime.runs.schemas import DisconnectMode
from deerflow.scheduler.host_notes import RUN_ERROR_INTERRUPTED


@asynccontextmanager
async def _database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'completion.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[ScheduledTaskRow.__table__, ScheduledTaskRunRow.__table__, RunRow.__table__]))
        yield engine, async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _launching_occurrence(sf, *, schedule_type, suffix="completion", trigger="manual"):
    now = datetime(2026, 9, 9, 8, tzinfo=UTC)
    tasks = ScheduledTaskRepository(sf)
    occurrences = ScheduledTaskRunRepository(sf)
    task_id = f"task-{suffix}"
    occurrence_id = f"occurrence-{suffix}"
    thread_id = f"thread-{suffix}"
    spec = {"run_at": now.isoformat()} if schedule_type == "once" else {"cron": "0 9 * * *"}
    await tasks.create(
        task_id=task_id,
        user_id="user-1",
        thread_id=None,
        context_mode="fresh_thread_per_run",
        assistant_id=None,
        title="completion",
        prompt="test",
        schedule_type=schedule_type,
        schedule_spec=spec,
        timezone="UTC",
        next_run_at=now,
    )
    await occurrences.create(
        run_record_id=occurrence_id,
        task_id=task_id,
        thread_id=thread_id,
        scheduled_for=now,
        trigger=trigger,
        status="queued",
    )
    claimed = await occurrences.claim_queued_run(
        occurrence_id,
        lease_owner="launcher",
        now=now,
        lease_seconds=120,
        global_max_concurrent_runs=3,
    )
    assert claimed is not None
    await tasks.update(
        task_id,
        user_id="user-1",
        updates={"status": "running" if schedule_type == "once" else "enabled", "last_error": "previous error"},
    )
    return tasks, occurrences, now


def _service(tasks, occurrences):
    return ScheduledTaskService(
        task_repo=tasks,
        task_run_repo=occurrences,
        launch_run=lambda **_kwargs: None,
        poll_interval_seconds=5,
        lease_seconds=120,
        max_concurrent_runs=3,
    )


def _completion(status, error):
    return RunRecord(
        run_id="run-completion",
        thread_id="thread-completion",
        assistant_id=None,
        status=status,
        on_disconnect=DisconnectMode.continue_,
        metadata={"scheduled_task_id": "task-completion", "scheduled_task_run_id": "occurrence-completion"},
        user_id="user-1",
        error=error,
    )


async def _snapshot(sf, task_id="task-completion", occurrence_id="occurrence-completion"):
    async with sf() as session:
        task = await session.get(ScheduledTaskRow, task_id)
        occurrence = await session.get(ScheduledTaskRunRow, occurrence_id)
        assert task is not None and occurrence is not None
        return task.to_dict(), occurrence.to_dict()


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule_type", ["once", "cron"])
@pytest.mark.parametrize(
    ("run_status", "error", "occurrence_status", "once_status", "expected_error"),
    [
        (RunStatus.success, None, "success", "completed", None),
        (RunStatus.error, "boom", "failed", "failed", "boom"),
        (RunStatus.timeout, "time limit", "failed", "failed", "time limit"),
        (RunStatus.interrupted, None, "interrupted", "cancelled", "run was interrupted before completion"),
    ],
)
async def test_completion_before_launch_bookkeeping_is_durable_and_counted_once(tmp_path, schedule_type, run_status, error, occurrence_status, once_status, expected_error):
    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _launching_occurrence(sf, schedule_type=schedule_type)
        service = _service(tasks, occurrences)
        record = _completion(run_status, error)
        await service.handle_run_completion(record)

        task, occurrence = await _snapshot(sf)
        assert task["status"] == (once_status if schedule_type == "once" else "enabled")
        assert task["last_error"] == expected_error
        assert task["last_run_id"] == "run-completion"
        assert task["last_thread_id"] == "thread-completion"
        assert task["run_count"] == 1
        assert occurrence["status"] == occurrence_status
        assert occurrence["error"] == expected_error
        assert occurrence["run_id"] == "run-completion"
        assert occurrence["finished_at"] is not None
        assert occurrence["launch_accounted"] is True
        assert occurrence["lease_owner"] is None
        assert occurrence["lease_expires_at"] is None

        # The late launcher and a repeated delivery must not undo the terminal
        # outcome or count the same launch a second time.
        await tasks.update_after_launch(
            "task-completion",
            task_run_id="occurrence-completion",
            status="running" if schedule_type == "once" else "enabled",
            next_run_at=None if schedule_type == "once" else now + timedelta(hours=1),
            last_run_at=now,
            last_run_id="run-completion",
            last_thread_id="thread-completion",
            last_error=None,
            increment_run_count=True,
            protect_terminal=True,
        )
        task_after_launch, _ = await _snapshot(sf)
        assert task_after_launch["run_count"] == 1
        assert task_after_launch["status"] == task["status"]
        assert task_after_launch["last_error"] == expected_error
        await service.handle_run_completion(record)
        task_after_retry, _ = await _snapshot(sf)
        assert task_after_retry["run_count"] == 1
        assert task_after_retry["status"] == task["status"]
        assert task_after_retry["last_error"] == expected_error


async def _running_occurrence_with_terminal_run(
    sf,
    *,
    run_status: str,
    error: str | None = None,
    goal_objective: str | None = None,
    goal_verdict: dict | None = None,
    suffix: str = "completion",
    trigger: str = "manual",
    schedule_type: str = "cron",
):
    tasks, occurrences, now = await _launching_occurrence(sf, schedule_type=schedule_type, suffix=suffix, trigger=trigger)
    occurrence_id = f"occurrence-{suffix}"
    task_id = f"task-{suffix}"
    thread_id = f"thread-{suffix}"
    run_id = f"run-{suffix}"
    await occurrences.update_status(
        occurrence_id,
        status="running",
        run_id=run_id,
        started_at=now,
    )
    await tasks.update(
        task_id,
        user_id="user-1",
        updates={"next_run_at": now if schedule_type == "once" else now + timedelta(days=1), "goal_objective": goal_objective},
    )
    async with sf() as session:
        if goal_objective is not None:
            occurrence = await session.get(ScheduledTaskRunRow, occurrence_id)
            assert occurrence is not None
            occurrence.goal_objective = goal_objective
        session.add(
            RunRow(
                run_id=run_id,
                thread_id=thread_id,
                user_id="user-1",
                status=run_status,
                error=error,
                metadata_json={"scheduled_task_id": task_id, "scheduled_task_run_id": occurrence_id},
                goal_verdict=goal_verdict,
            )
        )
        await session.commit()
    return tasks, occurrences, now


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["manual", "scheduled"])
async def test_run_once_finalizes_running_occurrence_from_terminal_run(tmp_path, trigger):
    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _running_occurrence_with_terminal_run(sf, run_status="success", trigger=trigger)
        service = _service(tasks, occurrences)

        await service.run_once(now=now)

        task, occurrence = await _snapshot(sf)
        assert occurrence["status"] == "success"
        assert task["status"] == "enabled"
        assert task["run_count"] == 1
        assert await tasks.reconcile_terminal_runs(now=now) == 0
        assert await _snapshot(sf) == (task, occurrence)


@pytest.mark.asyncio
async def test_reconcile_terminal_runs_isolates_a_poisoned_candidate(tmp_path, caplog):
    import logging

    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _running_occurrence_with_terminal_run(sf, run_status="success", suffix="aaa-poisoned", trigger="scheduled")
        await _running_occurrence_with_terminal_run(sf, run_status="success", suffix="zzz-healthy", trigger="scheduled")
        service = _service(tasks, occurrences)
        original = tasks._finalization_observer

        async def poisoned_observer(session, task, occurrence, *, events):
            if task is not None and task.id == "task-aaa-poisoned":
                raise RuntimeError("poisoned finalization observer")
            if original is not None:
                await original(session, task, occurrence, events=events)

        tasks.set_finalization_observer(poisoned_observer)

        with caplog.at_level(logging.ERROR):
            await service.run_once(now=now)

        healthy_task, healthy_occurrence = await _snapshot(sf, "task-zzz-healthy", "occurrence-zzz-healthy")
        poisoned_task, poisoned_occurrence = await _snapshot(sf, "task-aaa-poisoned", "occurrence-aaa-poisoned")
        assert healthy_occurrence["status"] == "success"
        assert healthy_task["status"] == "enabled"
        assert poisoned_occurrence["status"] == "running"
        assert poisoned_task["status"] == "enabled"
        assert "Failed to reconcile scheduled occurrence occurrence-aaa-poisoned" in caplog.text


@pytest.mark.asyncio
async def test_run_once_projects_once_task_from_terminal_run(tmp_path):
    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _running_occurrence_with_terminal_run(sf, run_status="success", schedule_type="once", trigger="scheduled")
        service = _service(tasks, occurrences)

        await service.run_once(now=now)

        task, occurrence = await _snapshot(sf)
        assert occurrence["status"] == "success"
        assert task["status"] == "completed"


@pytest.mark.asyncio
async def test_run_once_uses_terminal_run_goal_verdict(tmp_path):
    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _running_occurrence_with_terminal_run(
            sf,
            run_status="success",
            goal_objective="ship it",
            goal_verdict={"satisfied": False, "stand_down_reason": "not_met"},
        )
        service = _service(tasks, occurrences)

        await service.run_once(now=now)

        task, occurrence = await _snapshot(sf)
        assert occurrence["status"] == "unmet"
        assert occurrence["error"] == "not_met"
        assert task["last_error"] == "not_met"


@pytest.mark.asyncio
async def test_run_once_leaves_running_occurrence_with_live_run_alone(tmp_path):
    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _running_occurrence_with_terminal_run(sf, run_status="running")
        service = _service(tasks, occurrences)

        await service.run_once(now=now)

        task, occurrence = await _snapshot(sf)
        assert occurrence["status"] == "running"
        assert task["status"] == "enabled"
        assert task["run_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_status", "error", "occurrence_status", "expected_error"),
    [
        ("error", "boom", "failed", "boom"),
        ("timeout", "time limit", "failed", "time limit"),
        ("interrupted", None, "interrupted", RUN_ERROR_INTERRUPTED),
    ],
)
async def test_run_once_finalizes_terminal_run_outcomes(tmp_path, run_status, error, occurrence_status, expected_error):
    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _running_occurrence_with_terminal_run(sf, run_status=run_status, error=error)
        service = _service(tasks, occurrences)

        await service.run_once(now=now)

        task, occurrence = await _snapshot(sf)
        assert occurrence["status"] == occurrence_status
        assert task["status"] == "enabled"
        assert task["last_error"] == expected_error


@pytest.mark.asyncio
async def test_completion_commit_failure_rolls_back_outcome_and_accounting(tmp_path):
    async with _database(tmp_path) as (engine, sf):
        tasks, occurrences, _now = await _launching_occurrence(sf, schedule_type="once")
        before = await _snapshot(sf)

        class FailingCommitSession(AsyncSession):
            async def commit(self):
                await self.flush()
                raise RuntimeError("completion commit failed")

        failing_sf = async_sessionmaker(engine, class_=FailingCommitSession, expire_on_commit=False)
        failing_service = _service(ScheduledTaskRepository(failing_sf), occurrences)
        record = _completion(RunStatus.success, None)
        with pytest.raises(RuntimeError, match="completion commit failed"):
            await failing_service.handle_run_completion(record)

        # In particular, failure cannot leave a terminal child that active-run
        # recovery would skip while the parent count still lacks this launch.
        assert await _snapshot(sf) == before
        service = _service(tasks, occurrences)
        await service.handle_run_completion(record)
        await service.handle_run_completion(record)
        task, occurrence = await _snapshot(sf)
        assert task["status"] == "completed"
        assert task["run_count"] == 1
        assert occurrence["status"] == "success"
        assert occurrence["launch_accounted"] is True


async def _launching_occurrence_with_terminal_run(
    sf,
    occurrences,
    *,
    suffix: str,
    metadata=None,
    goal_verdict=None,
    goal_objective=None,
):
    """Point an already-claimed occurrence at a durable terminal run."""
    run_id = f"run-{suffix}"
    occurrence_id = f"occurrence-{suffix}"
    await occurrences.update_status(occurrence_id, status="launching", run_id=run_id)
    if metadata is None:
        metadata = {"scheduled_task_id": f"task-{suffix}", "scheduled_task_run_id": occurrence_id}
    async with sf() as session:
        occurrence = await session.get(ScheduledTaskRunRow, occurrence_id)
        assert occurrence is not None
        # The claim above starts its lease on the database clock; expire it so
        # the recovery passes see the row as an abandoned launch.
        occurrence.lease_expires_at = datetime(2000, 1, 1, tzinfo=UTC)
        if goal_objective is not None:
            occurrence.goal_objective = goal_objective
        session.add(
            RunRow(
                run_id=run_id,
                thread_id=f"thread-{suffix}",
                user_id="user-1",
                status="success",
                metadata_json=metadata,
                goal_verdict=goal_verdict,
            )
        )
        await session.commit()


async def _occurrence_status(sf, occurrence_id: str) -> str:
    async with sf() as session:
        occurrence = await session.get(ScheduledTaskRunRow, occurrence_id)
        assert occurrence is not None
        return occurrence.status


@pytest.mark.asyncio
async def test_recover_expired_launch_claims_isolates_a_poisoned_occurrence(tmp_path, caplog):
    import logging

    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _launching_occurrence(sf, schedule_type="cron", suffix="aaa-poisoned")
        await _launching_occurrence(sf, schedule_type="cron", suffix="zzz-healthy")
        await _launching_occurrence_with_terminal_run(sf, occurrences, suffix="aaa-poisoned")
        await _launching_occurrence_with_terminal_run(sf, occurrences, suffix="zzz-healthy")

        async def poisoned_observer(session, task, occurrence, *, events):
            if task is not None and task.id == "task-aaa-poisoned":
                raise RuntimeError("poisoned finalization observer")

        occurrences.set_finalization_observer(poisoned_observer)

        with caplog.at_level(logging.ERROR):
            recovered = await occurrences.recover_expired_launch_claims(error="recovery", now=now)

        assert recovered == 1
        assert await _occurrence_status(sf, "occurrence-zzz-healthy") == "success"
        assert await _occurrence_status(sf, "occurrence-aaa-poisoned") == "launching"
        assert "Failed to recover expired scheduled launch occurrence-aaa-poisoned" in caplog.text


@pytest.mark.asyncio
async def test_recover_expired_launch_claims_tolerates_stored_json_shapes(tmp_path):
    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _launching_occurrence(sf, schedule_type="cron", suffix="metadata")
        await _launching_occurrence_with_terminal_run(sf, occurrences, suffix="metadata", metadata=[{"scheduled_task_run_id": "metadata"}])
        assert await occurrences.recover_expired_launch_claims(error="recovery", now=now) == 1
        assert await _occurrence_status(sf, "occurrence-metadata") == "success"

        await _launching_occurrence(sf, schedule_type="cron", suffix="verdict")
        await _launching_occurrence_with_terminal_run(sf, occurrences, suffix="verdict", goal_objective="ship it", goal_verdict=["not", "an", "object"])
        assert await occurrences.recover_expired_launch_claims(error="recovery", now=now) == 1
        assert await _occurrence_status(sf, "occurrence-verdict") == "unmet"


@pytest.mark.asyncio
async def test_mark_stale_active_runs_isolates_a_poisoned_occurrence(tmp_path, caplog):
    import logging

    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _running_occurrence_with_terminal_run(sf, run_status="success", suffix="aaa-poisoned")
        await _running_occurrence_with_terminal_run(sf, run_status="success", suffix="zzz-healthy")

        async def poisoned_observer(session, task, occurrence, *, events):
            if task is not None and task.id == "task-aaa-poisoned":
                raise RuntimeError("poisoned finalization observer")

        occurrences.set_finalization_observer(poisoned_observer)

        with caplog.at_level(logging.ERROR):
            recovered = await occurrences.mark_stale_active_runs(error="restart")

        assert recovered == 1
        assert await _occurrence_status(sf, "occurrence-zzz-healthy") == "success"
        assert await _occurrence_status(sf, "occurrence-aaa-poisoned") == "running"
        assert "Failed to reconcile stale scheduled occurrence occurrence-aaa-poisoned at startup" in caplog.text


@pytest.mark.asyncio
async def test_reconcile_active_runs_isolates_a_poisoned_occurrence(tmp_path, caplog):
    import logging

    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _running_occurrence_with_terminal_run(sf, run_status="success", suffix="aaa-poisoned")
        await _running_occurrence_with_terminal_run(sf, run_status="success", suffix="zzz-healthy")

        async def poisoned_observer(session, task, occurrence, *, events):
            if task is not None and task.id == "task-aaa-poisoned":
                raise RuntimeError("poisoned finalization observer")

        occurrences.set_finalization_observer(poisoned_observer)

        with caplog.at_level(logging.ERROR):
            stale = await occurrences.reconcile_active_runs(error="reconcile", now=now, lease_grace_seconds=10)

        assert stale == 1
        assert await _occurrence_status(sf, "occurrence-zzz-healthy") == "success"
        assert await _occurrence_status(sf, "occurrence-aaa-poisoned") == "running"
        assert "Failed to reconcile scheduled occurrence occurrence-aaa-poisoned" in caplog.text


async def _running_occurrence_without_durable_run(sf, *, suffix: str):
    """An occurrence the dead runtime left ``running`` with no durable run."""
    tasks, occurrences, now = await _launching_occurrence(sf, schedule_type="cron", suffix=suffix)
    await occurrences.update_status(f"occurrence-{suffix}", status="running", run_id=f"run-{suffix}", started_at=now)
    return tasks, occurrences, now


@pytest.mark.asyncio
async def test_single_instance_start_retries_a_failed_occurrence_on_the_next_poll(tmp_path, caplog, monkeypatch):
    """Startup containment must not strand a running occurrence with no durable run.

    No later single-instance poll revisits that row: the terminal-run pass needs
    a durable run and admission rejects a running parent. The service keeps the
    failed identity and retries it, so the occurrence stops consuming a slot.
    """
    import logging

    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _running_occurrence_without_durable_run(sf, suffix="startup-retry")
        original = occurrences._finalize_recovered

        async def poisoned(session, task, row, candidate, *, error, now):
            if task is not None and task.id == "task-startup-retry":
                raise RuntimeError("poisoned recovery")
            return await original(session, task, row, candidate, error=error, now=now)

        monkeypatch.setattr(occurrences, "_finalize_recovered", poisoned)
        service = _service(tasks, occurrences)

        async def parked_run_loop():
            await service._stop.wait()

        service._run_loop = parked_run_loop
        try:
            with caplog.at_level(logging.ERROR):
                await service.start()
            assert await _occurrence_status(sf, "occurrence-startup-retry") == "running"
            assert await occurrences.count_active_runs() == 1

            monkeypatch.setattr(occurrences, "_finalize_recovered", original)
            await service.run_once(now=now)
        finally:
            await service.stop()

        assert await _occurrence_status(sf, "occurrence-startup-retry") == "interrupted"
        assert await occurrences.count_active_runs() == 0


@pytest.mark.asyncio
async def test_mark_stale_active_runs_retains_failed_occurrences_for_retry(tmp_path, caplog):
    import logging

    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _running_occurrence_with_terminal_run(sf, run_status="success", suffix="retry")

        async def poisoned_observer(session, task, occurrence, *, events):
            if task is not None and task.id == "task-retry":
                raise RuntimeError("poisoned finalization observer")

        occurrences.set_finalization_observer(poisoned_observer)
        with caplog.at_level(logging.ERROR):
            assert await occurrences.mark_stale_active_runs(error="restart") == 0
        assert await _occurrence_status(sf, "occurrence-retry") == "running"

        occurrences.set_finalization_observer(None)
        assert await occurrences.retry_pending_startup_recovery(error="restart", now=now) == 1
        assert await _occurrence_status(sf, "occurrence-retry") == "success"
        # A repaired occurrence is no longer retried.
        assert await occurrences.retry_pending_startup_recovery(error="restart", now=now) == 0


@pytest.mark.asyncio
async def test_recover_expired_launch_claims_prefers_exact_occurrence_over_stale_parent_hint(tmp_path):
    """A previous occurrence's run must not finalize the current occurrence.

    The parent can still carry the previous ``last_run_id`` while the new
    occurrence's durable run is committed but not yet recorded on the row. A
    damaged (non-object) metadata value on the old run must not make it look
    unlinked and win over the exact occurrence match.
    """
    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _launching_occurrence(sf, schedule_type="cron", suffix="precedence")
        async with sf() as session:
            session.add(
                RunRow(
                    run_id="run-previous",
                    thread_id="thread-previous",
                    user_id="user-1",
                    status="success",
                    metadata_json=[{"scheduled_task_run_id": "occurrence-previous"}],
                )
            )
            task = await session.get(ScheduledTaskRow, "task-precedence")
            assert task is not None
            task.last_run_id = "run-previous"
            session.add(
                RunRow(
                    run_id="run-current",
                    thread_id="thread-precedence",
                    user_id="user-1",
                    status="running",
                    metadata_json={"scheduled_task_id": "task-precedence", "scheduled_task_run_id": "occurrence-precedence"},
                )
            )
            occurrence = await session.get(ScheduledTaskRunRow, "occurrence-precedence")
            assert occurrence is not None
            # The claim set a live lease; expire it so recovery selects the row.
            occurrence.lease_expires_at = datetime(2000, 1, 1, tzinfo=UTC)
            await session.commit()

        assert await occurrences.recover_expired_launch_claims(error="recovery", now=now) == 1

        async with sf() as session:
            occurrence = await session.get(ScheduledTaskRunRow, "occurrence-precedence")
            assert occurrence is not None
            assert occurrence.status == "running"
            assert occurrence.run_id == "run-current"


@pytest.mark.asyncio
async def test_recover_expired_launch_claims_leaves_an_unverifiable_launch_queued(tmp_path):
    """An old parent hint must not finalize a launch whose run was never created.

    The parent can still carry the previous occurrence's run while the current
    occurrence has no durable run of its own. With no exact occurrence link,
    the hint cannot prove the run belongs here: recovery returns the launch to
    the queue instead of copying the previous success onto it.
    """
    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _launching_occurrence(sf, schedule_type="cron", suffix="unverified")
        async with sf() as session:
            session.add(
                RunRow(
                    run_id="run-previous",
                    thread_id="thread-previous",
                    user_id="user-1",
                    status="success",
                    metadata_json=[{"scheduled_task_run_id": "occurrence-previous"}],
                )
            )
            task = await session.get(ScheduledTaskRow, "task-unverified")
            assert task is not None
            task.last_run_id = "run-previous"
            occurrence = await session.get(ScheduledTaskRunRow, "occurrence-unverified")
            assert occurrence is not None
            occurrence.lease_expires_at = datetime(2000, 1, 1, tzinfo=UTC)
            await session.commit()

        assert await occurrences.recover_expired_launch_claims(error="recovery", now=now) == 1

        async with sf() as session:
            occurrence = await session.get(ScheduledTaskRunRow, "occurrence-unverified")
            assert occurrence is not None
            assert occurrence.status == "queued"
            assert occurrence.run_id is None


@pytest.mark.asyncio
async def test_startup_retry_skips_an_occurrence_reclaimed_for_a_new_attempt(tmp_path, caplog, monkeypatch):
    """A retained startup identity must not touch a later launch attempt.

    If the first poll retry also fails, the queue can reclaim the expired
    launch and start the occurrence again. The retry then carries the old
    attempt generation and must skip the row under the lock instead of
    finalizing the live run and releasing its slot.
    """
    import logging

    async with _database(tmp_path) as (_engine, sf):
        tasks, occurrences, now = await _launching_occurrence(sf, schedule_type="cron", suffix="attempt-fence")
        occurrence_id = "occurrence-attempt-fence"
        async with sf() as session:
            row = await session.get(ScheduledTaskRunRow, occurrence_id)
            assert row is not None
            row.lease_expires_at = datetime(2000, 1, 1, tzinfo=UTC)
            await session.commit()

        original = occurrences._find_underlying_run
        calls = 0

        async def failing(session, row, task):
            nonlocal calls
            if row.id == occurrence_id and calls == 0:
                calls += 1
                raise RuntimeError("simulated read failure")
            return await original(session, row, task)

        monkeypatch.setattr(occurrences, "_find_underlying_run", failing)
        with caplog.at_level(logging.ERROR):
            assert await occurrences.mark_stale_active_runs(error="restart") == 0

        # The queue reclaims the expired launch and starts a new attempt.
        assert await occurrences.recover_expired_launch_claims(error="recovery", now=now) == 1
        claimed = await occurrences.claim_queued_run(occurrence_id, lease_owner="new-launcher", now=now, lease_seconds=120, global_max_concurrent_runs=3)
        assert claimed is not None
        await occurrences.update_status(occurrence_id, status="running", run_id="run-new", started_at=now)
        async with sf() as session:
            session.add(
                RunRow(
                    run_id="run-new",
                    thread_id="thread-attempt-fence",
                    user_id="user-1",
                    status="running",
                    metadata_json={"scheduled_task_id": "task-attempt-fence", "scheduled_task_run_id": occurrence_id},
                )
            )
            await session.commit()

        # The retained identity belongs to the dead attempt: skip, do not finalize.
        assert await occurrences.retry_pending_startup_recovery(error="restart", now=now) == 0
        assert calls == 1, "the fenced retry must not even look up the new attempt"
        async with sf() as session:
            row = await session.get(ScheduledTaskRunRow, occurrence_id)
            assert row is not None
            assert row.status == "running"
            assert row.run_id == "run-new"
