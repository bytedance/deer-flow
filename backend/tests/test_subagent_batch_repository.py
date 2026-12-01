import asyncio
import re
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from support.subagent_batches import RetrySession, finalize_item, item_state
from support.subagent_batches import batch_repository as batch_repository
from support.subagent_batches import create_batch as _create
from support.subagent_batches import fail_first_item as _fail_first_item

from deerflow.config.database_config import DatabaseConfig
from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY
from deerflow.persistence.engine import close_engine, get_engine, get_session_factory, init_engine_from_config
from deerflow.persistence.extension_leases.model import ExtensionExecutionLeaseRow
from deerflow.persistence.subagent_batches import SubagentBatchRepository
from deerflow.persistence.subagent_batches.model import SubagentBatchItemRow, SubagentBatchRow

_MISSING = object()


@pytest_asyncio.fixture(autouse=True)
async def _close_engine() -> None:
    yield
    await close_engine()


async def _repo(tmp_path) -> SubagentBatchRepository:
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    sf = get_session_factory()
    assert sf is not None
    return SubagentBatchRepository(sf)


@pytest.mark.asyncio
async def test_claim_separates_total_live_leased_and_running(tmp_path) -> None:
    repo = await _repo(tmp_path)
    created = await _create(repo)
    assert created["counts"]["pending"] == 4

    now = datetime.now(UTC)
    claimed = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=10)
    assert len(claimed) == 1
    assert claimed[0]["status"] == "leased"

    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None
    assert batch["counts"] == {
        "pending": 2,
        "queued": 1,
        "leased": 1,
        "running": 0,
        "succeeded": 0,
        "failed": 0,
        "cancelled": 0,
    }
    assert await repo.mark_item_running(claimed[0]["id"], lease_owner="worker-1", now=now)

    while_full = await repo.claim_items(
        now=now + timedelta(seconds=1),
        lease_owner="worker-2",
        lease_seconds=60,
        limit=10,
    )
    assert while_full == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thread_incarnation", "expected_present"),
    [
        ("incarnation-1", True),
        (None, True),
        (_MISSING, False),
    ],
)
async def test_claim_preserves_thread_incarnation_presence(
    tmp_path,
    thread_incarnation,
    expected_present,
) -> None:
    repo = await _repo(tmp_path)
    execution_spec = {
        "subagent_config": {
            "name": "general-purpose",
            "description": "test",
        },
    }
    if thread_incarnation is not _MISSING:
        execution_spec[THREAD_INCARNATION_CONTEXT_KEY] = thread_incarnation
    await repo.create_batch(
        batch_id="batch-1",
        user_id="user-1",
        thread_id="thread-1",
        run_id="run-1",
        tool_call_id="call-1",
        submission_key="run-1:call-1",
        title="Incarnation persistence",
        subagent_type="general-purpose",
        items=[{"key": "item-1", "prompt": "Process item"}],
        max_live_items=1,
        max_running_items=1,
        max_attempts=1,
        execution_spec=execution_spec,
    )

    claimed = await repo.claim_items(
        now=datetime.now(UTC),
        lease_owner="worker-1",
        lease_seconds=60,
        limit=1,
    )

    assert len(claimed) == 1
    restored_spec = claimed[0]["batch"]["execution_spec"]
    assert (THREAD_INCARNATION_CONTEXT_KEY in restored_spec) is expected_present
    if expected_present:
        assert restored_spec[THREAD_INCARNATION_CONTEXT_KEY] == thread_incarnation


