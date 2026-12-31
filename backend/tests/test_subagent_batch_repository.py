import asyncio
import re
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from alembic import command
from langchain_core.messages import AIMessage
from sqlalchemy import event, inspect, literal, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from support.subagent_batches import RetrySession, finalize_item, item_state
from support.subagent_batches import batch_repository as batch_repository
from support.subagent_batches import create_batch as _create
from support.subagent_batches import fail_first_item as _fail_first_item

from deerflow.config.database_config import DatabaseConfig
from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY
from deerflow.persistence import bootstrap
from deerflow.persistence.engine import close_engine, get_engine, get_session_factory, init_engine_from_config
from deerflow.persistence.extension_leases.model import ExtensionExecutionLeaseRow
from deerflow.persistence.subagent_batches import SubagentBatchRepository
from deerflow.persistence.subagent_batches.model import SubagentBatchItemRow, SubagentBatchRow
from deerflow.persistence.subagent_batches.sql import (
    _PROVIDER_UNAVAILABLE_STREAK_KEY,
    MAX_ITEM_PROVIDER_RETRIES,
    _effective_batch_claim_turn,
    provider_backoff_delay,
)
from deerflow.subagents.provider_failures import is_provider_outage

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


async def _finalize(repo: SubagentBatchRepository, item_id: str, owner: str, *, succeeded: bool, token_usage, at: datetime, missing_usage=None) -> None:
    assert await repo.finalize_item(
        item_id,
        lease_owner=owner,
        succeeded=succeeded,
        result="done" if succeeded else None,
        result_preview="done" if succeeded else None,
        result_truncated=False,
        error=None if succeeded else "temporary",
        stop_reason=None,
        token_usage=token_usage,
        missing_usage=missing_usage,
        model_name="model-a",
        completed_at=at,
    )


@pytest.mark.asyncio
async def test_finalize_accumulates_token_usage_over_retried_attempts(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1, max_attempts=4)
    start = datetime.now(UTC)
    [unmetered] = await _claim_one(repo, start, owner="worker-0")
    await _finalize(repo, unmetered["id"], "worker-0", succeeded=False, token_usage=None, missing_usage={"provider-a": 1}, at=start)
    assert (await repo.list_items("batch-1", user_id="user-1"))[0]["token_usage"] is None

    now = start + timedelta(days=1)
    first = (await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1))[0]
    await _finalize(repo, first["id"], "worker-1", succeeded=False, token_usage={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}, missing_usage={"model-a": 1}, at=now)
    # An attempt without usage (the service's exception path) keeps what is stored.
    second = (await repo.claim_items(now=now + timedelta(seconds=1), lease_owner="worker-2", lease_seconds=60, limit=1))[0]
    await _finalize(repo, second["id"], "worker-2", succeeded=False, token_usage=None, at=now + timedelta(seconds=2))
    third = (await repo.claim_items(now=now + timedelta(seconds=3), lease_owner="worker-3", lease_seconds=60, limit=1))[0]
    await _finalize(repo, third["id"], "worker-3", succeeded=True, token_usage={"input_tokens": 40, "output_tokens": 5, "total_tokens": 45}, at=now + timedelta(seconds=4))

    item = (await repo.list_items("batch-1", user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    usage = item["token_usage"]
    assert {key: usage[key] for key in ("input_tokens", "output_tokens", "total_tokens")} == {"input_tokens": 140, "output_tokens": 25, "total_tokens": 165}
    # Each attempt with usage is kept with its time and model; the one without usage adds nothing.
    assert [(attempt["at"], attempt["by_model"]) for attempt in usage["attempts"]] == [
        (now.isoformat(), {"model-a": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}}),
        ((now + timedelta(seconds=4)).isoformat(), {"model-a": {"input_tokens": 40, "output_tokens": 5, "total_tokens": 45}}),
    ]
    assert "_missing_usage" not in usage
    retry, final = await repo.list_item_token_usage(user_id="user-1", thread_id="thread-1")
    assert (retry["at"], retry["total_tokens"]) == (now, 120)
    assert (final["at"], final["total_tokens"]) == (now + timedelta(seconds=4), 45)
    priced = await repo.list_item_token_usage(user_id="user-1", include_missing=True)
    mixed = {"at": now, "item_id": first["id"], "model_name": "model-a", "missing_usage_calls": 1}
    assert [row for row in priced if "missing_usage_calls" in row] == [{"at": start, "item_id": unmetered["id"], "model_name": "provider-a", "missing_usage_calls": 1}, mixed]
    assert await repo.list_item_token_usage(user_id="user-1", updated_since=now, include_missing=True) == [retry, final, mixed]
    assert await repo.list_item_token_usage(user_id="user-1", updated_since=final["at"]) == [final]


@pytest.mark.asyncio
async def test_manual_retry_adds_to_the_failed_attempts_token_usage(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1, max_attempts=1)
    now = datetime.now(UTC)
    failed = (await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1))[0]
    await _finalize(repo, failed["id"], "worker-1", succeeded=False, token_usage={"total_tokens": 70}, at=now)
    assert (await repo.list_items("batch-1", user_id="user-1"))[0]["status"] == "failed"

    assert await repo.retry_item("batch-1", failed["id"], user_id="user-1") is not None
    again = (await repo.claim_items(now=now + timedelta(seconds=1), lease_owner="worker-2", lease_seconds=60, limit=1))[0]
    await _finalize(repo, again["id"], "worker-2", succeeded=True, token_usage={"total_tokens": 30}, at=now + timedelta(seconds=2))

    assert (await repo.list_items("batch-1", user_id="user-1"))[0]["token_usage"]["total_tokens"] == 100
    # The failed attempt's tokens stay dated when they were spent, not when the retry ran.
    usage = await repo.list_item_token_usage(user_id="user-1")
    assert [(entry["at"], entry["total_tokens"]) for entry in usage] == [(now, 70), (now + timedelta(seconds=2), 30)]
    assert [entry["total_tokens"] for entry in await repo.list_item_token_usage(user_id="user-1", updated_since=now + timedelta(seconds=1))] == [30]


@pytest.mark.asyncio
async def test_item_token_usage_lists_items_with_usage_by_owner_thread_and_time(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=2, max_live=2, max_running=2)
    now = datetime.now(UTC)
    claimed = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=2)
    # Only the first item has finished; the second is still leased and has no usage.
    await _finalize(repo, claimed[0]["id"], "worker-1", succeeded=True, token_usage={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}, at=now)

    usage = await repo.list_item_token_usage(user_id="user-1", thread_id="thread-1")
    assert [{key: entry[key] for key in ("item_id", "model_name", "input_tokens", "output_tokens", "total_tokens", "cache_read_tokens")} for entry in usage] == [
        {"item_id": claimed[0]["id"], "model_name": "model-a", "input_tokens": 100, "output_tokens": 20, "total_tokens": 120, "cache_read_tokens": 0}
    ]
    assert usage[0]["at"] == now
    assert await repo.list_item_token_usage(user_id=None) == usage
    assert await repo.list_item_token_usage(user_id="user-2") == []
    assert await repo.list_item_token_usage(user_id="user-1", thread_id="thread-2") == []
    assert await repo.list_item_token_usage(user_id="user-1", updated_since=datetime.now(UTC) + timedelta(hours=1)) == []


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
async def test_repeated_provider_unavailability_pauses_durable_batch(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=5, max_live=5, max_running=5, max_attempts=2)
    now = datetime.now(UTC)
    claimed = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=3)
    assert len(claimed) == 3

    for index, item in enumerate(claimed):
        assert await repo.finalize_item(
            item["id"],
            lease_owner="worker-1",
            succeeded=False,
            result=None,
            result_preview=None,
            result_truncated=False,
            error="The configured LLM provider is temporarily unavailable.",
            stop_reason=None,
            token_usage=None,
            model_name="model-a",
            completed_at=now + timedelta(seconds=index + 1),
            provider_unavailable=True,
        )

    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None
    assert batch["status"] == "paused"
    assert batch["pause_reason"] == "Provider unavailable after 3 consecutive subagent item failures. Resume after the model endpoint recovers."
    items = await repo.list_items("batch-1", user_id="user-1")
    assert items is not None
    assert sum(item["attempt"] == 1 for item in items) == 3
    assert all(item["status"] != "failed" for item in items)
    assert await repo.claim_items(now=now + timedelta(seconds=4), lease_owner="worker-2", lease_seconds=60, limit=10) == []

    await close_engine()
    repo = await _repo(tmp_path)
    recovered = await repo.get_batch("batch-1", user_id="user-1")
    assert recovered is not None and recovered["status"] == "paused"
    assert recovered["pause_reason"] == batch["pause_reason"]


