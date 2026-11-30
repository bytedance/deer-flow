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
