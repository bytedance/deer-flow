"""Tests for MessageArchiveHook and GET /api/threads/{thread_id}/message-archive."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.runtime import Runtime

from app.gateway.routers import threads
from deerflow.agents.middlewares.message_archive_hook import MessageArchiveHook, message_archive_hook
from deerflow.agents.middlewares.summarization_middleware import SummarizationEvent
from deerflow.config.paths import Paths


def _event(
    messages_to_summarize,
    thread_id: str | None = "thread-abc",
    agent_name: str | None = None,
    user_id: str | None = None,
) -> SummarizationEvent:
    context: dict[str, str] = {}
    if thread_id:
        context["thread_id"] = thread_id
    if user_id:
        context["user_id"] = user_id
    runtime = Runtime(context=context)
    return SummarizationEvent(
        messages_to_summarize=tuple(messages_to_summarize),
        preserved_messages=(),
        thread_id=thread_id,
        agent_name=agent_name,
        runtime=runtime,
    )


def _msgs(*contents: str) -> list:
    msgs = []
    for i, content in enumerate(contents):
        if i % 2 == 0:
            msgs.append(HumanMessage(content=content, id=f"id-{i}"))
        else:
            msgs.append(AIMessage(content=content, id=f"id-{i}"))
    return msgs


def test_hook_writes_messages_to_archive(tmp_path: Path) -> None:
    hook = MessageArchiveHook()
    msgs = _msgs("hello", "world")

    with patch("deerflow.agents.middlewares.message_archive_hook.get_paths", return_value=Paths(tmp_path)):
        hook(_event(msgs, user_id="user1"))

    archive = Paths(tmp_path).thread_dir("thread-abc", user_id="user1") / "message_archive.jsonl"
    assert archive.exists()
    lines = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 2
    assert lines[0]["content"] == "hello"
    assert lines[1]["content"] == "world"
    assert lines[0]["id"] == "id-0"
    assert lines[1]["id"] == "id-1"


def test_hook_creates_parent_directory_if_missing(tmp_path: Path) -> None:
    hook = MessageArchiveHook()
    msgs = _msgs("hi")
    thread_dir = tmp_path / "users" / "u1" / "threads" / "t1"
    assert not thread_dir.exists()

    with patch("deerflow.agents.middlewares.message_archive_hook.get_paths") as mock_paths:
        mock_paths.return_value.thread_dir.return_value = thread_dir
        hook(_event(msgs, thread_id="t1", user_id="u1"))

    assert (thread_dir / "message_archive.jsonl").exists()


def test_hook_deduplicates_across_cycles(tmp_path: Path) -> None:
    hook = MessageArchiveHook()
    cycle1 = [HumanMessage(content="m1", id="id-0"), AIMessage(content="m2", id="id-1")]
    cycle2 = [HumanMessage(content="m3", id="id-2"), AIMessage(content="m4", id="id-3")]

    with patch("deerflow.agents.middlewares.message_archive_hook.get_paths", return_value=Paths(tmp_path)):
        hook(_event(cycle1, thread_id="t1", user_id="user1"))
        hook(_event(cycle1 + cycle2, thread_id="t1", user_id="user1"))

    archive = Paths(tmp_path).thread_dir("t1", user_id="user1") / "message_archive.jsonl"
    lines = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines() if line.strip()]
    ids = [line["id"] for line in lines]
    assert ids == ["id-0", "id-1", "id-2", "id-3"]


def test_hook_writes_message_without_id(tmp_path: Path) -> None:
    hook = MessageArchiveHook()
    msgs = [HumanMessage(content="no-id-msg")]

    with patch("deerflow.agents.middlewares.message_archive_hook.get_paths", return_value=Paths(tmp_path)):
        hook(_event(msgs, thread_id="t1", user_id="user1"))

    archive = Paths(tmp_path).thread_dir("t1", user_id="user1") / "message_archive.jsonl"
    lines = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["content"] == "no-id-msg"


def test_hook_normalizes_non_finite_floats(tmp_path: Path) -> None:
    hook = MessageArchiveHook()
    msg = AIMessage(content="scored", id="id-nan", response_metadata={"logprob": float("-inf")})

    with patch("deerflow.agents.middlewares.message_archive_hook.get_paths", return_value=Paths(tmp_path)):
        hook(_event([msg], thread_id="t1", user_id="user1"))

    archive = Paths(tmp_path).thread_dir("t1", user_id="user1") / "message_archive.jsonl"
    line = json.loads(archive.read_text(encoding="utf-8").strip())
    assert line["response_metadata"]["logprob"] is None


def test_hook_skips_when_thread_id_is_none() -> None:
    hook = MessageArchiveHook()
    hook(_event(_msgs("hi"), thread_id=None))


def test_hook_skips_corrupt_lines_on_dedup_read(tmp_path: Path) -> None:
    hook = MessageArchiveHook()
    paths = Paths(tmp_path)
    thread_dir = paths.thread_dir("t1", user_id="u1")
    thread_dir.mkdir(parents=True)
    archive = thread_dir / "message_archive.jsonl"
    archive.write_text('{"id": "id-0", "type": "human", "content": "old"}\n{CORRUPT JSON\n', encoding="utf-8")

    msgs = [HumanMessage(content="old-msg", id="id-0"), AIMessage(content="new-msg", id="id-1")]
    with patch("deerflow.agents.middlewares.message_archive_hook.get_paths", return_value=paths):
        hook(_event(msgs, thread_id="t1", user_id="u1"))

    ids = []
    for raw in archive.read_text(encoding="utf-8").splitlines():
        try:
            ids.append(json.loads(raw)["id"])
        except Exception:
            pass
    assert ids == ["id-0", "id-1"]


def test_hook_does_not_crash_on_invalid_thread_id() -> None:
    hook = MessageArchiveHook()
    msgs = _msgs("hi")

    with patch("deerflow.agents.middlewares.message_archive_hook.get_paths") as mock_paths:
        mock_paths.return_value.thread_dir.side_effect = ValueError("invalid thread_id")
        hook(_event(msgs, user_id="u1"))


def test_module_exposes_singleton() -> None:
    assert isinstance(message_archive_hook, MessageArchiveHook)


@pytest.mark.asyncio
async def test_get_message_archive_endpoint_returns_messages_and_strips_hidden_data_urls(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    thread_dir = paths.thread_dir("thread-read", user_id="alice")
    thread_dir.mkdir(parents=True)
    archive = thread_dir / "message_archive.jsonl"
    archive.write_text(
        "\n".join(
            [
                json.dumps({"id": "m1", "type": "human", "content": "first question"}),
                "{corrupt json",
                json.dumps(
                    {
                        "id": "m2",
                        "type": "human",
                        "additional_kwargs": {"hide_from_ui": True},
                        "content": [
                            {"type": "text", "text": "caption"},
                            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                        ],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    request = SimpleNamespace()
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("app.gateway.routers.threads.get_effective_user_id", return_value="alice"),
    ):
        response = await threads.get_message_archive.__wrapped__("thread-read", request)

    assert response["has_more"] is False
    assert [msg["id"] for msg in response["data"]] == ["m1", "m2"]
    assert response["data"][0]["content"] == "first question"
    assert response["data"][1]["content"] == [{"type": "text", "text": "caption"}]


@pytest.mark.asyncio
async def test_get_message_archive_endpoint_returns_empty_when_missing(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    request = SimpleNamespace()
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("app.gateway.routers.threads.get_effective_user_id", return_value="alice"),
    ):
        response = await threads.get_message_archive.__wrapped__("thread-missing", request)

    assert response == {"data": [], "has_more": False}


def _compaction_middleware():
    from unittest.mock import AsyncMock, MagicMock

    from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware

    model = MagicMock()
    model.ainvoke = AsyncMock(return_value=SimpleNamespace(text="compressed summary"))
    model.with_config.return_value = model
    return DeerFlowSummarizationMiddleware(
        model=model,
        trigger=("messages", 6),
        keep=("messages", 2),
        token_counter=len,
        before_summarization=[message_archive_hook],
    )


@pytest.mark.asyncio
async def test_async_compaction_then_regeneration_hides_superseded_archive_entries(tmp_path: Path) -> None:
    from langchain_core.messages import ToolMessage

    from deerflow.runtime.context_keys import CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    paths = Paths(tmp_path)
    run_store = MemoryRunStore()
    run_manager = RunManager(store=run_store)
    event_store = MemoryRunEventStore()
    thread_id = "thread-regen-compact"

    await run_store.put("run-1", thread_id=thread_id, user_id="alice", status="success")
    middleware = _compaction_middleware()
    runtime = Runtime(
        context={
            "thread_id": thread_id,
            "user_id": "alice",
            "run_id": "run-1",
            CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY: frozenset(),
        }
    )
    messages = [
        HumanMessage(content="Solve this hard task", id="h-1"),
        AIMessage(content="step 1", id="ai-1", tool_calls=[{"id": "tc-1", "name": "bash", "args": {}}]),
        ToolMessage(content="out 1", tool_call_id="tc-1", id="tool-1"),
        AIMessage(content="step 2", id="ai-2", tool_calls=[{"id": "tc-2", "name": "bash", "args": {}}]),
        ToolMessage(content="out 2", tool_call_id="tc-2", id="tool-2"),
        AIMessage(content="step 3", id="ai-3", tool_calls=[{"id": "tc-3", "name": "bash", "args": {}}]),
        ToolMessage(content="out 3", tool_call_id="tc-3", id="tool-3"),
        AIMessage(content="final step", id="ai-4"),
        AIMessage(content="wrap up", id="ai-5"),
    ]

    with patch("deerflow.agents.middlewares.message_archive_hook.get_paths", return_value=paths):
        result = await middleware.abefore_model({"messages": messages}, runtime)

    assert result is not None
    archive_path = paths.thread_dir(thread_id, user_id="alice") / "message_archive.jsonl"
    archived_rows = [json.loads(line) for line in archive_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [row["id"] for row in archived_rows] == ["ai-1", "tool-1", "ai-2", "tool-2", "ai-3", "tool-3"]
    assert all(row.get("run_id") == "run-1" for row in archived_rows)

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(run_manager=run_manager, run_event_store=event_store)),
    )

    # A failed regeneration must keep run-1's archived history visible.
    await run_store.put(
        "run-2-failed",
        thread_id=thread_id,
        user_id="alice",
        status="error",
        metadata={"regenerate_from_run_id": "run-1"},
    )
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("app.gateway.routers.threads.get_effective_user_id", return_value="alice"),
    ):
        before_success = await threads.get_message_archive.__wrapped__(thread_id, request)
    assert [row["id"] for row in before_success["data"]] == ["ai-1", "tool-1", "ai-2", "tool-2", "ai-3", "tool-3"]

    # Once regeneration succeeds, run-1 is hidden and none of its 6 archived messages resurface.
    await run_store.put(
        "run-3-success",
        thread_id=thread_id,
        user_id="alice",
        status="success",
        metadata={"regenerate_from_run_id": "run-1"},
    )
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("app.gateway.routers.threads.get_effective_user_id", return_value="alice"),
    ):
        after_success = await threads.get_message_archive.__wrapped__(thread_id, request)
    assert after_success == {"data": [], "has_more": False}


@pytest.mark.asyncio
async def test_multi_turn_compaction_keeps_prior_turn_when_latest_run_is_superseded(tmp_path: Path) -> None:
    from langchain_core.messages import ToolMessage

    from deerflow.runtime.context_keys import CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    paths = Paths(tmp_path)
    run_store = MemoryRunStore()
    run_manager = RunManager(store=run_store)
    event_store = MemoryRunEventStore()
    thread_id = "thread-multi-turn-regen"

    await run_store.put("run-1", thread_id=thread_id, user_id="alice", status="success")
    await run_store.put("run-2", thread_id=thread_id, user_id="alice", status="success")

    middleware = _compaction_middleware()
    runtime = Runtime(
        context={
            "thread_id": thread_id,
            "user_id": "alice",
            "run_id": "run-2",
            CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY: frozenset({"h-1", "ai-1"}),
        }
    )
    messages = [
        HumanMessage(content="turn 1 prompt", id="h-1"),
        AIMessage(content="turn 1 answer", id="ai-1"),
        HumanMessage(content="turn 2 prompt", id="h-2"),
        AIMessage(content="turn 2 step 1", id="ai-2", tool_calls=[{"id": "tc-1", "name": "bash", "args": {}}]),
        ToolMessage(content="turn 2 tool 1", tool_call_id="tc-1", id="tool-2"),
        AIMessage(content="turn 2 step 2", id="ai-3"),
        AIMessage(content="turn 2 final", id="ai-4"),
    ]

    with patch("deerflow.agents.middlewares.message_archive_hook.get_paths", return_value=paths):
        result = await middleware.abefore_model({"messages": messages}, runtime)

    assert result is not None
    await run_store.put(
        "run-3-regen",
        thread_id=thread_id,
        user_id="alice",
        status="success",
        metadata={"regenerate_from_run_id": "run-2"},
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(run_manager=run_manager, run_event_store=event_store)),
    )
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("app.gateway.routers.threads.get_effective_user_id", return_value="alice"),
    ):
        response = await threads.get_message_archive.__wrapped__(thread_id, request)

    # Turn 1 (pre-existing) remains visible; Turn 2's superseded messages are hidden.
    assert [row["id"] for row in response["data"]] == ["h-1", "ai-1"]


@pytest.mark.asyncio
async def test_legacy_unattributed_archive_uses_paginated_event_store_fallback_and_retains_unjournaled_history(tmp_path: Path) -> None:
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    paths = Paths(tmp_path)
    run_store = MemoryRunStore()
    run_manager = RunManager(store=run_store)
    event_store = MemoryRunEventStore()
    thread_id = "thread-legacy-paginated"

    await run_store.put("run-hidden", thread_id=thread_id, user_id="alice", status="success")
    await run_store.put(
        "run-regen",
        thread_id=thread_id,
        user_id="alice",
        status="success",
        metadata={"regenerate_from_run_id": "run-hidden"},
    )
    # Seed >200 messages in run-hidden so Layer 2 must paginate beyond a single 200-row batch.
    for index in range(205):
        await event_store.put(
            thread_id=thread_id,
            run_id="run-hidden",
            event_type="llm.ai.response",
            category="message",
            content={"id": f"hidden-msg-{index}", "type": "ai", "content": f"step {index}"},
        )

    thread_dir = paths.thread_dir(thread_id, user_id="alice")
    thread_dir.mkdir(parents=True)
    archive_path = thread_dir / "message_archive.jsonl"
    archive_path.write_text(
        "\n".join(
            [
                json.dumps({"id": "unjournaled-legacy-1", "type": "human", "content": "pre-journal question"}),
                json.dumps({"id": "hidden-msg-0", "type": "ai", "content": "first superseded step"}),
                json.dumps({"id": "hidden-msg-204", "type": "ai", "content": "last superseded step beyond 200"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(run_manager=run_manager, run_event_store=event_store)),
    )
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("app.gateway.routers.threads.get_effective_user_id", return_value="alice"),
    ):
        response = await threads.get_message_archive.__wrapped__(thread_id, request)

    assert [row["id"] for row in response["data"]] == ["unjournaled-legacy-1"]


@pytest.mark.asyncio
async def test_edit_replay_hides_superseded_source_and_failed_attempt_archives(tmp_path: Path) -> None:
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    paths = Paths(tmp_path)
    run_store = MemoryRunStore()
    run_manager = RunManager(store=run_store)
    event_store = MemoryRunEventStore()
    thread_id = "thread-edit-replay"

    await run_store.put("run-visible", thread_id=thread_id, user_id="alice", status="success")
    await run_store.put("run-edited-source", thread_id=thread_id, user_id="alice", status="success")
    await run_store.put(
        "run-edit-failed",
        thread_id=thread_id,
        user_id="alice",
        status="error",
        metadata={"replay_kind": "edit", "regenerate_from_run_id": "run-edited-source"},
    )
    await run_store.put(
        "run-edit-success",
        thread_id=thread_id,
        user_id="alice",
        status="success",
        metadata={"replay_kind": "edit", "regenerate_from_run_id": "run-edited-source"},
    )

    thread_dir = paths.thread_dir(thread_id, user_id="alice")
    thread_dir.mkdir(parents=True)
    (thread_dir / "message_archive.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"id": "m-vis", "type": "ai", "content": "kept", "run_id": "run-visible"}),
                json.dumps({"id": "m-src", "type": "ai", "content": "old source", "run_id": "run-edited-source"}),
                json.dumps({"id": "m-fail", "type": "ai", "content": "failed edit", "run_id": "run-edit-failed"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(run_manager=run_manager, run_event_store=event_store)),
    )
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("app.gateway.routers.threads.get_effective_user_id", return_value="alice"),
    ):
        response = await threads.get_message_archive.__wrapped__(thread_id, request)

    assert [row["id"] for row in response["data"]] == ["m-vis"]


def test_archive_ignores_unverified_run_id_and_dedupes_by_id_and_run_id(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    hook = MessageArchiveHook()
    forged = HumanMessage(content="forged", id="h-forged", additional_kwargs={"run_id": "forged-run"})

    with patch("deerflow.agents.middlewares.message_archive_hook.get_paths", return_value=paths):
        hook(_event([forged], thread_id="t1", user_id="alice"))
        # Re-archiving the same id under a verified run_id writes a distinct (id, run_id) entry.
        verified_event = SummarizationEvent(
            messages_to_summarize=(HumanMessage(content="verified", id="h-forged"),),
            preserved_messages=(),
            thread_id="t1",
            agent_name=None,
            runtime=Runtime(context={"thread_id": "t1", "user_id": "alice", "run_id": "run-real"}),
            message_run_ids=(("h-forged", "run-real"),),
        )
        hook(verified_event)

    archive_path = paths.thread_dir("t1", user_id="alice") / "message_archive.jsonl"
    rows = [json.loads(line) for line in archive_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 2
    assert "run_id" not in rows[0]
    assert rows[1]["run_id"] == "run-real"


@pytest.mark.asyncio
async def test_get_message_archive_fails_closed_when_visibility_lookup_errors(tmp_path: Path) -> None:
    from fastapi import HTTPException

    paths = Paths(tmp_path)
    thread_dir = paths.thread_dir("thread-fail-closed", user_id="alice")
    thread_dir.mkdir(parents=True)
    (thread_dir / "message_archive.jsonl").write_text(
        json.dumps({"id": "m-1", "type": "ai", "content": "archived", "run_id": "run-1"}) + "\n",
        encoding="utf-8",
    )

    class _BrokenRunManager:
        async def list_successful_regenerate_sources(self, *_args, **_kwargs):
            raise RuntimeError("db unavailable")

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(run_manager=_BrokenRunManager(), run_event_store=None)),
    )
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("app.gateway.routers.threads.get_effective_user_id", return_value="alice"),
        pytest.raises(HTTPException) as exc_info,
    ):
        await threads.get_message_archive.__wrapped__("thread-fail-closed", request)

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to get thread message archive"