@pytest.mark.asyncio
async def test_outage_pause_waits_for_resume_before_dispatching_continuation(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(
        repo,
        count=4,
        max_live=4,
        max_running=4,
        max_attempts=1,
        continuation={"prompt": "Summarize completed work"},
    )
    now = datetime.now(UTC)
    claimed = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=4)
    assert len(claimed) == 4

    for index, item in enumerate(claimed):
        assert await repo.finalize_item(
            item["id"],
            lease_owner="worker-1",
            succeeded=False,
            result=None,
            result_preview=None,
            result_truncated=False,
            error="The configured LLM provider is temporarily unavailable.",
            stop_reason=None,
            token_usage=None,
            model_name="model-a",
            completed_at=now + timedelta(seconds=index + 1),
            provider_unavailable=True,
        )
        batch = await repo.get_batch("batch-1", user_id="user-1")
        assert batch is not None
        if index < 2:
            assert batch["status"] == "running"
        else:
            assert batch["status"] == "paused"

    assert await repo.claim_continuations(now=now + timedelta(seconds=5), lease_owner="worker-2", lease_seconds=60) == []

    resumed = await repo.resume_batch("batch-1", user_id="user-1")
    assert resumed is not None and resumed["status"] == "failed"
    continuations = await repo.claim_continuations(now=now + timedelta(seconds=6), lease_owner="worker-2", lease_seconds=60)
    assert [batch["id"] for batch in continuations] == ["batch-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True], ids=["pause", "resume"])
async def test_sqlite_lease_recovery_observes_concurrent_outage_control(tmp_path, resume) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=4, max_live=4, max_running=4, max_attempts=1, continuation={"prompt": "Summarize"})
    now = datetime.now(UTC) - timedelta(seconds=10)
    assert len(await repo.claim_items(now=now, lease_owner="lost", lease_seconds=5, limit=1)) == 1
    first, second, third = await repo.claim_items(now=now, lease_owner="worker", lease_seconds=60, limit=3)

    async def outage(item, at):
        assert await repo.requeue_item_after_provider_outage(item["id"], lease_owner="worker", error="Unavailable", now=at, refund_attempt=False)

    await outage(first, now)
    await outage(second, now)
    if resume:
        await outage(third, now)

    # Commit the pause or resume in a second session after recovery reads the
    # parent but before it writes the last expired item.
    observed = None

    class RecoverySession(AsyncSession):
        async def execute(self, statement, *args, **kwargs):
            nonlocal observed
            result = await super().execute(statement, *args, **kwargs)
            if observed is None and statement.is_select and statement.column_descriptions[0].get("entity") is SubagentBatchRow:
                if resume:
                    await repo.resume_batch("batch-1", user_id="user-1")
                else:
                    await outage(third, now + timedelta(seconds=7))
                observed = await repo.get_batch("batch-1", user_id="user-1")
            return result

    recovery = SubagentBatchRepository(async_sessionmaker(get_engine(), class_=RecoverySession, expire_on_commit=False))
    assert await _claim_one(recovery, now + timedelta(seconds=6)) == []
    assert observed is not None and observed["status"] == ("queued" if resume else "paused")
    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch["counts"]["failed"] == 4
    assert batch["status"] == ("failed" if resume else "paused")
    if not resume:
        assert batch["pause_reason"] == observed["pause_reason"]
        assert batch["completed_at"] is None
        assert await repo.claim_continuations(now=datetime.now(UTC), lease_owner="lead", lease_seconds=60) == []
        await repo.resume_batch("batch-1", user_id="user-1")
    claimed = await repo.claim_continuations(now=datetime.now(UTC), lease_owner="lead", lease_seconds=60)
    assert [row["id"] for row in claimed] == ["batch-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_repository", ["sqlite"], indirect=True)
async def test_concurrent_provider_failures_pause_batch(batch_repository, monkeypatch) -> None:
    repo = batch_repository
    await _create(repo, count=5, max_live=5, max_running=5, max_attempts=2)
    now = datetime.now(UTC)
    claimed = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=3)
    assert len(claimed) == 3
    barrier = asyncio.Barrier(3)
    original_read = repo._owned_item_for_update

    async def read_before_any_write(*args, **kwargs):
        rows = await original_read(*args, **kwargs)
        await asyncio.wait_for(barrier.wait(), timeout=10)
        return rows

    monkeypatch.setattr(repo, "_owned_item_for_update", read_before_any_write)
    tasks = [
        asyncio.create_task(
            repo.finalize_item(
                item["id"],
                lease_owner="worker-1",
                succeeded=False,
                result=None,
                result_preview=None,
                result_truncated=False,
                error="Provider unavailable",
                stop_reason=None,
                token_usage=None,
                model_name="test-model",
                completed_at=now,
                provider_unavailable=True,
            )
        )
        for item in claimed
    ]
    try:
        assert all(await asyncio.wait_for(asyncio.gather(*tasks), timeout=15))
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None and batch["status"] == "paused"
    assert "3 consecutive" in batch["pause_reason"]
    assert await repo.claim_items(now=now, lease_owner="worker-2", lease_seconds=60, limit=5) == []