@pytest.mark.asyncio
async def test_expired_lease_is_recovered_with_stable_item_identity(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1)
    now = datetime.now(UTC)
    first = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=30, limit=1)

    reclaimed = await repo.claim_items(
        now=now + timedelta(seconds=31),
        lease_owner="worker-2",
        lease_seconds=30,
        limit=1,
    )
    assert len(reclaimed) == 1
    assert reclaimed[0]["id"] == first[0]["id"]
    assert reclaimed[0]["item_key"] == "item-0"
    assert reclaimed[0]["attempt"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("succeed_sibling", "expected_status"),
    [(False, "failed"), (True, "completed")],
)
async def test_exhausted_expired_lease_terminalizes_batch(tmp_path, succeed_sibling: bool, expected_status: str) -> None:
    repo = await _repo(tmp_path)
    count = 2 if succeed_sibling else 1
    await _create(repo, count=count, max_live=count, max_running=count, max_attempts=1)
    now = datetime.now(UTC)
    claimed = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=30, limit=count)
    assert len(claimed) == count

    if succeed_sibling:
        assert await repo.finalize_item(
            claimed[0]["id"],
            lease_owner="worker-1",
            succeeded=True,
            result="done",
            result_preview="done",
            result_truncated=False,
            error=None,
            stop_reason=None,
            token_usage=None,
            model_name=None,
            completed_at=now + timedelta(seconds=1),
        )

    assert (
        await repo.claim_items(
            now=now + timedelta(seconds=31),
            lease_owner="worker-2",
            lease_seconds=30,
            limit=count,
        )
        == []
    )
    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None
    assert batch["counts"]["failed"] == 1
    assert batch["status"] == expected_status
    assert batch["completed_at"] is not None

    retried = await repo.retry_item("batch-1", claimed[-1]["id"], user_id="user-1")
    assert retried is not None and retried["status"] == "pending"
    reopened = await repo.get_batch("batch-1", user_id="user-1")
    assert reopened is not None
    assert reopened["status"] == "queued"
    assert reopened["completed_at"] is None


@pytest.mark.asyncio
async def test_finalize_retries_then_terminalizes_and_completes_batch(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1)
    now = datetime.now(UTC)
    first = (await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1))[0]
    await repo.finalize_item(
        first["id"],
        lease_owner="worker-1",
        succeeded=False,
        result=None,
        result_preview=None,
        result_truncated=False,
        error="temporary",
        stop_reason=None,
        token_usage=None,
        model_name="model-a",
        completed_at=now,
    )
    item = (await repo.list_items("batch-1", user_id="user-1"))[0]
    assert item["status"] == "queued"

    second = (await repo.claim_items(now=now + timedelta(seconds=1), lease_owner="worker-2", lease_seconds=60, limit=1))[0]
    await repo.finalize_item(
        second["id"],
        lease_owner="worker-2",
        succeeded=True,
        result="done",
        result_preview="done",
        result_truncated=False,
        error=None,
        stop_reason=None,
        token_usage={"total_tokens": 12},
        model_name="model-a",
        completed_at=now + timedelta(seconds=2),
    )
    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None
    assert batch["status"] == "completed"
    assert batch["counts"]["succeeded"] == 1


@pytest.mark.asyncio
async def test_pause_resume_cancel_and_owner_scope(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=2, max_live=2, max_running=1)
    paused = await repo.pause_batch("batch-1", user_id="user-1")
    assert paused is not None and paused["status"] == "paused"
    assert await repo.claim_items(now=datetime.now(UTC), lease_owner="worker", lease_seconds=60, limit=1) == []
    resumed = await repo.resume_batch("batch-1", user_id="user-1")
    assert resumed is not None and resumed["status"] == "queued"
    cancelled = await repo.cancel_batch("batch-1", user_id="user-1")
    assert cancelled is not None and cancelled["status"] == "cancelled"
    assert cancelled["counts"]["cancelled"] == 2
    assert await repo.get_batch("batch-1", user_id="other") is None


