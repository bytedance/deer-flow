"""Native batch dependencies use committed outcomes without occupying worker slots."""

import asyncio
import os
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from sqlalchemy import event, inspect, select, text, update
from sqlalchemy.schema import DropSchema
from support.subagent_batches import RetrySession

from deerflow.config.database_config import DatabaseConfig
from deerflow.persistence import bootstrap
from deerflow.persistence.engine import close_engine, get_engine, get_session_factory, init_engine_from_config
from deerflow.persistence.subagent_batches import SubagentBatchRepository
from deerflow.persistence.subagent_batches.model import SubagentBatchItemRow, SubagentBatchRow


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def repo(tmp_path, request):
    config = DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path))
    if request.param == "postgres":
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI")
        config = DatabaseConfig(backend="postgres", postgres_url=uri, postgres_schema="native_batch_" + uuid4().hex)
    await init_engine_from_config(config)
    try:
        yield SubagentBatchRepository(get_session_factory())
    finally:
        if config.backend == "postgres":
            async with get_engine().begin() as connection:
                await connection.execute(DropSchema(config.postgres_schema, cascade=True))
        await close_engine()


async def create(repo, items, **overrides):
    values = dict(
        batch_id="batch",
        user_id="owner",
        thread_id="thread",
        run_id="run",
        tool_call_id="call",
        submission_key="run:call",
        title="Compare source files",
        subagent_type="general-purpose",
        items=items,
        max_live_items=3,
        max_running_items=3,
        max_attempts=1,
        execution_spec={},
    )
    return await repo.create_batch(**(values | overrides))


async def claim(repo, *, now=None, limit=3):
    return await repo.claim_items(now=now or datetime.now(UTC), lease_owner="worker", lease_seconds=120, limit=limit)


async def finish(repo, item, *, succeeded=True, stop_reason=None, **overrides):
    values = dict(
        lease_owner="worker",
        succeeded=succeeded,
        result="A useful result" if succeeded else None,
        result_preview="A useful result" if succeeded else None,
        result_truncated=False,
        error=None if succeeded else "Source unavailable",
        stop_reason=stop_reason,
        token_usage=None,
        model_name="local-test",
        completed_at=datetime.now(UTC),
    )
    return await repo.finalize_item(item["id"], **(values | overrides))


@pytest.mark.asyncio
@pytest.mark.parametrize("repo", ["postgres"], indirect=True)
async def test_claim_leaves_unvisited_batches_available_to_another_worker(repo, monkeypatch):
    for key in ("a", "b"):
        await create(repo, [{"key": key, "prompt": key}], batch_id=key, submission_key=f"run:{key}")

    now = datetime.now(UTC)
    peer = SubagentBatchRepository(get_session_factory())
    read_counts = repo._counts
    peer_claims = []
    checked = False

    async def count_while_peer_claims(session, batch_id):
        nonlocal checked
        if not checked:
            checked = True
            # The first transaction holds the parent lock until claim_items
            # commits. The peer must skip that batch and lease the other one.
            async with asyncio.timeout(10):
                peer_claims.extend(await peer.claim_items(now=now, lease_owner="peer", lease_seconds=120, limit=1))
        return await read_counts(session, batch_id)

    monkeypatch.setattr(repo, "_counts", count_while_peer_claims)
    first = await claim(repo, now=now, limit=1)
    assert [item["batch_id"] for item in first] == ["a"]
    assert [item["batch_id"] for item in peer_claims] == ["b"]
    assert await claim(repo, now=now, limit=1) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("repo", ["postgres"], indirect=True)
async def test_claim_skips_locked_prefix_in_one_query(repo):
    now = datetime.now(UTC)
    engine = get_engine().sync_engine
    statements = []

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    async with get_session_factory().begin() as holder:
        for start, size in ((0, 1), (1, 10)):
            for i in range(start, size):
                key = f"locked-{i}"
                await create(repo, [{"key": key, "prompt": key}], batch_id=key, submission_key=key)
            await holder.execute(select(SubagentBatchRow.id).with_for_update())
            statements.clear()
            event.listen(engine, "before_cursor_execute", record_statement)
            try:
                async with asyncio.timeout(10):
                    assert await claim(repo, now=now, limit=1) == []
            finally:
                event.remove(engine, "before_cursor_execute", record_statement)
            assert len(statements) == 1

        await create(repo, [{"key": "ready", "prompt": "ready"}], batch_id="ready")
        assert [item["batch_id"] for item in await claim(repo, now=now, limit=1)] == ["ready"]