@pytest.mark.asyncio
async def test_success_resets_provider_unavailability_streak(batch_repository) -> None:
    repo = batch_repository
    await _create(repo, count=4, max_live=4, max_running=1, max_attempts=2)
    now = datetime.now(UTC)

    async def finish_next(index: int, *, succeeded: bool, provider_unavailable: bool = False) -> None:
        item = (await repo.claim_items(now=now + timedelta(seconds=index), lease_owner=f"worker-{index}", lease_seconds=60, limit=1))[0]
        assert await repo.finalize_item(
            item["id"],
            lease_owner=f"worker-{index}",
            succeeded=succeeded,
            result="done" if succeeded else None,
            result_preview="done" if succeeded else None,
            result_truncated=False,
            error=None if succeeded else "provider failure",
            stop_reason=None,
            token_usage=None,
            model_name="model-a",
            completed_at=now + timedelta(seconds=index + 1),
            provider_unavailable=provider_unavailable,
        )

    await finish_next(1, succeeded=False, provider_unavailable=True)
    await finish_next(2, succeeded=False, provider_unavailable=True)
    await finish_next(3, succeeded=True)
    await finish_next(4, succeeded=False, provider_unavailable=True)
    await finish_next(5, succeeded=False, provider_unavailable=True)

    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None and batch["status"] != "paused"
    assert await repo.claim_items(now=now + timedelta(seconds=6), lease_owner="worker-6", lease_seconds=60, limit=1)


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
async def test_thread_batch_list_groups_counts_for_the_requested_page(batch_repository, monkeypatch):
    repo = batch_repository
    for key in ("a", "b", "c"):
        await repo.create_batch(
            batch_id=key,
            user_id="owner",
            thread_id="thread",
            run_id="run",
            tool_call_id=key,
            submission_key=f"run:{key}",
            title=key,
            subagent_type="general-purpose",
            items=[{"key": str(i), "prompt": key} for i in range(3)],
            max_live_items=2,
            max_running_items=1,
            max_attempts=1,
            execution_spec={},
        )
    claims = await repo.claim_items(now=datetime.now(UTC), lease_owner="worker", lease_seconds=60, limit=2)
    assert [item["batch_id"] for item in claims] == ["a", "b"]
    expected = [await repo.get_batch(key, user_id="owner") for key in ("c", "b", "a")]
    statements = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        assert await repo.list_by_thread("thread", user_id="owner", limit=2) == expected[:2]
        assert len(statements) == 2
        statements.clear()
        assert await repo.list_by_thread("thread", user_id="other") == []
        assert len(statements) == 1

        # Exercise a partial final chunk without inserting thousands of batches.
        monkeypatch.setattr("deerflow.persistence.subagent_batches.sql._BATCH_COUNT_CHUNK", 2)
        statements.clear()
        assert await repo.list_by_thread("thread", user_id="owner", limit=3) == expected
        assert len(statements) == 3
    finally:
        event.remove(engine, "before_cursor_execute", record)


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
async def test_create_independent_batch_counts_pending_items_without_autoflush(tmp_path) -> None:
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    session_factory = async_sessionmaker(get_engine(), autoflush=False, expire_on_commit=False)
    repo = SubagentBatchRepository(session_factory)

    created = await _create(repo, count=1)
    stored = await repo.get_batch(created["id"], user_id="user-1")

    assert stored is not None
    assert created["counts"]["pending"] == stored["counts"]["pending"] == 1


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
    failure_time = datetime.now(UTC)
    item = await _fail_first_item(repo, failure_time)
    original = await item_state(repo._sf, item["id"])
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
            assert await finalize_item(repo, item["id"], owner="winner", succeeded=winner_status == "succeeded", at=failure_time, error="new failure")
            assert len(await repo.claim_continuations(now=datetime.now(UTC), lease_owner="new-followup", lease_seconds=30)) == 1
        before["item"] = await item_state(sessions, item["id"])
        if winner_status == "failed":
            # The retry has exhausted the same budget at the same wall-clock time.
            for field in ("attempt", "completed_at", "updated_at"):
                assert before["item"][field] == original[field]
            assert before["item"]["error"] == "new failure"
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
        assert (await item_state(sessions, item["id"]))["retry_generation"] == 2


@pytest.mark.asyncio
async def test_retry_generation_migration_preserves_legacy_failed_item(batch_repository):
    repo = batch_repository
    await _create(repo, count=1, max_attempts=1)
    item = await _fail_first_item(repo, datetime.now(UTC))
    engine = get_engine()
    backend = "postgres" if engine.dialect.name == "postgresql" else "sqlite"
    async with engine.connect() as connection:
        schema = await connection.scalar(text("SELECT current_schema()")) if backend == "postgres" else ""
    config = bootstrap._get_alembic_config(engine, postgres_schema=schema)
    await asyncio.to_thread(command.downgrade, config, "0064_coordination_channel_origin")
    async with engine.connect() as connection:
        columns = await connection.run_sync(lambda sync: inspect(sync).get_columns("subagent_batch_items"))
        assert all(column["name"] != "retry_generation" for column in columns)
    await asyncio.to_thread(command.upgrade, config, "0065_batch_item_retry_generation")
    async with engine.connect() as connection:
        legacy = (await connection.execute(text("SELECT status, attempt, error, retry_generation FROM subagent_batch_items WHERE id=:id"), {"id": item["id"]})).one()
        assert tuple(legacy) == ("failed", 1, "permanent", None)
    # Current repositories require the complete current schema, including
    # recovery metadata introduced after the retry-generation revision.
    await asyncio.to_thread(command.upgrade, config, "head")
    legacy = await item_state(repo._sf, item["id"])
    assert (legacy["status"], legacy["attempt"], legacy["error"], legacy["retry_generation"]) == ("failed", 1, "permanent", None)
    retried = await repo.retry_item("batch-1", item["id"], user_id="user-1")
    assert (retried["status"], retried["attempt"]) == ("pending", 0)
    assert "retry_generation" not in retried
    assert (await item_state(repo._sf, item["id"]))["retry_generation"] == 1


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


@pytest.mark.asyncio
async def test_item_token_usage_splits_an_attempt_by_model(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1)
    now = datetime.now(UTC)
    item = (await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1))[0]
    attempt = {
        "input_tokens": 110,
        "output_tokens": 22,
        "total_tokens": 132,
        "cache_read_tokens": 60,
        "by_model": {
            "model-a": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120, "cache_read_tokens": 60},
            "summary-model": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        },
    }
    await _finalize(repo, item["id"], "worker-1", succeeded=True, token_usage=attempt, at=now)

    usage = await repo.list_item_token_usage(user_id="user-1")
    assert [(entry["model_name"], entry["total_tokens"], entry["cache_read_tokens"]) for entry in usage] == [("model-a", 120, 60), ("summary-model", 12, 0)]
    stored = (await repo.list_items("batch-1", user_id="user-1"))[0]["token_usage"]
    assert "by_model" not in stored
    assert stored["cache_read_tokens"] == 60


async def _claim_one(repo, at, owner="worker-1"):
    return await repo.claim_items(now=at, lease_owner=owner, lease_seconds=60, limit=1)


def test_backoff_doubles_per_outage_and_stops_at_the_ceiling() -> None:
    assert provider_backoff_delay(1) == timedelta(seconds=30)
    assert provider_backoff_delay(2) == timedelta(seconds=60)
    assert provider_backoff_delay(3) == timedelta(seconds=120)
    assert provider_backoff_delay(6) == timedelta(seconds=960)
    assert provider_backoff_delay(20) == timedelta(seconds=1800)
    # A retry count that never got recorded still waits instead of hammering.
    assert provider_backoff_delay(0) == timedelta(seconds=30)


@pytest.mark.asyncio
async def test_outage_requeues_with_a_wait_and_keeps_the_attempt(batch_repository) -> None:
    repo = batch_repository
    await _create(repo, count=1, max_live=1, max_running=1)
    now = datetime.now(UTC)
    first = (await _claim_one(repo, now))[0]
    assert first["attempt"] == 1
    assert await repo.mark_item_dispatch_started(first["id"], lease_owner="worker-1", now=now)

    assert await repo.requeue_item_after_provider_outage(
        first["id"],
        lease_owner="worker-1",
        error="The configured LLM provider is temporarily unavailable after multiple retries.",
        now=now,
    )

    waiting = await item_state(repo._sf, first["id"])
    assert (waiting["status"], waiting["attempt"], waiting["provider_retries"]) == ("pending", 0, 1)
    assert waiting["not_before"] is not None
    assert waiting["attempt_id"] is None and waiting["dispatch_started_at"] is None

    # The scheduler ticks during the wait and must leave the item alone.
    assert await _claim_one(repo, now + timedelta(seconds=1), owner="worker-2") == []
    assert await _claim_one(repo, now + timedelta(seconds=29), owner="worker-2") == []

    # Once the wait elapses the item is claimable again, still on attempt one.
    second = (await _claim_one(repo, now + timedelta(seconds=31), owner="worker-2"))[0]
    assert second["id"] == first["id"]
    assert second["attempt"] == 1
    assert second["attempt_id"] != first["attempt_id"]


