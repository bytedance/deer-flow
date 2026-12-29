"""Tests for FeedbackRepository and follow-up association.

Uses temp SQLite DB for ORM tests.
"""

import pytest
from _repository_race_helpers import miss_select_factory
from sqlalchemy.exc import IntegrityError

from deerflow.persistence.feedback import FeedbackAlreadyExistsError, FeedbackRepository
from deerflow.persistence.feedback.sql import _UPSERT_MAX_ATTEMPTS


async def _make_feedback_repo(tmp_path):
    from deerflow.persistence.engine import get_session_factory, init_engine

    url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
    return FeedbackRepository(get_session_factory())


async def _cleanup():
    from deerflow.persistence.engine import close_engine

    await close_engine()


# -- FeedbackRepository --


class TestFeedbackRepository:
    @pytest.mark.anyio
    async def test_create_twice_for_same_run_and_user_raises_already_exists(self, tmp_path):
        """A second create for one (thread, run, user) raises a domain error, not a raw IntegrityError."""
        repo = await _make_feedback_repo(tmp_path)
        try:
            first = await repo.create(run_id="r1", thread_id="t1", rating=1, user_id="u1", message_id="msg-a")
            with pytest.raises(FeedbackAlreadyExistsError):
                await repo.create(run_id="r1", thread_id="t1", rating=-1, user_id="u1", message_id="msg-b")

            rows = await repo.list_by_run("t1", "r1", user_id="u1")
            assert [(row["feedback_id"], row["rating"]) for row in rows] == [(first["feedback_id"], 1)]
            # The session was rolled back, so the repository keeps working.
            other = await repo.create(run_id="r1", thread_id="t1", rating=-1, user_id="u2")
            assert other["user_id"] == "u2"
        finally:
            await _cleanup()

    @pytest.mark.anyio
    async def test_create_reraises_integrity_errors_other_than_the_run_user_key(self, tmp_path, monkeypatch):
        """A violation that is not the (thread, run, user) key, e.g. a feedback_id collision, is not reported as 'already exists'."""
        import uuid
        from types import SimpleNamespace

        from deerflow.persistence.feedback import sql as feedback_sql

        fixed_id = uuid.UUID("00000000-0000-4000-8000-000000000001")
        monkeypatch.setattr(feedback_sql, "uuid", SimpleNamespace(uuid4=lambda: fixed_id))
        repo = await _make_feedback_repo(tmp_path)
        try:
            await repo.create(run_id="r1", thread_id="t1", rating=1, user_id="u1")
            with pytest.raises(IntegrityError):
                await repo.create(run_id="r2", thread_id="t1", rating=1, user_id="u2")
        finally:
            await _cleanup()

    @pytest.mark.anyio
    async def test_create_invalid_rating_zero(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        with pytest.raises(ValueError):
            await repo.create(run_id="r1", thread_id="t1", rating=0)
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_by_run(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        await repo.create(run_id="r1", thread_id="t1", rating=1, user_id="user-1")
        await repo.create(run_id="r1", thread_id="t1", rating=-1, user_id="user-2")
        await repo.create(run_id="r2", thread_id="t1", rating=1, user_id="user-1")
        results = await repo.list_by_run("t1", "r1", user_id=None)
        assert len(results) == 2
        assert all(r["run_id"] == "r1" for r in results)
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_by_thread(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        await repo.create(run_id="r1", thread_id="t1", rating=1)
        await repo.create(run_id="r2", thread_id="t1", rating=-1)
        await repo.create(run_id="r3", thread_id="t2", rating=1)
        results = await repo.list_by_thread("t1")
        assert len(results) == 2
        assert all(r["thread_id"] == "t1" for r in results)
        await _cleanup()

    @pytest.mark.anyio
    async def test_delete(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        created = await repo.create(run_id="r1", thread_id="t1", rating=1)
        deleted = await repo.delete(created["feedback_id"])
        assert deleted is True
        assert await repo.get(created["feedback_id"]) is None
        await _cleanup()

    @pytest.mark.anyio
    async def test_delete_nonexistent(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        deleted = await repo.delete("nonexistent")
        assert deleted is False
        await _cleanup()

    @pytest.mark.anyio
    async def test_aggregate_by_run(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        await repo.create(run_id="r1", thread_id="t1", rating=1, user_id="user-1")
        await repo.create(run_id="r1", thread_id="t1", rating=1, user_id="user-2")
        await repo.create(run_id="r1", thread_id="t1", rating=-1, user_id="user-3")
        stats = await repo.aggregate_by_run("t1", "r1")
        assert stats["total"] == 3
        assert stats["positive"] == 2
        assert stats["negative"] == 1
        assert stats["run_id"] == "r1"
        await _cleanup()

    @pytest.mark.anyio
    async def test_aggregate_empty(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        stats = await repo.aggregate_by_run("t1", "r1")
        assert stats["total"] == 0
        assert stats["positive"] == 0
        assert stats["negative"] == 0
        await _cleanup()

    @pytest.mark.anyio
    async def test_upsert_updates_existing(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        first = await repo.upsert(run_id="r1", thread_id="t1", rating=1, user_id="u1")
        second = await repo.upsert(run_id="r1", thread_id="t1", rating=-1, user_id="u1", comment="changed my mind")
        assert second["feedback_id"] == first["feedback_id"]
        assert second["rating"] == -1
        assert second["comment"] == "changed my mind"
        await _cleanup()

    @pytest.mark.anyio
    async def test_upsert_retries_as_update_when_concurrent_insert_wins(self, tmp_path):
        """A losing first-submission INSERT updates the winner's row instead of raising IntegrityError."""
        repo = await _make_feedback_repo(tmp_path)
        try:
            first = await repo.upsert(run_id="r1", thread_id="t1", rating=1, user_id="u1")
            real_factory = repo._sf
            repo._sf, _ = miss_select_factory(real_factory)
            try:
                second = await repo.upsert(run_id="r1", thread_id="t1", rating=-1, user_id="u1", comment="second tab")
            finally:
                repo._sf = real_factory

            assert second["feedback_id"] == first["feedback_id"]
            assert second["rating"] == -1
            assert second["comment"] == "second tab"
            rows = await repo.list_by_run("t1", "r1", user_id="u1")
            assert [row["feedback_id"] for row in rows] == [first["feedback_id"]]
        finally:
            await _cleanup()

    @pytest.mark.anyio
    async def test_upsert_raises_the_integrity_error_once_retries_are_exhausted(self, tmp_path):
        """If every attempt still collides, the original IntegrityError propagates instead of being swallowed."""
        repo = await _make_feedback_repo(tmp_path)
        try:
            first = await repo.upsert(run_id="r1", thread_id="t1", rating=1, user_id="u1")
            real_factory = repo._sf
            repo._sf, sessions = miss_select_factory(real_factory, misses=None)
            try:
                with pytest.raises(IntegrityError, match="feedback.thread_id, feedback.run_id, feedback.user_id"):
                    await repo.upsert(run_id="r1", thread_id="t1", rating=-1, user_id="u1")
            finally:
                repo._sf = real_factory

            assert [session.missed for session in sessions] == [_UPSERT_MAX_ATTEMPTS]
            rows = await repo.list_by_run("t1", "r1", user_id="u1")
            assert [(row["feedback_id"], row["rating"]) for row in rows] == [(first["feedback_id"], 1)]
        finally:
            await _cleanup()

    @pytest.mark.anyio
    async def test_upsert_different_users_separate(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        r1 = await repo.upsert(run_id="r1", thread_id="t1", rating=1, user_id="u1")
        r2 = await repo.upsert(run_id="r1", thread_id="t1", rating=-1, user_id="u2")
        assert r1["feedback_id"] != r2["feedback_id"]
        assert r1["rating"] == 1
        assert r2["rating"] == -1
        await _cleanup()

    @pytest.mark.anyio
    async def test_upsert_invalid_rating(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        with pytest.raises(ValueError):
            await repo.upsert(run_id="r1", thread_id="t1", rating=0, user_id="u1")
        await _cleanup()

    @pytest.mark.anyio
    async def test_delete_by_run(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        await repo.upsert(run_id="r1", thread_id="t1", rating=1, user_id="u1")
        deleted = await repo.delete_by_run(thread_id="t1", run_id="r1", user_id="u1")
        assert deleted is True
        results = await repo.list_by_run("t1", "r1", user_id="u1")
        assert len(results) == 0
        await _cleanup()

    @pytest.mark.anyio
    async def test_delete_by_run_nonexistent(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        deleted = await repo.delete_by_run(thread_id="t1", run_id="r1", user_id="u1")
        assert deleted is False
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_by_thread_grouped(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        await repo.upsert(run_id="r1", thread_id="t1", rating=1, user_id="u1")
        await repo.upsert(run_id="r2", thread_id="t1", rating=-1, user_id="u1")
        await repo.upsert(run_id="r3", thread_id="t2", rating=1, user_id="u1")
        grouped = await repo.list_by_thread_grouped("t1", user_id="u1")
        assert "r1" in grouped
        assert "r2" in grouped
        assert "r3" not in grouped
        assert grouped["r1"]["rating"] == 1
        assert grouped["r2"]["rating"] == -1
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_by_run_ids_is_thread_and_owner_scoped(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        await repo.upsert(run_id="r1", thread_id="t1", rating=1, user_id="u1")
        await repo.upsert(run_id="r2", thread_id="t1", rating=-1, user_id="u1")
        await repo.upsert(run_id="r3", thread_id="t1", rating=1, user_id="u1")
        await repo.upsert(run_id="r1", thread_id="t1", rating=-1, user_id="u2")
        await repo.upsert(run_id="r2", thread_id="t2", rating=1, user_id="u1")

        grouped = await repo.list_by_run_ids("t1", {"r1", "r2"}, user_id="u1")

        assert set(grouped) == {"r1", "r2"}
        assert grouped["r1"]["rating"] == 1
        assert grouped["r2"]["rating"] == -1
        await _cleanup()

    @pytest.mark.anyio
    async def test_unfiltered_reads_collapse_multi_user_feedback_deterministically(self, tmp_path):
        """Explicit-None reads (internal callers) collapse same-run feedback rows.

        Several browser users can hold feedback on one run of a shared
        NULL-owner thread; the per-run collapse must be deterministic —
        the most recently created feedback wins, ``feedback_id`` breaks ties.
        """
        import asyncio

        repo = await _make_feedback_repo(tmp_path)
        await repo.upsert(run_id="r1", thread_id="t1", rating=1, user_id="u1")
        # Guarantee a strictly later created_at than the first row.
        await asyncio.sleep(0.01)
        second = await repo.upsert(run_id="r1", thread_id="t1", rating=-1, user_id="u2")

        for _ in range(3):
            grouped = await repo.list_by_thread_grouped("t1", user_id=None)
            by_run_ids = await repo.list_by_run_ids("t1", {"r1"}, user_id=None)
            assert grouped["r1"]["feedback_id"] == second["feedback_id"]
            assert grouped["r1"]["rating"] == -1
            assert grouped["r1"]["user_id"] == "u2"
            assert by_run_ids["r1"]["feedback_id"] == second["feedback_id"]
        await _cleanup()

    @pytest.mark.anyio
    async def test_list_by_run_ids_empty_skips_query(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)

        assert await repo.list_by_run_ids("t1", set(), user_id="u1") == {}
        await _cleanup()


# -- Follow-up association --


class TestDeleteByThread:
    """Thread deletion clears feedback without crossing owner or thread scope."""

    @pytest.mark.anyio
    async def test_deletes_only_the_owners_rows_for_that_thread(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        try:
            await repo.create(run_id="r1", thread_id="t1", rating=1, user_id="alice")
            await repo.create(run_id="r2", thread_id="t1", rating=-1, user_id="alice")
            await repo.create(run_id="r1", thread_id="t1", rating=1, user_id="bob")
            await repo.create(run_id="r1", thread_id="t2", rating=1, user_id="alice")

            count = await repo.delete_by_thread("t1", user_id="alice")

            assert count == 2
            assert await repo.list_by_thread("t1", user_id="alice") == []
            assert len(await repo.list_by_thread("t1", user_id="bob")) == 1
            assert len(await repo.list_by_thread("t2", user_id="alice")) == 1
        finally:
            await _cleanup()

    @pytest.mark.anyio
    async def test_second_call_returns_zero(self, tmp_path):
        repo = await _make_feedback_repo(tmp_path)
        try:
            await repo.create(run_id="r1", thread_id="t1", rating=1, user_id="alice")

            assert await repo.delete_by_thread("t1", user_id="alice") == 1
            assert await repo.delete_by_thread("t1", user_id="alice") == 0
        finally:
            await _cleanup()
