"""Tests for thread-global message history pagination."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from _router_auth_helpers import make_authed_test_app
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage

from app.gateway.routers import thread_runs
from deerflow.runtime import RunRecord
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.journal import build_branch_history_seed_events
from deerflow.runtime.runs.manager import EditReplayVisibility


def _make_app(
    event_store: MemoryRunEventStore,
    *,
    superseded: set[str] | None = None,
    edit_visibility: EditReplayVisibility | None = None,
    records=None,
    feedback=None,
):
    app = make_authed_test_app()
    app.include_router(thread_runs.router)
    app.state.run_event_store = event_store
    run_manager = AsyncMock()
    run_manager.list_successful_regenerate_sources.return_value = superseded or set()
    run_manager.list_edit_replay_visibility.return_value = edit_visibility or EditReplayVisibility()
    run_manager.get_many_by_thread.return_value = records or {}
    app.state.run_manager = run_manager
    feedback_repo = AsyncMock()
    feedback_repo.list_by_run_ids.return_value = feedback or {}
    feedback_repo.list_by_thread_grouped.return_value = feedback or {}
    app.state.feedback_repo = feedback_repo
    return app


async def _put_message(store, run_id, message_type, message_id, *, caller="lead_agent", **fields):
    return await store.put(
        thread_id="thread-1",
        run_id=run_id,
        event_type="llm.ai.response" if message_type == "ai" else "llm.human.input",
        category="message",
        content={"type": message_type, "id": message_id, "content": message_id, "additional_kwargs": {}, **fields},
        metadata={"caller": caller},
    )


def test_thread_page_orders_across_runs_and_paginates_without_gaps():
    store = MemoryRunEventStore()

    async def seed():
        for index in range(1, 7):
            await _put_message(store, f"run-{(index + 1) // 2}", "human" if index % 2 else "ai", f"m-{index}")

    asyncio.run(seed())
    app = _make_app(store)
    with TestClient(app) as client:
        latest = client.get("/api/threads/thread-1/messages/page?limit=3")
        older = client.get("/api/threads/thread-1/messages/page?limit=3&before_seq=4")

    assert latest.status_code == 200
    assert [row["seq"] for row in latest.json()["data"]] == [4, 5, 6]
    assert latest.json()["has_more"] is True
    assert latest.json()["next_before_seq"] == 4
    assert [row["seq"] for row in older.json()["data"]] == [1, 2, 3]
    assert older.json()["has_more"] is False
    assert older.json()["next_before_seq"] is None


@pytest.mark.parametrize("caller", ["middleware:title", "subagent:general-purpose"])
def test_thread_page_scans_past_internal_ai_chunks_to_fill_visible_page(monkeypatch, caller):
    monkeypatch.setattr(thread_runs, "THREAD_MESSAGE_PAGE_SCAN_BATCH", 3)
    store = MemoryRunEventStore()

    async def seed():
        await _put_message(store, "run-1", "human", "visible-old")
        for index in range(3):
            await _put_message(store, "run-1", "ai", f"internal-{index}", caller=caller)
        await _put_message(store, "run-2", "human", "visible-new-human")
        await _put_message(store, "run-2", "ai", "visible-new-ai")

    asyncio.run(seed())
    app = _make_app(store)
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/messages/page?limit=2")

    body = response.json()
    assert [row["seq"] for row in body["data"]] == [5, 6]
    assert body["has_more"] is True
    assert body["next_before_seq"] == 5


def test_thread_page_hides_subagent_ai_but_keeps_root_task_result():
    store = MemoryRunEventStore()

    async def seed():
        await _put_message(store, "run-1", "human", "user-prompt")
        await store.put(
            thread_id="thread-1",
            run_id="run-1",
            event_type="llm.ai.response",
            category="message",
            content={
                "type": "ai",
                "id": "lead-task-call",
                "content": "",
                "tool_calls": [{"id": "task-0", "name": "task", "args": {}}],
                "additional_kwargs": {},
            },
            metadata={"caller": "lead_agent"},
        )
        await _put_message(
            store,
            "run-1",
            "ai",
            "internal-subagent-answer",
            caller="subagent:general-purpose",
        )
        await store.put(
            thread_id="thread-1",
            run_id="run-1",
            event_type="llm.tool.result",
            category="message",
            content={
                "type": "tool",
                "id": "root-task-result",
                "tool_call_id": "task-0",
                "content": "Task Succeeded. Result: poem",
                "additional_kwargs": {"subagent_status": "completed"},
            },
            metadata={},
        )
        await _put_message(store, "run-1", "ai", "lead-final-answer")

    asyncio.run(seed())
    app = _make_app(store)
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/messages/page")

    assert response.status_code == 200
    assert [row["content"]["id"] for row in response.json()["data"]] == [
        "user-prompt",
        "lead-task-call",
        "root-task-result",
        "lead-final-answer",
    ]


def test_thread_page_scans_large_middleware_only_region_with_production_batch_size():
    store = MemoryRunEventStore()

    async def seed():
        await _put_message(store, "run-old", "human", "visible-old")
        for index in range(thread_runs.THREAD_MESSAGE_PAGE_SCAN_BATCH * 2):
            await _put_message(store, "run-middle", "ai", f"middleware-{index}", caller="middleware:title")
        await _put_message(store, "run-new", "human", "visible-new-human")
        await _put_message(store, "run-new", "ai", "visible-new-ai")

    asyncio.run(seed())
    original_list_messages = store.list_messages
    store.list_messages = AsyncMock(wraps=original_list_messages)
    app = _make_app(store)
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/messages/page?limit=2")

    body = response.json()
    assert response.status_code == 200
    assert [row["seq"] for row in body["data"]] == [404, 405]
    assert body["has_more"] is True
    assert body["next_before_seq"] == 404
    assert store.list_messages.await_count == 3


def test_thread_page_filters_all_successfully_superseded_runs_before_filling():
    store = MemoryRunEventStore()

    async def seed():
        await _put_message(store, "run-a", "ai", "answer-a")
        await _put_message(store, "run-b", "ai", "answer-b")
        await _put_message(store, "run-c", "ai", "answer-c")

    asyncio.run(seed())
    app = _make_app(store, superseded={"run-a", "run-b"})
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/messages/page?limit=2")

    body = response.json()
    assert [row["run_id"] for row in body["data"]] == ["run-c"]
    assert body["has_more"] is False
    assert body["next_before_seq"] is None


def test_thread_page_applies_edit_replay_visibility_before_filling():
    store = MemoryRunEventStore()

    async def seed():
        await _put_message(store, "source-success", "ai", "source-success-answer")
        await _put_message(store, "edit-success", "ai", "edit-success-answer")
        await _put_message(store, "source-failed", "ai", "source-failed-answer")
        await _put_message(store, "edit-failed", "ai", "edit-failed-answer")

    asyncio.run(seed())
    app = _make_app(
        store,
        edit_visibility=EditReplayVisibility(
            hidden_source_run_ids={"source-success"},
            hidden_attempt_run_ids={"edit-failed"},
        ),
    )
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/messages/page?limit=4")

    body = response.json()
    assert [row["run_id"] for row in body["data"]] == ["edit-success", "source-failed"]
    assert body["has_more"] is False
    assert body["next_before_seq"] is None


def test_legacy_thread_messages_apply_regenerate_and_edit_replay_visibility():
    store = MemoryRunEventStore()

    async def seed():
        await _put_message(store, "regen-source", "ai", "regen-source-answer")
        await _put_message(store, "source-success", "ai", "source-success-answer")
        await _put_message(store, "edit-success", "ai", "edit-success-answer")
        await _put_message(store, "source-failed", "ai", "source-failed-answer")
        await _put_message(store, "edit-failed", "ai", "edit-failed-answer")

    asyncio.run(seed())
    app = _make_app(
        store,
        superseded={"regen-source"},
        edit_visibility=EditReplayVisibility(
            hidden_source_run_ids={"source-success"},
            hidden_attempt_run_ids={"edit-failed"},
        ),
    )
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/messages?limit=5")

    assert [row["run_id"] for row in response.json()] == ["edit-success", "source-failed"]


def test_legacy_thread_messages_applies_limit_after_visibility_filtering(monkeypatch):
    monkeypatch.setattr(thread_runs, "THREAD_MESSAGE_LEGACY_SCAN_BATCH", 2)
    store = MemoryRunEventStore()

    async def seed():
        await _put_message(store, "visible-old-1", "ai", "visible-old-1-answer")
        await _put_message(store, "visible-old-2", "ai", "visible-old-2-answer")
        await _put_message(store, "hidden-new-1", "ai", "hidden-new-1-answer")
        await _put_message(store, "hidden-new-2", "ai", "hidden-new-2-answer")

    asyncio.run(seed())
    app = _make_app(store, superseded={"hidden-new-1", "hidden-new-2"})
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/messages?limit=2")

    assert response.status_code == 200
    assert [row["run_id"] for row in response.json()] == ["visible-old-1", "visible-old-2"]


def test_thread_page_keeps_earlier_branch_turns_when_the_last_one_is_regenerated():
    """Regenerating a branch's inherited answer must not delete the turns before
    it (#4458).

    Supersession is run-scoped, so it can only stay confined to the regenerated
    turn while each seeded turn owns its own synthetic run id — this pins the
    seed builder's turn scoping against the filter that consumes it.
    """
    store = MemoryRunEventStore()
    branch_thread = "thread-1"

    async def seed():
        seed_events = build_branch_history_seed_events(
            [
                HumanMessage(id="h1", content="turn one"),
                AIMessage(id="a1", content="answer one"),
                HumanMessage(id="h2", content="turn two"),
                AIMessage(id="a2", content="answer two"),
            ],
            thread_id=branch_thread,
            run_id_prefix=f"branch-seed-{branch_thread}",
            parent_thread_id="parent-thread",
        )
        await store.put_batch(seed_events)
        # The regenerate run re-journals the same human id plus a fresh answer.
        await _put_message(store, "live-run", "human", "h2")
        await _put_message(store, "live-run", "ai", "a2-new")
        # Resolve the superseded source the way `_find_target_run_id` does:
        # the run id carried by the regenerated assistant row itself.
        return next(event["run_id"] for event in seed_events if event["content"]["id"] == "a2")

    superseded_run_id = asyncio.run(seed())
    app = _make_app(store, superseded={superseded_run_id})
    with TestClient(app) as client:
        body = client.get("/api/threads/thread-1/messages/page?limit=50").json()

    assert [row["content"]["id"] for row in body["data"]] == ["h1", "a1", "h2", "a2-new"]


def test_thread_page_logs_rows_missing_sequence_values(caplog):
    store = AsyncMock()
    store.list_messages.return_value = [{"run_id": "run-1", "content": {"type": "human"}}]
    app = _make_app(store)

    with caplog.at_level(logging.ERROR, logger="app.gateway.routers.thread_runs"):
        with TestClient(app) as client, pytest.raises(RuntimeError, match="missing sequence values"):
            client.get("/api/threads/thread-1/messages/page")

    assert "Thread message scan found rows without sequence values" in caplog.text
    assert "thread_id=thread-1" in caplog.text
    assert "scan_before=None" in caplog.text
    assert "row_count=1" in caplog.text


def test_thread_page_logs_when_scan_cursor_does_not_advance(caplog):
    store = AsyncMock()
    store.list_messages.return_value = [{"run_id": "run-1", "seq": 10, "content": {"type": "human"}}]
    app = _make_app(store)

    with caplog.at_level(logging.ERROR, logger="app.gateway.routers.thread_runs"):
        with TestClient(app) as client, pytest.raises(RuntimeError, match="did not advance"):
            client.get("/api/threads/thread-1/messages/page?before_seq=10")

    assert "Thread message scan cursor did not advance" in caplog.text
    assert "thread_id=thread-1" in caplog.text
    assert "scan_before=10" in caplog.text
    assert "next_cursor=10" in caplog.text
    assert "row_count=1" in caplog.text


def test_thread_page_feedback_only_attaches_to_global_last_ai_row():
    store = MemoryRunEventStore()

    async def seed():
        await _put_message(store, "run-1", "ai", "draft")
        await _put_message(store, "run-1", "human", "follow-up")
        await _put_message(store, "run-1", "ai", "final")

    asyncio.run(seed())
    original_list_messages = store.list_messages
    original_get_last_visible_ai_seq_by_run = store.get_last_visible_ai_seq_by_run
    store.list_messages = AsyncMock(wraps=original_list_messages)
    store.get_last_visible_ai_seq_by_run = AsyncMock(wraps=original_get_last_visible_ai_seq_by_run)
    feedback = {"run-1": {"feedback_id": "fb-1", "rating": 1, "comment": "good"}}
    app = _make_app(store, feedback=feedback)
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/messages/page?limit=3")

    data = response.json()["data"]
    assert data[0]["feedback"] is None
    assert data[1]["feedback"] is None
    assert data[2]["feedback"] == {"feedback_id": "fb-1", "rating": 1, "comment": "good"}
    scan_user_id = store.list_messages.await_args.kwargs["user_id"]
    enrichment_user_id = store.get_last_visible_ai_seq_by_run.await_args.kwargs["user_id"]
    assert enrichment_user_id == scan_user_id
    feedback_repo = app.state.feedback_repo
    feedback_repo.list_by_run_ids.assert_awaited_once_with("thread-1", {"run-1"}, user_id=scan_user_id)
    feedback_repo.list_by_thread_grouped.assert_not_awaited()


def test_thread_page_helpers_forward_explicit_user_without_request_context():
    event_store = AsyncMock()
    event_store.list_messages.return_value = []
    event_store.get_last_visible_ai_seq_by_run.return_value = {}
    run_manager = AsyncMock()
    run_manager.list_successful_regenerate_sources.return_value = set()
    run_manager.get_many_by_thread.return_value = {}
    request = MagicMock()
    request.app.state.run_event_store = event_store
    request.app.state.run_manager = run_manager
    request.app.state.feedback_repo = AsyncMock()

    async def exercise_helpers():
        await thread_runs._scan_thread_message_page(
            "thread-1",
            limit=10,
            before_seq=None,
            request=request,
            user_id="background-user",
        )
        await thread_runs._enrich_thread_message_page(
            "thread-1",
            [{"run_id": "run-1", "seq": 1, "content": {"type": "human"}}],
            request=request,
            user_id="background-user",
        )

    asyncio.run(exercise_helpers())

    assert event_store.list_messages.await_args.kwargs["user_id"] == "background-user"
    assert event_store.get_last_visible_ai_seq_by_run.await_args.kwargs["user_id"] == "background-user"


def test_thread_page_scan_rejects_any_row_without_sequence():
    event_store = AsyncMock()
    event_store.list_messages.return_value = [
        {"run_id": "run-1", "seq": 1, "content": {"type": "human"}},
        {"run_id": "run-1", "content": {"type": "ai"}},
    ]
    run_manager = AsyncMock()
    run_manager.list_successful_regenerate_sources.return_value = set()
    request = MagicMock()
    request.app.state.run_event_store = event_store
    request.app.state.run_manager = run_manager

    with pytest.raises(RuntimeError, match="missing sequence values"):
        asyncio.run(
            thread_runs._scan_thread_message_page(
                "thread-1",
                limit=1,
                before_seq=None,
                request=request,
                user_id="user-1",
            )
        )


@pytest.mark.parametrize("hidden", [{"additional_kwargs": {"hide_from_ui": True}}, {"name": "summary"}])
def test_thread_page_batch_hydrates_duration_for_old_runs(hidden):
    store = MemoryRunEventStore()
    asyncio.run(_put_message(store, "run-old", "ai", "answer"))
    asyncio.run(_put_message(store, "run-old", "ai", "hidden", **hidden))
    record = RunRecord(
        run_id="run-old",
        thread_id="thread-1",
        assistant_id=None,
        status="success",
        on_disconnect="cancel",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:07Z",
    )
    feedback = {"feedback_id": "fb-1", "rating": 1, "comment": "good"}
    app = _make_app(store, records={"run-old": record}, feedback={"run-old": feedback})
    with TestClient(app) as client:
        url = "/api/threads/thread-1/messages/page"
        latest = client.get(url, params={"limit": 1}).json()
        older = client.get(url, params={"limit": 1, "before_seq": latest["next_before_seq"]}).json()

    answer = older["data"][0]
    assert answer["content"]["id"] == "answer"
    assert answer["content"]["additional_kwargs"]["turn_duration"] == 7
    assert answer["feedback"] == feedback
    assert "turn_duration" not in latest["data"][0]["content"]["additional_kwargs"]
    assert latest["data"][0]["feedback"] is None


def test_thread_page_stamps_turn_duration_on_last_ai_message_only():
    # #4152 regression: a run with multiple AI messages (multi-step turn) must
    # carry turn_duration on the LAST AI message only, not on every one.
    store = MemoryRunEventStore()

    async def seed():
        await _put_message(store, "run-multi", "ai", "first-answer", additional_kwargs={"turn_duration": 45, "trace_id": "keep"})
        await _put_message(store, "run-multi", "ai", "second-answer")

    asyncio.run(seed())
    record = RunRecord(
        run_id="run-multi",
        thread_id="thread-1",
        assistant_id=None,
        status="success",
        on_disconnect="cancel",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:09Z",
    )
    app = _make_app(store, records={"run-multi": record})
    with TestClient(app) as client:
        url = "/api/threads/thread-1/messages/page"
        data = client.get(url).json()["data"]
        latest = client.get(url, params={"limit": 1}).json()
        older = client.get(url, params={"limit": 1, "before_seq": latest["next_before_seq"]}).json()

    # Splitting the run across pages must not stamp the intermediate AI message.
    assert older["data"] + latest["data"] == data
    first_row = next(row for row in data if row["content"]["id"] == "first-answer")
    second_row = next(row for row in data if row["content"]["id"] == "second-answer")
    assert second_row["content"]["additional_kwargs"]["turn_duration"] == 9
    assert first_row["content"]["additional_kwargs"] == {"trace_id": "keep"}
    stored = asyncio.run(store.list_messages_by_run("thread-1", "run-multi"))
    assert stored[0]["content"]["additional_kwargs"]["turn_duration"] == 45


def test_thread_page_preserves_tool_and_subagent_wrapper_metadata():
    store = MemoryRunEventStore()
    asyncio.run(
        store.put(
            thread_id="thread-1",
            run_id="run-tool",
            event_type="tool.result",
            category="message",
            content={
                "type": "tool",
                "id": "tool-message-1",
                "tool_call_id": "call-1",
                "content": "result",
                "artifact": {"kind": "subagent"},
            },
            metadata={"caller": "subagent:research", "task_id": "task-1", "message_index": 3},
        )
    )
    app = _make_app(store)
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/messages/page")

    row = response.json()["data"][0]
    assert row["run_id"] == "run-tool"
    assert row["content"]["artifact"] == {"kind": "subagent"}
    assert row["metadata"] == {"caller": "subagent:research", "task_id": "task-1", "message_index": 3}


def test_thread_page_empty_and_exact_limit_cursor_contract():
    empty_store = MemoryRunEventStore()
    with TestClient(_make_app(empty_store)) as client:
        empty = client.get("/api/threads/thread-1/messages/page?limit=2")
    assert empty.json() == {"data": [], "has_more": False, "next_before_seq": None}

    store = MemoryRunEventStore()

    async def seed():
        await _put_message(store, "run-1", "human", "one")
        await _put_message(store, "run-1", "ai", "two")

    asyncio.run(seed())
    with TestClient(_make_app(store)) as client:
        exact = client.get("/api/threads/thread-1/messages/page?limit=2")
    assert [row["seq"] for row in exact.json()["data"]] == [1, 2]
    assert exact.json()["has_more"] is False
    assert exact.json()["next_before_seq"] is None


def test_thread_page_rejects_forward_cursor_and_invalid_bounds():
    app = _make_app(MemoryRunEventStore())
    with TestClient(app) as client:
        assert client.get("/api/threads/thread-1/messages/page?after_seq=1").status_code == 422
        assert client.get("/api/threads/thread-1/messages/page?limit=0").status_code == 422
        assert client.get("/api/threads/thread-1/messages/page?limit=201").status_code == 422
        assert client.get("/api/threads/thread-1/messages/page?before_seq=0").status_code == 422


@pytest.mark.anyio
async def test_sqlite_thread_page_cursor_at_max_event_seq_round_trips(tmp_path):
    """A server-generated cursor at the seq ceiling must be accepted by the next page."""
    from uuid import uuid4

    import httpx

    from app.gateway.auth.models import User
    from deerflow.constants import MAX_EVENT_SEQ
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
    from deerflow.persistence.models.run_event import RunEventThreadSeqRow
    from deerflow.runtime.events.store.db import DbRunEventStore
    from deerflow.runtime.user_context import reset_current_user, set_current_user

    await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}", sqlite_dir=str(tmp_path))
    user = User(id=uuid4(), email="thread-page@example.com", password_hash="x", system_role="user")
    token = set_current_user(user)
    try:
        session_factory = get_session_factory()
        async with session_factory() as session:
            session.add(RunEventThreadSeqRow(thread_id="thread-1", seq=MAX_EVENT_SEQ - 2))
            await session.commit()
        store = DbRunEventStore(session_factory)
        await _put_message(store, "run-1", "human", "older")
        await _put_message(store, "run-1", "ai", "newest")

        app = make_authed_test_app(user_factory=lambda: user)
        app.include_router(thread_runs.router)
        app.state.run_event_store = store
        run_manager = AsyncMock()
        run_manager.list_successful_regenerate_sources.return_value = set()
        run_manager.list_edit_replay_visibility.return_value = EditReplayVisibility()
        run_manager.get_many_by_thread.return_value = {}
        app.state.run_manager = run_manager
        feedback_repo = AsyncMock()
        feedback_repo.list_by_run_ids.return_value = {}
        app.state.feedback_repo = feedback_repo

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as client:
            latest = await client.get("/api/threads/thread-1/messages/page", params={"limit": 1})
            assert latest.status_code == 200, latest.text
            page = latest.json()
            assert page["has_more"] is True
            assert page["next_before_seq"] == MAX_EVENT_SEQ

            older = await client.get(
                "/api/threads/thread-1/messages/page",
                params={"limit": 1, "before_seq": page["next_before_seq"]},
            )
        assert older.status_code == 200, older.text
        assert [row["seq"] for row in older.json()["data"]] == [MAX_EVENT_SEQ - 1]
    finally:
        reset_current_user(token)
        await close_engine()