@pytest.mark.asyncio
async def test_backoff_waits_need_only_one_poll_query(batch_repository) -> None:
    repo = batch_repository
    await _create(repo, count=1, max_live=1, max_running=1)
    now = datetime(2040, 1, 1, tzinfo=UTC)
    (item,) = await _claim_one(repo, now)
    assert await repo.requeue_item_after_provider_outage(item["id"], lease_owner="worker-1", error="502 Bad Gateway", now=now)
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        for seconds in (1, 2, 29):
            statements.clear()
            assert await _claim_one(repo, now + timedelta(seconds=seconds)) == []
            assert len(statements) == 1, statements
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(await _claim_one(repo, now + timedelta(seconds=30))) == 1


@pytest.mark.asyncio
async def test_each_consecutive_outage_doubles_the_wait(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1)
    at = datetime.now(UTC)

    for outage in (1, 2, 3):
        claim = await _claim_one(repo, at)
        assert claim, f"item should be claimable for outage {outage}"
        item_id = claim[0]["id"]
        assert await repo.requeue_item_after_provider_outage(item_id, lease_owner="worker-1", error="provider unavailable", now=at)
        delay = provider_backoff_delay(outage)
        # One second short of the wait is still too early.
        assert await _claim_one(repo, at + delay - timedelta(seconds=1)) == []
        at = at + delay

    state = await item_state(repo._sf, item_id)
    assert (state["status"], state["provider_retries"]) == ("pending", 3)


@pytest.mark.asyncio
async def test_a_streak_of_outages_pauses_the_batch_in_the_same_write(tmp_path) -> None:
    """Three outages in a row stop the queue, not just the item that hit them.

    One execution slot is the shape that hid this: the failed item was handed
    back with a wait, and the next item started on the very next tick against
    the same dead endpoint. The batch streak and the item backoff therefore have
    to be written together — an item that waits without the streak looks
    patient while the batch spends itself one item at a time.
    """
    repo = await _repo(tmp_path)
    await _create(repo, count=4, max_live=4, max_running=1, max_attempts=2)
    at = datetime.now(UTC)
    backed_off: list[str] = []

    for outage in range(1, 4):
        claim = await _claim_one(repo, at)
        assert len(claim) == 1, f"one slot means one item per tick: {claim}"
        backed_off.append(claim[0]["id"])
        assert await repo.requeue_item_after_provider_outage(
            claim[0]["id"],
            lease_owner="worker-1",
            error="The configured LLM provider is temporarily unavailable.",
            now=at,
        )
        waiting = await item_state(repo._sf, claim[0]["id"])
        assert (waiting["status"], waiting["attempt"]) == ("pending", 0)
        assert waiting["not_before"] is not None

        batch = await repo.get_batch("batch-1", user_id="user-1")
        assert batch is not None
        # Two outages are a blip; the third is a service that is not coming back.
        assert (batch["status"] == "paused") is (outage == 3)
        at = at + timedelta(seconds=1)

    # Paused is not a hint: the fourth item does not start even once every
    # wait has elapsed, because the batch itself is out of the queue.
    assert await _claim_one(repo, at + timedelta(hours=1), owner="worker-2") == []

    resumed = await repo.resume_batch("batch-1", user_id="user-1")
    assert resumed is not None
    assert resumed["status"] == "queued"

    # The first three are still inside their waits, so resume hands out the
    # item that never ran instead of replaying the ones that already failed.
    claim = await _claim_one(repo, at, owner="worker-2")
    assert len(claim) == 1
    assert claim[0]["id"] not in backed_off


@pytest.mark.asyncio
async def test_a_rate_limited_item_waits_without_pausing_the_batch(tmp_path) -> None:
    """The wait is about this item; the pause is a claim about the endpoint.

    A 429 says this item can come back later. It does not say the endpoint is
    down for everyone, so the batch keeps handing out its other items while
    this one waits — the two judgements are separate on purpose.
    """
    repo = await _repo(tmp_path)
    await _create(repo, count=4, max_live=4, max_running=1, max_attempts=2)
    at = datetime.now(UTC)

    for _ in range(3):
        claim = await _claim_one(repo, at)
        assert len(claim) == 1
        assert await repo.requeue_item_after_provider_outage(
            claim[0]["id"],
            lease_owner="worker-1",
            error="Rate limit exceeded",
            now=at,
            pauses_batch=False,
        )
        at = at + timedelta(seconds=1)

    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None
    assert batch["status"] == "running"
    async with repo._sf() as session:
        row = await session.get(SubagentBatchRow, "batch-1")
        spec = dict(row.execution_spec or {})
    assert _PROVIDER_UNAVAILABLE_STREAK_KEY not in spec

    # The fourth item still gets its turn: three rate limits did not stop the
    # queue, they only made three items wait.
    assert len(await _claim_one(repo, at)) == 1


@pytest.mark.asyncio
async def test_due_retries_share_the_live_window(batch_repository) -> None:
    repo = batch_repository
    await _create(repo, count=5, max_live=1, max_running=1)
    now = datetime.now(UTC)
    attempts = []
    for offset in range(5):
        at = now + timedelta(seconds=offset)
        item = (await _claim_one(repo, at))[0]
        attempts.append(item["id"])
        assert await repo.requeue_item_after_provider_outage(item["id"], lease_owner="worker-1", error="429", now=at, pauses_batch=False)

    assert len(set(attempts)) == 5
    assert await _claim_one(repo, now + timedelta(seconds=29)) == []
    # All five waits have expired, but only one retry at a time can go live.
    due = now + timedelta(seconds=36)
    for index, item_id in enumerate(attempts):
        retry = (await _claim_one(repo, due))[0]
        assert (retry["id"], retry["attempt"]) == (item_id, 1)
        batch = await repo.get_batch("batch-1", user_id="user-1")
        counts = batch["counts"]
        assert (counts["pending"], counts["queued"], counts["leased"]) == (4 - index, 0, 1)
        assert await finalize_item(repo, item_id, owner="worker-1", succeeded=True, at=due)


@pytest.mark.asyncio
async def test_sqlite_rechecks_capacity_if_another_worker_promotes_a_retry(tmp_path, monkeypatch) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=2, max_live=1, max_running=1)
    now = datetime.now(UTC)
    first = (await _claim_one(repo, now))[0]
    assert await repo.requeue_item_after_provider_outage(first["id"], lease_owner="worker-1", error="429", now=now, pauses_batch=False)
    due = now + timedelta(seconds=31)

    # SQLite leaves the first worker's count unlocked. Let another worker
    # take the slot for the due retry before the first selects pending work.
    stale = SubagentBatchRepository(repo._sf)
    read_counts = stale._counts
    winner = []

    async def claim_after_count(session, batch_id):
        counts = await read_counts(session, batch_id)
        if not winner:
            winner.extend(await _claim_one(repo, due, owner="worker-2"))
        return counts

    monkeypatch.setattr(stale, "_counts", claim_after_count)
    assert await _claim_one(stale, due) == []
    assert [item["id"] for item in winner] == [first["id"]]
    batch = await repo.get_batch("batch-1", user_id="user-1")
    counts = batch["counts"]
    assert (counts["pending"], counts["queued"], counts["leased"]) == (1, 0, 1)


