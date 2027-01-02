"""Tests for RunRepository (SQLAlchemy-backed RunStore).

Uses a temp SQLite DB to test ORM-backed CRUD operations.
"""

import contextlib
import copy
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import DropSchema

from deerflow.persistence.run import RunRepository
from deerflow.runtime import CancelOutcome, RunManager, RunStatus, ThreadOperationKind
from deerflow.runtime.runs.manager import ConflictError, RunIdempotencyKeyMismatch
from deerflow.runtime.runs.store.base import RunStore


async def _make_repo(tmp_path):
    from deerflow.persistence.engine import get_session_factory, init_engine

    url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
    return RunRepository(get_session_factory())


async def _cleanup():
    from deerflow.persistence.engine import close_engine

    await close_engine()


class _CustomRunStoreWithoutProgress(RunStore):
    def __init__(self):
        self.legacy_atomic_calls = 0

    async def put(self, *args, **kwargs):
        return None

    async def get(self, *args, **kwargs):
        return None

    async def list_by_thread(self, *args, **kwargs):
        return []

    async def update_status(self, *args, **kwargs):
        return None

    async def start_run(self, *args, **kwargs):
        return False

    async def delete(self, *args, **kwargs):
        return None

    async def update_model_name(self, *args, **kwargs):
        return None

    async def update_run_completion(self, *args, **kwargs):
        return None

    async def list_pending(self, *args, **kwargs):
        return []

    async def list_inflight(self, *args, **kwargs):
        return []

    async def aggregate_tokens_by_thread(self, *args, **kwargs):
        return {}

    async def update_lease(self, *args, **kwargs):
        return True

    async def list_inflight_with_expired_lease(self, *args, **kwargs):
        return []

    async def create_run_atomic(self, *args, **kwargs):
        self.legacy_atomic_calls += 1
        return {}, []

    async def claim_for_takeover(self, *args, **kwargs):
        return False


class _LegacyExplicitPutRunStore(_CustomRunStoreWithoutProgress):
    async def put(
        self,
        run_id,
        *,
        thread_id,
        assistant_id=None,
        user_id=None,
        model_name=None,
        status="pending",
        operation_kind="run",
        multitask_strategy="reject",
        metadata=None,
        kwargs=None,
        error=None,
        stop_reason=None,
        created_at=None,
        goal_verdict=None,
        owner_worker_id=None,
        lease_expires_at=None,
        idempotency_key=None,
    ):
        del (
            run_id,
            thread_id,
            assistant_id,
            user_id,
            model_name,
            status,
            operation_kind,
            multitask_strategy,
            metadata,
            kwargs,
            error,
            stop_reason,
            created_at,
            goal_verdict,
            owner_worker_id,
            lease_expires_at,
            idempotency_key,
        )


@pytest.mark.anyio
async def test_update_run_progress_defaults_to_noop_for_custom_store():
    store = _CustomRunStoreWithoutProgress()

    await store.update_run_progress("r1", total_tokens=1)


@pytest.mark.anyio
async def test_legacy_create_run_atomic_store_remains_compatible():
    store = _CustomRunStoreWithoutProgress()

    await store.create_thread_operation_atomic(
        "r1",
        thread_id="t1",
        owner_worker_id="worker-1",
        lease_expires_at=None,
    )

    assert store.legacy_atomic_calls == 1
    with pytest.raises(NotImplementedError, match="cannot create non-run"):
        await store.create_thread_operation_atomic(
            "checkpoint-write-1",
            thread_id="t1",
            owner_worker_id="worker-1",
            lease_expires_at=None,
            operation_kind=ThreadOperationKind.checkpoint_write,
        )


@pytest.mark.anyio
async def test_non_idempotent_run_remains_compatible_with_legacy_explicit_put_signature():
    manager = RunManager(store=_LegacyExplicitPutRunStore())

    record = await manager.create("t1")

    assert record.thread_id == "t1"


@pytest.mark.anyio
async def test_keyed_resume_rejects_legacy_create_run_atomic_adapter_before_admission():
    from deerflow.runtime import RunIdempotencyUnsupported

    manager = RunManager(store=_CustomRunStoreWithoutProgress())

    with pytest.raises(RunIdempotencyUnsupported, match="structured run output"):
        await manager.create_or_reject("t1", idempotency_request={"kind": "input", "schema_sha256": "b" * 64})

    with pytest.raises(RunIdempotencyUnsupported, match="does not support keyed resume"):
        await manager.create_or_reject(
            "t1",
            idempotency_key="http-run:resume",
            idempotency_request={
                "version": 1,
                "kind": "resume",
                "sha256": "a" * 64,
            },
        )