@pytest.mark.asyncio
async def test_claim_scans_past_a_full_batch_to_fill_one_slot(repo):
    await create(repo, [{"key": "a", "prompt": "A"}], batch_id="a", max_running_items=1)
    now = datetime.now(UTC)
    assert [item["batch_id"] for item in await claim(repo, now=now, limit=1)] == ["a"]
    await create(repo, [{"key": "b", "prompt": "B"}], batch_id="b", submission_key="run:b")
    # Tied creation times must advance by ID past the full parent.
    async with get_session_factory().begin() as session:
        await session.execute(update(SubagentBatchRow).values(created_at=now))
    assert [item["batch_id"] for item in await claim(repo, now=now, limit=1)] == ["b"]


@pytest.mark.asyncio
async def test_ready_dependency_starts_before_unrelated_item_finishes_and_survives_reopen(repo):
    await create(
        repo,
        [
            {"key": "d", "prompt": "Combine A and B", "depends_on": ["a", "b"]},
            {"key": "a", "prompt": "Read sales"},
            {"key": "b", "prompt": "Read risks"},
            {"key": "c", "prompt": "Wait for independent appendix"},
        ],
    )
    running = {item["item_key"]: item for item in await claim(repo)}
    assert set(running) == {"a", "b", "c"}
    await finish(repo, running["a"])
    assert await claim(repo) == []
    await finish(repo, running["b"])
    reopened = SubagentBatchRepository(get_session_factory())
    ready = await claim(reopened)
    assert [item["item_key"] for item in ready] == ["d"]
    rows = await reopened.list_items("batch", user_id="owner")
    assert next(item for item in rows if item["item_key"] == "c")["status"] == "leased"
    assert next(item for item in rows if item["item_key"] == "d")["attempt"] == 1


@pytest.mark.asyncio
async def test_failed_prerequisite_blocks_descendants_but_keeps_independent_work(repo):
    await create(
        repo,
        [
            {"key": "a", "prompt": "Missing source"},
            {"key": "d", "prompt": "Requires A", "depends_on": ["a"]},
            {"key": "e", "prompt": "Requires D", "depends_on": ["d"]},
            {"key": "c", "prompt": "Independent work"},
        ],
    )
    running = {item["item_key"]: item for item in await claim(repo)}
    assert set(running) == {"a", "c"}
    await finish(repo, running["a"], succeeded=False)
    assert await claim(repo) == []
    await finish(repo, running["c"])
    batch = await repo.get_batch("batch", user_id="owner")
    assert batch["counts"]["failed"] == 3
    assert batch["counts"]["succeeded"] == 1
    rows = await repo.list_items("batch", user_id="owner")
    assert all(item["attempt"] == 0 for item in rows if item["item_key"] in {"d", "e"})

    # A manual retry still affects just A. Only an explicit request releases D.
    a = running["a"]["id"]
    assert await repo.retry_item("batch", a, user_id="owner")
    await finish(repo, (await claim(repo))[0])
    assert await claim(repo) == []
    assert await repo.resume_dependents("batch", a, thread_id="thread", user_id="owner") == 1
    reopened = await repo.get_batch("batch", user_id="owner")
    assert reopened["status"] == "queued" and reopened["completed_at"] is None
    (d,) = await claim(repo)
    assert d["item_key"] == "d" and d["attempt"] == 1
    await finish(repo, d)
    assert await claim(repo) == []
    assert await repo.resume_dependents("batch", a, thread_id="thread", user_id="owner") == 0
    assert await repo.resume_dependents("batch", d["id"], thread_id="thread", user_id="owner") == 1
    assert [item["item_key"] for item in await claim(repo)] == ["e"]