@pytest.mark.asyncio
async def test_sqlite_rechecks_capacity_if_another_worker_claims_the_slot(tmp_path, monkeypatch) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=3, max_live=3, max_running=1)
    now = datetime.now(UTC)
    first = (await _claim_one(repo, now))[0]
    assert await repo.requeue_item_after_admission_failure(first["id"], lease_owner="worker-1", error=None, now=now)

    # SQLite leaves the first worker's count unlocked. Let another worker take
    # the slot after the first worker's final count read, then resume it.
    stale = SubagentBatchRepository(repo._sf)
    read_counts = stale._counts
    winner = []
    calls = 0
    claim_time = now + timedelta(seconds=1)

    async def claim_after_count(session, batch_id):
        nonlocal calls
        counts = await read_counts(session, batch_id)
        calls += 1
        if calls == 2:
            winner.extend(await _claim_one(repo, claim_time, owner="worker-2"))
            assert await repo.mark_item_running(winner[0]["id"], lease_owner="worker-2", now=claim_time)
        return counts

    monkeypatch.setattr(stale, "_counts", claim_after_count)
    assert await _claim_one(stale, now + timedelta(seconds=2)) == []
    assert calls == 2
    assert [item["id"] for item in winner] == [first["id"]]
    batch = await repo.get_batch("batch-1", user_id="user-1")
    counts = batch["counts"]
    assert (counts["queued"], counts["leased"], counts["running"]) == (2, 0, 1)


@pytest.mark.asyncio
async def test_a_backing_off_item_releases_its_live_slot(tmp_path) -> None:
    """A delayed item must not starve a ready item of its live slot.

    With ``max_live_items=1`` and two items, the first item's backoff makes it
    unclaimable while its ``not_before`` is in the future. It still held the
    one live slot, so the second item stayed pending and could never start —
    the slot the delay is meant to free stayed occupied (#9022 review).
    """
    repo = await _repo(tmp_path)
    await _create(repo, count=2, max_live=1, max_running=1)
    now = datetime.now(UTC)

    first = (await _claim_one(repo, now))[0]
    assert await repo.requeue_item_after_provider_outage(
        first["id"],
        lease_owner="worker-1",
        error="Rate limit exceeded",
        now=now,
        pauses_batch=False,
    )

    # The first item is parked, but it no longer holds the slot: the second
    # item is promoted and claimable on the very next tick, without waiting out
    # the first item's backoff.
    second = (await _claim_one(repo, now + timedelta(seconds=1), owner="worker-2"))[0]
    assert second["id"] != first["id"]

    # And the parked item is not claimable until its own wait has elapsed.
    assert await _claim_one(repo, now + timedelta(seconds=29), owner="worker-3") == []


@pytest.mark.asyncio
async def test_a_rate_limit_does_not_clear_the_streak_a_real_outage_built(tmp_path) -> None:
    """A 429 is not evidence the endpoint recovered.

    The two judgements are separate, but "does not count" cannot mean "clears":
    under a mixed outage every rate limit would wipe the streak the preceding
    502s built, ``_PROVIDER_UNAVAILABLE_PAUSE_THRESHOLD`` would never be
    reached, and the batch would keep handing items to an endpoint that is
    already failing for everyone (#8972).
    """
    repo = await _repo(tmp_path)
    await _create(repo, count=6, max_live=6, max_running=1, max_attempts=2)
    at = datetime.now(UTC)

    # 502, 429, 502, 429, 502 — only the real outages count toward the pause.
    for outage, pauses_batch in ((1, True), (2, False), (3, True), (4, False), (5, True)):
        claim = await _claim_one(repo, at)
        assert len(claim) == 1, f"item {outage} should be claimable: {claim}"
        assert await repo.requeue_item_after_provider_outage(
            claim[0]["id"],
            lease_owner="worker-1",
            error="502 Bad Gateway" if pauses_batch else "Rate limit exceeded",
            now=at,
            pauses_batch=pauses_batch,
        )
        at = at + timedelta(seconds=1)
        batch = await repo.get_batch("batch-1", user_id="user-1")
        assert batch is not None
        assert batch["status"] == ("paused" if outage == 5 else "running")

    async with repo._sf() as session:
        row = await session.get(SubagentBatchRow, "batch-1")
        spec = dict(row.execution_spec or {})
    assert spec[_PROVIDER_UNAVAILABLE_STREAK_KEY] == 3


@pytest.mark.asyncio
async def test_a_cancel_that_lands_mid_outage_ends_like_any_other_cancel(batch_repository) -> None:
    """One terminal shape for a cancelled item, whichever path saw the cancel.

    ``finalize_item`` clears the wait and the outage count together; the requeue
    an outage goes through has to agree, or the same cancelled item keeps a
    leftover count depending on which writer got there first.
    """
    repo = batch_repository
    await _create(repo, count=1, max_live=1, max_running=1)
    at = datetime.now(UTC)
    item = (await _claim_one(repo, at))[0]
    assert await repo.requeue_item_after_provider_outage(item["id"], lease_owner="worker-1", error="502 Bad Gateway", now=at)

    # The second attempt is in flight when the user cancels: the flag lands
    # while the worker still owns the lease, which is the only way into the
    # requeue's cancelled branch (a batch cancel clears the lease first).
    later = at + timedelta(seconds=31)
    second = (await _claim_one(repo, later))[0]
    assert await repo.mark_item_dispatch_started(second["id"], lease_owner="worker-1", now=later)
    dispatched = await item_state(repo._sf, second["id"])
    async with repo._sf() as session:
        row = await session.get(SubagentBatchItemRow, second["id"])
        row.cancel_requested_at = later
        await session.commit()

    assert await repo.requeue_item_after_provider_outage(second["id"], lease_owner="worker-1", error="502 Bad Gateway", now=later)

    done = await item_state(repo._sf, second["id"])
    assert (done["status"], done["not_before"], done["provider_retries"]) == ("cancelled", None, 0)
    assert done["attempt_id"] == dispatched["attempt_id"]
    assert done["dispatch_started_at"] == dispatched["dispatch_started_at"]


@pytest.mark.asyncio
async def test_an_attempt_that_ran_a_tool_is_charged_instead_of_refunded(batch_repository) -> None:
    """A tool that already ran costs the attempt, so the budget still binds.

    With ``max_attempts=1`` the refunded shape let the item come back and write
    the same record a second time: the tool had run, but the outage handed the
    attempt back as if the try had never happened.
    """
    repo = batch_repository
    await _create(repo, count=1, max_live=1, max_running=1, max_attempts=1)
    now = datetime.now(UTC)
    item = (await _claim_one(repo, now))[0]
    assert await repo.mark_item_dispatch_started(item["id"], lease_owner="worker-1", now=now)
    dispatched = await item_state(repo._sf, item["id"])

    assert await repo.requeue_item_after_provider_outage(
        item["id"],
        lease_owner="worker-1",
        error="502 Bad Gateway",
        now=now,
        token_usage={
            "input_tokens": 13,
            "output_tokens": 7,
            "total_tokens": 20,
            "by_model": {"model-a": {"input_tokens": 13, "output_tokens": 7, "total_tokens": 20}},
        },
        model_name="model-a",
        refund_attempt=False,
    )

    done = await item_state(repo._sf, item["id"])
    # The attempt that ran its tool is the item's one attempt.
    assert (done["status"], done["attempt"], done["not_before"]) == ("failed", 1, None)
    assert done["attempt_id"] == dispatched["attempt_id"]
    assert done["dispatch_started_at"] == dispatched["dispatch_started_at"]
    # A spent attempt is not a wait: nothing is claimable afterwards.
    assert await _claim_one(repo, now + timedelta(hours=1), owner="worker-2") == []

    # The tokens the aborted turn spent are still the provider's bill.
    entries = await repo.list_item_token_usage(user_id="user-1")
    spent = [entry for entry in entries if entry["item_id"] == item["id"]]
    assert [(entry["input_tokens"], entry["output_tokens"]) for entry in spent] == [(13, 7)]


