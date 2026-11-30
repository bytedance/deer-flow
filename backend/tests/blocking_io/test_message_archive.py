"""Regression anchors: message archive writes and reads must stay off the event loop.

``MessageArchiveHook`` reads ``{thread_dir}/message_archive.jsonl`` to
deduplicate message IDs and appends newly summarized messages before compaction
commits, and ``GET /api/threads/{thread_id}/message-archive`` serves that file
over HTTP. Both must execute off the Gateway event loop so strict blocking-I/O
detection never trips (and so ``MessageArchiveHook`` cannot silently swallow a
``BlockingError`` and let compaction proceed without a durable archive).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.gateway.routers import threads
from deerflow.agents.middlewares.message_archive_hook import message_archive_hook
from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware
from deerflow.config.paths import Paths
from deerflow.runtime.user_context import get_effective_user_id

pytestmark = pytest.mark.asyncio


def _middleware() -> DeerFlowSummarizationMiddleware:
    model = MagicMock()
    model.ainvoke = AsyncMock(return_value=SimpleNamespace(text="compressed summary"))
    model.with_config.return_value = model
    return DeerFlowSummarizationMiddleware(
        model=model,
        trigger=("messages", 4),
        keep=("messages", 2),
        token_counter=len,
        before_summarization=[message_archive_hook],
    )


def _read_archive_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _seed_archive(paths: Paths, thread_id: str, user_id: str, rows: list[dict]) -> Path:
    thread_dir = paths.thread_dir(thread_id, user_id=user_id)
    thread_dir.mkdir(parents=True, exist_ok=True)
    archive_path = thread_dir / "message_archive.jsonl"
    archive_path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return archive_path


async def test_async_compaction_archives_messages_off_the_event_loop(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    paths = await asyncio.to_thread(Paths, tmp_path)
    runtime = SimpleNamespace(context={"thread_id": "thread-archive-offloop", "user_id": "alice"})
    middleware = _middleware()

    cycle1 = [
        HumanMessage("first question", id="h1"),
        AIMessage("first answer", id="a1"),
        HumanMessage("second question", id="h2"),
        AIMessage("second answer", id="a2"),
    ]
    cycle2 = [
        HumanMessage("first question", id="h1"),
        AIMessage("first answer", id="a1"),
        HumanMessage("third question", id="h3"),
        AIMessage("third answer", id="a3"),
        HumanMessage("fourth question", id="h4"),
        AIMessage("fourth answer", id="a4"),
    ]

    with (
        patch("deerflow.agents.middlewares.message_archive_hook.get_paths", return_value=paths),
        caplog.at_level("DEBUG"),
    ):
        result1 = await middleware.abefore_model({"messages": cycle1}, runtime)
        result2 = await middleware.abefore_model({"messages": cycle2}, runtime)

    assert result1 is not None
    assert result2 is not None
    assert "Blocking call" not in caplog.text

    archive_path = await asyncio.to_thread(lambda: paths.thread_dir("thread-archive-offloop", user_id="alice") / "message_archive.jsonl")
    archived = await asyncio.to_thread(_read_archive_lines, archive_path)
    assert [row["id"] for row in archived] == ["h1", "a1", "h3", "a3"]


async def test_get_message_archive_endpoint_does_not_block_event_loop(tmp_path: Path) -> None:
    user_id = get_effective_user_id()
    paths = await asyncio.to_thread(Paths, tmp_path)
    await asyncio.to_thread(
        _seed_archive,
        paths,
        "thread-archive-get",
        user_id,
        [
            {"id": "m1", "type": "human", "content": "archived user turn"},
            {"id": "m2", "type": "ai", "content": "archived assistant turn"},
        ],
    )
    request = SimpleNamespace()

    with patch("app.gateway.routers.threads.get_paths", return_value=paths):
        response = await threads.get_message_archive.__wrapped__("thread-archive-get", request)

    assert response == {
        "data": [
            {"id": "m1", "type": "human", "content": "archived user turn"},
            {"id": "m2", "type": "ai", "content": "archived assistant turn"},
        ],
        "has_more": False,
    }
