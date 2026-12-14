"""Shutdown lifecycle and claimed-batch lease release guarantees for ScheduledTaskService."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from app.scheduler.service import ScheduledTaskService
from deerflow.config.database_config import DatabaseConfig
from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
from deerflow.persistence.scheduled_task_runs import ScheduledTaskRunRepository
from deerflow.persistence.scheduled_tasks import ScheduledTaskRepository

pytestmark = pytest.mark.asyncio

DUE = datetime(2026, 1, 1, tzinfo=UTC)


def _make_service(
    task_repo,
    run_repo,
    launched: list[dict],
    *,
    launch_fn=None,
    multi_instance: bool = False,
    poll_interval_seconds: int = 60,
    lease_seconds: int = 300,
    max_concurrent_runs: int = 10,
) -> ScheduledTaskService:
    async def default_launch(**kwargs):
        launched.append(kwargs)
        return {"run_id": f"run-{len(launched)}", "thread_id": kwargs["thread_id"]}

    return ScheduledTaskService(
        task_repo=task_repo,
        task_run_repo=run_repo,
        launch_run=launch_fn or default_launch,
        poll_interval_seconds=poll_interval_seconds,
        lease_seconds=lease_seconds,
        max_concurrent_runs=max_concurrent_runs,
        multi_instance=multi_instance,
        own_stop_available=False,
    )


async def _seed_task(task_repo: ScheduledTaskRepository, task_id: str) -> None:
    await task_repo.create(
        task_id=task_id,
        user_id="user-1",
        thread_id=None,
        context_mode="fresh_thread_per_run",
        assistant_id="lead_agent",
        title=task_id,
        prompt="do the thing",
        schedule_type="cron",
        schedule_spec={"cron": "*/5 * * * *"},
        timezone="UTC",
        next_run_at=DUE,
    )


@pytest.mark.parametrize("multi_instance", [False, True], ids=["single-instance", "multi-instance"])
async def test_stop_during_start_recovery_fences_poller_startup(tmp_path, monkeypatch, multi_instance):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        task_repo = ScheduledTaskRepository(sf)
        run_repo = ScheduledTaskRunRepository(sf)
        launched: list[dict] = []
        service = _make_service(task_repo, run_repo, launched, multi_instance=multi_instance)

        entered_recovery = asyncio.Event()
        release_recovery = asyncio.Event()

        if multi_instance:
            orig = run_repo.reconcile_active_runs

            async def gated_recovery(*args, **kwargs):
                entered_recovery.set()
                await release_recovery.wait()
                return await orig(*args, **kwargs)

            monkeypatch.setattr(run_repo, "reconcile_active_runs", gated_recovery)
        else:
            orig = run_repo.mark_stale_active_runs

            async def gated_recovery(*args, **kwargs):
                entered_recovery.set()
                await release_recovery.wait()
                return await orig(*args, **kwargs)

            monkeypatch.setattr(run_repo, "mark_stale_active_runs", gated_recovery)

        start_task = asyncio.create_task(service.start())
        await asyncio.wait_for(entered_recovery.wait(), timeout=5.0)

        await service.stop()
        release_recovery.set()
        await asyncio.wait_for(start_task, timeout=5.0)

        assert not service.is_running
        assert service._task is None
        assert service._stop.is_set()

        # A subsequent start() after stop() completed must still work cleanly.
        await service.start()
        try:
            assert service.is_running
            assert service._task is not None
        finally:
            await service.stop()
        assert not service.is_running
        assert service._task is None
    finally:
        await close_engine()


async def test_timed_out_stop_clears_finished_poller_and_allows_restart(tmp_path):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        task_repo = ScheduledTaskRepository(sf)
        run_repo = ScheduledTaskRunRepository(sf)
        await _seed_task(task_repo, "task-hang")

        entered_launch = asyncio.Event()
        release_launch = asyncio.Event()
        launched: list[dict] = []

        async def blocking_launch(**kwargs):
            launched.append(kwargs)
            entered_launch.set()
            try:
                await release_launch.wait()
            except asyncio.CancelledError:
                # Simulate bounded unwinding before cancellation completes.
                await asyncio.sleep(0.02)
                raise
            return {"run_id": f"run-{len(launched)}", "thread_id": kwargs["thread_id"]}

        service = _make_service(task_repo, run_repo, launched, launch_fn=blocking_launch)
        await service.start()
        try:
            await asyncio.wait_for(entered_launch.wait(), timeout=5.0)
            old_poller = service._task
            assert old_poller is not None

            with pytest.raises(TimeoutError):
                await asyncio.wait_for(service.stop(), timeout=0.02)

            # Wait for the cancelled poller task to finish unwinding.
            await asyncio.wait_for(asyncio.wait({old_poller}), timeout=5.0)
            assert old_poller.done()
            assert service._task is None
            assert not service.is_running

            # Restarting the service after the unwinding poller finished must work.
            await service.start()
            assert service.is_running
            assert service._task is not None
            assert service._task is not old_poller
        finally:
            release_launch.set()
            await service.stop()
    finally:
        await close_engine()


async def test_stop_after_claim_due_tasks_skips_dispatch_and_releases_leases_for_peer(tmp_path, monkeypatch):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        task_repo = ScheduledTaskRepository(sf)
        run_repo = ScheduledTaskRunRepository(sf)
        await _seed_task(task_repo, "task-a")
        await _seed_task(task_repo, "task-b")

        launched_a: list[dict] = []
        service_a = _make_service(task_repo, run_repo, launched_a, lease_seconds=300)
        stop_scheduled = asyncio.Event()
        stop_task_holder: list[asyncio.Task] = []

        orig_claim = task_repo.claim_due_tasks

        async def claim_then_stop(*args, **kwargs):
            rows = await orig_claim(*args, **kwargs)
            if rows and not stop_task_holder:
                stop_task_holder.append(asyncio.create_task(service_a.stop()))
                stop_scheduled.set()
                await asyncio.sleep(0)
            return rows

        monkeypatch.setattr(task_repo, "claim_due_tasks", claim_then_stop)

        await service_a.start()
        await asyncio.wait_for(stop_scheduled.wait(), timeout=5.0)
        await asyncio.wait_for(stop_task_holder[0], timeout=5.0)

        # Neither claimed task may be dispatched once shutdown begins.
        assert launched_a == []
        for task_id in ("task-a", "task-b"):
            row = await task_repo.get_internal(task_id)
            assert row is not None
            assert row["status"] == "enabled"
            assert row["lease_owner"] is None
            assert row["lease_expires_at"] is None

        # A peer instance can claim and dispatch both tasks immediately.
        launched_b: list[dict] = []
        service_b = _make_service(task_repo, run_repo, launched_b, lease_seconds=300)
        await service_b.run_once(now=datetime.now(UTC))
        assert {item["metadata"]["scheduled_task_id"] for item in launched_b} == {"task-a", "task-b"}
    finally:
        await close_engine()


async def test_stop_mid_claimed_batch_releases_remaining_task_leases_for_peer(tmp_path):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        task_repo = ScheduledTaskRepository(sf)
        run_repo = ScheduledTaskRunRepository(sf)
        await _seed_task(task_repo, "task-1")
        await _seed_task(task_repo, "task-2")
        await _seed_task(task_repo, "task-3")

        launched_a: list[dict] = []
        stop_scheduled = asyncio.Event()
        stop_task_holder: list[asyncio.Task] = []

        async def stop_during_first_launch(**kwargs):
            launched_a.append(kwargs)
            if len(launched_a) == 1:
                stop_task_holder.append(asyncio.create_task(service_a.stop()))
                stop_scheduled.set()
                await asyncio.sleep(0)
            return {"run_id": f"run-a-{len(launched_a)}", "thread_id": kwargs["thread_id"]}

        service_a = _make_service(task_repo, run_repo, launched_a, launch_fn=stop_during_first_launch, lease_seconds=300)
        await service_a.start()
        await asyncio.wait_for(stop_scheduled.wait(), timeout=5.0)
        await asyncio.wait_for(stop_task_holder[0], timeout=5.0)

        # Only task-1 ran; task-2 and task-3 were not launched and released their leases.
        assert [item["metadata"]["scheduled_task_id"] for item in launched_a] == ["task-1"]
        for task_id in ("task-2", "task-3"):
            row = await task_repo.get_internal(task_id)
            assert row is not None
            assert row["status"] == "enabled"
            assert row["lease_owner"] is None
            assert row["lease_expires_at"] is None

        # Peer claims and launches the remaining two tasks immediately.
        launched_b: list[dict] = []
        service_b = _make_service(task_repo, run_repo, launched_b, lease_seconds=300)
        await service_b.run_once(now=datetime.now(UTC))
        assert {item["metadata"]["scheduled_task_id"] for item in launched_b} == {"task-2", "task-3"}
    finally:
        await close_engine()


async def test_cancelled_poller_mid_dispatch_releases_unstarted_leases_without_clobbering_queued_task(tmp_path):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        task_repo = ScheduledTaskRepository(sf)
        run_repo = ScheduledTaskRunRepository(sf)
        await _seed_task(task_repo, "task-1")
        await _seed_task(task_repo, "task-2")
        await _seed_task(task_repo, "task-3")

        entered_launch = asyncio.Event()
        never_finish = asyncio.Event()
        launched_a: list[dict] = []

        async def blocking_launch(**kwargs):
            launched_a.append(kwargs)
            entered_launch.set()
            await never_finish.wait()
            return {"run_id": "run-never", "thread_id": kwargs["thread_id"]}

        service_a = _make_service(task_repo, run_repo, launched_a, launch_fn=blocking_launch, lease_seconds=300)
        await service_a.start()
        try:
            await asyncio.wait_for(entered_launch.wait(), timeout=5.0)
            poller = service_a._task
            assert poller is not None

            with pytest.raises(TimeoutError):
                await asyncio.wait_for(service_a.stop(), timeout=0.02)

            await asyncio.wait_for(asyncio.wait({poller}), timeout=5.0)
            assert poller.done()
        finally:
            never_finish.set()
            await service_a.stop()

        # task-1 already created an active occurrence (must remain tracked, not clobbered).
        active_task_1 = await run_repo.get_active_run("task-1")
        assert active_task_1 is not None

        # task-2 and task-3 were never started and must immediately have their leases released.
        for task_id in ("task-2", "task-3"):
            row = await task_repo.get_internal(task_id)
            assert row is not None
            assert row["status"] == "enabled"
            assert row["lease_owner"] is None
            assert row["lease_expires_at"] is None

        launched_b: list[dict] = []
        service_b = _make_service(task_repo, run_repo, launched_b, lease_seconds=300)
        await service_b.run_once(now=datetime.now(UTC))
        assert {item["metadata"]["scheduled_task_id"] for item in launched_b} == {"task-2", "task-3"}
    finally:
        await close_engine()