@pytest.mark.asyncio
async def test_retry_item_keeps_paused_batch_paused_until_resume(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=3, max_live=3, max_running=3, max_attempts=1)
    now = datetime.now(UTC)
    failed = (await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1))[0]
    await repo.finalize_item(
        failed["id"],
        lease_owner="worker-1",
        succeeded=False,
        result=None,
        result_preview=None,
        result_truncated=False,
        error="permanent",
        stop_reason=None,
        token_usage=None,
        model_name="model-a",
        completed_at=now,
    )
    paused = await repo.pause_batch("batch-1", user_id="user-1")
    assert paused is not None and paused["status"] == "paused"
    assert await repo.claim_items(now=now + timedelta(seconds=1), lease_owner="worker-2", lease_seconds=60, limit=10) == []

    retried = await repo.retry_item("batch-1", failed["id"], user_id="user-1")

    assert retried is not None
    assert retried["status"] == "pending"
    assert retried["attempt"] == 0
    assert retried["error"] is None
    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None and batch["status"] == "paused"
    assert batch["counts"]["pending"] == 1
    assert batch["counts"]["queued"] == 2
    assert await repo.claim_items(now=now + timedelta(seconds=2), lease_owner="worker-2", lease_seconds=60, limit=10) == []

    await close_engine()
    repo = await _repo(tmp_path)
    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None and batch["status"] == "paused"

    resumed = await repo.resume_batch("batch-1", user_id="user-1")
    assert resumed is not None and resumed["status"] == "queued"
    claimed = await repo.claim_items(now=now + timedelta(seconds=3), lease_owner="worker-3", lease_seconds=60, limit=10)
    assert len(claimed) == 3
    assert failed["id"] in {item["id"] for item in claimed}


@pytest.mark.asyncio
async def test_retry_item_in_running_batch_keeps_batch_schedulable(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=3, max_live=3, max_running=3, max_attempts=1)
    now = datetime.now(UTC)
    failed = (await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1))[0]
    await repo.finalize_item(
        failed["id"],
        lease_owner="worker-1",
        succeeded=False,
        result=None,
        result_preview=None,
        result_truncated=False,
        error="permanent",
        stop_reason=None,
        token_usage=None,
        model_name="model-a",
        completed_at=now,
    )
    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None and batch["status"] == "running"

    retried = await repo.retry_item("batch-1", failed["id"], user_id="user-1")

    assert retried is not None and retried["status"] == "pending"
    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None and batch["status"] == "queued"
    claimed = await repo.claim_items(now=now + timedelta(seconds=1), lease_owner="worker-2", lease_seconds=60, limit=10)
    assert len(claimed) == 3
    assert failed["id"] in {item["id"] for item in claimed}


async def _assert_cancel_kept(repo: SubagentBatchRepository, failed: dict, now: datetime) -> None:
    items = await repo.list_items("batch-1", user_id="user-1")
    retried = next(item for item in items if item["id"] == failed["id"])
    assert retried["status"] == "failed"
    assert retried["error"] == "permanent"
    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None and batch["status"] == "cancelled"
    assert batch["completed_at"] is not None
    assert batch["counts"]["pending"] == 0
    assert await repo.claim_items(now=now, lease_owner="worker-2", lease_seconds=60, limit=10) == []


@pytest.mark.asyncio
async def test_retry_item_does_not_reopen_cancelled_batch(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=3, max_live=3, max_running=3, max_attempts=1)
    now = datetime.now(UTC)
    failed = await _fail_first_item(repo, now)
    cancelled = await repo.cancel_batch("batch-1", user_id="user-1")
    assert cancelled is not None and cancelled["status"] == "cancelled"

    assert await repo.retry_item("batch-1", failed["id"], user_id="user-1") is None

    await _assert_cancel_kept(repo, failed, now + timedelta(seconds=1))


@pytest.mark.asyncio
async def test_retry_item_does_not_reopen_batch_cancelled_after_its_read(tmp_path) -> None:
    # SQLite ignores FOR UPDATE, so the cancel can commit after retry_item has
    # read the batch as running. (On PostgreSQL the row lock blocks the cancel.)
    repo = await _repo(tmp_path)
    await _create(repo, count=3, max_live=3, max_running=3, max_attempts=1)
    now = datetime.now(UTC)
    failed = await _fail_first_item(repo, now)
    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None and batch["status"] == "running"
    sessions = get_session_factory()
    racing = SubagentBatchRepository(lambda: RetrySession(sessions(), lambda: repo.cancel_batch("batch-1", user_id="user-1")))

    assert await racing.retry_item("batch-1", failed["id"], user_id="user-1") is None

    await _assert_cancel_kept(repo, failed, now + timedelta(seconds=1))


