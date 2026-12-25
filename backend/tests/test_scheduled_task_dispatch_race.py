"""Concurrency regression tests for the scheduled-task dispatch TOCTOU.

``ScheduledTaskService.dispatch_task`` guards the "at most one non-terminal
occurrence per task" invariant with a non-atomic active-row lookup followed by
a separate ``create(status="queued")``
insert. Two concurrent dispatches (double-click, client retry, or a manual
trigger racing the poller) can both pass the check and both launch. The fix
makes the database the atomic arbiter via the partial unique index
``uq_scheduled_task_run_active`` (``task_id WHERE status IN
('queued','launching','running')``); the losing insert is translated to the
typed ``ActiveScheduledRunConflict``.

These tests drive the REAL ``ScheduledTaskRunRepository`` + ``ScheduledTaskService``
against a real file-backed ``sqlite+aiosqlite`` DB (so the index is actually
enforced), with a fake ``launch_run`` that only records launches.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import update

from app.scheduler.service import ScheduledTaskService
from deerflow.config.database_config import DatabaseConfig
from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
from deerflow.persistence.scheduled_task_runs import ActiveScheduledRunConflict, ScheduledTaskRunRepository
from deerflow.persistence.scheduled_task_runs.model import ScheduledTaskRunRow
from deerflow.persistence.scheduled_tasks import ScheduledTaskRepository
from deerflow.persistence.scheduled_tasks.model import ScheduledTaskRow

pytestmark = pytest.mark.asyncio

_ACTIVE_STATUSES = {"queued", "launching", "running"}


class _BarrierRunRepo(ScheduledTaskRunRepository):
    """Real repository that only releases both dispatchers past
    ``get_active_run`` once both have read it, so their ``create()`` calls
    genuinely race for the task's single active slot — a deterministic
    reproduction of the check-then-insert TOCTOU."""

    def __init__(self, session_factory, barrier: asyncio.Barrier | None) -> None:
        super().__init__(session_factory)
        self._barrier = barrier
        self._barrier_reads = 0

    async def get_active_run(self, task_id: str):
        result = await super().get_active_run(task_id)
        self._barrier_reads += 1
        if self._barrier is not None and self._barrier_reads <= 2:
            await self._barrier.wait()
        return result


def _make_service(task_repo, run_repo, launched: list) -> ScheduledTaskService:
    async def fake_launch(**kwargs):
        # Yield so a truly-concurrent sibling can interleave, then record.
        await asyncio.sleep(0)
        launched.append(kwargs)
        return {"run_id": f"run-{len(launched)}", "thread_id": kwargs["thread_id"]}

    return ScheduledTaskService(
        task_repo=task_repo,
        task_run_repo=run_repo,
        launch_run=fake_launch,
        poll_interval_seconds=5,
        lease_seconds=120,
        max_concurrent_runs=10,
    )


class _PausingTaskRepo(ScheduledTaskRepository):
    """Real repository that parks the first task-row lock it takes.

    The pause transaction stops after acquiring the row (holding SQLite's
    writer) and before committing, so a dispatch release genuinely runs while
    a pause is in flight — the window in which the release used to read a
    stale ``lease_owner`` and write the task back to ``enabled``.
    """

    def __init__(self, session_factory, *, holding: asyncio.Event, resume: asyncio.Event) -> None:
        super().__init__(session_factory)
        self._holding = holding
        self._resume = resume
        self._parked = False

    async def _lock_task(self, session, task_id):  # type: ignore[override]
        row = await ScheduledTaskRepository._lock_task(session, task_id)
        if not self._parked:
            self._parked = True
            self._holding.set()
            await self._resume.wait()
        return row


async def _seed_task(task_repo: ScheduledTaskRepository, task_id: str, *, next_run_at: datetime | None = None) -> dict:
    # fresh_thread_per_run: every dispatch gets a NEW thread_id, so #4003's
    # per-thread uq_runs_thread_active can never fire for two dispatches of the
    # same task — this is precisely the gap the per-task index closes.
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
        next_run_at=next_run_at,
    )
    task = await task_repo.get(task_id, user_id="user-1")
    assert task is not None
    assert task["overlap_policy"] == "enqueue"
    return task


async def _active_run_count(run_repo: ScheduledTaskRunRepository, task_id: str) -> int:
    rows = await run_repo.list_by_task(task_id, limit=100)
    return sum(1 for row in rows if row["status"] in _ACTIVE_STATUSES)


async def test_two_concurrent_manual_dispatches_launch_exactly_once(tmp_path):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        assert sf is not None
        task_repo = ScheduledTaskRepository(sf)
        run_repo = _BarrierRunRepo(sf, asyncio.Barrier(2))
        launched: list = []
        service = _make_service(task_repo, run_repo, launched)
        task = await _seed_task(task_repo, "task-race-manual")
        now = datetime.now(UTC)

        results = await asyncio.gather(
            service.dispatch_task(dict(task), now=now, trigger="manual"),
            service.dispatch_task(dict(task), now=now, trigger="manual"),
        )

        outcomes = sorted(result["outcome"] for result in results)
        # Exactly one wins the occurrence slot; the loser either observes the
        # queued row and coalesces into it or sees execution already starting.
        assert outcomes.count("launched") == 1, outcomes
        assert set(outcomes) <= {"launched", "queued", "conflict"}, outcomes
        assert len(launched) == 1, launched
        assert await _active_run_count(run_repo, "task-race-manual") == 1
        assert len({r["task_run_id"] for r in results if r["task_run_id"] is not None}) == 1
    finally:
        await close_engine()


async def test_scheduled_and_manual_dispatch_launch_exactly_once(tmp_path):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        assert sf is not None
        task_repo = ScheduledTaskRepository(sf)
        run_repo = _BarrierRunRepo(sf, asyncio.Barrier(2))
        launched: list = []
        service = _make_service(task_repo, run_repo, launched)
        task = await _seed_task(task_repo, "task-race-mixed")
        now = datetime.now(UTC)

        results = await asyncio.gather(
            service.dispatch_task(dict(task), now=now, trigger="scheduled"),
            service.dispatch_task(dict(task), now=now, trigger="manual"),
        )

        outcomes = sorted(result["outcome"] for result in results)
        # Whichever won launched; the loser coalesces or sees execution begin.
        assert outcomes.count("launched") == 1, outcomes
        assert set(outcomes) <= {"launched", "queued", "conflict"}, outcomes
        assert len(launched) == 1, launched
        assert await _active_run_count(run_repo, "task-race-mixed") == 1
    finally:
        await close_engine()


async def test_natural_timing_concurrent_dispatch_launches_exactly_once(tmp_path):
    # No barrier: exercise the fix under the same natural interleaving that
    # reproduced the bug (5/5 both-launch on main). The fix must hold whether
    # the second dispatch is caught by the has_active_runs fast path or by the
    # index-violation path.
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        assert sf is not None
        task_repo = ScheduledTaskRepository(sf)
        run_repo = ScheduledTaskRunRepository(sf)
        for i in range(5):
            launched: list = []
            service = _make_service(task_repo, run_repo, launched)
            task_id = f"task-natural-{i}"
            task = await _seed_task(task_repo, task_id)
            now = datetime.now(UTC)

            results = await asyncio.gather(
                service.dispatch_task(dict(task), now=now, trigger="manual"),
                service.dispatch_task(dict(task), now=now, trigger="manual"),
            )

            outcomes = sorted(result["outcome"] for result in results)
            assert outcomes.count("launched") == 1, (i, outcomes)
            assert len(launched) == 1, (i, launched)
            assert await _active_run_count(run_repo, task_id) == 1, i
    finally:
        await close_engine()


async def test_partial_unique_index_enforces_one_active_run_per_task(tmp_path):
    # Focused repository-level test of the index semantics + the typed conflict.
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        assert sf is not None
        run_repo = ScheduledTaskRunRepository(sf)
        now = datetime(2026, 7, 2, 1, 0, tzinfo=UTC)

        await run_repo.create(run_record_id="r1", task_id="t1", thread_id="th1", scheduled_for=now, trigger="scheduled", status="queued")

        # queued -> running is a same-row UPDATE: keeps the one active slot, no
        # violation (this is the normal launch transition).
        await run_repo.update_status("r1", status="running", run_id="run-1", started_at=now)
        assert await run_repo.has_active_runs("t1") is True

        # A second active insert for the same task is a domain conflict.
        with pytest.raises(ActiveScheduledRunConflict):
            await run_repo.create(run_record_id="r2", task_id="t1", thread_id="th2", scheduled_for=now, trigger="manual", status="queued")

        # Terminal-status rows for the same task are outside the index predicate.
        await run_repo.create(run_record_id="r3", task_id="t1", thread_id="th3", scheduled_for=now, trigger="scheduled", status="skipped")

        # A different task's active row is independent.
        await run_repo.create(run_record_id="r4", task_id="t2", thread_id="th4", scheduled_for=now, trigger="scheduled", status="queued")

        # Finishing the active run frees the slot; a fresh active row is allowed.
        await run_repo.update_status("r1", status="success", run_id="run-1", finished_at=now)
        assert await run_repo.has_active_runs("t1") is False
        await run_repo.create(run_record_id="r5", task_id="t1", thread_id="th5", scheduled_for=now, trigger="scheduled", status="queued")
        assert await run_repo.has_active_runs("t1") is True
    finally:
        await close_engine()


async def test_release_dispatch_lease_does_not_revive_a_paused_task(tmp_path):
    """A pause landing mid-dispatch must survive the scheduler's lease release.

    ``release_dispatch_lease`` writes the status its caller asked for
    (``"enabled"`` for scheduled dispatch) and only guards on the lease owner.
    Reading that owner outside SQLite's writer lock let the release pass its
    guard against a pre-pause snapshot and then overwrite the user's pause.
    """
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        assert sf is not None
        holding, resume = asyncio.Event(), asyncio.Event()
        task_repo = _PausingTaskRepo(sf, holding=holding, resume=resume)
        now = datetime.now(UTC)
        await _seed_task(task_repo, "task-pause-race", next_run_at=now)
        claimed = await task_repo.claim_due_tasks(now=now, lease_owner="scheduler-A", lease_seconds=120, limit=10)
        assert [row["id"] for row in claimed] == ["task-pause-race"]

        pause = asyncio.create_task(task_repo.pause_with_queue_cancellation("task-pause-race", user_id="user-1", error="paused by user", now=now))
        await asyncio.wait_for(holding.wait(), timeout=5)

        release = asyncio.create_task(task_repo.release_dispatch_lease("task-pause-race", expected_lease_owner="scheduler-A", status="enabled"))
        await asyncio.sleep(0.2)  # the release is in flight while the pause holds the row
        resume.set()

        assert await asyncio.wait_for(pause, timeout=10) == "paused"
        assert await asyncio.wait_for(release, timeout=10) is False

        task = await task_repo.get("task-pause-race", user_id="user-1")
        assert task is not None
        assert task["status"] == "paused", "the user's pause must not be reverted by the lease release"
        assert task["lease_owner"] is None
    finally:
        await close_engine()


async def test_claim_due_tasks_does_not_claim_a_task_paused_mid_poll(tmp_path):
    """A pause committing while a poll waits must fence the claim.

    ``claim_due_tasks`` selected candidates with ``FOR UPDATE SKIP LOCKED``,
    which SQLite ignores: the candidate read could run against a pre-pause
    snapshot while the pause held the writer, and the poll then claimed the
    stale row (writing it back to ``running``) once the pause committed.
    The claim now takes SQLite's writer before reading candidates, so it
    observes the committed pause and claims nothing.
    """
    from sqlalchemy import event

    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        assert sf is not None
        holding, resume = asyncio.Event(), asyncio.Event()
        pausing_repo = _PausingTaskRepo(sf, holding=holding, resume=resume)
        task_repo = ScheduledTaskRepository(sf)
        now = datetime.now(UTC)
        await _seed_task(task_repo, "task-claim-pause-race", next_run_at=now)

        pause = asyncio.create_task(pausing_repo.pause_with_queue_cancellation("task-claim-pause-race", user_id="user-1", error="paused by user", now=now))
        await asyncio.wait_for(holding.wait(), timeout=5)

        # Synchronize on the claim's first write attempt instead of sleeping:
        # a fixed sleep does not prove the claim reached SQLite while the
        # pause held the writer, so a slow runner could pass without ever
        # exercising the race. The listener is armed only after the pause is
        # holding, so the first BEGIN IMMEDIATE (fixed code) or UPDATE
        # (unfixed code) seen afterwards is the claim's.
        claim_writing = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _signal_claim_write(conn, cursor, statement, parameters, context, executemany):
            normalized = statement.lstrip().upper()
            if normalized.startswith("BEGIN IMMEDIATE") or normalized.startswith("UPDATE"):
                loop.call_soon_threadsafe(claim_writing.set)

        async with sf() as probe:
            bind = probe.get_bind()
            sync_engine = getattr(bind, "sync_engine", bind)
        event.listen(sync_engine, "before_cursor_execute", _signal_claim_write)
        try:
            claim = asyncio.create_task(task_repo.claim_due_tasks(now=now, lease_owner="scheduler-A", lease_seconds=120, limit=10))
            try:
                await asyncio.wait_for(claim_writing.wait(), timeout=5)
            finally:
                resume.set()
        finally:
            event.remove(sync_engine, "before_cursor_execute", _signal_claim_write)

        assert await asyncio.wait_for(pause, timeout=10) == "paused"
        assert await asyncio.wait_for(claim, timeout=10) == []

        task = await task_repo.get("task-claim-pause-race", user_id="user-1")
        assert task is not None
        assert task["status"] == "paused", "the user's pause must not be claimed over"
        assert task["lease_owner"] is None
    finally:
        await close_engine()


class _ParkingRunRepoSession:
    """AsyncSession proxy that parks the first load of a given run row, so a
    second writer can commit inside the reader's WAL snapshot window — the
    deterministic stand-in for a lease-expiry requeue + re-claim racing a late
    status write."""

    def __init__(self, real, state) -> None:
        self._real = real
        self._state = state

    async def __aenter__(self):
        await self._real.__aenter__()
        return self

    async def __aexit__(self, *exc):
        return await self._real.__aexit__(*exc)

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def get(self, *args, **kwargs):
        row = await self._real.get(*args, **kwargs)
        state = self._state
        if state["armed"] and not state["done"] and args and args[0] is ScheduledTaskRunRow and args[1] == state["run_record_id"]:
            state["done"] = True
            state["holding"].set()
            await state["resume"].wait()
        return row


async def test_update_status_lease_guard_does_not_read_a_stale_snapshot(tmp_path):
    """A late ``update_status`` must fence against a re-claim that landed
    after its read.

    ``update_status`` guarded ``expected_lease_owner`` on a plain SELECT. On
    SQLite (WAL) that guard read a pre-requeue snapshot: a lease-expiry
    requeue plus a re-claim by another scheduler that committed while the late
    write was in flight passed the stale guard and clobbered the fresh claim.
    The guard now re-reads under the parent's writer lock — the same
    staleness #5777 fixed for the task-level lease release.
    """
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        assert sf is not None
        now = datetime.now(UTC)
        task_repo = ScheduledTaskRepository(sf)
        await _seed_task(task_repo, "task-stale-guard", next_run_at=now)

        state = {
            "armed": False,
            "done": False,
            "holding": asyncio.Event(),
            "resume": asyncio.Event(),
            "run_record_id": "run-stale-guard",
        }

        def hooked_factory():
            return _ParkingRunRepoSession(sf(), state)

        run_repo = ScheduledTaskRunRepository(sf)
        parked_repo = ScheduledTaskRunRepository(hooked_factory)
        plain_repo = ScheduledTaskRunRepository(sf)

        created = await run_repo.create(
            run_record_id="run-stale-guard",
            task_id="task-stale-guard",
            thread_id="th-1",
            scheduled_for=now,
            trigger="cron",
            status="queued",
        )
        assert created["status"] == "queued"
        claimed = await run_repo.claim_queued_run("run-stale-guard", lease_owner="scheduler-A", now=now, lease_seconds=120, global_max_concurrent_runs=10)
        assert claimed is not None and claimed["lease_owner"] == "scheduler-A"

        state["armed"] = True
        late = asyncio.create_task(parked_repo.update_status("run-stale-guard", status="failed", error="late completion", expected_lease_owner="scheduler-A"))
        await asyncio.wait_for(state["holding"].wait(), timeout=5)

        # A lease-expiry requeue plus a fresh claim by another scheduler land
        # while the late write is parked between its read and its write.
        assert await plain_repo.requeue_claimed_run("run-stale-guard", lease_owner="scheduler-A") is True
        reclaimed = await plain_repo.claim_queued_run("run-stale-guard", lease_owner="scheduler-B", now=now, lease_seconds=120, global_max_concurrent_runs=10)
        assert reclaimed is not None and reclaimed["lease_owner"] == "scheduler-B"
        state["resume"].set()

        assert await asyncio.wait_for(late, timeout=10) is False, "the stale guard must fence the late write"

        row = await plain_repo.get_active_run("task-stale-guard")
        assert row is not None
        assert row["status"] == "launching", "the re-claim must survive the late write"
        assert row["lease_owner"] == "scheduler-B"
    finally:
        await close_engine()


def _make_shutdown_service(task_repo, run_repo, launched: list[dict], *, launch_fn=None) -> ScheduledTaskService:
    async def default_launch(**kwargs):
        launched.append(kwargs)
        return {"run_id": f"run-a-{len(launched)}", "thread_id": kwargs["thread_id"]}

    return ScheduledTaskService(
        task_repo=task_repo,
        task_run_repo=run_repo,
        launch_run=launch_fn or default_launch,
        poll_interval_seconds=60,
        lease_seconds=300,
        max_concurrent_runs=10,
        own_stop_available=False,
    )


async def test_stop_after_claim_due_tasks_skips_dispatch_and_releases_leases_for_peer(tmp_path, monkeypatch):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    service_a: ScheduledTaskService | None = None
    stop_task: asyncio.Task | None = None
    try:
        sf = get_session_factory()
        assert sf is not None
        task_repo = ScheduledTaskRepository(sf)
        run_repo = ScheduledTaskRunRepository(sf)
        due = datetime(2026, 1, 1, tzinfo=UTC)
        await _seed_task(task_repo, "task-a", next_run_at=due)
        await _seed_task(task_repo, "task-b", next_run_at=due)

        launched_a: list[dict] = []
        service_a = _make_shutdown_service(task_repo, run_repo, launched_a)
        stop_scheduled = asyncio.Event()
        claim_intercepted = False
        orig_claim = task_repo.claim_due_tasks

        async def claim_then_stop(*args, **kwargs):
            nonlocal stop_task, claim_intercepted
            rows = await orig_claim(*args, **kwargs)
            if rows and stop_task is None:
                claim_intercepted = True
                stop_task = asyncio.create_task(service_a.stop())
                stop_scheduled.set()
                await asyncio.sleep(0)
            return rows

        monkeypatch.setattr(task_repo, "claim_due_tasks", claim_then_stop)

        await service_a.start()
        await asyncio.wait_for(stop_scheduled.wait(), timeout=5.0)
        assert claim_intercepted is True
        assert stop_task is not None
        await asyncio.wait_for(stop_task, timeout=5.0)

        assert launched_a == []
        for task_id in ("task-a", "task-b"):
            row = await task_repo.get_internal(task_id)
            assert row is not None
            assert row["status"] == "enabled"
            assert row["lease_owner"] is None
            assert row["lease_expires_at"] is None

        launched_b: list[dict] = []
        service_b = _make_service(task_repo, run_repo, launched_b)
        await service_b.run_once(now=datetime.now(UTC))
        assert {item["metadata"]["scheduled_task_id"] for item in launched_b} == {"task-a", "task-b"}
    finally:
        if stop_task is not None and not stop_task.done():
            await asyncio.wait_for(stop_task, timeout=5.0)
        if service_a is not None:
            await service_a.stop()
        await close_engine()


async def test_stop_mid_claimed_batch_releases_remaining_task_leases_for_peer(tmp_path):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    service_a: ScheduledTaskService | None = None
    stop_task: asyncio.Task | None = None
    try:
        sf = get_session_factory()
        assert sf is not None
        task_repo = ScheduledTaskRepository(sf)
        run_repo = ScheduledTaskRunRepository(sf)
        due = datetime(2026, 1, 1, tzinfo=UTC)
        await _seed_task(task_repo, "task-1", next_run_at=due)
        await _seed_task(task_repo, "task-2", next_run_at=due)
        await _seed_task(task_repo, "task-3", next_run_at=due)

        launched_a: list[dict] = []
        stop_scheduled = asyncio.Event()

        async def stop_during_first_launch(**kwargs):
            nonlocal stop_task
            launched_a.append(kwargs)
            if len(launched_a) == 1:
                assert service_a is not None
                stop_task = asyncio.create_task(service_a.stop())
                stop_scheduled.set()
                await asyncio.sleep(0)
            return {"run_id": f"run-a-{len(launched_a)}", "thread_id": kwargs["thread_id"]}

        service_a = ScheduledTaskService(
            task_repo=task_repo,
            task_run_repo=run_repo,
            launch_run=stop_during_first_launch,
            poll_interval_seconds=60,
            lease_seconds=300,
            max_concurrent_runs=10,
            own_stop_available=False,
        )
        await service_a.start()
        await asyncio.wait_for(stop_scheduled.wait(), timeout=5.0)
        assert stop_task is not None
        await asyncio.wait_for(stop_task, timeout=5.0)

        assert [item["metadata"]["scheduled_task_id"] for item in launched_a] == ["task-1"]
        for task_id in ("task-2", "task-3"):
            row = await task_repo.get_internal(task_id)
            assert row is not None
            assert row["status"] == "enabled"
            assert row["lease_owner"] is None
            assert row["lease_expires_at"] is None

        launched_b: list[dict] = []
        service_b = _make_service(task_repo, run_repo, launched_b)
        await service_b.run_once(now=datetime.now(UTC))
        assert {item["metadata"]["scheduled_task_id"] for item in launched_b} == {"task-2", "task-3"}
    finally:
        if stop_task is not None and not stop_task.done():
            await asyncio.wait_for(stop_task, timeout=5.0)
        if service_a is not None:
            await service_a.stop()
        await close_engine()


async def test_cancelled_poller_mid_dispatch_releases_unstarted_leases_without_clobbering_queued_task(tmp_path):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    service_a: ScheduledTaskService | None = None
    never_finish = asyncio.Event()
    poller: asyncio.Task | None = None
    try:
        sf = get_session_factory()
        assert sf is not None
        task_repo = ScheduledTaskRepository(sf)
        run_repo = ScheduledTaskRunRepository(sf)
        due = datetime(2026, 1, 1, tzinfo=UTC)
        await _seed_task(task_repo, "task-1", next_run_at=due)
        await _seed_task(task_repo, "task-2", next_run_at=due)
        await _seed_task(task_repo, "task-3", next_run_at=due)

        entered_launch = asyncio.Event()
        launched_a: list[dict] = []

        async def blocking_launch(**kwargs):
            launched_a.append(kwargs)
            entered_launch.set()
            await never_finish.wait()
            return {"run_id": "run-never", "thread_id": kwargs["thread_id"]}

        service_a = ScheduledTaskService(
            task_repo=task_repo,
            task_run_repo=run_repo,
            launch_run=blocking_launch,
            poll_interval_seconds=60,
            lease_seconds=300,
            max_concurrent_runs=10,
            own_stop_available=False,
        )
        await service_a.start()
        await asyncio.wait_for(entered_launch.wait(), timeout=5.0)
        poller = service_a._task
        assert poller is not None

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(service_a.stop(), timeout=0.02)

        await asyncio.wait_for(asyncio.wait({poller}), timeout=5.0)
        assert poller.done()
        await service_a.stop()

        active_task_1 = await run_repo.get_active_run("task-1")
        assert active_task_1 is not None

        for task_id in ("task-2", "task-3"):
            row = await task_repo.get_internal(task_id)
            assert row is not None
            assert row["status"] == "enabled"
            assert row["lease_owner"] is None
            assert row["lease_expires_at"] is None

        launched_b: list[dict] = []
        service_b = _make_service(task_repo, run_repo, launched_b)
        await service_b.run_once(now=datetime.now(UTC))
        assert {item["metadata"]["scheduled_task_id"] for item in launched_b} == {"task-2", "task-3"}
    finally:
        never_finish.set()
        if poller is not None and not poller.done():
            await asyncio.wait_for(asyncio.wait({poller}), timeout=5.0)
        if service_a is not None:
            await service_a.stop()
        await close_engine()


async def test_cancelled_poller_during_claim_due_tasks_releases_committed_leases_for_peer(tmp_path, monkeypatch):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    service_a: ScheduledTaskService | None = None
    release_claim = asyncio.Event()
    poller: asyncio.Task | None = None
    try:
        sf = get_session_factory()
        assert sf is not None
        task_repo = ScheduledTaskRepository(sf)
        run_repo = ScheduledTaskRunRepository(sf)
        due = datetime(2026, 1, 1, tzinfo=UTC)
        await _seed_task(task_repo, "task-c1", next_run_at=due)
        await _seed_task(task_repo, "task-c2", next_run_at=due)

        claim_committed = asyncio.Event()
        claim_parked = False
        orig_claim = task_repo.claim_due_tasks

        async def parked_claim(*args, **kwargs):
            nonlocal claim_parked
            rows = await orig_claim(*args, **kwargs)
            if rows and not claim_parked:
                claim_parked = True
                claim_committed.set()
                await release_claim.wait()
            return rows

        monkeypatch.setattr(task_repo, "claim_due_tasks", parked_claim)

        launched_a: list[dict] = []
        service_a = _make_shutdown_service(task_repo, run_repo, launched_a)
        await service_a.start()
        await asyncio.wait_for(claim_committed.wait(), timeout=5.0)
        assert claim_parked is True
        poller = service_a._task
        assert poller is not None

        # Time out stop() so the poller is cancelled while suspended in the
        # claim_due_tasks await after the SQL claim already committed.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(service_a.stop(), timeout=0.02)

        release_claim.set()
        await asyncio.wait_for(asyncio.wait({poller}), timeout=5.0)
        assert poller.done()
        await service_a.stop()

        assert launched_a == []
        for task_id in ("task-c1", "task-c2"):
            row = await task_repo.get_internal(task_id)
            assert row is not None
            assert row["status"] == "enabled"
            assert row["lease_owner"] is None
            assert row["lease_expires_at"] is None

        launched_b: list[dict] = []
        service_b = _make_service(task_repo, run_repo, launched_b)
        await service_b.run_once(now=datetime.now(UTC))
        assert {item["metadata"]["scheduled_task_id"] for item in launched_b} == {"task-c1", "task-c2"}
    finally:
        release_claim.set()
        if poller is not None and not poller.done():
            await asyncio.wait_for(asyncio.wait({poller}), timeout=5.0)
        if service_a is not None:
            await service_a.stop()
        await close_engine()


@pytest.mark.parametrize("newer_status", ["paused", "completed", "failed"])
async def test_release_dispatch_lease_preserves_newer_non_running_status(tmp_path, monkeypatch, newer_status):
    """Releasing an unstarted dispatch lease must not reactivate a task that
    moved to paused/terminal while our lease_owner remained on the row (e.g.
    a manual trial finishing during multi-instance shutdown)."""
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    service_a: ScheduledTaskService | None = None
    stop_task: asyncio.Task | None = None
    try:
        sf = get_session_factory()
        assert sf is not None
        task_repo = ScheduledTaskRepository(sf)
        run_repo = ScheduledTaskRunRepository(sf)
        due = datetime(2026, 1, 1, tzinfo=UTC)
        await _seed_task(task_repo, "task-status-changed", next_run_at=due)
        await _seed_task(task_repo, "task-still-due", next_run_at=due)

        launched_a: list[dict] = []
        service_a = _make_shutdown_service(task_repo, run_repo, launched_a)
        stop_scheduled = asyncio.Event()
        claim_intercepted = False
        orig_claim = task_repo.claim_due_tasks

        async def claim_mutate_and_stop(*args, **kwargs):
            nonlocal stop_task, claim_intercepted
            rows = await orig_claim(*args, **kwargs)
            if rows and stop_task is None:
                claim_intercepted = True
                # Simulate a concurrent manual trial finishing and moving the
                # parent row to paused/terminal while leaving lease_owner intact.
                async with sf() as session:
                    await session.execute(update(ScheduledTaskRow).where(ScheduledTaskRow.id == "task-status-changed").values(status=newer_status))
                    await session.commit()
                stop_task = asyncio.create_task(service_a.stop())
                stop_scheduled.set()
                await asyncio.sleep(0)
            return rows

        monkeypatch.setattr(task_repo, "claim_due_tasks", claim_mutate_and_stop)

        await service_a.start()
        await asyncio.wait_for(stop_scheduled.wait(), timeout=5.0)
        assert claim_intercepted is True
        assert stop_task is not None
        await asyncio.wait_for(stop_task, timeout=5.0)

        assert launched_a == []
        changed = await task_repo.get_internal("task-status-changed")
        assert changed is not None
        assert changed["status"] == newer_status
        assert changed["lease_owner"] is None
        assert changed["lease_expires_at"] is None

        still_due = await task_repo.get_internal("task-still-due")
        assert still_due is not None
        assert still_due["status"] == "enabled"
        assert still_due["lease_owner"] is None
        assert still_due["lease_expires_at"] is None

        # A peer must claim ONLY the still-enabled task, never the paused/terminal one.
        launched_b: list[dict] = []
        service_b = _make_service(task_repo, run_repo, launched_b)
        await service_b.run_once(now=datetime.now(UTC))
        assert [item["metadata"]["scheduled_task_id"] for item in launched_b] == ["task-still-due"]
    finally:
        if stop_task is not None and not stop_task.done():
            await asyncio.wait_for(stop_task, timeout=5.0)
        if service_a is not None:
            await service_a.stop()
        await close_engine()