@pytest.mark.asyncio
async def test_resume_dependents_rechecks_all_inputs_and_preserves_executed_failures(repo):
    await create(
        repo,
        [
            {"key": "a", "prompt": "A"},
            {"key": "b", "prompt": "B"},
            {"key": "c", "prompt": "C"},
            {"key": "both", "prompt": "Join", "depends_on": ["a", "b"]},
            {"key": "capped", "prompt": "Needs C", "depends_on": ["a", "c"]},
            {"key": "ready", "prompt": "Use A", "depends_on": ["a"]},
        ],
    )
    inputs = {item["item_key"]: item for item in await claim(repo)}
    for key in ("a", "b"):
        await finish(repo, inputs[key], succeeded=False)
    await finish(repo, inputs["c"], stop_reason="turn_capped")
    assert await claim(repo) == []

    async def resume(key):
        return await repo.resume_dependents("batch", inputs[key]["id"], thread_id="thread", user_id="owner")

    assert await resume("c") is None
    for key, expected in (("a", "ready"), ("b", "both")):
        assert await repo.retry_item("batch", inputs[key]["id"], user_id="owner")
        await finish(repo, (await claim(repo))[0])
        assert sorted(await asyncio.gather(resume("a"), resume(key))) == [0, 1]
        (child,) = await claim(repo)
        assert child["item_key"] == expected
        await finish(repo, child, succeeded=False, error="A prerequisite did not complete successfully")
    before = await repo.list_items("batch", user_id="owner", include_result=True)
    assert await resume("a") == 0
    assert await repo.list_items("batch", user_id="owner", include_result=True) == before
    assert await claim(repo) == []


async def _retry_prerequisite(repo, *, keep_running=False, continuation=None):
    items = [{"key": "a", "prompt": "A"}, {"key": "b", "prompt": "B", "depends_on": ["a"]}]
    if keep_running:
        items.append({"key": "c", "prompt": "Independent"})
    await create(repo, items, continuation=continuation)
    a = (await claim(repo))[0]
    await finish(repo, a, succeeded=False)
    assert await claim(repo) == []
    assert await repo.retry_item("batch", a["id"], user_id="owner")
    await finish(repo, (await claim(repo))[0])
    return a["id"]


@pytest.mark.asyncio
async def test_resume_dependents_rolls_back_child_and_parent_on_failure(repo):
    source = await _retry_prerequisite(repo)
    batch = await repo.get_batch("batch", user_id="owner")
    rows = await repo.list_items("batch", user_id="owner")
    engine = get_engine().sync_engine

    def interrupt(_connection, _cursor, statement, *_args):
        if statement.lower().startswith("update subagent_batches "):
            raise RuntimeError("interrupted reopen")

    event.listen(engine, "after_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="interrupted reopen"):
            await repo.resume_dependents("batch", source, thread_id="thread", user_id="owner")
    finally:
        event.remove(engine, "after_cursor_execute", interrupt)
    assert await repo.get_batch("batch", user_id="owner") == batch
    assert await repo.list_items("batch", user_id="owner") == rows
    assert await repo.resume_dependents("batch", source, thread_id="thread", user_id="owner") == 1


@pytest.mark.asyncio
async def test_resume_dependents_rejects_legacy_failures_after_migration(repo):
    source = await _retry_prerequisite(repo)
    engine = get_engine()
    async with engine.connect() as connection:
        schema = await connection.scalar(text("SELECT current_schema()")) if engine.dialect.name == "postgresql" else ""
    config = bootstrap._get_alembic_config(engine, postgres_schema=schema)
    await asyncio.to_thread(command.downgrade, config, "0068_coordination_parent_thread")
    async with engine.connect() as connection:
        columns = await connection.run_sync(lambda sync: inspect(sync).get_columns("subagent_batch_items"))
        assert all(column["name"] != "dependency_state" for column in columns)
    await asyncio.to_thread(command.upgrade, config, "head")
    assert await repo.resume_dependents("batch", source, user_id="owner", thread_id="thread") == 0
    a, b = await repo.list_items("batch", user_id="owner", include_result=True)
    assert a["result"] == "A useful result" and b["status"] == "failed" and b["attempt"] == 0
    assert await repo.retry_item("batch", b["id"], user_id="owner")
    assert [item["item_key"] for item in await claim(repo)] == ["b"]


@pytest.mark.asyncio
@pytest.mark.parametrize("repo", ["sqlite"], indirect=True)
async def test_resume_fences_a_stale_individual_retry(repo):
    source = await _retry_prerequisite(repo)
    _, child = await repo.list_items("batch", user_id="owner")

    async def release_then_fail():
        assert await repo.resume_dependents("batch", source, user_id="owner", thread_id="thread") == 1
        (running,) = await claim(repo)
        assert await finish(repo, running, succeeded=False, error="Failed after writing")

    stale = SubagentBatchRepository(lambda: RetrySession(repo._sf(), after_read=release_then_fail))
    assert await stale.retry_item("batch", child["id"], user_id="owner") is None
    assert await repo.resume_dependents("batch", source, user_id="owner", thread_id="thread") == 0
    assert await claim(repo) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["pause", "cancel", "continuation"])