@pytest.mark.asyncio
async def test_cancel_terminalizes_in_flight_items_and_fences_stale_completion(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1)
    now = datetime.now(UTC)
    claimed = (await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1))[0]
    assert await repo.mark_item_running(claimed["id"], lease_owner="worker-1", now=now)

    cancelled = await repo.cancel_batch("batch-1", user_id="user-1")

    assert cancelled is not None
    assert cancelled["counts"]["cancelled"] == 1
    item = (await repo.list_items("batch-1", user_id="user-1"))[0]
    assert item["status"] == "cancelled"
    assert not await repo.finalize_item(
        claimed["id"],
        lease_owner="worker-1",
        succeeded=True,
        result="late result",
        result_preview="late result",
        result_truncated=False,
        error=None,
        stop_reason=None,
        token_usage=None,
        model_name="model-a",
        completed_at=now + timedelta(seconds=1),
    )


@pytest.mark.asyncio
async def test_executor_admission_failure_requeues_without_consuming_attempt(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1)
    now = datetime.now(UTC)
    first = (await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1))[0]
    assert first["attempt"] == 1

    assert await repo.requeue_item_after_admission_failure(
        first["id"],
        lease_owner="worker-1",
        error="Process-wide subagent capacity is full",
        now=now,
    )
    queued = (await repo.list_items("batch-1", user_id="user-1"))[0]
    assert queued["status"] == "queued"
    assert queued["attempt"] == 0

    second = (await repo.claim_items(now=now + timedelta(seconds=1), lease_owner="worker-2", lease_seconds=60, limit=1))[0]
    assert second["attempt"] == 1


@pytest.mark.asyncio
async def test_all_failed_items_mark_batch_failed(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1, max_attempts=1)
    now = datetime.now(UTC)
    item = (await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1))[0]

    assert await repo.finalize_item(
        item["id"],
        lease_owner="worker-1",
        succeeded=False,
        result=None,
        result_preview=None,
        result_truncated=False,
        error="permanent",
        stop_reason=None,
        token_usage=None,
        model_name="model-a",
        completed_at=now,
    )
    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None
    assert batch["status"] == "failed"


@pytest.mark.asyncio
async def test_public_projections_omit_execution_context_and_full_results(tmp_path) -> None:
    repo = await _repo(tmp_path)
    created = await _create(repo, count=1, max_live=1, max_running=1)
    assert "execution_spec" not in created
    assert "user_id" not in created
    assert "submission_key" not in created
    assert "run_id" not in created
    assert "tool_call_id" not in created

    now = datetime.now(UTC)
    item = (await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1))[0]
    assert await repo.finalize_item(
        item["id"],
        lease_owner="worker-1",
        succeeded=True,
        result="full private result",
        result_preview="preview",
        result_truncated=False,
        error=None,
        stop_reason=None,
        token_usage=None,
        model_name="model-a",
        completed_at=now,
    )

    public_batch = await repo.get_batch("batch-1", user_id="user-1")
    assert public_batch is not None
    assert "execution_spec" not in public_batch
    public_item = (await repo.list_items("batch-1", user_id="user-1"))[0]
    assert public_item["result_preview"] == "preview"
    assert "result" not in public_item
    assert "lease_owner" not in public_item
    export_item = (await repo.list_items("batch-1", user_id="user-1", include_result=True))[0]
    assert export_item["result"] == "full private result"


@pytest.mark.asyncio
async def test_item_list_selects_only_the_heavy_columns_it_returns(tmp_path) -> None:
    # The workspace polls this list every 2 s. Selecting whole rows decoded
    # every full report and evidence artifact only to return their previews.
    repo = await _repo(tmp_path)
    await _create(repo, count=1)
    statements = []
    sync_engine = get_engine().sync_engine
    listener = lambda *args, **kwargs: statements.append(args[2])  # noqa: E731
    event.listen(sync_engine, "before_cursor_execute", listener)
    try:
        public_items = await repo.list_items("batch-1", user_id="user-1")
        full_items = await repo.list_items("batch-1", user_id="user-1", include_result=True, include_prompt=True)
    finally:
        event.remove(sync_engine, "before_cursor_execute", listener)

    item_columns = [set(re.findall(r"subagent_batch_items\.(\w+)", statement)) for statement in statements if "FROM subagent_batch_items" in statement]
    heavy_columns = {"prompt", "result", "result_artifact"}
    assert len(item_columns) == 2
    assert not heavy_columns & item_columns[0]
    assert heavy_columns <= item_columns[1]
    assert "result_preview" in public_items[0]
    assert full_items[0]["prompt"] == "Process 0"
    assert full_items[0]["result"] is None