@pytest.mark.asyncio
async def test_a_charged_attempt_with_budget_left_waits_for_its_next_try(tmp_path) -> None:
    """Charging the attempt removes the refund, not the backoff."""
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1, max_attempts=2)
    now = datetime.now(UTC)
    item = (await _claim_one(repo, now))[0]

    assert await repo.requeue_item_after_provider_outage(
        item["id"],
        lease_owner="worker-1",
        error="502 Bad Gateway",
        now=now,
        refund_attempt=False,
    )

    waiting = await item_state(repo._sf, item["id"])
    # The claim counter is not decremented: this try was really spent.
    assert (waiting["status"], waiting["attempt"]) == ("pending", 1)
    assert waiting["not_before"] is not None
    assert await _claim_one(repo, now + timedelta(seconds=29), owner="worker-2") == []

    second = (await _claim_one(repo, now + timedelta(seconds=31), owner="worker-2"))[0]
    assert second["attempt"] == 2


@pytest.mark.asyncio
async def test_the_tokens_spent_before_the_outage_survive_the_requeue(tmp_path) -> None:
    """A tool turn that ran, then a 502 on the next one, still cost tokens.

    The requeue returns before ``finalize_item``, and ``finalize_item`` is the
    only other writer of usage — so without this write the usage views show an
    attempt that never ran, while the provider billed for it.
    """
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1)
    now = datetime.now(UTC)
    item = (await _claim_one(repo, now))[0]

    assert await repo.requeue_item_after_provider_outage(
        item["id"],
        lease_owner="worker-1",
        error="502 Bad Gateway",
        now=now,
        token_usage={
            "input_tokens": 13,
            "output_tokens": 7,
            "total_tokens": 20,
            "by_model": {"model-a": {"input_tokens": 13, "output_tokens": 7, "total_tokens": 20}},
        },
        model_name="model-a",
    )

    state = await item_state(repo._sf, item["id"])
    assert (state["status"], state["provider_retries"]) == ("pending", 1)

    entries = await repo.list_item_token_usage(user_id="user-1")
    spent = [entry for entry in entries if entry["item_id"] == item["id"]]
    assert [(entry["input_tokens"], entry["output_tokens"]) for entry in spent] == [(13, 7)]
    assert spent[0]["model_name"] == "model-a"


@pytest.mark.asyncio
async def test_a_dead_provider_still_terminalizes_the_item(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1, max_attempts=2)
    at = datetime.now(UTC)

    for _ in range(MAX_ITEM_PROVIDER_RETRIES):
        claim = await _claim_one(repo, at)
        if not claim:
            # The batch paused on the streak, which is the whole point: the
            # item only keeps counting because a resume puts it back in play.
            assert await repo.resume_batch("batch-1", user_id="user-1") is not None
            claim = await _claim_one(repo, at)
        assert claim
        item_id = claim[0]["id"]
        assert await repo.requeue_item_after_provider_outage(item_id, lease_owner="worker-1", error="provider unavailable", now=at)
        at = at + provider_backoff_delay((await item_state(repo._sf, item_id))["provider_retries"])

    survived = await item_state(repo._sf, item_id)
    assert (survived["status"], survived["attempt"]) == ("pending", 0)

    claim = await _claim_one(repo, at)
    if not claim:
        assert await repo.resume_batch("batch-1", user_id="user-1") is not None
        claim = await _claim_one(repo, at)
    assert claim
    assert await repo.requeue_item_after_provider_outage(item_id, lease_owner="worker-1", error="provider unavailable", now=at)

    # Past the cap the item is not parked forever: it fails like any other.
    dead = await item_state(repo._sf, item_id)
    assert (dead["status"], dead["error"]) == ("failed", "provider unavailable")
    assert dead["not_before"] is None
    batch = await repo.get_batch("batch-1", user_id="user-1")
    assert batch is not None
    assert batch["status"] == "failed"

    # A manual retry starts clean: no leftover wait, no leftover outage count.
    retried = await repo.retry_item("batch-1", item_id, user_id="user-1")
    assert retried is not None
    assert (retried["status"], retried["attempt"]) == ("pending", 0)
    reset = await item_state(repo._sf, item_id)
    assert (reset["not_before"], reset["provider_retries"]) == (None, 0)


@pytest.mark.asyncio
async def test_a_normal_outcome_clears_the_outage_state(tmp_path) -> None:
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1, max_attempts=2)
    now = datetime.now(UTC)
    first = (await _claim_one(repo, now))[0]
    assert await repo.requeue_item_after_provider_outage(first["id"], lease_owner="worker-1", error="unavailable", now=now)

    later = now + timedelta(seconds=31)
    second = (await _claim_one(repo, later))[0]
    assert await finalize_item(repo, second["id"], owner="worker-1", succeeded=True, at=later)

    done = await item_state(repo._sf, second["id"])
    assert (done["status"], done["not_before"], done["provider_retries"]) == ("succeeded", None, 0)


@pytest.mark.asyncio
async def test_a_plain_failure_still_retries_on_the_next_tick(tmp_path) -> None:
    """Only the outage class waits; an ordinary failure keeps its old timing."""
    repo = await _repo(tmp_path)
    await _create(repo, count=1, max_live=1, max_running=1, max_attempts=3)
    now = datetime.now(UTC)
    first = (await _claim_one(repo, now))[0]
    assert await finalize_item(repo, first["id"], owner="worker-1", at=now, error="tool crashed")

    queued_soon = await item_state(repo._sf, first["id"])
    assert (queued_soon["status"], queued_soon["attempt"], queued_soon["not_before"]) == ("queued", 1, None)
    retried = await _claim_one(repo, now + timedelta(seconds=1), owner="worker-2")
    assert retried and retried[0]["attempt"] == 2