async def test_resume_dependents_respects_batch_controls(repo, control):
    source = await _retry_prerequisite(repo, keep_running=True, continuation={"prompt": "Summarize"} if control == "continuation" else None)
    if control == "pause":
        await repo.pause_batch("batch", user_id="owner")
    elif control == "cancel":
        await repo.cancel_batch("batch", user_id="owner")
    before = await repo.get_batch("batch", user_id="owner")
    rows = await repo.list_items("batch", user_id="owner")
    assert await repo.resume_dependents("batch", source, thread_id="thread", user_id="owner") is None
    assert await repo.get_batch("batch", user_id="owner") == before
    assert await repo.list_items("batch", user_id="owner") == rows
    if control == "pause":
        await repo.resume_batch("batch", user_id="owner")
        assert await repo.resume_dependents("batch", source, thread_id="thread", user_id="owner") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["pause_batch", "cancel_batch"])
async def test_concurrent_control_cannot_be_undone_by_resume_dependents(repo, control):
    source = await _retry_prerequisite(repo, keep_running=True)
    count, _ = await asyncio.gather(
        repo.resume_dependents("batch", source, thread_id="thread", user_id="owner"),
        getattr(repo, control)("batch", user_id="owner"),
    )
    assert count in (None, 1)
    paused = control == "pause_batch"
    assert (await repo.get_batch("batch", user_id="owner"))["status"] == ("paused" if paused else "cancelled")
    _, child, _ = await repo.list_items("batch", user_id="owner")
    assert child["status"] == ("failed" if count is None else "pending" if paused else "cancelled")
    assert await claim(repo) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery_policy", ["retry", "conservative"])