@pytest.mark.asyncio
async def test_duplicate_submission_key_returns_original_batch(tmp_path) -> None:
    repo = await _repo(tmp_path)
    original = await _create(repo, count=1)
    duplicate = await repo.create_batch(
        batch_id="batch-2",
        user_id="user-1",
        thread_id="thread-1",
        run_id="run-1",
        tool_call_id="call-1",
        submission_key="run-1:call-1",
        title="Duplicate retry",
        subagent_type="general-purpose",
        items=[{"key": "different", "prompt": "Must not be inserted"}],
        max_live_items=1,
        max_running_items=1,
        max_attempts=2,
        execution_spec={"subagent_config": {"name": "general-purpose", "description": "test"}},
    )

    assert duplicate["id"] == original["id"] == "batch-1"
    items = await repo.list_items("batch-1", user_id="user-1", include_prompt=True)
    assert items is not None
    assert [item["item_key"] for item in items] == ["item-0"]


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_repository", ["sqlite"], indirect=True)
@pytest.mark.parametrize("winner_status", ["running", "succeeded", "failed"])
async def test_stale_retry_preserves_new_attempt_and_continuation(batch_repository, winner_status):
    repo = batch_repository
    await _create(repo, count=1, max_attempts=1, continuation={"prompt": "Summarize"})
    item = await _fail_first_item(repo, datetime.now(UTC))
    assert len(await repo.claim_continuations(now=datetime.now(UTC), lease_owner="old-followup", lease_seconds=30)) == 1
    sessions = repo._sf
    before = {}

    async def advance_winner():
        assert await repo.retry_item("batch-1", item["id"], user_id="user-1") is not None
        assert not await repo.finish_continuation("batch-1", lease_owner="old-followup", status="dispatched", run_id="stale-followup")
        claimed = await repo.claim_items(now=datetime.now(UTC), lease_owner="winner", lease_seconds=60, limit=1)
        assert [row["id"] for row in claimed] == [item["id"]]
        assert await repo.mark_item_running(item["id"], lease_owner="winner", now=datetime.now(UTC))
        if winner_status != "running":
            assert await finalize_item(repo, item["id"], owner="winner", succeeded=winner_status == "succeeded")
            assert len(await repo.claim_continuations(now=datetime.now(UTC), lease_owner="new-followup", lease_seconds=30)) == 1
        before["item"] = await item_state(sessions, item["id"])
        before["batch"] = await repo.get_batch("batch-1", user_id="user-1")
        async with sessions() as session:
            before["fence"] = dict((await session.execute(select(ExtensionExecutionLeaseRow.__table__))).mappings().one())

    stale = SubagentBatchRepository(lambda: RetrySession(sessions(), after_read=advance_winner))
    assert await stale.retry_item("batch-1", item["id"], user_id="user-1") is None
    assert before["item"]["status"] == winner_status
    assert await item_state(sessions, item["id"]) == before["item"]
    assert await repo.get_batch("batch-1", user_id="user-1") == before["batch"]
    async with sessions() as session:
        assert dict((await session.execute(select(ExtensionExecutionLeaseRow.__table__))).mappings().one()) == before["fence"]
    assert not await finalize_item(repo, item["id"], owner="worker-1", succeeded=True)
    if winner_status == "running":
        assert await repo.renew_item_lease(item["id"], lease_owner="winner", lease_seconds=60, now=datetime.now(UTC)) == {"valid": True, "cancel_requested": False}
    elif winner_status == "failed":
        assert await repo.retry_item("batch-1", item["id"], user_id="user-1") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_repository", ["sqlite"], indirect=True)