@pytest.mark.asyncio
async def test_provider_backoff_columns_survive_a_migration_round_trip(batch_repository) -> None:
    repo = batch_repository
    await _create(repo, count=1, max_live=1, max_running=1)
    item = (await _claim_one(repo, datetime.now(UTC)))[0]

    engine = get_engine()
    backend = "postgres" if engine.dialect.name == "postgresql" else "sqlite"
    async with engine.connect() as connection:
        schema = await connection.scalar(text("SELECT current_schema()")) if backend == "postgres" else ""
    config = bootstrap._get_alembic_config(engine, postgres_schema=schema)

    await asyncio.to_thread(command.downgrade, config, "0066_coord_task_list_index")
    async with engine.connect() as connection:
        columns = await connection.run_sync(lambda sync: {column["name"] for column in inspect(sync).get_columns("subagent_batch_items")})
    assert "not_before" not in columns
    assert "provider_retries" not in columns

    await asyncio.to_thread(command.upgrade, config, "head")
    migrated = await item_state(repo._sf, item["id"])
    assert (migrated["not_before"], migrated["provider_retries"]) == (None, 0)


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("busy", True),
        ("transient", True),
        ("quota", False),
        ("auth", False),
        ("burst_rate", False),
        ("empty_response", False),
        ("generic", False),
        (None, False),
    ],
)
def test_only_endpoint_reasons_count_as_a_provider_outage(reason, expected) -> None:
    """Quota, auth and rate limits need a human; waiting does not fix them."""
    metadata = {"deerflow_error_fallback": True}
    if reason is not None:
        metadata["error_reason"] = reason
    state = {"messages": [AIMessage(content="The configured LLM provider is unavailable.", additional_kwargs=metadata)]}

    assert is_provider_outage(state) is expected


def test_ordinary_output_is_not_a_provider_outage() -> None:
    state = {"messages": [AIMessage(content="Here is the summary you asked for.")]}
    assert is_provider_outage(state) is False
    assert is_provider_outage(None) is False


async def _create_fairness_batch(repo, *, batch_id, user_id, count, max_running=3):
    return await repo.create_batch(
        batch_id=batch_id,
        user_id=user_id,
        thread_id=f"thread-{batch_id}",
        run_id=f"run-{batch_id}",
        tool_call_id=f"call-{batch_id}",
        submission_key=f"submission-{batch_id}",
        title="Fair claim regression",
        subagent_type="general-purpose",
        items=[{"key": f"item-{i}", "prompt": f"Process {i}"} for i in range(count)],
        max_live_items=6,
        max_running_items=max_running,
        max_attempts=2,
        execution_spec={"subagent_config": {"name": "general-purpose", "description": "test"}},
    )


@pytest.mark.asyncio
async def test_fairness_unserved_batch_rank_is_bounded(batch_repository):
    # Evaluate the production SQL expression on ordinary constant rank values;
    # no scheduler workload is needed to verify its ordering contract.
    cases = [
        (None, 0, 0),
        (None, 1, 0),
        (None, 4, 3),
        (2, 4, 2),
        (4, 4, 4),
    ]
    async with batch_repository._sf() as session:
        values = (await session.execute(select(*(_effective_batch_claim_turn(literal(previous), literal(owner)) for previous, owner, _ in cases)))).one()
    assert tuple(values) == tuple(expected for _, _, expected in cases)


@pytest.mark.asyncio
@pytest.mark.parametrize(("pool_size", "extra_same_owner"), [(3, False), (1, False), (1, True)])
async def test_fairness_cross_owner_slot_refill(batch_repository, pool_size, extra_same_owner):
    repo = batch_repository
    await _create_fairness_batch(repo, batch_id="A", user_id="owner-A", count=30)
    now = datetime.now(UTC)
    worker = "worker-1"
    active = await repo.claim_items(now=now, lease_owner=worker, lease_seconds=3600, limit=pool_size)
    assert len(active) == pool_size and {item["batch"]["id"] for item in active} == {"A"}
    for item in active:
        assert await repo.mark_item_running(item["id"], lease_owner=worker, now=now)
    if extra_same_owner:
        await _create_fairness_batch(repo, batch_id="A2", user_id="owner-A", count=5)
    await _create_fairness_batch(repo, batch_id="B", user_id="owner-B", count=3)
    started = [item["batch"]["id"] for item in active]
    while active:
        completed = active.pop(0)
        assert await finalize_item(repo, completed["id"], owner=worker, succeeded=True, at=now)
        replacement = await repo.claim_items(now=now, lease_owner=worker, lease_seconds=3600, limit=1)
        assert len(replacement) <= 1
        for item in replacement:
            assert await repo.mark_item_running(item["id"], lease_owner=worker, now=now)
            started.append(item["batch"]["id"])
            active.append(item)
    assert started.count("A") == 30 and started.count("B") == 3
    if extra_same_owner:
        assert started.count("A2") == 5
    assert started.index("B") <= pool_size


@pytest.mark.asyncio
async def test_fairness_single_active_batch_fills_available_slots(batch_repository):
    repo = batch_repository
    await _create_fairness_batch(repo, batch_id="A", user_id="owner-A", count=30)
    now = datetime.now(UTC)
    initial = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=3600, limit=3)
    assert len(initial) == 3 and {item["batch"]["id"] for item in initial} == {"A"}
    assert await finalize_item(repo, initial[0]["id"], owner="worker-1", succeeded=True, at=now)
    replacement = await repo.claim_items(now=now, lease_owner="worker-2", lease_seconds=3600, limit=1)
    assert len(replacement) == 1 and replacement[0]["batch"]["id"] == "A"


@pytest.mark.asyncio
async def test_fairness_interleaves_initial_waiting_owners_and_batches(batch_repository):
    repo = batch_repository
    for name, owner in [("A1", "owner-A"), ("A2", "owner-A"), ("B", "owner-B")]:
        await _create_fairness_batch(repo, batch_id=name, user_id=owner, count=3)
    now = datetime.now(UTC)
    claimed = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=3)
    assert [item["batch_id"] for item in claimed] == ["A1", "B", "A2"]
    # All clocks stay equal; a new repository instance still shares the turn.
    peer = SubagentBatchRepository(repo._sf)
    for item in claimed:
        assert await finalize_item(repo, item["id"], owner="worker-1", succeeded=True, at=now)
    claimed = await peer.claim_items(now=now, lease_owner="worker-2", lease_seconds=60, limit=3)
    assert [item["batch_id"] for item in claimed] == ["B", "A1", "B"]


@pytest.mark.asyncio
async def test_fairness_retains_completed_owner_turn_and_refunded_attempt(batch_repository):
    repo = batch_repository
    await _create_fairness_batch(repo, batch_id="A1", user_id="owner-A", count=1)
    await _create_fairness_batch(repo, batch_id="A2", user_id="owner-A", count=4)
    await _create_fairness_batch(repo, batch_id="B", user_id="owner-B", count=4)
    now = datetime.now(UTC)
    [first] = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1)
    assert first["batch_id"] == "A1"
    assert await finalize_item(repo, first["id"], owner="worker-1", succeeded=True, at=now)
    peer = SubagentBatchRepository(repo._sf)
    [second] = await peer.claim_items(now=now, lease_owner="worker-2", lease_seconds=60, limit=1)
    assert second["batch_id"] == "B"
    assert await peer.requeue_item_after_admission_failure(second["id"], lease_owner="worker-2", error="admission refused", now=now)
    state = await item_state(repo._sf, second["id"])
    assert (state["attempt"], state["started_at"], state["status"]) == (0, None, "queued")
    [third] = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1)
    assert third["batch_id"] == "A2"
    assert await finalize_item(repo, third["id"], owner="worker-1", succeeded=True, at=now)
    [fourth] = await peer.claim_items(now=now, lease_owner="worker-2", lease_seconds=60, limit=1)
    assert fourth["id"] == second["id"] and fourth["attempt"] == 1