@pytest.mark.parametrize("failure", ["final", "provider", "paused-expiry"])
async def test_manual_retry_before_next_poll_keeps_descendants_failed(repo, failure, recovery_policy):
    await create(
        repo,
        [{"key": "a", "prompt": "Read A"}, {"key": "b", "prompt": "Use A", "depends_on": ["a"]}, {"key": "c", "prompt": "Use B", "depends_on": ["b"]}],
        recovery_policy=recovery_policy,
    )
    now = datetime.now(UTC)
    item = (await claim(repo, now=now))[0]
    if failure == "paused-expiry":
        await repo.pause_batch("batch", user_id="owner")
        assert await claim(repo, now=now + timedelta(seconds=121)) == []
    elif failure == "provider":
        assert await repo.requeue_item_after_provider_outage(item["id"], lease_owner="worker", error="Unavailable", now=now, refund_attempt=False)
    else:
        assert await finish(repo, item, succeeded=False)

    assert await repo.retry_item("batch", item["id"], user_id="owner")
    if failure == "paused-expiry":
        await repo.resume_batch("batch", user_id="owner")
    retry = (await claim(repo))[0]
    assert retry["item_key"] == "a"
    assert await finish(repo, retry)
    assert await claim(repo) == []
    rows = await repo.list_items("batch", user_id="owner")
    assert [(row["item_key"], row["status"], row["attempt"]) for row in rows] == [("a", "succeeded", 1), ("b", "failed", 0), ("c", "failed", 0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("repo", ["postgres"], indirect=True)
async def test_promotion_query_count_is_independent_of_live_window(repo):
    engine = get_engine().sync_engine
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    totals = []
    for window in (1, 100):
        key = f"batch-{window}"
        items = [{"key": f"item-{i}", "prompt": "Read"} for i in range(102)]
        items[0]["depends_on"] = ["item-1"]
        await create(repo, items, batch_id=key, submission_key=key, max_live_items=window, max_running_items=1)
        statements.clear()
        event.listen(engine, "before_cursor_execute", record)
        try:
            claimed = await claim(repo, limit=1)
        finally:
            event.remove(engine, "before_cursor_execute", record)
        totals.append(len(statements))
        assert [(row["position"], row["attempt"]) for row in claimed] == [(1, 1)]
        rows = await repo.list_items(key, user_id="owner", limit=102)
        assert [row["status"] for row in rows] == ["pending", "leased"] + ["queued"] * (window - 1) + ["pending"] * (101 - window)
        await repo.cancel_batch(key, user_id="owner")

    assert totals[1] == totals[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("repo", ["postgres"], indirect=True)
async def test_promotion_skips_locked_item_and_fills_only_free_slots(repo):
    await create(repo, [{"key": str(i), "prompt": "Read"} for i in range(5)], max_live_items=2, max_running_items=1)
    async with get_session_factory().begin() as holder:
        await holder.execute(select(SubagentBatchItemRow.id).where(SubagentBatchItemRow.position == 0).with_for_update())
        async with asyncio.timeout(10):
            claimed = await claim(repo, limit=1)
        assert [row["position"] for row in claimed] == [1]
    rows = await repo.list_items("batch", user_id="owner")
    assert [row["status"] for row in rows] == ["pending", "leased", "queued", "pending", "pending"]


@pytest.mark.asyncio
async def test_items_and_dependencies_inserted_across_chunks_keep_order_and_edges(repo, monkeypatch):
    # Large batches are inserted in chunks so the event loop is not held for
    # the whole batch; a chunk boundary must not lose, reorder or detach rows.
    from deerflow.persistence.subagent_batches import sql

    monkeypatch.setattr(sql, "_ITEM_INSERT_CHUNK", 2)
    items = [{"key": "s0", "prompt": "Start", "acceptance_criteria": ["file:/mnt/user-data/outputs/s0.md non-empty"]}]
    items += [{"key": f"s{n}", "prompt": f"Step {n}", "depends_on": [f"s{n - 1}"]} for n in range(1, 5)]
    items.append({"key": "end", "prompt": "Combine", "depends_on": ["s2", "s3", "s4"]})
    batch = await create(repo, items)
    assert batch["total_items"] == 6
    assert batch["counts"]["pending"] == 6
    rows = await repo.list_items("batch", user_id="owner")
    assert [(item["position"], item["item_key"]) for item in rows] == list(enumerate(item["key"] for item in items))
    assert rows[0]["acceptance_criteria"] == ["file:/mnt/user-data/outputs/s0.md non-empty"]
    assert rows[1]["acceptance_criteria"] is None
    for step in [f"s{n}" for n in range(5)]:
        ready = await claim(repo)
        assert [item["item_key"] for item in ready] == [step]
        await finish(repo, ready[0])
    assert [item["item_key"] for item in await claim(repo)] == ["end"]


@pytest.mark.asyncio
@pytest.mark.parametrize("dependencies", [["missing"], ["a"], ["b"]])
async def test_invalid_dependencies_are_rejected_before_any_batch_is_saved(repo, dependencies):
    items = [{"key": "a", "prompt": "A", "depends_on": dependencies}, {"key": "b", "prompt": "B", "depends_on": ["a"]}]
    with pytest.raises(ValueError):
        await create(repo, items)
    assert await repo.get_batch("batch", user_id="owner") is None


@pytest.mark.asyncio
async def test_cancelled_batch_does_not_release_waiting_dependencies(repo):
    await create(
        repo,
        [
            {"key": "done", "prompt": "Already has a result"},
            {"key": "failed", "prompt": "Source unavailable"},
            {"key": "running", "prompt": "Worker started"},
            {"key": "leased", "prompt": "Worker claimed"},
            {"key": "queued", "prompt": "Ready for a worker"},
            {"key": "waiting", "prompt": "Wait for the running item", "depends_on": ["running"]},
        ],
        max_live_items=5,
        max_running_items=4,
    )
    now = datetime(2026, 1, 1, tzinfo=UTC)
    claimed = {item["item_key"]: item for item in await claim(repo, now=now, limit=4)}
    artifact = {"path": "reports/done.md"}
    assert await finish(repo, claimed["done"], result_artifact=artifact, completed_at=now)
    assert await finish(repo, claimed["failed"], succeeded=False, completed_at=now)
    running = claimed["running"]
    assert await repo.mark_item_running(running["id"], lease_owner="worker", now=now)
    await create(repo, [{"key": "unrelated", "prompt": "Another batch"}], batch_id="other", submission_key="run:other")

    before = {item["item_key"]: item for item in await repo.list_items("batch", user_id="owner", include_result=True)}
    assert {key: item["status"] for key, item in before.items()} == {
        "done": "succeeded",
        "failed": "failed",
        "running": "running",
        "leased": "leased",
        "queued": "queued",
        "waiting": "pending",
    }
    assert before["done"]["result"] == "A useful result"
    assert before["done"]["result_artifact"] == artifact
    assert before["failed"]["error"] == "Source unavailable"
    other_before = await repo.get_batch("other", user_id="owner")
    other_items_before = await repo.list_items("other", user_id="owner", include_result=True)

    assert await repo.cancel_batch("missing", user_id="owner") is None
    assert await repo.cancel_batch("batch", user_id="other-owner") is None

    statements = []
    engine = get_engine().sync_engine

    def capture(_connection, _cursor, statement, _parameters, _context, executemany):
        statements.append((" ".join(statement.lower().split()), executemany))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        cancelled = await repo.cancel_batch("batch", user_id="owner")
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    item_table = SubagentBatchItemRow.__tablename__
    assert [many for sql, many in statements if sql.startswith(f"update {item_table} ")] == [False]
    item_reads = [sql.split(" from ", 1)[0] for sql, _ in statements if re.search(rf"\bfrom {item_table}\b", sql)]
    assert all(re.fullmatch(rf"select {item_table}\.status, count\(\*\)( as \w+)?", columns) for columns in item_reads), item_reads

    assert cancelled["status"] == "cancelled"
    assert cancelled["counts"] == {"pending": 0, "queued": 0, "leased": 0, "running": 0, "succeeded": 1, "failed": 1, "cancelled": 4}
    assert not await finish(repo, running, result="Late result", result_artifact={"path": "reports/late.md"})
    assert await repo.renew_item_lease(running["id"], lease_owner="worker", lease_seconds=120, now=now + timedelta(seconds=1)) == {"valid": False, "cancel_requested": True}

    after = {item["item_key"]: item for item in await repo.list_items("batch", user_id="owner", include_result=True)}
    assert after["done"] == before["done"]
    assert after["failed"] == before["failed"]
    assert await repo.get_batch("batch", user_id="owner") == cancelled
    assert await repo.get_batch("other", user_id="owner") == other_before
    assert await repo.list_items("other", user_id="owner", include_result=True) == other_items_before

    async with get_session_factory()() as session:
        rows = await session.scalars(select(SubagentBatchItemRow).where(SubagentBatchItemRow.batch_id == "batch"))
        persisted = {row.item_key: row for row in rows}
    cancel_time = datetime.fromisoformat(cancelled["completed_at"])
    for key in ("running", "leased", "queued", "waiting"):
        row = persisted[key]
        assert row.status == "cancelled"
        assert row.error == "Cancelled by user"
        assert row.cancel_requested_at is not None
        assert row.cancel_requested_at == row.updated_at == row.completed_at
        assert row.cancel_requested_at.replace(tzinfo=UTC) == cancel_time
        assert row.lease_owner is None and row.lease_expires_at is None
        assert row.result is None and row.result_artifact is None

    assert await repo.cancel_batch("batch", user_id="owner") is not None
    assert {item["item_key"]: item for item in await repo.list_items("batch", user_id="owner", include_result=True)} == after
    assert [item["batch_id"] for item in await claim(repo)] == ["other"]


@pytest.mark.asyncio
async def test_batch_cancel_rolls_back_after_item_update(repo):
    await create(repo, [{"key": "a", "prompt": "A"}], continuation={"prompt": "Summarize"})
    now = datetime(2026, 1, 1, tzinfo=UTC)
    item = (await claim(repo, now=now))[0]
    batch_before = await repo.get_batch("batch", user_id="owner")
    assert batch_before["continuation_status"] == "pending"
    items_before = await repo.list_items("batch", user_id="owner", include_result=True)

    engine = get_engine().sync_engine
    updated_rows = []
    error = RuntimeError("Cancel interrupted after item update")
    item_table = SubagentBatchItemRow.__tablename__

    def fail_after_item_update(_connection, cursor, statement, _parameters, _context, _executemany):
        if statement.lower().startswith(f"update {item_table} "):
            updated_rows.append(cursor.rowcount)
            raise error

    event.listen(engine, "after_cursor_execute", fail_after_item_update)
    try:
        with pytest.raises(RuntimeError) as exc:
            await repo.cancel_batch("batch", user_id="owner")
    finally:
        event.remove(engine, "after_cursor_execute", fail_after_item_update)

    assert exc.value is error
    assert updated_rows == [1]
    reopened = SubagentBatchRepository(get_session_factory())
    assert await reopened.get_batch("batch", user_id="owner") == batch_before
    assert await reopened.list_items("batch", user_id="owner", include_result=True) == items_before
    async with get_session_factory()() as session:
        persisted = await session.get(SubagentBatchItemRow, item["id"])
    assert persisted is not None
    assert persisted.cancel_requested_at is None
    assert persisted.lease_owner == "worker"
    assert persisted.lease_expires_at is not None
    assert persisted.lease_expires_at.replace(tzinfo=UTC) == now + timedelta(seconds=120)


@pytest.mark.asyncio
async def test_capped_attempt_can_retry_before_releasing_its_dependent(repo):
    await create(repo, [{"key": "a", "prompt": "A"}, {"key": "b", "prompt": "Use A", "depends_on": ["a"]}], max_attempts=3)
    first = (await claim(repo))[0]
    await finish(repo, first, succeeded=False, stop_reason="turn_capped", error="No usable partial result")
    retry = (await claim(repo))[0]
    assert retry["item_key"] == "a" and retry["attempt"] == 2
    await finish(repo, retry)
    ready = await claim(repo)
    assert [item["item_key"] for item in ready] == ["b"]
    assert ready[0]["attempt"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("independent", [False, True])
async def test_paused_batch_propagates_capped_result_without_another_poll(repo, independent):
    items = [{"key": "a", "prompt": "Read A"}, {"key": "b", "prompt": "Use A", "depends_on": ["a"]}, {"key": "d", "prompt": "Use B", "depends_on": ["b"]}]
    if independent:
        items.append({"key": "c", "prompt": "Independent work"})
    await create(repo, items, max_live_items=1, continuation={"prompt": "Summarize"})
    (item,) = await claim(repo)
    assert item["item_key"] == "a"
    await repo.pause_batch("batch", user_id="owner")
    assert await finish(repo, item, stop_reason="turn_capped")

    # A paused batch with no expired lease gets no further item poll.
    rows = await repo.list_items("batch", user_id="owner", include_result=True)
    assert rows[0]["status"] == "succeeded" and rows[0]["result"] == "A useful result"
    assert [(row["status"], row["attempt"]) for row in rows[1:3]] == [("failed", 0), ("failed", 0)]
    batch = await repo.get_batch("batch", user_id="owner")
    assert batch["status"] == ("paused" if independent else "completed")
    if independent:
        assert rows[3]["status"] == "pending"
    followups = await repo.claim_continuations(now=datetime.now(UTC), lease_owner="lead", lease_seconds=120)
    assert [entry["id"] for entry in followups] == ([] if independent else ["batch"])


@pytest.mark.asyncio
async def test_capped_result_fails_descendants_but_outage_pause_holds_followup_until_resume(repo):
    items = [{"key": "a", "prompt": "Read A"}, {"key": "b", "prompt": "Use A", "depends_on": ["a"]}, {"key": "d", "prompt": "Use B", "depends_on": ["b"]}]
    items.extend({"key": key, "prompt": key} for key in ("x", "y", "z"))
    await create(repo, items, max_live_items=4, max_running_items=4, continuation={"prompt": "Summarize"})
    now = datetime.now(UTC)
    running = {item["item_key"]: item for item in await claim(repo, now=now, limit=4)}
    # Three independent attempts exhaust their budgets while A is still running.
    for key in ("x", "y", "z"):
        assert await repo.requeue_item_after_provider_outage(running[key]["id"], lease_owner="worker", error="Unavailable", now=now, refund_attempt=False)
    paused = await repo.get_batch("batch", user_id="owner")
    assert paused["status"] == "paused" and paused["pause_reason"]

    assert await finish(repo, running["a"], stop_reason="turn_capped")
    batch = await repo.get_batch("batch", user_id="owner")
    rows = await repo.list_items("batch", user_id="owner")
    assert {row["item_key"] for row in rows if row["status"] == "failed"} == {"b", "d", "x", "y", "z"}
    assert batch["counts"]["succeeded"] == 1
    assert batch["status"] == "paused" and batch["completed_at"] is None
    assert batch["pause_reason"] == paused["pause_reason"]
    assert await repo.claim_continuations(now=datetime.now(UTC), lease_owner="lead", lease_seconds=120) == []

    resumed = await repo.resume_batch("batch", user_id="owner")
    assert resumed["status"] == "completed" and resumed["completed_at"] is not None
    (followup,) = await repo.claim_continuations(now=datetime.now(UTC), lease_owner="lead", lease_seconds=120)
    assert followup["id"] == "batch"