async def test_retry_of_another_item_preserves_running_sibling(batch_repository):
    repo = batch_repository
    await _create(repo, count=2, max_live=2, max_running=2, max_attempts=1)
    first = await _fail_first_item(repo, datetime.now(UTC))
    second = await _fail_first_item(repo, datetime.now(UTC))
    before = {}

    async def start_sibling():
        assert await repo.retry_item("batch-1", first["id"], user_id="user-1") is not None
        assert [row["id"] for row in await repo.claim_items(now=datetime.now(UTC), lease_owner="winner", lease_seconds=60, limit=1)] == [first["id"]]
        assert await repo.mark_item_running(first["id"], lease_owner="winner", now=datetime.now(UTC))
        before.update(await item_state(repo._sf, first["id"]))

    delayed = SubagentBatchRepository(lambda: RetrySession(repo._sf(), after_read=start_sibling))
    assert (await delayed.retry_item("batch-1", second["id"], user_id="user-1"))["status"] == "pending"
    assert before["status"] == "running"
    assert await item_state(repo._sf, first["id"]) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_repository", ["postgres"], indirect=True)
async def test_retry_serializes_at_parent_before_reading_item(batch_repository, monkeypatch):
    repo = batch_repository
    await _create(repo, count=1, max_attempts=1)
    item = await _fail_first_item(repo, datetime.now(UTC))
    read, release, parent_read = asyncio.Event(), asyncio.Event(), asyncio.Event()
    tasks = []
    peer = None
    peer_pid = None
    lock_order = []
    original_get = AsyncSession.get

    async def hold_read():
        read.set()
        await asyncio.wait_for(release.wait(), 10)

    async def get(session, entity, ident, **kwargs):
        nonlocal peer_pid
        if asyncio.current_task() is peer and kwargs.get("with_for_update"):
            lock_order.append(entity)
            if entity is SubagentBatchRow:
                peer_pid = await session.scalar(text("SELECT pg_backend_pid()"))
                parent_read.set()
        return await original_get(session, entity, ident, **kwargs)

    monkeypatch.setattr(AsyncSession, "get", get)
    first = SubagentBatchRepository(lambda: RetrySession(repo._sf(), after_read=hold_read))
    try:
        tasks.append(asyncio.create_task(first.retry_item("batch-1", item["id"], user_id="user-1")))
        await asyncio.wait_for(read.wait(), 10)
        peer = asyncio.create_task(repo.retry_item("batch-1", item["id"], user_id="user-1"))
        tasks.append(peer)
        await asyncio.wait_for(parent_read.wait(), 10)
        async with asyncio.timeout(10):
            while True:
                async with repo._sf() as session:
                    waiting = await session.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE pid=:pid AND wait_event_type='Lock'"), {"pid": peer_pid})
                if waiting:
                    break
                await asyncio.sleep(0.01)
        assert lock_order == [SubagentBatchRow]
        release.set()
        accepted, duplicate = await asyncio.wait_for(asyncio.gather(*tasks), 10)
        assert accepted["status"] == "pending"
        assert duplicate is None
        assert lock_order == [SubagentBatchRow, SubagentBatchItemRow]
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_repository", ["sqlite"], indirect=True)
@pytest.mark.parametrize("after_write", [False, True], ids=["after-read", "after-write"])
async def test_cancelled_retry_rolls_back_and_allows_next_request(batch_repository, after_write):
    repo = batch_repository
    await _create(repo, count=1, max_attempts=1)
    item = await _fail_first_item(repo, datetime.now(UTC))
    before = await item_state(repo._sf, item["id"])
    reached, release = asyncio.Event(), asyncio.Event()

    async def hold():
        reached.set()
        await asyncio.wait_for(release.wait(), 10)

    racing = SubagentBatchRepository(lambda: RetrySession(repo._sf(), after_read=None if after_write else hold, after_write=hold if after_write else None))
    task = asyncio.create_task(racing.retry_item("batch-1", item["id"], user_id="user-1"))
    try:
        await asyncio.wait_for(reached.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await item_state(repo._sf, item["id"]) == before
        assert await repo.retry_item("batch-1", item["id"], user_id="user-1") is not None
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
