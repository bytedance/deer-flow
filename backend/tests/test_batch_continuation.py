"""One durable follow-up belongs to one explicitly opted-in native batch."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from langgraph.types import Interrupt
from sqlalchemy import event, update
from test_batch_dependencies import claim, create, finish
from test_batch_dependencies import repo as _repo_fixture

from deerflow.config.run_ownership_config import RunOwnershipConfig
from deerflow.persistence.engine import get_engine, get_session_factory
from deerflow.persistence.run import RunRepository
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.subagent_batches import SubagentBatchRepository
from deerflow.runtime import CancelOutcome, MemoryStreamBridge, RunContext, RunManager, RunStatus, run_agent
from deerflow.runtime.events.store.memory import MemoryRunEventStore

repo = _repo_fixture


async def completed_batch(repo, *, succeeded=True):
    await create(
        repo,
        [{"key": "a", "prompt": "Read A"}],
        title="Summarize records",
        max_live_items=1,
        max_running_items=1,
        continuation={"prompt": "Write the requested summary", "grant": {"token_version": 1}},
    )
    now = datetime.now(UTC)
    assert await repo.claim_continuations(now=now, lease_owner="first", lease_seconds=30) == []
    item = (await repo.claim_items(now=now, lease_owner="worker", lease_seconds=120, limit=1))[0]
    await finish(repo, item, succeeded=succeeded, result="Read A", result_preview="Read A", error=None, model_name="local", completed_at=now)
    return now


@pytest.mark.asyncio
async def test_continuation_has_one_claim_and_recovers_with_the_same_identity(repo):
    now = await completed_batch(repo)
    first = await repo.claim_continuations(now=now, lease_owner="first", lease_seconds=30)
    assert len(first) == 1
    assert await repo.claim_continuations(now=now, lease_owner="second", lease_seconds=30) == []
    reopened = SubagentBatchRepository(get_session_factory())
    recovered = await reopened.claim_continuations(now=now + timedelta(seconds=31), lease_owner="second", lease_seconds=30)
    assert recovered[0]["id"] == first[0]["id"]
    assert recovered[0]["continuation"] == first[0]["continuation"]
    assert not await repo.finish_continuation("batch", lease_owner="first", status="dispatched", run_id="stale")
    assert await repo.finish_continuation("batch", lease_owner="second", status="dispatched", run_id="follow-up")
    assert await repo.claim_continuations(now=now + timedelta(minutes=2), lease_owner="third", lease_seconds=30) == []
    public = await repo.get_batch("batch", user_id="owner")
    assert public["continuation_status"] == "dispatched" and public["continuation_run_id"] == "follow-up"
    assert "continuation" not in public and "token_version" not in str(public)


@pytest.mark.asyncio
async def test_cancelling_a_completed_batch_suppresses_an_unlaunched_followup(repo):
    now = await completed_batch(repo)
    await repo.cancel_batch("batch", user_id="owner")
    public = await repo.get_batch("batch", user_id="owner")
    assert public["status"] == "completed"
    assert public["continuation_status"] == "cancelled"
    assert await repo.claim_continuations(now=now, lease_owner="worker", lease_seconds=30) == []


@pytest.mark.asyncio
async def test_cancel_wins_over_an_inflight_followup_receipt(repo):
    now = await completed_batch(repo)
    assert len(await repo.claim_continuations(now=now, lease_owner="first", lease_seconds=30)) == 1
    await repo.cancel_batch("batch", user_id="owner")
    assert not await repo.finish_continuation("batch", lease_owner="first", status="dispatched", run_id="late")
    assert (await repo.get_batch("batch", user_id="owner"))["continuation_status"] == "cancelled"


@pytest.mark.asyncio
async def test_deferred_continuations_yield_to_other_conversations_after_reopen(repo):
    for index in range(17):
        await create(
            repo,
            [{"key": "a", "prompt": "Read"}],
            batch_id=f"batch-{index:02}",
            user_id=f"owner-{index}",
            thread_id=f"thread-{index}",
            run_id=f"run-{index}",
            submission_key=f"submit-{index}",
            max_live_items=1,
            max_running_items=1,
            continuation={"prompt": "Summarize"},
        )
    items = await repo.claim_items(now=datetime.now(UTC), lease_owner="worker", lease_seconds=120, limit=17)
    assert len(items) == 17
    for item in items:
        await finish(repo, item, result="Done", result_preview="Done", model_name="local")
    seen = set()
    for index in range(3):
        reopened = SubagentBatchRepository(get_session_factory())
        owner = f"followup-{index}"
        claimed = await reopened.claim_continuations(now=datetime.now(UTC), lease_owner=owner, lease_seconds=30, limit=8)
        seen.update(batch["id"] for batch in claimed)
        for batch in claimed:
            assert await reopened.finish_continuation(batch["id"], lease_owner=owner, status="pending")
    assert seen == {f"batch-{index:02}" for index in range(17)}


@pytest.mark.asyncio
async def test_manual_item_retry_defers_an_unadmitted_followup(repo):
    now = await completed_batch(repo, succeeded=False)
    await repo.claim_continuations(now=now, lease_owner="before-retry", lease_seconds=30)
    item = (await repo.list_items("batch", user_id="owner"))[0]
    assert await repo.retry_item("batch", item["id"], user_id="owner")
    assert not await repo.finish_continuation("batch", lease_owner="before-retry", status="dispatched", run_id="late")
    assert await repo.claim_continuations(now=now, lease_owner="after-retry", lease_seconds=30) == []
    assert (await repo.get_batch("batch", user_id="owner"))["continuation_status"] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("keys", [("failed",), ("failed", "waiting")])
async def test_retry_before_recovery_respects_stopped_source(repo, keys):
    await create(repo, [{"key": key, "prompt": "Read"} for key in keys], continuation={"prompt": "Report"})
    [item] = await claim(repo, limit=1)
    assert await finish(repo, item, succeeded=False)
    await RunRepository(get_session_factory()).put("run", thread_id="thread", user_id="owner", status="interrupted")

    retry = await repo.retry_item("batch", item["id"], user_id="owner")
    if "waiting" in keys:
        assert retry is None
        assert not await claim(repo)
        assert [item["status"] for item in await repo.list_items("batch", user_id="owner")] == ["failed", "cancelled"]
    else:
        assert retry["status"] == "pending"
        assert not await repo.cancel_batch("batch", user_id="owner", linked_only=True)
        [retried] = await claim(repo)
        assert retried["id"] == item["id"]
        assert await finish(repo, retried)
        assert not await repo.claim_continuations(now=datetime.now(UTC), lease_owner="peer", lease_seconds=30)
    assert (await repo.get_batch("batch", user_id="owner"))["continuation_status"] == "cancelled"


@pytest.mark.asyncio
async def test_goal_suppression_and_claim_do_not_deadlock(repo, monkeypatch):
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    from deerflow.persistence.engine import get_engine

    if get_engine().dialect.name != "postgresql":
        pytest.skip("PostgreSQL row-lock interleaving")
    now = await completed_batch(repo)
    await repo.claim_continuations(now=now, lease_owner="initial", lease_seconds=30)
    await repo.finish_continuation("batch", lease_owner="initial", status="pending")
    locked, release = asyncio.Event(), asyncio.Event()
    original = AsyncSession.execute
    claim_task = suppression = None
    suppression_pid = None

    async def execute(session, statement, *args, **kwargs):
        nonlocal suppression_pid
        if asyncio.current_task() is suppression and suppression_pid is None:
            suppression_pid = (await original(session, text("SELECT pg_backend_pid()"))).scalar_one()
        result = await original(session, statement, *args, **kwargs)
        if asyncio.current_task() is claim_task and getattr(statement, "is_update", False) and statement.table.name == "subagent_batches":
            locked.set()
            await release.wait()
        return result

    monkeypatch.setattr(AsyncSession, "execute", execute)
    claim_task = asyncio.create_task(repo.claim_continuations(now=now, lease_owner="claim", lease_seconds=30))
    try:
        await asyncio.wait_for(locked.wait(), 10)
        suppression = asyncio.create_task(repo.suppress_thread_continuations("thread"))
        waiting = False
        for _ in range(200):
            async with repo._sf() as session:
                waiting = await session.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE pid=:pid AND wait_event_type='Lock'"), {"pid": suppression_pid})
            if waiting:
                break
            await asyncio.sleep(0.01)
        assert waiting, "suppression must reach the competing row lock"
        release.set()
        await asyncio.wait_for(asyncio.gather(claim_task, suppression), 5)
        assert (await repo.get_batch("batch", user_id="owner"))["continuation_status"] == "suppressed"
    finally:
        release.set()
        for task in (claim_task, suppression):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (claim_task, suppression) if task is not None), return_exceptions=True)


@pytest.mark.asyncio
async def test_schema_upgrade_and_rollback_preserve_existing_batch_work(repo):
    import asyncio

    from alembic import command
    from sqlalchemy import text

    from deerflow.persistence import bootstrap
    from deerflow.persistence.engine import get_engine

    await completed_batch(repo)
    engine = get_engine()
    async with engine.connect() as connection:
        schema = await connection.scalar(text("SELECT current_schema()")) if engine.dialect.name == "postgresql" else ""
    config = bootstrap._get_alembic_config(engine, postgres_schema=schema)
    await asyncio.to_thread(command.downgrade, config, "0051_merge_run_inputs_fencing")
    async with engine.connect() as connection:
        assert (await connection.execute(text("SELECT title FROM subagent_batches WHERE id='batch'"))).scalar_one() == "Summarize records"
        assert (await connection.execute(text("SELECT status FROM subagent_batch_items WHERE batch_id='batch'"))).scalar_one() == "succeeded"
    await asyncio.to_thread(command.upgrade, config, "head")
    batch = await repo.get_batch("batch", user_id="owner")
    assert batch["counts"]["succeeded"] == 1
    assert "continuation_status" not in batch


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["poll", "thread_cleanup", "error_poll", "error_hook"])
async def test_recover_interrupted_source_keeps_results_and_independent_work(repo, recovery):
    runs = RunRepository(get_session_factory())
    await runs.put("run", thread_id="thread", user_id="owner", status="running")
    items = [{"key": "read", "prompt": "Read"}, {"key": "write", "prompt": "Write", "depends_on": ["read"]}]
    await create(repo, items, continuation={"prompt": "Report"}, recovery_policy="conservative")
    [first] = await claim(repo)
    assert await finish(repo, first)
    await create(repo, [{"key": "free", "prompt": "Independent"}], batch_id="free", submission_key="run:free")
    # A staged error can commit after a peer requests cancellation.
    delivery_error = recovery in ("error_poll", "error_hook")
    if delivery_error:
        assert await runs.request_cancel("run", action="interrupt") == "interrupt"
    assert await runs.update_status("run", "error" if delivery_error else "interrupted")
    if recovery == "error_hook":
        assert await repo.suppress_run_continuations("run") == [("batch", "owner")]
        assert (await repo.get_batch("batch", user_id="owner"))["status"] == "cancelled"
    if recovery == "thread_cleanup":
        await repo.suppress_thread_continuations("thread")
        await runs.delete_by_thread("thread", user_id="owner")
    peer = SubagentBatchRepository(get_session_factory())
    assert [item["item_key"] for item in await claim(peer)] == ["free"]
    read, write = await repo.list_items("batch", user_id="owner", include_result=True)
    assert (read["status"], read["result"]) == ("succeeded", "A useful result")
    assert (write["status"], write["attempt"]) == ("cancelled", 0)
    batch = await repo.get_batch("batch", user_id="owner")
    assert (batch["status"], batch["continuation_status"]) == ("cancelled", "cancelled")
    assert not await claim(peer)
    assert await repo.get_batch("batch", user_id="owner") == batch


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "action"),
    [("pending", "interrupt"), ("running", "rollback"), ("running", None), ("takeover", "interrupt"), ("takeover", "rollback"), ("orphan", "interrupt"), ("orphan", None), ("scheduled", "rollback"), ("scheduled", None)],
)
async def test_orphan_recovery_honors_cancellation_before_owner_heartbeat(repo, phase, action):
    sessions = get_session_factory()
    runs = RunRepository(sessions)
    ownership = RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=300, grace_seconds=0)
    owner = RunManager(store=runs, worker_id="owner-worker", run_ownership_config=ownership)
    peer = RunManager(store=runs, worker_id="peer-worker", run_ownership_config=ownership)
    try:
        run = await owner.create_or_reject("thread")
        if phase != "pending":
            await owner.set_status(run.run_id, RunStatus.running)
        await create(repo, [{"key": "write", "prompt": "Write"}], run_id=run.run_id, user_id=run.user_id, continuation={"prompt": "Report"})
        if action and phase != "takeover":
            assert await peer.cancel(run.run_id, action=action) == CancelOutcome.requested
        # Only expire the lease. The peer must observe the durable cancellation.
        async with sessions.begin() as session:
            await session.execute(update(RunRow).where(RunRow.run_id == run.run_id).values(lease_expires_at=datetime.now(UTC) - timedelta(minutes=1)))
        reason = None
        if phase == "takeover":
            assert await peer.cancel(run.run_id, action=action) == CancelOutcome.taken_over
            reason = "orphan_recovered"
        elif phase in ("orphan", "scheduled"):
            reason = "scheduled_task_orphan_recovered" if phase == "scheduled" else "orphan_recovered"
            [recovered] = await peer.reconcile_orphaned_inflight_runs(error="Owner lease expired", stop_reason=reason)
            assert recovered.run_id == run.run_id
        stored = await runs.get(run.run_id, user_id=run.user_id)
        assert (stored["status"], stored["stop_reason"], stored["cancel_action"]) == ("error" if reason else phase, reason, action)

        assert [item["item_key"] for item in await claim(repo)] == (["write"] if action is None else [])
        [write] = await repo.list_items("batch", user_id=run.user_id)
        assert (write["status"], write["attempt"]) == (("cancelled", 0) if action else ("leased", 1))
        if action:
            batch = await repo.get_batch("batch", user_id=run.user_id)
            assert (batch["status"], batch["continuation_status"]) == ("cancelled", "cancelled")
    finally:
        await peer.shutdown()
        await owner.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["interrupt", "rollback", None])
async def test_linked_write_respects_cancellation_during_input_pause(repo, monkeypatch, action):
    runs = RunRepository(get_session_factory())
    ownership = RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=300)
    owner = RunManager(store=runs, worker_id="owner-worker", run_ownership_config=ownership)
    peer = RunManager(store=runs, worker_id="peer-worker", run_ownership_config=ownership)
    bridge = MemoryStreamBridge()

    class PausingAgent:
        async def astream(self, graph_input, **kwargs):
            yield {"messages": [], "__interrupt__": (Interrupt(value={"question": "Continue?"}, id="pause"),)}

    try:
        run = await owner.create_or_reject("thread")
        items = [{"key": "read", "prompt": "Read"}, {"key": "write", "prompt": "Write", "depends_on": ["read"]}]
        await create(repo, items, run_id=run.run_id, user_id=run.user_id, continuation={"prompt": "Report"})
        [read] = await claim(repo)
        assert await finish(repo, read)

        stage = owner.set_status_if_not_cancelled

        async def stage_then_heartbeat(run_id, status, **kwargs):
            result = await stage(run_id, status, **kwargs)
            if status == RunStatus.waiting_for_input and not kwargs.get("persist", True):
                if action:
                    assert await peer.cancel(run_id, action=action) == CancelOutcome.requested
                await owner._renew_leases()
            return result

        monkeypatch.setattr(owner, "set_status_if_not_cancelled", stage_then_heartbeat)
        ctx = RunContext(checkpointer=None, event_store=MemoryRunEventStore())
        await run_agent(bridge, owner, run, ctx=ctx, agent_factory=lambda **kwargs: PausingAgent(), graph_input={}, config={})
        assert run.abort_event.is_set() == (action is not None)
        stored = await runs.get(run.run_id, user_id=run.user_id)
        assert (stored["status"], stored["cancel_action"]) == ("waiting_for_input", action)

        assert [item["item_key"] for item in await claim(repo)] == ([] if action else ["write"])
        read, write = await repo.list_items("batch", user_id=run.user_id)
        assert read["status"] == "succeeded"
        assert (write["status"], write["attempt"]) == (("cancelled", 0) if action else ("leased", 1))
    finally:
        await bridge.close()
        await peer.shutdown()
        await owner.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["queued", "paused", "completed"])
async def test_stopped_batch_cleanup_rotates_past_persistent_failures(repo, state):
    for key in ("bad-a", "bad-b", "good-c"):
        await create(repo, [{"key": key, "prompt": "Read"}], batch_id=key, submission_key=key, continuation={"prompt": "Report"})
        if state == "paused":
            assert await repo.pause_batch(key, user_id="owner")
    if state == "completed":
        for item in await claim(repo):
            assert await finish(repo, item)
    else:
        await create(repo, [{"key": "free", "prompt": "Independent"}], batch_id="free", submission_key="free")
    await RunRepository(get_session_factory()).put("run", thread_id="thread", user_id="owner", status="interrupted")

    poll = repo.claim_continuations if state == "completed" else repo.claim_items
    failures = set()
    engine = get_engine().sync_engine

    @event.listens_for(engine, "after_cursor_execute")
    def fail_update(conn, cursor, statement, parameters, context, executemany):
        # Fail after the write so the savepoint must undo it.
        if context.isupdate and "cancelled" in parameters and (bad := {"bad-a", "bad-b"}.intersection(parameters)):
            failures.update(bad)
            raise RuntimeError("Cancellation unavailable")

    try:
        if state != "completed":
            assert [item["item_key"] for item in await claim(repo, limit=1)] == ["free"]
            assert failures == {"bad-a"}
        for _ in range(5):
            assert not await poll(now=datetime.now(UTC), lease_owner="peer", lease_seconds=30, limit=1)
        assert failures == {"bad-a", "bad-b"}
        batches = await repo.list_by_thread("thread", user_id="owner")
        assert {b["id"]: b["continuation_status"] for b in batches if "continuation_status" in b} == {"bad-a": "pending", "bad-b": "pending", "good-c": "cancelled"}
    finally:
        event.remove(engine, "after_cursor_execute", fail_update)
    for _ in range(2):
        assert not await poll(now=datetime.now(UTC), lease_owner="peer", lease_seconds=30, limit=1)
    for key in ("bad-a", "bad-b", "good-c"):
        batch = await repo.get_batch(key, user_id="owner")
        assert (batch["status"], batch["continuation_status"]) == ("completed" if state == "completed" else "cancelled", "cancelled")


@pytest.mark.asyncio
async def test_interrupted_source_revokes_live_followup_without_starving_ready_work(repo):
    now = await completed_batch(repo, succeeded=False)
    [live] = await repo.claim_continuations(now=now, lease_owner="first", lease_seconds=30)
    await RunRepository(get_session_factory()).put("run", thread_id="thread", user_id="owner", status="interrupted")
    await create(repo, [{"key": "free", "prompt": "Read"}], batch_id="free", submission_key="free", run_id="other", continuation={"prompt": "Report"})
    [item] = await claim(repo)
    assert await finish(repo, item, completed_at=now + timedelta(seconds=1))
    with patch.object(repo, "_apply_control", side_effect=RuntimeError("Cancellation unavailable")) as cancel:
        [free] = await repo.claim_continuations(now=now, lease_owner="next", lease_seconds=30, limit=1)
        cancel.assert_awaited_once()
    assert free["id"] == "free"
    assert not await repo.finish_continuation(live["id"], lease_owner="first", status="dispatched", run_id="late")
    assert not await repo.claim_continuations(now=now, lease_owner="next", lease_seconds=30)
    stored = await repo.get_batch("batch", user_id="owner")
    assert (stored["status"], stored["continuation_status"]) == ("failed", "cancelled")
    # A late source callback cannot cancel a manual retry.
    [failed] = await repo.list_items("batch", user_id="owner")
    assert await repo.retry_item("batch", failed["id"], user_id="owner")
    assert not await repo.cancel_batch("batch", user_id="owner", linked_only=True)
    assert (await repo.cancel_batch("batch", user_id="owner"))["status"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "reason", "cancel"),
    [
        ("interrupted", None, True),
        ("timeout", None, True),
        ("success", "token_capped", True),
        ("error", "loop_capped", True),
        ("error", "rollback", True),
        ("error", "recreated_rollback", True),
        ("error", None, False),
        ("error", "recursion_capped", False),
        ("interrupted", "goal_wakeup_superseded", False),
    ],
)
async def test_lease_renewal_observes_source_even_on_completion_fallback(repo, status, reason, cancel):
    runs = RunRepository(get_session_factory())
    manager = RunManager(store=runs)
    try:
        record = await manager.create_or_reject("thread", user_id="owner")
        await create(repo, [{"key": "write", "prompt": "Write"}], run_id=record.run_id, continuation={"prompt": "Report"})
        [item] = await claim(repo)
        recreate = reason == "recreated_rollback"
        if reason in ("rollback", "recreated_rollback"):
            await manager.cancel(record.run_id, action="rollback")
            reason = None
        await manager.set_status(record.run_id, RunStatus(status), stop_reason=reason, persist=recreate)
        if recreate:
            assert (await runs.get(record.run_id, user_id="owner"))["cancel_action"] == "rollback"
            await runs.delete(record.run_id, user_id="owner")
        await manager.update_run_completion(record.run_id, status=status)
        if recreate:
            assert (await runs.get(record.run_id, user_id="owner"))["cancel_action"] == "rollback"
        if cancel:
            assert not await finish(repo, item)  # Completion can race the next heartbeat.
        renewed = await repo.renew_item_lease(item["id"], lease_owner="worker", lease_seconds=60, now=datetime.now(UTC))
        assert renewed == {"valid": not cancel, "cancel_requested": cancel}
        if cancel:
            assert (await repo.get_batch("batch", user_id="owner"))["status"] == "cancelled"
    finally:
        await manager.shutdown()