class TestRunRepository:
    @pytest.mark.anyio
    async def test_put_and_get(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", status="pending")
        row = await repo.get("r1")
        assert row is not None
        assert row["run_id"] == "r1"
        assert row["thread_id"] == "t1"
        assert row["status"] == "pending"
        await _cleanup()

    @pytest.mark.anyio
    async def test_put_is_idempotent_for_retried_writes(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", assistant_id="old-agent", status="pending")

        await repo.put("r1", thread_id="t1", assistant_id="new-agent", status="running", error="retry")

        row = await repo.get("r1")
        assert row["assistant_id"] == "new-agent"
        assert row["status"] == "running"
        assert row["error"] == "retry"
        await _cleanup()

    @pytest.mark.anyio
    async def test_manager_snapshot_put_preserves_private_idempotency_request(self, tmp_path):
        repo = await _make_repo(tmp_path)
        manager = RunManager(store=repo, worker_id="worker-a")
        identity = {
            "version": 1,
            "kind": "resume",
            "sha256": "a" * 64,
        }
        record = await manager.create_or_reject(
            "t1",
            idempotency_key="http-run:key",
            idempotency_request=identity,
        )

        record.error = "snapshot retry"
        assert await manager._persist_to_store(record) is True

        row = await repo.get(record.run_id)
        assert row is not None
        assert row["idempotency_request"] == identity
        assert row["error"] == "snapshot retry"
        await _cleanup()

    @pytest.mark.anyio
    async def test_get_missing_returns_none(self, tmp_path):
        repo = await _make_repo(tmp_path)
        assert await repo.get("nope") is None
        await _cleanup()

    @pytest.mark.anyio
    async def test_update_status(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1")
        updated = await repo.update_status("r1", "running")
        row = await repo.get("r1")
        assert updated is True
        assert row["status"] == "running"
        await _cleanup()

    @pytest.mark.anyio
    async def test_answer_approval_is_single_winner_and_restores_exact_pause(self, tmp_path):
        repo = await _make_repo(tmp_path)
        original_metadata = {"hitl_approval": {"request_id": "approval-1"}, "retained": True}
        answered_metadata = {"retained": True}
        answered_updated_at = "2026-01-02T03:04:05.123456+00:00"
        # Completion can be the first durable write if the status update failed.
        manager = RunManager(store=repo)
        paused = await manager.create_or_reject("t1", run_id="paused-run", metadata=answered_metadata)
        paused.metadata = original_metadata
        output = {"output_status": "needs_input"}
        await manager.set_status(paused.run_id, RunStatus.waiting_for_input, final_output=output, persist=False)
        assert paused.final_output is None
        await manager.update_run_completion(paused.run_id, status="waiting_for_input")
        assert paused.final_output == output
        assert (await repo.get(paused.run_id))["metadata"] == original_metadata

        assert await repo.answer_approval("paused-run", metadata=answered_metadata, answered_updated_at=answered_updated_at, expected_request_id="approval-0") is False
        assert await repo.answer_approval("paused-run", metadata=answered_metadata, answered_updated_at=answered_updated_at, expected_request_id="approval-1") is True
        assert await repo.answer_approval("paused-run", metadata=answered_metadata, answered_updated_at=answered_updated_at, expected_request_id="approval-1") is False
        row = await repo.get("paused-run")
        assert row["status"] == "success"
        assert row["final_output"] == output
        assert row["metadata"] == answered_metadata
        assert row["updated_at"] == answered_updated_at

        assert await repo.restore_approval("paused-run", metadata=original_metadata, expected_updated_at="2026-01-02T03:04:05.123455+00:00") is False
        assert await repo.restore_approval("paused-run", metadata=original_metadata, expected_updated_at=answered_updated_at) is True
        assert await repo.restore_approval("paused-run", metadata=original_metadata, expected_updated_at=answered_updated_at) is False
        restored = await repo.get("paused-run")
        assert restored["status"] == "waiting_for_input"
        assert restored["final_output"] == output
        assert restored["metadata"] == original_metadata
        await _cleanup()

    @pytest.mark.anyio
    async def test_approval_cas_compiles_without_postgres_json_equality(self):
        captured = []

        class FakeResult:
            rowcount = 1

        class FakeSession:
            async def execute(self, stmt):
                captured.append(stmt)
                return FakeResult()

            async def commit(self):
                return None

        class FakeSessionContext:
            async def __aenter__(self):
                return FakeSession()

            async def __aexit__(self, exc_type, exc, tb):
                return None

        repo = RunRepository(lambda: FakeSessionContext())
        repo._next_change_seq = AsyncMock(return_value=1)
        await repo.answer_approval(
            "paused-run",
            metadata={"retained": True},
            answered_updated_at="2026-01-02T03:04:05.123456+00:00",
            expected_request_id="approval-1",
        )
        await repo.restore_approval(
            "paused-run",
            metadata={"hitl_approval": {"request_id": "approval-1"}},
            expected_updated_at="2026-01-02T03:04:05.123456+00:00",
        )

        answer_where = str(captured[0].compile(dialect=postgresql.dialect())).split(" WHERE ", 1)[1]
        restore_where = str(captured[1].compile(dialect=postgresql.dialect())).split(" WHERE ", 1)[1]
        assert "metadata_json" in answer_where
        assert "->>" in answer_where
        assert "metadata_json =" not in answer_where
        assert "updated_at =" in restore_where
        assert "metadata_json =" not in restore_where

    @pytest.mark.anyio
    async def test_answer_and_restore_approval_on_postgres(self):
        uri = os.environ.get("TEST_POSTGRES_URI") or os.environ.get("DEERFLOW_TEST_POSTGRES_URL")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI or DEERFLOW_TEST_POSTGRES_URL")

        from support.postgres import asyncpg_test_url

        from deerflow.config.database_config import DatabaseConfig
        from deerflow.persistence.engine import get_engine, get_session_factory, init_engine_from_config

        schema = f"approval_cas_{uuid4().hex}"
        config = DatabaseConfig(backend="postgres", postgres_url=asyncpg_test_url(uri), postgres_schema=schema)
        await init_engine_from_config(config)
        try:
            repo = RunRepository(get_session_factory())
            original_metadata = {"hitl_approval": {"request_id": "approval-1"}, "retained": True}
            answered_updated_at = "2026-01-02T03:04:05.123456+00:00"
            lease = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
            await repo.put("paused-run", thread_id="t1", status="running", owner_worker_id="worker", lease_expires_at=lease)
            rejected = await repo.finalize_if_not_cancelled("paused-run", status="waiting_for_input", owner_worker_id="peer", pause_metadata=original_metadata)
            assert not rejected.finalized
            assert "hitl_approval" not in (await repo.get("paused-run"))["metadata"]
            result = await repo.finalize_if_not_cancelled("paused-run", status="waiting_for_input", owner_worker_id="worker", pause_metadata=original_metadata)
            assert result.finalized
            assert (await repo.get("paused-run"))["metadata"] == original_metadata
            assert await repo.answer_approval("paused-run", metadata={"retained": True}, answered_updated_at=answered_updated_at, expected_request_id="approval-0") is False
            assert await repo.answer_approval("paused-run", metadata={"retained": True}, answered_updated_at=answered_updated_at, expected_request_id="approval-1") is True
            assert await repo.restore_approval("paused-run", metadata=original_metadata, expected_updated_at="2026-01-02T03:04:05.123455+00:00") is False
            assert await repo.restore_approval("paused-run", metadata=original_metadata, expected_updated_at=answered_updated_at) is True
        finally:
            async with get_engine().begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True))
            await _cleanup()

    @pytest.mark.anyio
    async def test_update_status_returns_false_for_missing_row(self, tmp_path):
        repo = await _make_repo(tmp_path)
        updated = await repo.update_status("missing", "error", error="lost")
        assert updated is False
        await _cleanup()

    @pytest.mark.anyio
    async def test_start_run_only_updates_pending_rows(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("pending-run", thread_id="t1", status="pending")
        await repo.put("cancelled-run", thread_id="t2", status="pending")
        await repo.update_status("cancelled-run", "interrupted")

        assert await repo.start_run("pending-run") is True
        assert await repo.start_run("cancelled-run") is False

        pending_row = await repo.get("pending-run")
        cancelled_row = await repo.get("cancelled-run")
        assert pending_row["status"] == "running"
        assert cancelled_row["status"] == "interrupted"
        await _cleanup()

    @pytest.mark.anyio
    async def test_update_status_with_error(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1")
        await repo.update_status("r1", "error", error="boom")
        row = await repo.get("r1")
        assert row["status"] == "error"
        assert row["error"] == "boom"
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_by_thread(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", status="success")
        await repo.put("r2", thread_id="t1", status="pending")
        await repo.put("r3", thread_id="t2", status="pending")
        rows = await repo.list_by_thread("t1")
        assert len(rows) == 2
        assert all(r["thread_id"] == "t1" for r in rows)
        await _cleanup()

    @pytest.mark.anyio
    async def test_run_history_excludes_internal_thread_operations(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", status="success")
        await repo.put(
            "checkpoint-write-1",
            thread_id="t1",
            status="error",
            operation_kind=ThreadOperationKind.checkpoint_write,
        )

        rows = await repo.list_by_thread("t1")

        assert [row["run_id"] for row in rows] == ["r1"]
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_by_thread_owner_filter(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", user_id="alice", status="success")
        await repo.put("r2", thread_id="t1", user_id="bob", status="pending")
        rows = await repo.list_by_thread("t1", user_id="alice")
        assert len(rows) == 1
        assert rows[0]["user_id"] == "alice"
        await _cleanup()

    @pytest.mark.anyio
    async def test_delete(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1")
        await repo.delete("r1")
        assert await repo.get("r1") is None
        await _cleanup()

    @pytest.mark.anyio
    async def test_delete_nonexistent_is_noop(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.delete("nope")  # should not raise
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_pending(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", status="pending")
        await repo.put("r2", thread_id="t2", status="running")
        await repo.put("r3", thread_id="t3", status="pending")
        pending = await repo.list_pending()
        assert len(pending) == 2
        assert all(r["status"] == "pending" for r in pending)
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_inflight_returns_pending_and_running_before_cutoff(self, tmp_path):
        repo = await _make_repo(tmp_path)
        # Each thread can hold at most one pending/running row (partial unique
        # index ``uq_runs_thread_active``), so spread the inflight rows across
        # distinct threads to exercise the before-cutoff filter.
        await repo.put("pending-old", thread_id="t1", status="pending", created_at="2026-01-01T00:00:00+00:00")
        await repo.put("running-old", thread_id="t2", status="running", created_at="2026-01-01T00:00:01+00:00")
        await repo.put("success-old", thread_id="t3", status="success", created_at="2026-01-01T00:00:02+00:00")
        await repo.put("pending-new", thread_id="t4", status="pending", created_at="2026-01-01T00:00:03+00:00")

        inflight = await repo.list_inflight(before="2026-01-01T00:00:02+00:00")

        assert [row["run_id"] for row in inflight] == ["pending-old", "running-old"]
        await _cleanup()

    @pytest.mark.anyio
    async def test_update_run_completion(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", status="running")
        updated = await repo.update_run_completion(
            "r1",
            status="success",
            total_input_tokens=100,
            total_output_tokens=50,
            total_tokens=150,
            llm_call_count=2,
            lead_agent_tokens=120,
            subagent_tokens=20,
            middleware_tokens=10,
            message_count=3,
            last_ai_message="The answer is 42",
            first_human_message="What is the meaning?",
        )
        row = await repo.get("r1")
        assert updated is True
        assert row["status"] == "success"
        assert row["total_tokens"] == 150
        assert row["llm_call_count"] == 2
        assert row["lead_agent_tokens"] == 120
        assert row["message_count"] == 3
        assert row["last_ai_message"] == "The answer is 42"
        assert row["first_human_message"] == "What is the meaning?"
        await _cleanup()

    @pytest.mark.anyio
    async def test_update_run_completion_returns_false_for_missing_row(self, tmp_path):
        repo = await _make_repo(tmp_path)
        updated = await repo.update_run_completion("missing", status="error", total_tokens=1)
        assert updated is False
        await _cleanup()

    @pytest.mark.anyio
    async def test_update_run_completion_does_not_replace_terminal_status(self, tmp_path):
        """Late completion data cannot rewrite a peer's terminal outcome."""
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", status="running")
        await repo.update_status("r1", "error", error="peer takeover")

        updated = await repo.update_run_completion("r1", status="success", total_tokens=1)

        row = await repo.get("r1")
        assert updated is False
        assert row["status"] == "error"
        assert row["error"] == "peer takeover"
        await _cleanup()

    @pytest.mark.anyio
    async def test_metadata_preserved(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", metadata={"key": "value"})
        row = await repo.get("r1")
        assert row["metadata"] == {"key": "value"}
        await _cleanup()

    @pytest.mark.anyio
    async def test_kwargs_with_non_serializable(self, tmp_path):
        """kwargs containing non-JSON-serializable objects should be safely handled."""
        repo = await _make_repo(tmp_path)

        class Dummy:
            pass

        await repo.put("r1", thread_id="t1", kwargs={"obj": Dummy()})
        row = await repo.get("r1")
        assert "obj" in row["kwargs"]
        await _cleanup()

    @pytest.mark.anyio
    async def test_update_run_completion_preserves_existing_fields(self, tmp_path):
        """update_run_completion does not overwrite thread_id or assistant_id."""
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", assistant_id="agent1", status="running")
        await repo.update_run_completion("r1", status="success", total_tokens=100)
        row = await repo.get("r1")
        assert row["thread_id"] == "t1"
        assert row["assistant_id"] == "agent1"
        assert row["total_tokens"] == 100
        await _cleanup()

    @pytest.mark.anyio
    async def test_update_run_progress_keeps_status_running(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", status="running")
        await repo.update_run_progress(
            "r1",
            total_input_tokens=40,
            total_output_tokens=10,
            total_tokens=50,
            llm_call_count=1,
            message_count=2,
            last_ai_message="partial answer",
        )
        row = await repo.get("r1")
        assert row["status"] == "running"
        assert row["total_tokens"] == 50
        assert row["llm_call_count"] == 1
        assert row["message_count"] == 2
        assert row["last_ai_message"] == "partial answer"
        await _cleanup()

    @pytest.mark.anyio
    async def test_update_run_progress_preserves_omitted_fields(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", status="running")
        await repo.update_run_progress(
            "r1",
            total_input_tokens=40,
            total_output_tokens=10,
            total_tokens=50,
            llm_call_count=1,
            lead_agent_tokens=30,
            subagent_tokens=20,
            message_count=2,
        )

        await repo.update_run_progress("r1", total_tokens=60, last_ai_message="updated")

        row = await repo.get("r1")
        assert row["total_input_tokens"] == 40
        assert row["total_output_tokens"] == 10
        assert row["total_tokens"] == 60
        assert row["llm_call_count"] == 1
        assert row["lead_agent_tokens"] == 30
        assert row["subagent_tokens"] == 20
        assert row["message_count"] == 2
        assert row["last_ai_message"] == "updated"
        await _cleanup()

    @pytest.mark.anyio
    async def test_update_run_progress_skips_terminal_runs(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", status="running")
        await repo.update_run_completion("r1", status="success", total_tokens=100, llm_call_count=1)

        await repo.update_run_progress("r1", total_tokens=200, llm_call_count=2)

        row = await repo.get("r1")
        assert row["status"] == "success"
        assert row["total_tokens"] == 100
        assert row["llm_call_count"] == 1
        await _cleanup()

    @pytest.mark.anyio
    async def test_aggregate_tokens_by_thread_counts_completed_runs_only(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("success-run", thread_id="t1", status="running")
        await repo.update_run_completion(
            "success-run",
            status="success",
            total_input_tokens=70,
            total_output_tokens=30,
            total_tokens=100,
            lead_agent_tokens=80,
            subagent_tokens=15,
            middleware_tokens=5,
        )
        await repo.put("error-run", thread_id="t1", status="running")
        await repo.update_run_completion(
            "error-run",
            status="error",
            total_input_tokens=20,
            total_output_tokens=30,
            total_tokens=50,
            lead_agent_tokens=40,
            subagent_tokens=10,
        )
        await repo.put("running-run", thread_id="t1", status="running")
        await repo.update_run_completion(
            "running-run",
            status="running",
            total_input_tokens=900,
            total_output_tokens=99,
            total_tokens=999,
            lead_agent_tokens=999,
        )
        await repo.put("other-thread-run", thread_id="t2", status="running")
        await repo.update_run_completion(
            "other-thread-run",
            status="success",
            total_tokens=888,
            lead_agent_tokens=888,
        )

        agg = await repo.aggregate_tokens_by_thread("t1")

        assert agg["total_tokens"] == 150
        assert agg["total_input_tokens"] == 90
        assert agg["total_output_tokens"] == 60
        assert agg["total_runs"] == 2
        assert agg["by_model"] == {"unknown": {"tokens": 150, "runs": 2}}
        assert agg["by_caller"] == {
            "lead_agent": 120,
            "subagent": 25,
            "middleware": 5,
        }
        await _cleanup()

    @pytest.mark.anyio
    async def test_aggregate_tokens_by_thread_can_include_active_runs(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("success-run", thread_id="t1", status="running")
        await repo.update_run_completion("success-run", status="success", total_tokens=100, lead_agent_tokens=100)
        await repo.put("running-run", thread_id="t1", status="running")
        await repo.update_run_progress("running-run", total_tokens=25, lead_agent_tokens=20, subagent_tokens=5)

        without_active = await repo.aggregate_tokens_by_thread("t1")
        with_active = await repo.aggregate_tokens_by_thread("t1", include_active=True)

        assert without_active["total_tokens"] == 100
        assert without_active["total_runs"] == 1
        assert with_active["total_tokens"] == 125
        assert with_active["total_runs"] == 2
        assert with_active["by_caller"] == {
            "lead_agent": 120,
            "subagent": 5,
            "middleware": 0,
        }
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_by_thread_ordered_desc(self, tmp_path):
        """list_by_thread returns newest first."""
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", status="success", created_at="2024-01-01T00:00:00+00:00")
        await repo.put("r2", thread_id="t1", status="pending", created_at="2024-01-02T00:00:00+00:00")
        rows = await repo.list_by_thread("t1")
        assert rows[0]["run_id"] == "r2"
        assert rows[1]["run_id"] == "r1"
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_by_thread_limit(self, tmp_path):
        repo = await _make_repo(tmp_path)
        # Only one row can be pending/running per thread; mark earlier ones
        # terminal so the partial unique index still holds.
        for i in range(4):
            await repo.put(f"r{i}", thread_id="t1", status="success")
        await repo.put("r4", thread_id="t1", status="pending")
        rows = await repo.list_by_thread("t1", limit=2)
        assert len(rows) == 2
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_by_thread_keyset_cursor(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", status="success", created_at="2024-01-01T00:00:00+00:00")
        await repo.put("r2", thread_id="t1", status="success", created_at="2024-01-02T00:00:00+00:00")
        await repo.put("r3", thread_id="t1", status="success", created_at="2024-01-03T00:00:00+00:00")
        first = await repo.list_by_thread("t1", limit=2)
        assert [row["run_id"] for row in first] == ["r3", "r2"]
        second = await repo.list_by_thread(
            "t1",
            limit=2,
            before_created_at=first[-1]["created_at"],
            before_run_id=first[-1]["run_id"],
        )
        assert [row["run_id"] for row in second] == ["r1"]
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_by_thread_keyset_breaks_timestamp_ties(self, tmp_path):
        repo = await _make_repo(tmp_path)
        tied = "2024-01-01T00:00:00+00:00"
        await repo.put("a", thread_id="t1", status="success", created_at=tied)
        await repo.put("b", thread_id="t1", status="success", created_at=tied)
        await repo.put("c", thread_id="t1", status="success", created_at=tied)
        first = await repo.list_by_thread("t1", limit=2)
        assert [row["run_id"] for row in first] == ["c", "b"]
        second = await repo.list_by_thread(
            "t1",
            limit=2,
            before_created_at=first[-1]["created_at"],
            before_run_id=first[-1]["run_id"],
        )
        assert [row["run_id"] for row in second] == ["a"]
        await _cleanup()

    @pytest.mark.anyio
    async def test_owner_none_returns_all(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", user_id="alice", status="success")
        await repo.put("r2", thread_id="t1", user_id="bob", status="pending")
        rows = await repo.list_by_thread("t1", user_id=None)
        assert len(rows) == 2
        await _cleanup()

    @pytest.mark.anyio
    async def test_model_name_persistence(self, tmp_path):
        """RunRepository should persist, normalize, and truncate model_name correctly via SQL."""
        from deerflow.persistence.engine import get_session_factory, init_engine

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        repo = RunRepository(get_session_factory())

        await repo.put("run-1", thread_id="thread-1", model_name="gpt-4o", status="success")
        row = await repo.get("run-1")
        assert row is not None
        assert row["model_name"] == "gpt-4o"

        long_name = "a" * 200
        await repo.put("run-2", thread_id="thread-1", model_name=long_name, status="success")
        row2 = await repo.get("run-2")
        assert row2["model_name"] == "a" * 128

        await repo.put("run-3", thread_id="thread-1", model_name=123, status="success")
        row3 = await repo.get("run-3")
        assert row3["model_name"] == "123"

        await repo.put("run-4", thread_id="thread-1", model_name=None, status="pending")
        row4 = await repo.get("run-4")
        assert row4["model_name"] is None

        await _cleanup()

    @pytest.mark.anyio
    async def test_aggregate_tokens_by_thread_returns_zeros_when_no_rows(self):
        """Empty thread aggregates to all-zero totals, no model buckets, and a
        single query — replaces the older test that pinned the now-removed
        ``GROUP BY coalesce(model_name)`` shape (issue #3645 reduces by_model
        in Python from each row's per-model JSON column instead)."""
        captured = []

        class FakeResult:
            def all(self):
                return []

        class FakeSession:
            async def execute(self, stmt):
                captured.append(stmt)
                return FakeResult()

        class FakeSessionContext:
            async def __aenter__(self):
                return FakeSession()

            async def __aexit__(self, exc_type, exc, tb):
                return None

        repo = RunRepository(lambda: FakeSessionContext())

        agg = await repo.aggregate_tokens_by_thread("t1")
        assert agg == {
            "total_tokens": 0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_runs": 0,
            "by_model": {},
            "by_caller": {"lead_agent": 0, "subagent": 0, "middleware": 0},
        }
        assert len(captured) == 1

    @pytest.mark.anyio
    async def test_aggregate_tokens_by_thread_compiles_on_postgres_dialect(self):
        """Compile-smoke the new SELECT on the postgres dialect.

        The project ships both SQLite and Postgres backends. The new aggregation
        projects ``RunRow.token_usage_by_model`` (a JSON column) directly into
        the row set instead of grouping on a scalar, so the SQL needs to compile
        cleanly under PG's JSON/JSONB binding too. Pins:
          * the JSON column is selected by name (PG would otherwise need a
            ``::jsonb`` cast or coalesce around it)
          * there is no GROUP BY / aggregate function left (the per-model
            reduction now happens in Python — see issue #3645)
        """

        captured = []

        class FakeResult:
            def all(self):
                return []

        class FakeSession:
            async def execute(self, stmt):
                captured.append(stmt)
                return FakeResult()

        class FakeSessionContext:
            async def __aenter__(self):
                return FakeSession()

            async def __aexit__(self, exc_type, exc, tb):
                return None

        repo = RunRepository(lambda: FakeSessionContext())
        await repo.aggregate_tokens_by_thread("t1")

        compiled = str(captured[0].compile(dialect=postgresql.dialect()))
        assert "token_usage_by_model" in compiled
        assert "GROUP BY" not in compiled.upper()

    @pytest.mark.anyio
    async def test_run_manager_hydrates_store_only_run_from_sql(self, tmp_path):
        """RunManager should hydrate historical runs from SQL-backed store."""
        repo = await _make_repo(tmp_path)
        await repo.put(
            "sql-store-only",
            thread_id="thread-1",
            assistant_id="lead_agent",
            status="success",
            metadata={"source": "sql"},
            kwargs={"input": "value"},
            model_name="model-a",
        )
        manager = RunManager(store=repo)

        record = await manager.get("sql-store-only")
        rows = await manager.list_by_thread("thread-1")

        assert record is not None
        assert record.run_id == "sql-store-only"
        assert record.status == RunStatus.success
        assert record.metadata == {"source": "sql"}
        assert record.kwargs == {"input": "value"}
        assert record.model_name == "model-a"
        assert [run.run_id for run in rows] == ["sql-store-only"]
        await _cleanup()

    @pytest.mark.anyio
    async def test_run_manager_cancel_persists_interrupted_status_to_sql(self, tmp_path):
        """RunManager.cancel should write interrupted status to SQL-backed store."""
        repo = await _make_repo(tmp_path)
        manager = RunManager(store=repo)
        record = await manager.create("thread-1")
        await manager.set_status(record.run_id, RunStatus.running)

        cancelled = await manager.cancel(record.run_id)
        row = await repo.get(record.run_id)

        assert cancelled == CancelOutcome.cancelled
        assert row is not None
        assert row["status"] == "interrupted"
        await _cleanup()

    @pytest.mark.anyio
    async def test_update_model_name(self, tmp_path):
        """RunRepository.update_model_name should update model_name for existing run."""
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", model_name="initial-model")
        await repo.update_model_name("r1", "updated-model")
        row = await repo.get("r1")
        assert row["model_name"] == "updated-model"
        await _cleanup()

    @pytest.mark.anyio
    async def test_update_model_name_normalizes_value(self, tmp_path):
        """RunRepository.update_model_name should normalize and truncate model_name."""
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1")
        long_name = "a" * 200
        await repo.update_model_name("r1", long_name)
        row = await repo.get("r1")
        assert row["model_name"] == "a" * 128
        await _cleanup()

    @pytest.mark.anyio
    async def test_update_model_name_to_none(self, tmp_path):
        """RunRepository.update_model_name should allow setting model_name to None."""
        repo = await _make_repo(tmp_path)
        await repo.put("r1", thread_id="t1", model_name="initial-model")
        await repo.update_model_name("r1", None)
        row = await repo.get("r1")
        assert row["model_name"] is None
        await _cleanup()

    @pytest.mark.anyio
    async def test_run_manager_update_model_name_persists_to_sql(self, tmp_path):
        """RunManager.update_model_name should persist to SQL-backed store without integrity error."""
        repo = await _make_repo(tmp_path)
        manager = RunManager(store=repo)
        record = await manager.create("thread-1")

        await manager.update_model_name(record.run_id, "gpt-4o")

        row = await repo.get(record.run_id)
        assert row is not None
        assert row["model_name"] == "gpt-4o"
        await _cleanup()

    @pytest.mark.anyio
    async def test_run_manager_update_model_name_twice(self, tmp_path):
        """RunManager.update_model_name should support multiple updates."""
        repo = await _make_repo(tmp_path)
        manager = RunManager(store=repo)
        record = await manager.create("thread-1")

        await manager.update_model_name(record.run_id, "model-1")
        await manager.update_model_name(record.run_id, "model-2")

        row = await repo.get(record.run_id)
        assert row["model_name"] == "model-2"
        await _cleanup()

    @pytest.mark.anyio
    async def test_create_thread_operation_atomic_rejects_unique_violation(self, tmp_path):
        """reject path against a real SQLite-backed store must surface as ConflictError, not raw IntegrityError.

        The partial unique index ``uq_runs_thread_active`` is created by
        ``Base.metadata.create_all`` on SQLite too. Every other atomic-create
        test in the suite uses ``MemoryRunStore``, which raises ConflictError
        directly and never exercises the manager's
        ``_is_unique_violation``-based conversion. This test is the load-bearing
        coverage for that branch on a real DB: pre-insert an active run on
        thread T, then attempt a reject-strategy create for the same thread,
        and assert ConflictError (HTTP 409) — not a leaking IntegrityError
        (HTTP 500).
        """
        from datetime import UTC, datetime, timedelta

        from deerflow.config.run_ownership_config import RunOwnershipConfig

        repo = await _make_repo(tmp_path)
        manager = RunManager(
            store=repo,
            run_ownership_config=RunOwnershipConfig(
                lease_seconds=30,
                grace_seconds=10,
                heartbeat_enabled=False,
            ),
        )

        # Pre-insert an active run on thread T directly through the store so
        # the partial unique index has something to enforce on the second insert.
        lease = (datetime.now(UTC) + timedelta(seconds=30)).isoformat()
        await repo.create_thread_operation_atomic(
            "run-A",
            thread_id="thread-T",
            owner_worker_id="worker-A",
            lease_expires_at=lease,
            multitask_strategy="reject",
            created_at=datetime.now(UTC).isoformat(),
        )

        # Second reject-strategy create against the same thread must convert the
        # underlying IntegrityError into ConflictError via ``_is_unique_violation``.
        with pytest.raises(ConflictError, match="already has an active run"):
            await manager.create_or_reject(
                "thread-T",
                multitask_strategy="reject",
            )

        await _cleanup()

    @pytest.mark.anyio
    async def test_run_admission_reuses_process_wide_idempotency_key(self, tmp_path):
        repo = await _make_repo(tmp_path)
        first_manager = RunManager(store=repo, worker_id="worker-a")
        second_manager = RunManager(store=repo, worker_id="worker-b")

        first = await first_manager.create_or_reject(
            "thread-T",
            user_id="user-1",
            idempotency_key="mcp-task:task-1:1:0",
        )
        reused = await second_manager.create_or_reject(
            "thread-T",
            user_id="user-1",
            idempotency_key="mcp-task:task-1:1:0",
        )

        assert reused.run_id == first.run_id
        assert reused.idempotency_reused is True
        assert len(await repo.list_by_thread("thread-T", user_id="user-1")) == 1
        await _cleanup()

    @pytest.mark.anyio
    @pytest.mark.parametrize("strategy", ["interrupt", "rollback"])
    async def test_peer_interrupt_strategy_reuses_live_idempotency_key_before_foreign_lease_conflict(
        self,
        tmp_path,
        strategy,
    ):
        from deerflow.config.run_ownership_config import RunOwnershipConfig

        repo = await _make_repo(tmp_path)
        ownership = RunOwnershipConfig(
            lease_seconds=30,
            grace_seconds=10,
            heartbeat_enabled=True,
        )
        owner = RunManager(
            store=repo,
            worker_id="worker-a",
            run_ownership_config=ownership,
        )
        peer = RunManager(
            store=repo,
            worker_id="worker-b",
            run_ownership_config=ownership,
        )
        first = await owner.create_or_reject(
            "thread-T",
            user_id="user-1",
            multitask_strategy=strategy,
            idempotency_key="http-run:same",
        )

        reused = await peer.create_or_reject(
            "thread-T",
            user_id="user-1",
            multitask_strategy=strategy,
            idempotency_key="http-run:same",
        )

        assert reused.run_id == first.run_id
        assert reused.idempotency_reused is True
        assert reused.store_only is True
        stored = await repo.get(first.run_id, user_id="user-1")
        assert stored is not None
        assert stored["status"] == "pending"
        assert stored["owner_worker_id"] == "worker-a"
        assert len(await repo.list_by_thread("thread-T", user_id="user-1")) == 1
        await _cleanup()

    @pytest.fixture(params=["sqlite", "memory"])
    async def replay_store(self, request, tmp_path):
        from deerflow.runtime.runs.store.memory import MemoryRunStore

        if request.param == "memory":
            yield MemoryRunStore()
            return
        try:
            yield await _make_repo(tmp_path)
        finally:
            await _cleanup()

    @pytest.mark.anyio
    async def test_peer_idempotent_reuse_releases_thread_after_owner_completes(self, replay_store):
        repo = replay_store
        owner = RunManager(store=repo, worker_id="worker-a")
        peer = RunManager(store=repo, worker_id="worker-b")
        first = await owner.create_or_reject("thread-T", user_id="user-1", idempotency_key="mcp-task:task-1:1:0")
        await peer.create_or_reject("thread-T", user_id="user-1", idempotency_key="mcp-task:task-1:1:0")

        await owner.set_status(first.run_id, RunStatus.success)
        await owner.cleanup(first.run_id, delay=0)

        async def check_replay(manager, strategy="reject"):
            retried = await manager.create_or_reject("thread-T", user_id="user-1", idempotency_key=first.idempotency_key, multitask_strategy=strategy)
            assert retried.run_id == first.run_id
            assert retried.store_only is True
            assert retried.idempotency_reused is True
            assert retried.status == RunStatus.success

        await check_replay(peer)
        await check_replay(owner)
        async with peer.reserve_thread_operation("thread-T", kind=ThreadOperationKind.artifact_archive, user_id="user-1"):
            for strategy in ("interrupt", "rollback"):
                await check_replay(peer, strategy)
                with pytest.raises(ConflictError):
                    await peer.create_or_reject("thread-T", user_id="user-1", idempotency_key="new-key", multitask_strategy=strategy)
        follow_up = await peer.create_or_reject("thread-T", user_id="user-1")
        assert follow_up.run_id != first.run_id
        # The peer sees the follow-up locally, the owner only in the store.
        for strategy in ("reject", "interrupt", "rollback"):
            await check_replay(peer, strategy)
        await check_replay(owner)
        with pytest.raises(ConflictError, match="already has an active run"):
            await peer.create_or_reject("thread-T", user_id="user-1", idempotency_key="new-key")
        assert [row["run_id"] for row in await repo.list_inflight()] == [follow_up.run_id]
        if isinstance(repo, RunRepository):
            from deerflow_extension_api import ExecutionFence

            # A fenced request cannot take the read-only replay path.
            with pytest.raises(ConflictError, match="already has an active run"):
                await peer.create_or_reject("thread-T", user_id="user-1", idempotency_key=first.idempotency_key, execution_fence=ExecutionFence("test", "workflow", "owner", 1))

    @pytest.mark.anyio
    async def test_redelivery_after_thread_change_is_key_mismatch_even_when_busy(self, replay_store):
        """An IM redelivery after /new still belongs to the original thread."""
        old = RunManager(store=replay_store)
        key = "internal-run:message"
        first = await old.create_or_reject("old", user_id="owner", idempotency_key=key)
        await old.set_status(first.run_id, RunStatus.success)
        restarted = RunManager(store=replay_store)
        active = await restarted.create_or_reject("new", user_id="owner")
        with pytest.raises(RunIdempotencyKeyMismatch):
            await restarted.create_or_reject("new", user_id="owner", idempotency_key=key)
        assert [row["run_id"] for row in await replay_store.list_inflight()] == [active.run_id]

    @pytest.mark.anyio
    @pytest.mark.no_auto_user
    async def test_idempotent_lookup_requires_exact_owner_including_none(self, replay_store):
        manager = RunManager(store=replay_store)
        for owner, other in (("owner", None), (None, "owner")):
            key = f"lookup-{owner}"
            first = await manager.create_or_reject(key, user_id=owner, idempotency_key=key)
            row = await replay_store.find_idempotent_run(key, user_id=owner)
            assert row["run_id"] == first.run_id
            assert await replay_store.find_idempotent_run(key, user_id=other) is None
            assert await replay_store.find_idempotent_run(key, user_id="another-owner") is None

    @pytest.mark.anyio
    @pytest.mark.parametrize("admit", ["create", "create_or_reject"])
    async def test_run_record_owner_matches_row_stamped_from_context(self, tmp_path, admit):
        """Both record constructors resolve an omitted owner the way the SQL store does."""
        repo = await _make_repo(tmp_path)
        manager = RunManager(store=repo)
        record = await getattr(manager, admit)("thread-T")

        stored = await repo.get(record.run_id)
        assert stored is not None
        assert record.user_id == stored["user_id"] == "test-user-autouse"
        await _cleanup()

    @pytest.mark.anyio
    async def test_keyed_retry_without_explicit_user_reuses_row_stamped_from_context(self, tmp_path):
        """A retry that hydrates the stamped row must not read it as another user's run."""
        repo = await _make_repo(tmp_path)
        owner = RunManager(store=repo, worker_id="worker-a")
        peer = RunManager(store=repo, worker_id="worker-b")
        first = await owner.create_or_reject("thread-T", idempotency_key="http-run:retry")

        await owner.set_status(first.run_id, RunStatus.success)
        await owner.cleanup(first.run_id, delay=0)
        for manager in (peer, owner):
            retried = await manager.create_or_reject("thread-T", idempotency_key="http-run:retry")
            assert retried.run_id == first.run_id
            assert retried.idempotency_reused is True
        await _cleanup()

    @pytest.mark.anyio
    async def test_checkpoint_write_reservation_blocks_interrupt_run_on_sql_store(self, tmp_path):
        """An interrupt-strategy run cannot displace a durable checkpoint writer."""
        repo = await _make_repo(tmp_path)
        compaction_worker = RunManager(store=repo, worker_id="worker-a")
        run_worker = RunManager(store=repo, worker_id="worker-b")

        async with compaction_worker.reserve_thread_operation("thread-T", kind=ThreadOperationKind.checkpoint_write):
            with pytest.raises(ConflictError, match="checkpoint write"):
                await run_worker.create_or_reject("thread-T", multitask_strategy="interrupt")

        assert await repo.list_by_thread("thread-T") == []
        admitted = await run_worker.create_or_reject("thread-T")
        assert admitted.status == RunStatus.pending
        await _cleanup()

    @pytest.mark.anyio
    async def test_reservation_release_uses_record_user_without_ambient_context(self, tmp_path):
        """Release must not depend on the request ContextVar still being set."""
        repo = await _make_repo(tmp_path)
        manager = RunManager(store=repo)

        async with manager.reserve_thread_operation(
            "thread-T",
            kind=ThreadOperationKind.checkpoint_write,
            user_id="reservation-owner",
        ):
            inflight = await repo.list_inflight()
            assert len(inflight) == 1
            assert inflight[0]["user_id"] == "reservation-owner"

        assert await repo.list_inflight() == []
        await _cleanup()

    @pytest.mark.anyio
    async def test_interrupt_reclaims_expired_checkpoint_write_reservation_on_sql_store(self, tmp_path):
        """An expired durable checkpoint writer is immediately reclaimable."""
        repo = await _make_repo(tmp_path)
        expired = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
        await repo.put(
            "checkpoint-write-1",
            thread_id="thread-T",
            status="pending",
            operation_kind=ThreadOperationKind.checkpoint_write,
            owner_worker_id="dead-worker",
            lease_expires_at=expired,
            created_at=expired,
        )
        manager = RunManager(store=repo, worker_id="worker-b")

        admitted = await manager.create_or_reject("thread-T", multitask_strategy="interrupt")

        assert admitted.status == RunStatus.pending
        stale = await repo.get("checkpoint-write-1")
        assert stale is not None
        assert stale["status"] == "interrupted"
        assert stale["owner_worker_id"] == "worker-b"
        await _cleanup()

    @pytest.mark.anyio
    async def test_is_unique_violation_detects_real_sqlite_integrity_error(self, tmp_path):
        """``_is_unique_violation`` must return True for a real SQLite IntegrityError.

        SQLite raises ``UNIQUE constraint failed: runs.uq_runs_thread_active``
        which contains "unique" but neither "violat" nor "duplicate" — the
        previous substring-only heuristic returned False on SQLite, leaking the
        raw IntegrityError. This test triggers a real violation against the
        partial unique index and feeds the resulting SQLAlchemy IntegrityError
        (with the wrapped sqlite3.IntegrityError on ``.orig``) through the
        detector to assert True.
        """
        import sqlite3

        from sqlalchemy.exc import IntegrityError

        from deerflow.runtime.runs.manager import _is_unique_violation

        repo = await _make_repo(tmp_path)

        # First insert succeeds; second collides on the partial unique index.
        await repo.put("first", thread_id="thread-T", status="pending")
        with pytest.raises(IntegrityError) as exc_info:
            await repo.put("second", thread_id="thread-T", status="pending")

        # The wrapped driver exception must be a sqlite3 IntegrityError carrying
        # SQLITE_CONSTRAINT_UNIQUE. Walk the chain so we assert on the actual
        # driver-level signal, not the SQLAlchemy wrapper.
        driver = exc_info.value.orig
        assert isinstance(driver, sqlite3.IntegrityError)
        assert driver.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE

        # The detector must return True regardless of message phrasing.
        assert _is_unique_violation(exc_info.value) is True

        await _cleanup()

    @pytest.mark.anyio
    async def test_is_unique_violation_does_not_misclassify_application_exception(self):
        """Message fallbacks must not fire on non-IntegrityError exceptions.

        A ``ValueError`` / ``RuntimeError`` whose ``str()`` happens to
        contain ``"duplicate key"`` or ``"unique" + "violat"`` substrings
        must NOT be classified as a unique violation — that would silently
        mask real application bugs as HTTP 409 conflicts instead of 500.
        Pre-fix the substring-only fallback fired regardless of exception
        type. The fix gates the fallback on
        ``isinstance(current, (SAIntegrityError, sqlite3.IntegrityError))``.
        """
        from deerflow.runtime.runs.manager import _is_unique_violation

        assert _is_unique_violation(ValueError("duplicate key in input data: 'email'")) is False
        assert _is_unique_violation(RuntimeError("unique violat detected in config")) is False
        assert _is_unique_violation(Exception("unique constraint failed (in a unit test mock)")) is False

    @pytest.mark.anyio
    async def test_is_unique_violation_detects_psycopg3_sqlstate(self):
        """psycopg3 exposes the error code via ``sqlstate``, not ``pgcode``.

        On Postgres (the only supported multi-worker backend), psycopg3's
        ``sqlstate=23505`` must be detected as a unique violation without
        falling through to the message-substring fallback.
        """
        from sqlalchemy.exc import IntegrityError as SAIntegrityError

        from deerflow.runtime.runs.manager import _is_unique_violation

        # Simulate psycopg3's sqlstate attribute on a wrapped IntegrityError
        dbapi_err = Exception()
        dbapi_err.sqlstate = "23505"  # psycopg3 uses sqlstate

        sa_err = SAIntegrityError(
            "duplicate key value violates unique constraint",
            params=None,
            orig=dbapi_err,
        )

        assert _is_unique_violation(sa_err) is True

    @pytest.mark.anyio
    async def test_create_thread_operation_atomic_tolerates_tz_naive_lease_on_sqlite(self, tmp_path):
        """Interrupt path must not raise TypeError comparing naive vs aware datetimes.

        SQLite drops tzinfo on read despite ``DateTime(timezone=True)`` (see
        the comment in ``RunRepository._row_to_dict``). The interrupt branch
        of ``create_thread_operation_atomic`` compares ``row.lease_expires_at`` against
        the aware ``cutoff = datetime.now(UTC) - ...`` in Python. Under
        default config (heartbeat disabled) leases are always NULL so the
        ``is not None`` check short-circuits, but there is no guard against
        ``heartbeat_enabled=true`` on SQLite — a naive lease would raise
        ``TypeError: can't compare offset-naive and offset-aware datetimes``
        and surface as an opaque 500.

        Pre-fix this test fails with TypeError; post-fix it raises
        ConflictError (the live other-worker run blocks the interrupt).
        """
        from datetime import UTC, datetime, timedelta

        repo = await _make_repo(tmp_path)

        # Seed an active run owned by another worker with a still-valid lease.
        # The lease value is stored as ISO; SQLite reads it back as a tz-naive
        # datetime — exactly the shape that triggered the bug.
        valid_lease = (datetime.now(UTC) + timedelta(seconds=30)).isoformat()
        await repo.create_thread_operation_atomic(
            "valid-lease-run",
            thread_id="thread-T",
            owner_worker_id="other-worker",
            lease_expires_at=valid_lease,
            multitask_strategy="reject",
            created_at=datetime.now(UTC).isoformat(),
        )

        # The interrupt path must surface a clean ConflictError, not a
        # TypeError from the naive-vs-aware comparison.
        with pytest.raises(ConflictError, match="another worker"):
            await repo.create_thread_operation_atomic(
                "run-new",
                thread_id="thread-T",
                owner_worker_id="w1",
                lease_expires_at=(datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
                multitask_strategy="interrupt",
                created_at=datetime.now(UTC).isoformat(),
            )

        await _cleanup()

    # ------------------------------------------------------------------
    # claim_for_takeover SQL path
    # ------------------------------------------------------------------

    @pytest.mark.anyio
    async def test_claim_for_takeover_succeeds_with_expired_lease(self, tmp_path):
        repo = await _make_repo(tmp_path)
        grace = 10
        expired = (datetime.now(UTC) - timedelta(seconds=grace + 5)).isoformat()
        await repo.put("run-1", thread_id="t1", status="running", owner_worker_id="w-a", lease_expires_at=expired, created_at=datetime.now(UTC).isoformat())

        ok = await repo.claim_for_takeover("run-1", grace_seconds=grace, error="claimed")
        assert ok is True

        row = await repo.get("run-1")
        assert row["status"] == "error"
        assert row["error"] == "claimed"
        await _cleanup()

    @pytest.mark.anyio
    async def test_claim_for_takeover_fails_on_valid_lease(self, tmp_path):
        repo = await _make_repo(tmp_path)
        grace = 10
        valid = (datetime.now(UTC) + timedelta(seconds=30)).isoformat()
        await repo.put("run-1", thread_id="t1", status="running", owner_worker_id="w-a", lease_expires_at=valid, created_at=datetime.now(UTC).isoformat())

        ok = await repo.claim_for_takeover("run-1", grace_seconds=grace, error="claimed")
        assert ok is False

        row = await repo.get("run-1")
        assert row["status"] == "running"
        await _cleanup()

    @pytest.mark.anyio
    async def test_request_cancel_is_returned_by_owner_lease_renewal(self, tmp_path):
        """The SQL store must atomically carry the first cancel action to the owner."""
        repo = await _make_repo(tmp_path)
        lease = (datetime.now(UTC) + timedelta(seconds=30)).isoformat()
        await repo.put(
            "run-1",
            thread_id="t1",
            status="running",
            owner_worker_id="worker-a",
            lease_expires_at=lease,
        )

        assert await repo.request_cancel("run-1", action="rollback") == "rollback"
        assert await repo.request_cancel("run-1", action="interrupt") == "rollback"

        renewal = await repo.renew_lease(
            "run-1",
            owner_worker_id="worker-a",
            lease_expires_at=(datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
        )

        assert renewal.renewed is True
        assert renewal.cancel_action == "rollback"
        row = await repo.get("run-1")
        assert row["cancel_action"] == "rollback"
        assert row["cancel_requested_at"] is not None
        await _cleanup()

    @pytest.mark.anyio
    async def test_request_cancel_rejects_terminal_run(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("run-1", thread_id="t1", status="success")

        assert await repo.request_cancel("run-1", action="interrupt") is None
        await _cleanup()

    @pytest.mark.anyio
    async def test_cancel_request_wins_before_owner_completion(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put(
            "run-1",
            thread_id="t1",
            status="running",
            owner_worker_id="worker-a",
        )

        assert await repo.request_cancel("run-1", action="rollback") == "rollback"
        result = await repo.finalize_if_not_cancelled(
            "run-1",
            status="success",
            final_output={"output_status": "ready", "structured_response": {"ok": True}},
        )

        assert result.finalized is False
        assert result.cancel_action == "rollback"
        assert (await repo.get("run-1"))["final_output"] is None
        assert (await repo.get("run-1"))["status"] == "running"
        await _cleanup()

    @pytest.mark.anyio
    async def test_owner_completion_wins_before_cancel_request(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put(
            "run-1",
            thread_id="t1",
            status="running",
            owner_worker_id="worker-a",
        )

        result = await repo.finalize_if_not_cancelled(
            "run-1",
            status="success",
        )

        assert result.finalized is True
        assert await repo.request_cancel("run-1", action="rollback") is None
        assert (await repo.get("run-1"))["status"] == "success"
        await _cleanup()

    @pytest.mark.anyio
    async def test_reconciliation_claims_run_whose_expired_owner_attempted_renewal(self, tmp_path):
        """An expired lease cannot be renewed to evade the SQL takeover CAS."""
        repo = await _make_repo(tmp_path)
        grace = 10
        run_id = "renewed-after-scan"
        owner_worker_id = "worker-alive"
        try:
            await repo.put(
                run_id,
                thread_id="t1",
                status="running",
                owner_worker_id=owner_worker_id,
                lease_expires_at=(datetime.now(UTC) - timedelta(seconds=grace + 5)).isoformat(),
                created_at=(datetime.now(UTC) - timedelta(seconds=120)).isoformat(),
            )
            original_scan = repo.list_inflight_with_expired_lease

            async def scan_then_renew(*, before=None, grace_seconds=10):
                rows = await original_scan(before=before, grace_seconds=grace_seconds)
                renewed = await repo.update_lease(
                    run_id,
                    owner_worker_id=owner_worker_id,
                    lease_expires_at=(datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
                )
                assert renewed is False
                return rows

            repo.list_inflight_with_expired_lease = scan_then_renew
            manager = RunManager(store=repo)

            recovered = await manager.reconcile_orphaned_inflight_runs(error="orphaned")

            row = await repo.get(run_id)
            assert [r.run_id for r in recovered] == [run_id]
            assert row is not None
            assert row["status"] == "error"
            assert datetime.fromisoformat(row["lease_expires_at"]) < datetime.now(UTC)
        finally:
            await _cleanup()

    @pytest.mark.anyio
    async def test_claim_for_takeover_succeeds_with_null_lease(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("run-null", thread_id="t1", status="running", created_at=datetime.now(UTC).isoformat())

        ok = await repo.claim_for_takeover("run-null", grace_seconds=10, error="claimed")
        assert ok is True

        row = await repo.get("run-null")
        assert row["status"] == "error"
        await _cleanup()

    @pytest.mark.anyio
    async def test_claim_for_takeover_fails_on_terminal_row(self, tmp_path):
        repo = await _make_repo(tmp_path)
        await repo.put("run-done", thread_id="t1", status="success", created_at=datetime.now(UTC).isoformat())

        ok = await repo.claim_for_takeover("run-done", grace_seconds=10, error="claimed")
        assert ok is False
        await _cleanup()

    @pytest.mark.anyio
    async def test_claim_for_takeover_nonexistent_run(self, tmp_path):
        repo = await _make_repo(tmp_path)
        ok = await repo.claim_for_takeover("no-such-run", grace_seconds=10, error="claimed")
        assert ok is False
        await _cleanup()


class TestRunRepositoryDeleteByThread:
    """Bulk thread cleanup must never delete internal thread-operation rows."""

    @pytest.mark.anyio
    async def test_preserves_thread_operation_reservation(self, tmp_path):
        repo = await _make_repo(tmp_path)
        try:
            await repo.put("historical-run", thread_id="t1", user_id="alice", status="success", operation_kind="run")
            await repo.put(
                "delete-reservation",
                thread_id="t1",
                user_id="alice",
                status="pending",
                operation_kind=ThreadOperationKind.delete,
            )

            count = await repo.delete_by_thread("t1", user_id="alice")

            assert count == 1
            assert await repo.get("historical-run", user_id="alice") is None
            reservation = await repo.get("delete-reservation", user_id="alice")
            assert reservation is not None
            assert reservation["operation_kind"] == "delete"
        finally:
            await _cleanup()

    @pytest.mark.anyio
    async def test_is_owner_and_thread_scoped(self, tmp_path):
        repo = await _make_repo(tmp_path)
        try:
            await repo.put("alice-t1", thread_id="t1", user_id="alice", status="success")
            await repo.put("bob-t1", thread_id="t1", user_id="bob", status="success")
            await repo.put("alice-t2", thread_id="t2", user_id="alice", status="success")

            count = await repo.delete_by_thread("t1", user_id="alice")

            assert count == 1
            assert await repo.get("alice-t1", user_id="alice") is None
            assert await repo.get("bob-t1", user_id="bob") is not None
            assert await repo.get("alice-t2", user_id="alice") is not None
        finally:
            await _cleanup()

    @pytest.mark.anyio
    async def test_second_call_returns_zero(self, tmp_path):
        repo = await _make_repo(tmp_path)
        try:
            await repo.put("alice-t1", thread_id="t1", user_id="alice", status="success")

            assert await repo.delete_by_thread("t1", user_id="alice") == 1
            assert await repo.delete_by_thread("t1", user_id="alice") == 0
        finally:
            await _cleanup()


class TestMemoryRunStoreDeleteByThread:
    """MemoryRunStore mirrors the SQL store's cleanup semantics."""

    @pytest.mark.anyio
    async def test_removes_only_run_operations_for_the_owner(self):
        from deerflow.runtime.runs.store.memory import MemoryRunStore

        store = MemoryRunStore()
        await store.put("alice-run", thread_id="t1", user_id="alice", status="success")
        await store.put(
            "delete-reservation",
            thread_id="t1",
            user_id="alice",
            status="pending",
            operation_kind=ThreadOperationKind.delete,
        )
        await store.put("bob-run", thread_id="t1", user_id="bob", status="success")
        await store.put("alice-other-thread", thread_id="t2", user_id="alice", status="success")

        count = await store.delete_by_thread("t1", user_id="alice")

        assert count == 1
        assert await store.get("alice-run", user_id="alice") is None
        assert await store.get("delete-reservation", user_id="alice") is not None
        assert await store.get("bob-run", user_id="bob") is not None
        assert await store.get("alice-other-thread", user_id="alice") is not None

    @pytest.mark.anyio
    async def test_keeps_the_thread_index_consistent(self):
        from deerflow.runtime.runs.store.memory import MemoryRunStore

        store = MemoryRunStore()
        await store.put("alice-run", thread_id="t1", user_id="alice", status="success")
        await store.put(
            "delete-reservation",
            thread_id="t1",
            user_id="alice",
            status="pending",
            operation_kind=ThreadOperationKind.delete,
        )

        await store.delete_by_thread("t1", user_id="alice")

        assert "alice-run" not in store._runs
        assert "alice-run" not in store._runs_by_thread.get("t1", {})
        assert "delete-reservation" in store._runs_by_thread.get("t1", {})
        # list_by_thread is run-scoped, so the surviving reservation is not listed
        # even though the row is still tracked.
        assert await store.list_by_thread("t1", user_id="alice") == []


class TestMergeOwnedMetadata:
    """Both stores merge metadata only for the live owner of an active row."""

    @staticmethod
    @contextlib.asynccontextmanager
    async def _store(kind, tmp_path):
        if kind == "memory":
            from deerflow.runtime.runs.store.memory import MemoryRunStore

            yield MemoryRunStore()
            return
        if kind == "sqlite":
            try:
                yield await _make_repo(tmp_path)
            finally:
                await _cleanup()
            return
        uri = os.environ.get("TEST_POSTGRES_URI") or os.environ.get("DEERFLOW_TEST_POSTGRES_URL")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI or DEERFLOW_TEST_POSTGRES_URL")

        from support.postgres import asyncpg_test_url

        from deerflow.config.database_config import DatabaseConfig
        from deerflow.persistence.engine import get_engine, get_session_factory, init_engine_from_config

        schema = f"owned_metadata_{uuid4().hex}"
        await init_engine_from_config(DatabaseConfig(backend="postgres", postgres_url=asyncpg_test_url(uri), postgres_schema=schema))
        try:
            yield RunRepository(get_session_factory())
        finally:
            async with get_engine().begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True))
            await _cleanup()

    @staticmethod
    async def _put_owned(store, *, status="running", lease_delta=timedelta(seconds=30)):
        lease = (datetime.now(UTC) + lease_delta).isoformat()
        await store.put(
            "run-1",
            thread_id="t1",
            status=status,
            owner_worker_id="worker-a",
            lease_expires_at=lease,
            error="kept",
            metadata={"existing": 1},
        )
        # MemoryRunStore.get returns its live row; compare against a copy.
        return copy.deepcopy(await store.get("run-1"))

    @pytest.mark.anyio
    @pytest.mark.parametrize("kind", ["memory", "sqlite", "postgresql"])
    @pytest.mark.parametrize("heartbeat", [True, False])
    async def test_only_committed_output_is_visible_to_owner_and_peer(self, kind, heartbeat, tmp_path, monkeypatch):
        from deerflow.config.run_ownership_config import RunOwnershipConfig

        async with self._store(kind, tmp_path) as store:
            owner = RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=heartbeat))
            peer = RunManager(store=store, worker_id="peer")
            record = await owner.create_or_reject("t1", user_id="alice", idempotency_request={"kind": "input", "schema_sha256": "b" * 64})
            method = "finalize_if_not_cancelled" if heartbeat else "update_status"
            commit = getattr(store, method)
            expected = {"output_status": "ready", "structured_response": {"value": [1, False]}}
            output = copy.deepcopy(expected)
            observed = []

            async def observe(*args, **kwargs):
                observed.append((record.final_output, (await peer.get(record.run_id, user_id="alice")).final_output))
                output["structured_response"]["value"].clear()
                return await commit(*args, **kwargs)

            monkeypatch.setattr(store, method, observe)
            await owner.set_status_if_not_cancelled(record.run_id, RunStatus.success, final_output=output)
            assert observed == [(None, None)]
            assert record.final_output == record.terminal_commit_proof.final_output == expected
            await owner.set_status_if_not_cancelled(record.run_id, RunStatus.success, final_output={"output_status": "invalid"})
            await owner.update_run_completion(record.run_id, status="success", total_tokens=1, final_output={"output_status": "invalid"})
            assert record.terminal_status_persisted and record.final_output == expected
            replay = await peer.get(record.run_id, user_id="alice")
            assert (replay.status, replay.final_output) == (RunStatus.success, expected)
            assert await peer.get(record.run_id, user_id="bob") is None
            replay.final_output["structured_response"].clear()
            assert (await peer.get(record.run_id, user_id="alice")).final_output == expected

    @pytest.mark.anyio
    @pytest.mark.parametrize("kind", ["memory", "sqlite", "postgresql"])
    @pytest.mark.parametrize("status", ["pending", "running"])
    async def test_live_owner_merges_only_metadata(self, kind, status, tmp_path):
        async with self._store(kind, tmp_path) as store:
            before = await self._put_owned(store, status=status)

            assert await store.merge_owned_metadata("run-1", {"evidence": {"v": 1}}, owner_worker_id="worker-a") is True

            after = await store.get("run-1")
            assert after["metadata"] == {"existing": 1, "evidence": {"v": 1}}
            for key in ("status", "owner_worker_id", "lease_expires_at", "error", "stop_reason"):
                assert after[key] == before[key]
            assert after["change_seq"] > before["change_seq"]

    @pytest.mark.anyio
    @pytest.mark.parametrize("kind", ["memory", "sqlite", "postgresql"])
    @pytest.mark.parametrize("case", ["foreign-owner", "expired-lease", "terminal-row", "peer-takeover"])
    async def test_rejects_write_without_live_ownership(self, kind, case, tmp_path):
        async with self._store(kind, tmp_path) as store:
            owner = "worker-a"
            if case == "foreign-owner":
                await self._put_owned(store)
                owner = "worker-b"
            elif case == "expired-lease":
                await self._put_owned(store, lease_delta=timedelta(seconds=-5))
            elif case == "terminal-row":
                await self._put_owned(store, status="success")
            else:
                await self._put_owned(store, lease_delta=timedelta(seconds=-60))
                assert await store.claim_for_takeover("run-1", grace_seconds=10, error="reclaimed", stop_reason="orphan_recovered") is True
            before = copy.deepcopy(await store.get("run-1"))

            assert await store.merge_owned_metadata("run-1", {"evidence": {"v": 1}}, owner_worker_id=owner) is False

            after = await store.get("run-1")
            for key in ("status", "metadata", "owner_worker_id", "lease_expires_at", "error", "stop_reason"):
                assert after[key] == before[key]

    @pytest.mark.anyio
    async def test_missing_row_is_rejected(self, tmp_path):
        repo = await _make_repo(tmp_path)
        try:
            assert await repo.merge_owned_metadata("missing", {"evidence": {}}, owner_worker_id="worker-a") is False
        finally:
            await _cleanup()