@pytest.mark.asyncio
async def test_fairness_skips_paused_backoff_and_cancelled_batches(batch_repository):
    repo = batch_repository
    await _create_fairness_batch(repo, batch_id="A", user_id="owner-A", count=1)
    now = datetime.now(UTC)
    [first] = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1)
    assert await repo.requeue_item_after_provider_outage(first["id"], lease_owner="worker-1", error="429", now=now, pauses_batch=False)
    await _create_fairness_batch(repo, batch_id="paused", user_id="owner-P", count=3)
    await repo.pause_batch("paused", user_id="owner-P")
    await _create_fairness_batch(repo, batch_id="cancelled", user_id="owner-C", count=3)
    await repo.cancel_batch("cancelled", user_id="owner-C")
    await _create_fairness_batch(repo, batch_id="B", user_id="owner-B", count=3)
    claimed = await repo.claim_items(now=now, lease_owner="worker-2", lease_seconds=60, limit=3)
    assert len(claimed) == 3 and {item["batch_id"] for item in claimed} == {"B"}
    async with repo._sf() as session:
        turns = dict((await session.execute(select(SubagentBatchRow.id, SubagentBatchRow.last_claim_turn))).tuples().all())
    assert turns["paused"] is None and turns["cancelled"] is None
    assert 0 < turns["A"] < turns["B"]


@pytest.mark.asyncio
async def test_batch_claim_turn_migration_preserves_batches_and_is_idempotent(batch_repository):
    repo = batch_repository
    await _create_fairness_batch(repo, batch_id="legacy", user_id="owner", count=2)
    now = datetime.now(UTC)
    [item] = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1)
    assert await finalize_item(repo, item["id"], owner="worker-1", succeeded=True, at=now)
    prior_batch = await repo.get_batch("legacy", user_id="owner")
    prior_items = await repo.list_items("legacy", user_id="owner")
    assert "last_claim_turn" not in prior_batch
    engine = get_engine()
    async with engine.connect() as connection:
        schema = await connection.scalar(text("SELECT current_schema()")) if engine.dialect.name == "postgresql" else ""
    config = bootstrap._get_alembic_config(engine, postgres_schema=schema)
    prior_revision = "0072_scheduled_cron_cursor"
    indexes = {"ix_subagent_batches_claim_turn": ["last_claim_turn"], "ix_subagent_batches_owner_claim_turn": ["user_id", "last_claim_turn"]}
    await asyncio.to_thread(command.downgrade, config, prior_revision)
    async with engine.connect() as connection:
        columns = await connection.run_sync(lambda sync: {column["name"] for column in inspect(sync).get_columns("subagent_batches")})
        assert "last_claim_turn" not in columns
        existing_indexes = await connection.run_sync(lambda sync: {index["name"] for index in inspect(sync).get_indexes("subagent_batches")})
        assert indexes.keys().isdisjoint(existing_indexes)
    await asyncio.to_thread(command.upgrade, config, "head")
    async with engine.connect() as connection:
        existing_indexes = await connection.run_sync(lambda sync: {index["name"]: index["column_names"] for index in inspect(sync).get_indexes("subagent_batches")})
        assert {key: existing_indexes[key] for key in indexes} == indexes
    assert await repo.get_batch("legacy", user_id="owner") == prior_batch
    assert await repo.list_items("legacy", user_id="owner") == prior_items
    async with repo._sf() as session:
        assert (await session.get(SubagentBatchRow, "legacy")).last_claim_turn is None
    [remaining] = await repo.claim_items(now=now, lease_owner="worker-2", lease_seconds=60, limit=1)
    assert remaining["id"] != item["id"]
    async with repo._sf() as session:
        turn = (await session.get(SubagentBatchRow, "legacy")).last_claim_turn
    assert turn == 1
    await asyncio.to_thread(command.stamp, config, prior_revision)
    await asyncio.to_thread(command.upgrade, config, "head")
    async with repo._sf() as session:
        assert (await session.get(SubagentBatchRow, "legacy")).last_claim_turn == turn


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_repository", ["postgres"], indirect=True)
async def test_fairness_concurrent_postgres_turn_ties_rotate_after_commit(batch_repository, monkeypatch):
    repo = batch_repository
    await _create_fairness_batch(repo, batch_id="A", user_id="owner-A", count=3, max_running=1)
    await _create_fairness_batch(repo, batch_id="B", user_id="owner-B", count=3, max_running=1)
    now = datetime.now(UTC)
    peer = SubagentBatchRepository(repo._sf)
    both_read, release = asyncio.Event(), asyncio.Event()
    reads = []
    scalar = AsyncSession.scalar

    async def read_turn(session, statement, *args, **kwargs):
        result = await scalar(session, statement, *args, **kwargs)
        if "max(subagent_batches.last_claim_turn)" in str(statement).lower() and len(reads) < 2:
            reads.append(result)
            if len(reads) == 2:
                both_read.set()
            await release.wait()
        return result

    monkeypatch.setattr(AsyncSession, "scalar", read_turn)
    tasks = [asyncio.create_task(worker.claim_items(now=now, lease_owner=owner, lease_seconds=60, limit=1)) for worker, owner in ((repo, "worker-1"), (peer, "worker-2"))]
    try:
        await asyncio.wait_for(both_read.wait(), 10)
    finally:
        release.set()
        first, second = await asyncio.wait_for(asyncio.gather(*tasks), 10)
    assert reads == [None, None]
    assert {first[0]["batch_id"], second[0]["batch_id"]} == {"A", "B"}
    async with repo._sf() as session:
        turns = dict((await session.execute(select(SubagentBatchRow.id, SubagentBatchRow.last_claim_turn))).tuples().all())
    assert turns == {"A": 1, "B": 1}
    for claims, owner in ((first, "worker-1"), (second, "worker-2")):
        assert await finalize_item(repo, claims[0]["id"], owner=owner, succeeded=True, at=now)
    [next_item] = await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1)
    assert await finalize_item(repo, next_item["id"], owner="worker-1", succeeded=True, at=now)
    [other_item] = await peer.claim_items(now=now, lease_owner="worker-2", lease_seconds=60, limit=1)
    assert next_item["batch_id"] != other_item["batch_id"]


@pytest.mark.asyncio
async def test_fairness_claim_turn_rolls_back_with_item_grant(batch_repository, monkeypatch):
    repo = batch_repository
    await _create_fairness_batch(repo, batch_id="A", user_id="owner-A", count=3)
    now = datetime.now(UTC)
    before = await repo.get_batch("A", user_id="owner-A")
    before_items = await repo.list_items("A", user_id="owner-A")
    scalar = AsyncSession.scalar
    injected = False

    async def interrupt_after_slot_grant(session, statement, *args, **kwargs):
        nonlocal injected
        result = await scalar(session, statement, *args, **kwargs)
        if "max(subagent_batches.last_claim_turn)" in str(statement).lower() and not injected:
            # The real item CAS has succeeded inside this uncommitted transaction.
            injected = True
            raise RuntimeError("interrupt before publishing claim turn")
        return result

    monkeypatch.setattr(AsyncSession, "scalar", interrupt_after_slot_grant)
    with pytest.raises(RuntimeError, match="interrupt before publishing claim turn"):
        await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1)
    assert injected
    assert await repo.get_batch("A", user_id="owner-A") == before
    assert await repo.list_items("A", user_id="owner-A") == before_items
    async with repo._sf() as session:
        assert (await session.get(SubagentBatchRow, "A")).last_claim_turn is None
    [item] = await repo.claim_items(now=now, lease_owner="worker-2", lease_seconds=60, limit=1)
    assert item["attempt"] == 1
    async with repo._sf() as session:
        assert (await session.get(SubagentBatchRow, "A")).last_claim_turn == 1
