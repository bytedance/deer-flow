from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _router_auth_helpers import call_unwrapped, make_authed_test_app
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.base import empty_checkpoint, uuid6
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import MessagesState, StateGraph
from support.run_start import reporting_reuse
from support.scaling import LINEAR_LIMIT, growth

from deerflow.knowledge_scope import KNOWLEDGE_SCOPE_KEY, KNOWLEDGE_SCOPE_RUNTIME_KEY
from deerflow.runtime import DisconnectMode, RunRecord, RunStatus
from deerflow.runtime.checkpoint_state import CheckpointStateAccessor
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.runs.manager import RunManager
from deerflow.runtime.runs.store.memory import MemoryRunStore
from deerflow.runtime.runs.worker import RunContext, run_agent
from deerflow.utils.messages import ORIGINAL_USER_CONTENT_KEY


def _checkpoint(
    checkpoint_id: str,
    messages: list[object],
    *,
    metadata: dict | None = None,
    goal: dict | None = None,
    next_tasks: tuple[str, ...] = (),
    parent_config: dict | None = None,
):
    channel_values = {"messages": messages}
    if goal is not None:
        channel_values["goal"] = goal
    return SimpleNamespace(
        config={
            "configurable": {
                "thread_id": "thread-1",
                "checkpoint_ns": "",
                "checkpoint_id": checkpoint_id,
                "checkpoint_map": None,
            }
        },
        checkpoint={"channel_values": channel_values},
        metadata=metadata or {},
        parent_config=parent_config,
        next=next_tasks,
    )


async def _put_memory_checkpoint(
    checkpointer: InMemorySaver,
    thread_id: str,
    messages: list[object],
    *,
    step: int,
    parent_config: dict | None = None,
    metadata: dict | None = None,
) -> dict:
    checkpoint = empty_checkpoint()
    checkpoint["id"] = str(uuid6())
    checkpoint["channel_values"] = {"messages": messages}
    checkpoint["channel_versions"] = {"messages": step}
    checkpoint_metadata = {
        "step": step,
        "source": "loop",
        "writes": {"test": {"messages": messages}},
        "parents": {},
    }
    checkpoint_metadata.update(metadata or {})
    return await checkpointer.aput(
        parent_config or {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        checkpoint,
        checkpoint_metadata,
        {"messages": step},
    )


async def _collect_checkpoints(checkpointer: InMemorySaver, config: dict) -> list:
    return [checkpoint async for checkpoint in checkpointer.alist(config)]


class FakeCheckpointer:
    def __init__(self, history, *, latest=None, materialized_history=None, materialized_latest=None):
        self.history = history
        self.latest = latest
        self.materialized_history = materialized_history
        self.materialized_latest = materialized_latest
        self.alist_limits = []

    async def aget_tuple(self, config):
        checkpoint_id = config.get("configurable", {}).get("checkpoint_id")
        if checkpoint_id:
            return next((item for item in self.history if item.config["configurable"]["checkpoint_id"] == checkpoint_id), None)
        return self.latest or (self.history[0] if self.history else None)

    async def alist(self, config, limit=200):
        self.alist_limits.append(limit)
        for item in self.history[:limit]:
            yield item


def _snapshot(checkpoint_id: str, messages: list[object], *, metadata: dict | None = None):
    return SimpleNamespace(
        values={"messages": messages},
        config={
            "configurable": {
                "thread_id": "thread-1",
                "checkpoint_ns": "",
                "checkpoint_id": checkpoint_id,
                "checkpoint_map": None,
            }
        },
        metadata=metadata or {},
    )


def _human_input_response(
    value: str,
    *,
    request_id: str,
    source: str = "ask_clarification",
) -> dict:
    return {
        "version": 1,
        "kind": "human_input_response",
        "source": source,
        "request_id": request_id,
        "response_kind": "text",
        "value": value,
    }


class FakeAccessor:
    def __init__(self, checkpointer: FakeCheckpointer):
        self.checkpointer = checkpointer

    @staticmethod
    def _from_raw(checkpoint):
        return SimpleNamespace(
            values=dict(checkpoint.checkpoint.get("channel_values", {})),
            config=checkpoint.config,
            metadata=checkpoint.metadata,
            parent_config=getattr(checkpoint, "parent_config", None),
            next=getattr(checkpoint, "next", ()),
        )

    async def aget(self, config):
        materialized_latest = getattr(self.checkpointer, "materialized_latest", None)
        if materialized_latest is not None and not config.get("configurable", {}).get("checkpoint_id"):
            return materialized_latest
        raw = await self.checkpointer.aget_tuple(config)
        return self._from_raw(raw) if raw is not None else SimpleNamespace(values={}, config={}, metadata={})

    async def ahistory(self, config, *, limit=None):
        alist_limits = getattr(self.checkpointer, "alist_limits", None)
        if alist_limits is not None:
            alist_limits.append(limit)
        history = getattr(self.checkpointer, "materialized_history", None)
        if history is None:
            if hasattr(self.checkpointer, "history"):
                history = [self._from_raw(item) for item in self.checkpointer.history]
            else:
                history = [self._from_raw(item) async for item in self.checkpointer.alist(config, limit=limit)]
        return history[:limit]


@pytest.fixture(autouse=True)
def _patch_checkpoint_accessor(monkeypatch):
    from app.gateway import services
    from app.gateway.routers import thread_runs

    def build_accessor(request, *, thread_id, assistant_id=None, checkpoint_id=None):
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        if checkpoint_id is not None:
            config["configurable"]["checkpoint_id"] = checkpoint_id
        return FakeAccessor(request.app.state.checkpointer), config

    async def build_thread_accessor(request, *, thread_id, checkpoint_id=None):
        return build_accessor(request, thread_id=thread_id, checkpoint_id=checkpoint_id)

    monkeypatch.setattr(services, "build_checkpoint_state_accessor", build_accessor)
    monkeypatch.setattr(thread_runs, "build_thread_checkpoint_state_accessor", build_thread_accessor)


class FakeEventStore:
    def __init__(self, rows):
        self.rows = rows

    async def list_messages(self, thread_id, *, limit=50, before_seq=None, after_seq=None, user_id=None):
        rows = [{**row, "seq": seq} for seq, row in enumerate(self.rows, 1) if before_seq is None or seq < before_seq]
        return rows[-limit:]

    async def list_messages_by_run(self, thread_id, run_id, *, limit=50, before_seq=None, user_id=None):
        rows = await self.list_messages(thread_id, limit=len(self.rows) or 1, before_seq=before_seq, user_id=user_id)
        return [row for row in rows if row["run_id"] == run_id][-limit:]


def _event_store_for_ai(
    content: str,
    *,
    message_id: str = "ai-1",
    run_id: str = "run-old",
) -> FakeEventStore:
    return FakeEventStore(
        [
            {
                "run_id": run_id,
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {
                    "id": message_id,
                    "type": "ai",
                    "content": content,
                },
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )


class FakeRunManager:
    def __init__(self, records):
        self.records = records

    async def list_by_thread(self, thread_id, *, user_id=None, limit=100):
        return self.records[:limit]

    async def get(self, run_id, *, user_id=None):
        return next((record for record in self.records if record.run_id == run_id), None)


def _request(checkpointer, event_store, *, run_manager=None, user_id="user-1"):
    from app.gateway.auth_disabled import AUTH_SOURCE_SESSION

    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                checkpointer=checkpointer,
                run_event_store=event_store,
                run_manager=run_manager or FakeRunManager([]),
            )
        ),
        state=SimpleNamespace(user=SimpleNamespace(id=user_id), auth_source=AUTH_SOURCE_SESSION),
    )


def test_run_wait_readers_return_materialized_final_values() -> None:
    from app.gateway import services
    from app.gateway.routers import runs, thread_runs

    snapshot = SimpleNamespace(
        values={
            "messages": [
                HumanMessage(id="h1", content="question"),
                AIMessage(id="a1", content="answer"),
            ]
        },
        config={
            "configurable": {
                "thread_id": "thread-1",
                "checkpoint_ns": "",
                "checkpoint_id": "ckpt-2",
            }
        },
        parent_config={"configurable": {"checkpoint_id": "ckpt-1"}},
        metadata={"step": 2},
        next=(),
        tasks=(),
        created_at=None,
    )
    accessor = SimpleNamespace(aget=AsyncMock(return_value=snapshot))
    record = SimpleNamespace(
        run_id="run-1",
        thread_id="thread-1",
        task=None,
        status=RunStatus.success,
        assistant_id="lead-agent",
        final_checkpoint_id="ckpt-2",
        ownership_lost=False,
        error=None,
    )
    request = SimpleNamespace()
    body = thread_runs.RunCreateRequest(
        assistant_id="lead-agent",
        config={"configurable": {"thread_id": "thread-1"}},
    )

    async def _scenario() -> tuple[dict, dict]:
        with (
            patch.object(thread_runs, "get_stream_bridge", return_value=object()),
            patch.object(thread_runs, "get_run_manager", return_value=object()),
            patch.object(thread_runs, "start_run_reporting_reuse", reporting_reuse(AsyncMock(return_value=record))),
            patch.object(
                services,
                "build_checkpoint_state_accessor",
                create=True,
                new=MagicMock(return_value=(accessor, snapshot.config)),
            ),
            patch.object(runs, "get_stream_bridge", return_value=object()),
            patch.object(runs, "get_run_manager", return_value=object()),
            patch.object(runs, "start_run_reporting_reuse", reporting_reuse(AsyncMock(return_value=record))),
            patch.object(
                services,
                "build_checkpoint_state_accessor",
                create=True,
                new=MagicMock(return_value=(accessor, snapshot.config)),
            ),
        ):
            thread_result = await call_unwrapped(thread_runs.wait_run, "thread-1", body, request)
            stateless_result = await call_unwrapped(runs.stateless_wait, body, request)
        return thread_result, stateless_result

    thread_result, stateless_result = asyncio.run(_scenario())

    assert [message["id"] for message in thread_result["messages"]] == ["h1", "a1"]
    assert [message["id"] for message in stateless_result["messages"]] == ["h1", "a1"]


def test_run_wait_readers_preserve_terminal_error_without_checkpoint() -> None:
    from app.gateway import services
    from app.gateway.routers import runs, thread_runs

    snapshot = SimpleNamespace(
        values={},
        config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": ""}},
        parent_config=None,
        metadata={},
        next=(),
        tasks=(),
        created_at=None,
    )
    accessor = SimpleNamespace(aget=AsyncMock(return_value=snapshot))
    record = SimpleNamespace(
        run_id="run-1",
        thread_id="thread-1",
        task=None,
        status=RunStatus.error,
        error="run failed before checkpoint",
    )
    request = SimpleNamespace()
    body = thread_runs.RunCreateRequest(config={"configurable": {"thread_id": "thread-1"}})

    async def _scenario() -> tuple[dict, dict]:
        with (
            patch.object(thread_runs, "get_stream_bridge", return_value=object()),
            patch.object(thread_runs, "get_run_manager", return_value=object()),
            patch.object(thread_runs, "start_run_reporting_reuse", reporting_reuse(AsyncMock(return_value=record))),
            patch.object(
                services,
                "build_checkpoint_state_accessor",
                new=MagicMock(return_value=(accessor, snapshot.config)),
            ),
            patch.object(runs, "get_stream_bridge", return_value=object()),
            patch.object(runs, "get_run_manager", return_value=object()),
            patch.object(runs, "start_run_reporting_reuse", reporting_reuse(AsyncMock(return_value=record))),
            patch.object(
                services,
                "build_checkpoint_state_accessor",
                new=MagicMock(return_value=(accessor, snapshot.config)),
            ),
        ):
            thread_result = await call_unwrapped(thread_runs.wait_run, "thread-1", body, request)
            stateless_result = await call_unwrapped(runs.stateless_wait, body, request)
        return thread_result, stateless_result

    thread_result, stateless_result = asyncio.run(_scenario())

    expected = {
        "status": "error",
        "error": "run failed before checkpoint",
        "__error__": {"error": "RunError", "message": "run failed before checkpoint"},
    }
    assert thread_result == expected
    assert stateless_result == expected


@pytest.mark.parametrize("route_name", ["thread", "stateless"])
def test_run_wait_readers_preserve_terminal_error_when_accessor_builder_fails(route_name: str) -> None:
    from app.gateway import services
    from app.gateway.routers import runs, thread_runs

    record = SimpleNamespace(
        run_id="run-1",
        thread_id="thread-1",
        task=None,
        status=RunStatus.error,
        error="run failed before checkpoint",
    )
    request = SimpleNamespace()
    body = thread_runs.RunCreateRequest(config={"configurable": {"thread_id": "thread-1"}})

    async def _scenario() -> dict:
        if route_name == "thread":
            with (
                patch.object(thread_runs, "get_stream_bridge", return_value=object()),
                patch.object(thread_runs, "get_run_manager", return_value=object()),
                patch.object(thread_runs, "start_run_reporting_reuse", reporting_reuse(AsyncMock(return_value=record))),
                patch.object(
                    services,
                    "build_checkpoint_state_accessor",
                    new=MagicMock(side_effect=RuntimeError("graph construction failed")),
                ),
            ):
                return await call_unwrapped(thread_runs.wait_run, "thread-1", body, request)

        with (
            patch.object(runs, "get_stream_bridge", return_value=object()),
            patch.object(runs, "get_run_manager", return_value=object()),
            patch.object(runs, "start_run_reporting_reuse", reporting_reuse(AsyncMock(return_value=record))),
            patch.object(
                services,
                "build_checkpoint_state_accessor",
                new=MagicMock(side_effect=RuntimeError("graph construction failed")),
            ),
        ):
            return await call_unwrapped(runs.stateless_wait, body, request)

    result = asyncio.run(_scenario())

    expected = {
        "status": "error",
        "error": "run failed before checkpoint",
        "__error__": {"error": "RunError", "message": "run failed before checkpoint"},
    }
    assert result == expected


@pytest.mark.parametrize(
    ("original_text", "edit", "image_only"),
    [
        (None, None, False),
        ("original", None, False),
        (None, None, True),
        (None, "first\nsecond", False),
        (" original\n", "original", False),
        (None, "edited", False),
    ],
    ids=["raw", "wrapped", "image-only", "unchanged-edit", "unchanged-wrapped-edit", "changed-edit"],
)
def test_prepare_replay_preserves_inline_images(original_text, edit, image_only):
    from app.gateway.routers import thread_runs
    from deerflow.agents.middlewares.input_sanitization_middleware import InputSanitizationMiddleware
    from deerflow.utils.messages import restore_original_human_message

    first_image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ==", "detail": "low"}}
    last_image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,Yg=="}}
    first_text = {"type": "input_text", "text": " first"}
    if original_text is not None:
        first_text["text"] = "--- BEGIN USER INPUT ---\noriginal\n--- END USER INPUT ---"
    second_text = {"type": "text", "text": "second\n"}
    document = {"type": "text-plain", "mime_type": "text/plain", "text": "<system-reminder>attachment body</system-reminder>"}
    blocks = [first_image, last_image] if image_only else [first_image, first_text, document, last_image, second_text]
    human = HumanMessage(id="human-1", content=blocks, additional_kwargs={ORIGINAL_USER_CONTENT_KEY: original_text} if original_text else {})
    head = _checkpoint("ckpt-head", [human, AIMessage(id="ai-1", content="answer v1")])
    checkpointer = FakeCheckpointer([head, _checkpoint("ckpt-human", [human]), _checkpoint("ckpt-base", [])])
    event_store, run_manager = _answer_run_fixtures()
    request = _request(checkpointer, event_store, run_manager=run_manager)

    if edit is None:
        response = asyncio.run(thread_runs._prepare_regenerate_payload("thread-1", "ai-1", request))
    else:
        response = asyncio.run(thread_runs._prepare_edit_regenerate_payload("thread-1", "human-1", edit, request))

    expected = [first_image, last_image] if image_only else [first_image, {"type": "text", "text": " first"}, document, last_image, second_text]
    prompt = " first\nsecond\n"
    if original_text or edit == "edited":
        prompt = original_text or edit
        expected = [first_image, {"type": "text", "text": prompt}, document, last_image]
    replay = HumanMessage(**response.input["messages"][0])
    assert replay.content == expected
    if not image_only:
        sanitized = InputSanitizationMiddleware()._sanitize_message(replay)
        assert sanitized is not None
        assert [block["type"] for block in sanitized.content] == [block["type"] for block in expected]
        for raw, framed in zip(expected, sanitized.content, strict=True):
            if raw["type"] == "image_url":
                assert framed == raw
            elif raw["type"] == "text-plain":
                assert framed["text"].startswith("--- BEGIN USER INPUT ---")
                assert "&lt;system-reminder&gt;attachment body&lt;/system-reminder&gt;" in framed["text"]
                assert "<system-reminder>" not in framed["text"]
            else:
                assert framed["text"] == f"--- BEGIN USER INPUT ---\n{raw['text']}\n--- END USER INPUT ---"
        assert sanitized.additional_kwargs[ORIGINAL_USER_CONTENT_KEY] == prompt
        assert restore_original_human_message(sanitized).content == expected
        assert replay.content == expected


@pytest.mark.parametrize("edit", [None, "caption A\ncaption B", "updated"])
@pytest.mark.parametrize("checkpoint_shape", ["upload", "legacy-upload", "legacy-raw", "legacy-preamble"])
def test_prepare_replay_restores_uploaded_blocks(checkpoint_shape, edit, tmp_path):
    from app.gateway.routers import thread_runs
    from deerflow.agents.middlewares.uploads_middleware import UploadsMiddleware

    image_a = {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}
    image_b = {"type": "image_url", "image_url": {"url": "data:image/png;base64,Yg=="}}
    document = {"type": "text-plain", "mime_type": "text/plain", "text": "body"}
    original = [image_a, {"type": "text", "text": " caption A"}, document, image_b, {"type": "text", "text": "caption B\n"}]
    human = HumanMessage(id="human-1", content=original, additional_kwargs={"files": [{"filename": "info.txt"}], "skill_references": ["research"]})
    if checkpoint_shape != "legacy-raw":
        update = UploadsMiddleware(base_dir=str(tmp_path)).before_agent({"messages": [human]}, SimpleNamespace(context={}))
        human = update["messages"][-1]
    if checkpoint_shape == "legacy-preamble":
        human.content[0]["text"] = human.content[0]["text"].replace("current_uploads", "uploaded_files")
    if checkpoint_shape in {"legacy-upload", "legacy-raw"}:
        # Prior versions joined every block with a text field, including the document.
        human.additional_kwargs[ORIGINAL_USER_CONTENT_KEY] = " caption A\nbody\ncaption B\n"
    head = _checkpoint("head", [human, AIMessage(id="ai-1", content="answer v1")])
    event_store, run_manager = _answer_run_fixtures()
    request = _request(FakeCheckpointer([head, _checkpoint("human", [human]), _checkpoint("base", [])]), event_store, run_manager=run_manager)

    if edit is None:
        response = asyncio.run(thread_runs._prepare_regenerate_payload("thread-1", "ai-1", request))
    else:
        response = asyncio.run(thread_runs._prepare_edit_regenerate_payload("thread-1", "human-1", edit, request))
    replay = response.input["messages"][0]
    if edit == "updated":
        assert replay["content"] == [image_a, {"type": "text", "text": edit}, document, image_b]
        assert "skill_references" not in replay["additional_kwargs"]
    else:
        assert replay["content"] == original
        assert replay["additional_kwargs"]["skill_references"] == ["research"]


def test_regenerate_keeps_user_authored_upload_tag_and_caption_matching_document():
    from app.gateway.routers import thread_runs

    literal = "<current_uploads>example</current_uploads>\n\n"
    blocks = [{"type": "text", "text": literal}, {"type": "text-plain", "text": "body"}, {"type": "text", "text": "body"}]
    human = HumanMessage(content=blocks, additional_kwargs={ORIGINAL_USER_CONTENT_KEY: literal + "\nbody\nbody"})

    assert thread_runs._clean_human_message_for_regenerate(human)["content"] == blocks


def test_prepare_regenerate_payload_returns_clean_input_and_base_checkpoint():
    from app.gateway.routers import thread_runs

    human = HumanMessage(
        id="human-1",
        content="<current_uploads>injected</current_uploads>\n\n/data-analysis analyze data.csv",
        additional_kwargs={
            ORIGINAL_USER_CONTENT_KEY: "/data-analysis analyze data.csv",
            "files": [{"filename": "data.csv", "path": "/mnt/user-data/uploads/data.csv"}],
            "worker_references": [{"task_id": "worker-task", "title": "Review"}],
        },
    )
    ai = AIMessage(id="ai-1", content="answer v1")
    base = _checkpoint("ckpt-base", [])
    after_human = _checkpoint("ckpt-human", [human])
    latest = _checkpoint("ckpt-ai", [human, ai])
    checkpointer = FakeCheckpointer([latest, after_human, base])
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-old",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"id": "ai-1", "type": "ai", "content": "answer v1"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )

    original_builder = thread_runs.build_thread_checkpoint_state_accessor
    thread_builder = AsyncMock(side_effect=original_builder)
    with patch.object(thread_runs, "build_thread_checkpoint_state_accessor", thread_builder):
        response = asyncio.run(thread_runs._prepare_regenerate_payload("thread-1", "ai-1", _request(checkpointer, event_store)))

    assert [call.kwargs["thread_id"] for call in thread_builder.await_args_list] == ["thread-1", "thread-1"]

    assert response.checkpoint == {
        "checkpoint_ns": "",
        "checkpoint_id": "ckpt-base",
        "checkpoint_map": None,
    }
    assert response.target_run_id == "run-old"
    assert response.metadata == {
        "regenerate_from_message_id": "ai-1",
        "regenerate_from_run_id": "run-old",
        "regenerate_checkpoint_id": "ckpt-base",
    }
    assert "title" not in response.input
    regenerated_human = response.input["messages"][0]
    assert regenerated_human["id"] == "human-1"
    assert regenerated_human["content"] == [{"type": "text", "text": "/data-analysis analyze data.csv"}]
    assert regenerated_human["additional_kwargs"] == {
        "files": [{"filename": "data.csv", "path": "/mnt/user-data/uploads/data.csv"}],
        "worker_references": [{"task_id": "worker-task", "title": "Review"}],
    }


@pytest.mark.parametrize("materialized_delta", [False, True], ids=["full", "delta"])
def test_prepare_regenerate_payload_replays_latest_confirmed_human_input_response(
    materialized_delta: bool,
):
    from app.gateway.routers import thread_runs

    original_human = HumanMessage(id="human-1", content="Help me plan a trip")
    first_clarification = ToolMessage(
        id="tool-city",
        tool_call_id="call-city",
        content="Which city?",
    )
    city_answer = HumanMessage(
        id="human-city",
        content="Shanghai",
        additional_kwargs={
            "hide_from_ui": True,
            "human_input_response": _human_input_response(
                "Shanghai",
                request_id="clarification:call-city",
            ),
        },
    )
    second_clarification = ToolMessage(
        id="tool-duration",
        tool_call_id="call-duration",
        content="How many days?",
    )
    duration_metadata = _human_input_response(
        "Five days",
        request_id="clarification:call-duration",
    )
    duration_answer = HumanMessage(
        id="human-duration",
        content="Five days",
        additional_kwargs={
            "hide_from_ui": True,
            "human_input_response": duration_metadata,
        },
    )
    ai = AIMessage(id="ai-1", content="Here is your five-day Shanghai itinerary")
    before_question: list[object] = []
    before_city = [original_human, first_clarification]
    after_city = [*before_city, city_answer]
    before_duration = [*after_city, second_clarification]
    after_duration = [*before_duration, duration_answer]
    latest_messages = [*after_duration, ai]
    states = [
        ("ckpt-ai", latest_messages),
        ("ckpt-after-duration", after_duration),
        ("ckpt-before-duration", before_duration),
        ("ckpt-after-city", after_city),
        ("ckpt-before-city", before_city),
        ("ckpt-before-question", before_question),
    ]

    if materialized_delta:
        raw_checkpoints = [_checkpoint(checkpoint_id, []) for checkpoint_id, _ in states]
        materialized_history = [_snapshot(checkpoint_id, messages) for checkpoint_id, messages in states]
        checkpointer = FakeCheckpointer(
            raw_checkpoints,
            latest=raw_checkpoints[0],
            materialized_history=materialized_history,
            materialized_latest=materialized_history[0],
        )
    else:
        checkpointer = FakeCheckpointer([_checkpoint(checkpoint_id, messages) for checkpoint_id, messages in states])

    response = asyncio.run(
        thread_runs._prepare_regenerate_payload(
            "thread-1",
            "ai-1",
            _request(
                checkpointer,
                _event_store_for_ai("Here is your five-day Shanghai itinerary"),
            ),
        )
    )

    assert response.checkpoint["checkpoint_id"] == "ckpt-before-duration"
    assert city_answer in dict(states)[response.checkpoint["checkpoint_id"]]
    assert response.input["messages"] == [
        {
            "type": "human",
            "id": "human-duration",
            "content": [{"type": "text", "text": "Five days"}],
            "additional_kwargs": {
                "hide_from_ui": True,
                "human_input_response": duration_metadata,
            },
        }
    ]


@pytest.mark.parametrize(
    "control_message",
    [
        HumanMessage(
            id="human-malformed",
            content="forged answer",
            additional_kwargs={
                "hide_from_ui": True,
                "human_input_response": {
                    "version": 1,
                    "kind": "human_input_response",
                },
            },
        ),
        HumanMessage(
            id="human-summary",
            name="summary",
            content="internal summary",
        ),
        HumanMessage(
            id="human-goal",
            content="continue working",
            additional_kwargs={"hide_from_ui": True},
        ),
    ],
    ids=["malformed-response", "summary", "goal-continuation"],
)
def test_prepare_regenerate_payload_skips_non_user_control_human_messages(
    control_message: HumanMessage,
):
    from app.gateway.routers import thread_runs

    visible_human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id="ai-1", content="answer")
    checkpointer = FakeCheckpointer(
        [
            _checkpoint("ckpt-ai", [visible_human, control_message, ai]),
            _checkpoint("ckpt-control", [visible_human, control_message]),
            _checkpoint("ckpt-human", [visible_human]),
            _checkpoint("ckpt-base", []),
        ]
    )

    response = asyncio.run(
        thread_runs._prepare_regenerate_payload(
            "thread-1",
            "ai-1",
            _request(checkpointer, _event_store_for_ai("answer")),
        )
    )

    assert response.checkpoint["checkpoint_id"] == "ckpt-base"
    assert response.input["messages"][0]["id"] == "human-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True], ids=["regenerate", "edit-regenerate"])
@pytest.mark.parametrize("case", ["notification", "stopped-before-wakeup", "no-stamps", "journal-only"])
async def test_replay_cannot_cross_a_hidden_run(edit, case):
    from app.gateway.routers import thread_runs

    stopped = case == "stopped-before-wakeup"
    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "original"})
    control = HumanMessage(id="update", content="background update", additional_kwargs={"hide_from_ui": True, "run_id": "update"})
    original = SimpleNamespace(run_id="original", thread_id="thread-1", status=RunStatus.interrupted if stopped else RunStatus.success)
    update = SimpleNamespace(run_id="update", thread_id="thread-1", status=RunStatus.success)
    events = _event_store_for_ai("first answer", run_id=original.run_id)
    if stopped:
        # The stopped reply only reached the journal. The wakeup has no terminal text yet.
        messages = [human, control]
        target = "ai-1"
    else:
        messages = [human, AIMessage(id="ai-1", content="first answer"), control, AIMessage(id="ai-2", content="report")]
        if case == "no-stamps":
            human.additional_kwargs.clear()
            control.additional_kwargs = {"hide_from_ui": True, "untrusted_input": True}
        if case == "journal-only":
            messages.remove(control)
            events.rows.insert(0, {"run_id": original.run_id, "event_type": "llm.human.input", "content": human.model_dump()})
        events.rows.extend(_event_store_for_ai("report", message_id="ai-2", run_id=update.run_id).rows)
        target = "ai-2"
    checkpointer = FakeCheckpointer([_checkpoint("head", messages), _checkpoint("base", [])])
    request = _request(checkpointer, events, run_manager=FakeRunManager([update, original]))

    with pytest.raises(HTTPException) as exc:
        if edit:
            await thread_runs._prepare_edit_regenerate_payload("thread-1", human.id, "edited", request)
        else:
            await thread_runs._prepare_regenerate_payload("thread-1", target, request)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True], ids=["regenerate", "edit-regenerate"])
async def test_replay_keeps_same_run_controls_and_summaries(edit):
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "run-old"})
    messages = [
        human,
        AIMessage(id="progress", content="Still working"),
        HumanMessage(id="summary", name="summary", content="summary"),
        HumanMessage(id="goal", content="continue", additional_kwargs={"hide_from_ui": True, "deerflow_goal_continuation": True, "run_id": "run-old"}),
        AIMessage(id="ai-1", content="answer v1"),
    ]
    events, manager = _answer_run_fixtures()
    request = _request(FakeCheckpointer([_checkpoint("head", messages), _checkpoint("base", [])]), events, run_manager=manager)
    if edit:
        prepared = await thread_runs._prepare_edit_regenerate_payload("thread-1", human.id, "edited", request)
        assert prepared.source_message_ids == [message.id for message in messages]
    else:
        prepared = await thread_runs._prepare_regenerate_payload("thread-1", "ai-1", request)
        assert prepared.input["messages"][0]["id"] == human.id
    assert prepared.checkpoint["checkpoint_id"] == "base"
    assert prepared.target_run_id == "run-old"


@pytest.mark.asyncio
async def test_edit_replay_allows_confirmed_hidden_reply_in_the_user_turn():
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "original"})
    reply = HumanMessage(id="choice", content="yes", additional_kwargs={"hide_from_ui": True, "human_input_response": _human_input_response("yes", request_id="confirm"), "run_id": "run-old"})
    messages = [human, reply, AIMessage(id="ai-1", content="answer v1")]
    events, manager = _answer_run_fixtures()
    events.rows[:0] = [{"run_id": m.additional_kwargs["run_id"], "event_type": "llm.human.input", "content": m.model_dump()} for m in (human, reply)]
    request = _request(FakeCheckpointer([_checkpoint("head", messages), _checkpoint("base", [])]), events, run_manager=manager)
    prepared = await thread_runs._prepare_edit_regenerate_payload("thread-1", human.id, "edited", request)
    assert prepared.source_message_ids == [human.id, reply.id, "ai-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["same-run-goal-after-reply", "wakeup-after-reply", "wakeup-before-reply"])
async def test_edit_replay_tracks_confirmed_reply_run_ownership_for_controls(case: str):
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "original"})
    reply = HumanMessage(
        id="choice",
        content="yes",
        additional_kwargs={"hide_from_ui": True, "human_input_response": _human_input_response("yes", request_id="confirm"), "run_id": "run-old"},
    )
    goal = HumanMessage(
        id="goal",
        content="continue",
        additional_kwargs={"hide_from_ui": True, "deerflow_goal_continuation": True, "run_id": "run-old"},
    )
    wakeup = HumanMessage(
        id="wakeup",
        content="worker update",
        additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "run_id": "run-wakeup"},
    )
    ai = AIMessage(id="ai-1", content="answer v1")

    if case == "same-run-goal-after-reply":
        messages = [human, reply, goal, ai]
    elif case == "wakeup-after-reply":
        messages = [human, reply, goal, wakeup, ai]
    else:
        messages = [human, wakeup, reply, ai]

    events, manager = _answer_run_fixtures()
    events.rows[:0] = [{"run_id": m.additional_kwargs["run_id"], "event_type": "llm.human.input", "content": m.model_dump()} for m in (human, reply)]
    request = _request(FakeCheckpointer([_checkpoint("head", messages), _checkpoint("base", [])]), events, run_manager=manager)

    if case == "same-run-goal-after-reply":
        prepared = await thread_runs._prepare_edit_regenerate_payload("thread-1", human.id, "edited", request)
        assert prepared.target_run_id == "run-old"
        assert prepared.source_message_ids == [human.id, reply.id, goal.id, ai.id]
    else:
        with pytest.raises(HTTPException) as exc:
            await thread_runs._prepare_edit_regenerate_payload("thread-1", human.id, "edited", request)
        assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("worker_report", [False, True])
async def test_edit_clarified_journal_checks_the_latest_confirmed_prompt(worker_report):
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "original"})
    reply = HumanMessage(id="choice", content="yes", additional_kwargs={"hide_from_ui": True, "human_input_response": _human_input_response("yes", request_id="confirm"), "run_id": "clarified"})
    ai = AIMessage(id="ai-1", content="answer v1")
    events, manager = _answer_run_fixtures()
    events.rows[:0] = [{"run_id": m.additional_kwargs["run_id"], "event_type": "llm.human.input", "content": m.model_dump()} for m in (human, reply)]
    if not worker_report:
        events.rows[-1]["run_id"] = manager.records[0].run_id = "clarified"
    request = _request(FakeCheckpointer([_checkpoint("head", [human, reply, ai]), _checkpoint("base", [])]), events, run_manager=manager)
    if worker_report:
        with pytest.raises(HTTPException) as exc:
            await thread_runs._prepare_edit_regenerate_payload("thread-1", human.id, "edited", request)
        assert exc.value.detail == thread_runs._CROSS_RUN_REPLAY_DETAIL
    else:
        result = await thread_runs._prepare_edit_regenerate_payload("thread-1", human.id, "edited", request)
        assert result.target_run_id == "clarified"
        assert result.metadata["edit_from_message_id"] == human.id


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize("seeded", [False, True])
@pytest.mark.parametrize("pairs", [99, 100])
async def test_target_ownership_after_long_retry(edit, seeded, pairs):
    from app.gateway.routers import thread_runs
    from deerflow.runtime.journal import build_branch_history_seed_events

    human = HumanMessage(id="h", content="question", additional_kwargs={"run_id": "source"})
    wake = HumanMessage(id="wake", content="update", additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "run_id": "worker"})
    answer = AIMessage(id="a", content="report")

    def row(run, kind, message):
        return {"run_id": run, "event_type": kind, "category": "message", "content": message.model_dump(), "metadata": {"caller": "lead_agent"}}

    messages = [human, wake, answer] if seeded else [human, answer]
    if seeded:
        rows = build_branch_history_seed_events(messages, thread_id="thread-1", run_id_prefix="branch", parent_thread_id="parent")
    else:
        rows = [row("source", "llm.human.input", human), row("worker", "llm.ai.response", answer)]
    rows.append(row("retry", "llm.human.input", human))
    for i in range(pairs):
        rows.append(row("retry", "llm.ai.response", AIMessage(id=f"call-{i}", content="", tool_calls=[{"name": "bash", "id": str(i), "args": {}}])))
        rows.append(row("retry", "llm.tool.result", ToolMessage(id=f"result-{i}", content="ok", tool_call_id=str(i))))
    manager = FakeRunManager([SimpleNamespace(run_id=run, status=RunStatus.success, metadata={}) for run in ("branch-1", "source", "worker")])
    request = _request(FakeCheckpointer([_checkpoint("head", messages), _checkpoint("base", [])]), FakeEventStore(rows), run_manager=manager)
    prepare = thread_runs._prepare_edit_regenerate_payload("thread-1", "h", "edited", request) if edit else thread_runs._prepare_regenerate_payload("thread-1", "a", request)
    if seeded:
        assert (await prepare).target_run_id == "branch-1"
    else:
        with pytest.raises(HTTPException) as exc:
            await prepare
        assert exc.value.detail == thread_runs._CROSS_RUN_REPLAY_DETAIL


@pytest.mark.asyncio
@pytest.mark.parametrize("new_branch_wakeup", [False, True], ids=["seeded-wakeup-only", "new-wakeup-after-branch"])
async def test_branch_seed_allows_inherited_wakeup_regenerate_until_new_cross_run_update(new_branch_wakeup):
    from app.gateway.routers import thread_runs
    from deerflow.runtime.journal import build_branch_history_seed_events

    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "parent-run-1"})
    first_ai = AIMessage(id="ai-1", content="first answer")
    inherited_wakeup = HumanMessage(id="wakeup-1", content="worker update", additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "run_id": "parent-run-2"})
    report_ai = AIMessage(id="ai-2", content="report")
    messages = [human, first_ai, inherited_wakeup, report_ai]
    seed_events = build_branch_history_seed_events(messages, thread_id="branch-1", run_id_prefix="branch-seed-branch-1", parent_thread_id="parent-1")
    if new_branch_wakeup:
        messages = [*messages, HumanMessage(id="wakeup-2", content="later update", additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "run_id": "branch-run-3"})]
    request = _request(FakeCheckpointer([_checkpoint("head", messages), _checkpoint("base", [])]), FakeEventStore(seed_events), run_manager=FakeRunManager([]))

    if new_branch_wakeup:
        with pytest.raises(HTTPException) as exc:
            await thread_runs._prepare_regenerate_payload("branch-1", "ai-2", request)
        assert exc.value.status_code == 409
    else:
        prepared = await thread_runs._prepare_regenerate_payload("branch-1", "ai-2", request)
        assert prepared.target_run_id == "branch-seed-branch-1-1"
        assert prepared.checkpoint["checkpoint_id"] == "base"
        assert prepared.input["messages"][0]["id"] == "human-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "inherited-tail-fresh-branch",
        "inherited-tail-after-metadata-update",
        "new-wakeup-after-inherited-tail",
        "new-wakeup-after-clean-branch",
    ],
)
async def test_branch_seed_exempts_inherited_hidden_tail_until_post_branch_wakeup(case: str):
    from app.gateway.routers import thread_runs
    from deerflow.runtime.journal import build_branch_history_seed_events

    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "parent-run-1"})
    first_ai = AIMessage(id="ai-1", content="first answer")
    stopped_wakeup = HumanMessage(id="wakeup-1", content="stopped update", additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "run_id": "parent-run-2"})
    new_wakeup = HumanMessage(id="wakeup-2", content="later branch update", additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "run_id": "branch-run-3"})

    branch_messages = [human, first_ai] if case == "new-wakeup-after-clean-branch" else [human, first_ai, stopped_wakeup]
    seed_events = build_branch_history_seed_events(branch_messages, thread_id="branch-1", run_id_prefix="branch-seed-branch-1", parent_thread_id="parent-1")

    base = _checkpoint("base", [], metadata={"deerflow_branch": True})
    branch_head = _checkpoint("branch-head", branch_messages, metadata={"deerflow_branch": True}, parent_config=base.config)
    if case == "inherited-tail-fresh-branch":
        history = [branch_head, base]
    elif case == "inherited-tail-after-metadata-update":
        latest = _checkpoint("post-rename", list(branch_messages), metadata={"source": "update"}, parent_config=branch_head.config)
        history = [latest, branch_head, base]
    else:
        latest = _checkpoint("post-wakeup", [*branch_messages, new_wakeup], metadata={"source": "loop"}, parent_config=branch_head.config)
        history = [latest, branch_head, base]

    request = _request(FakeCheckpointer(history), FakeEventStore(seed_events), run_manager=FakeRunManager([]))
    if case.startswith("new-wakeup"):
        with pytest.raises(HTTPException) as exc:
            await thread_runs._prepare_regenerate_payload("branch-1", "ai-1", request)
        assert exc.value.status_code == 409
    else:
        prepared = await thread_runs._prepare_regenerate_payload("branch-1", "ai-1", request)
        assert prepared.target_run_id == "branch-seed-branch-1-1"
        assert prepared.checkpoint["checkpoint_id"] == "base"
        assert prepared.input["messages"][0]["id"] == "human-1"


@pytest.mark.asyncio
async def test_checkpoint_seed_survives_a_delta_replay_rollback(monkeypatch):
    from app.gateway import services
    from app.gateway.routers import thread_runs
    from deerflow.runtime.checkpoint_state import build_state_mutation_graph
    from deerflow.runtime.runs.worker import _capture_rollback_point, _linearize_delta_checkpoint_resume, _rollback_to_pre_run_checkpoint

    saver = InMemorySaver()
    accessor = CheckpointStateAccessor.bind(build_state_mutation_graph("checkpoint_resume", "delta"), saver, mode="delta")
    config = {"configurable": {"thread_id": "thread-1", "checkpoint_ns": ""}}
    request = _request(saver, MemoryRunEventStore())
    monkeypatch.setattr(services, "abuild_checkpoint_state_accessor", AsyncMock(return_value=(accessor, config)))
    monkeypatch.setattr(thread_runs, "build_thread_checkpoint_state_accessor", AsyncMock(return_value=(accessor, config)))
    await accessor.aupdate(config, {"messages": [], "title": "Initial"}, as_node="checkpoint_resume")
    wake = HumanMessage(id="old", content="update", additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "run_id": "worker"})
    await accessor.aupdate(config, {"messages": [HumanMessage(id="h", content="question"), AIMessage(id="a", content="answer"), wake]}, as_node="checkpoint_resume")
    await services.ensure_checkpoint_history_seeded(request, thread_id="thread-1", assistant_id=None)
    prepared = await thread_runs._prepare_regenerate_payload("thread-1", "a", request)
    rollback = await _capture_rollback_point(accessor, saver, config)
    run = dict(accessor=accessor, checkpointer=saver, thread_id="thread-1", run_id="retry")
    await _linearize_delta_checkpoint_resume(**run, config={"configurable": {**config["configurable"], **prepared.checkpoint}})
    base = await accessor.aget(config)
    assert not base.values.get("messages")
    assert await _rollback_to_pre_run_checkpoint(**run, rollback_point=rollback, snapshot_capture_failed=False)

    again = await thread_runs._prepare_regenerate_payload("thread-1", "a", request)
    assert again.checkpoint["checkpoint_id"] == base.config["configurable"]["checkpoint_id"]
    assert again.target_run_id == prepared.target_run_id
    await accessor.aupdate(config, {"messages": [wake.model_copy(update={"id": "new"})]}, as_node="checkpoint_resume")
    with pytest.raises(HTTPException) as exc:
        await thread_runs._prepare_regenerate_payload("thread-1", "a", request)
    assert exc.value.detail == thread_runs._CROSS_RUN_REPLAY_DETAIL


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["inherited", "renamed", "appended", "replaced", "reused-id", "clean-then-woken", "deep", "deep-woken"])
async def test_checkpoint_backfill_only_exempts_the_inherited_wakeup_tail(case: str):
    from app.gateway.routers import thread_runs
    from app.gateway.services import ensure_checkpoint_history_seeded

    saver = InMemorySaver()
    events = MemoryRunEventStore()
    request = _request(saver, events)
    turn = [HumanMessage(id="h", content="question", additional_kwargs={"run_id": "original"}), AIMessage(id="a", content="answer")]
    old = HumanMessage(id="old", content="stopped update", additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "run_id": "old-run"})
    new = HumanMessage(id="old" if case == "reused-id" else "new", content="new update", additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "run_id": "new-run"})
    inherited = turn if case == "clean-then-woken" else [*turn, old]
    base = await _put_memory_checkpoint(saver, "thread-1", [], step=0)
    seed = await _put_memory_checkpoint(saver, "thread-1", inherited, step=1, parent_config=base)
    await ensure_checkpoint_history_seeded(request, thread_id="thread-1", assistant_id=None)
    rows = await events.list_messages("thread-1", user_id=None)
    assert [row["content"]["id"] for row in rows] == ["h", "a"]

    if case.startswith("deep"):
        for step in range(2, 403):
            seed = await _put_memory_checkpoint(saver, "thread-1", inherited, step=step, parent_config=seed, metadata={"source": "update"})
    if case == "renamed":
        await _put_memory_checkpoint(saver, "thread-1", inherited, step=2, parent_config=seed, metadata={"source": "update"})
    elif case not in ("inherited", "deep"):
        current = [*turn, new] if case in {"replaced", "reused-id"} else [*inherited, new]
        await _put_memory_checkpoint(saver, "thread-1", current, step=403 if case == "deep-woken" else 2, parent_config=seed)
        with pytest.raises(HTTPException) as exc:
            await thread_runs._prepare_regenerate_payload("thread-1", "a", request)
        assert exc.value.status_code == 409
        assert exc.value.detail == thread_runs._CROSS_RUN_REPLAY_DETAIL
        with pytest.raises(HTTPException) as exc:
            await thread_runs._prepare_edit_regenerate_payload("thread-1", "h", "edited", request)
        assert exc.value.status_code == 409
        assert exc.value.detail == thread_runs._CROSS_RUN_REPLAY_DETAIL
        return

    prepared = await thread_runs._prepare_regenerate_payload("thread-1", "a", request)
    assert prepared.target_run_id == "checkpoint-seed-thread-1-1"
    assert prepared.checkpoint["checkpoint_id"] == base["configurable"]["checkpoint_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "branch-seed-long-turn",
        "checkpoint-seed-long-turn",
        "new-wakeup-after-long-seeded-turn",
        "journal-only-cross-run-beyond-window",
    ],
)
async def test_resolve_target_run_pages_prompt_ownership_beyond_recent_window(case: str):
    from app.gateway.routers import thread_runs
    from deerflow.runtime.journal import build_branch_history_seed_events, build_checkpoint_history_seed_events

    pair_count = (thread_runs.REGENERATE_HISTORY_SCAN_LIMIT // 2) + 5
    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "parent-run-1"})
    tool_steps: list[object] = []
    for idx in range(pair_count):
        tool_steps.append(AIMessage(id=f"tool-call-{idx}", content="", tool_calls=[{"name": "bash", "args": {"cmd": "echo"}, "id": f"call-{idx}"}]))
        tool_steps.append(ToolMessage(id=f"tool-res-{idx}", content="ok", tool_call_id=f"call-{idx}"))
    inherited_wakeup = HumanMessage(id="wakeup-1", content="worker update", additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "run_id": "parent-run-2"})
    report_ai = AIMessage(id="ai-2", content="report")

    if case == "journal-only-cross-run-beyond-window":
        messages = [human, *tool_steps, report_ai]
        events = [
            {"run_id": "run-1", "event_type": "llm.human.input", "category": "message", "content": human.model_dump(), "metadata": {"caller": "lead_agent"}},
            *[
                {
                    "run_id": "run-1",
                    "event_type": "llm.ai.response" if isinstance(msg, AIMessage) else "llm.tool.result",
                    "category": "message",
                    "content": msg.model_dump(),
                    "metadata": {"caller": "lead_agent"},
                }
                for msg in tool_steps
            ],
            {"run_id": "run-2", "event_type": "llm.ai.response", "category": "message", "content": report_ai.model_dump(), "metadata": {"caller": "lead_agent"}},
        ]
        request = _request(FakeCheckpointer([_checkpoint("head", messages), _checkpoint("base", [])]), FakeEventStore(events), run_manager=FakeRunManager([]))
        with pytest.raises(HTTPException) as exc:
            await thread_runs._prepare_regenerate_payload("thread-1", "ai-2", request)
        assert exc.value.status_code == 409
        return

    messages = [human, *tool_steps, inherited_wakeup, report_ai]
    if case == "checkpoint-seed-long-turn":
        seed_events = build_checkpoint_history_seed_events(messages, thread_id="branch-1", run_id_prefix="ckpt-seed-branch-1")
        expected_run_id = "ckpt-seed-branch-1-1"
    else:
        seed_events = build_branch_history_seed_events(messages, thread_id="branch-1", run_id_prefix="branch-seed-branch-1", parent_thread_id="parent-1")
        expected_run_id = "branch-seed-branch-1-1"

    if case == "new-wakeup-after-long-seeded-turn":
        messages = [*messages, HumanMessage(id="wakeup-2", content="later update", additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "run_id": "branch-run-3"})]

    request = _request(FakeCheckpointer([_checkpoint("head", messages), _checkpoint("base", [])]), FakeEventStore(seed_events), run_manager=FakeRunManager([]))
    if case == "new-wakeup-after-long-seeded-turn":
        with pytest.raises(HTTPException) as exc:
            await thread_runs._prepare_regenerate_payload("branch-1", "ai-2", request)
        assert exc.value.status_code == 409
    else:
        prepared = await thread_runs._prepare_regenerate_payload("branch-1", "ai-2", request)
        assert prepared.target_run_id == expected_run_id
        assert prepared.checkpoint["checkpoint_id"] == "base"
        assert prepared.input["messages"][0]["id"] == "human-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True], ids=["regenerate", "edit-regenerate"])
@pytest.mark.parametrize("seeded", [False, True], ids=["normal-turn", "branch-seed-turn"])
async def test_replay_ignores_rolled_back_regenerate_prompt_after_target_answer(edit: bool, seeded: bool):
    from app.gateway.routers import thread_runs
    from deerflow.runtime.journal import build_branch_history_seed_events

    if seeded:
        human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "parent-run-1"})
        inherited_wakeup = HumanMessage(id="wakeup-1", content="worker update", additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "run_id": "parent-run-2"})
        target_ai = AIMessage(id="ai-2", content="report")
        messages = [human, AIMessage(id="ai-1", content="first answer"), inherited_wakeup, target_ai]
        events = build_branch_history_seed_events(messages, thread_id="branch-1", run_id_prefix="branch-seed-branch-1", parent_thread_id="parent-1")
        expected_run_id = "branch-seed-branch-1-1"
        thread_id = "branch-1"
    else:
        human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "run-old"})
        target_ai = AIMessage(id="ai-1", content="answer v1")
        messages = [human, target_ai]
        events = [
            {"run_id": "run-old", "event_type": "llm.human.input", "category": "message", "content": human.model_dump(), "metadata": {"caller": "lead_agent"}},
            {"run_id": "run-old", "event_type": "llm.ai.response", "category": "message", "content": target_ai.model_dump(), "metadata": {"caller": "lead_agent"}},
        ]
        expected_run_id = "run-old"
        thread_id = "thread-1"

    # A non-edit regenerate attempt cancelled with action=rollback restores the
    # checkpoint while leaving its journaled prompt visible after target_ai.
    events.append(
        {
            "run_id": "run-rolled-back",
            "event_type": "llm.human.input",
            "category": "message",
            "content": HumanMessage(id="human-1", content="question").model_dump(),
            "metadata": {"caller": "lead_agent"},
        }
    )
    run_manager = FakeRunManager(
        [
            SimpleNamespace(run_id="run-rolled-back", thread_id=thread_id, status=RunStatus.interrupted, metadata={"regenerate_from_run_id": expected_run_id}),
            SimpleNamespace(run_id=expected_run_id, thread_id=thread_id, status=RunStatus.success, metadata={}, last_ai_message=target_ai.content),
        ]
    )
    request = _request(FakeCheckpointer([_checkpoint("head", messages), _checkpoint("base", [])]), FakeEventStore(events), run_manager=run_manager)

    if edit:
        prepared = await thread_runs._prepare_edit_regenerate_payload(thread_id, "human-1", "edited question", request)
    else:
        prepared = await thread_runs._prepare_regenerate_payload(thread_id, target_ai.id, request)
    assert prepared.target_run_id == expected_run_id
    assert prepared.checkpoint["checkpoint_id"] == "base"


def test_prepare_regenerate_payload_preserves_latest_thread_title():
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id="ai-1", content="answer v1")
    base = _checkpoint("ckpt-base", [])
    latest = _checkpoint("ckpt-ai", [human, ai])
    latest.checkpoint["channel_values"]["title"] = "User renamed title"
    checkpointer = FakeCheckpointer([latest, base])
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-old",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"id": "ai-1", "type": "ai", "content": "answer v1"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )

    response = asyncio.run(
        thread_runs._prepare_regenerate_payload(
            "thread-1",
            "ai-1",
            _request(checkpointer, event_store),
        )
    )

    assert response.checkpoint["checkpoint_id"] == "ckpt-base"
    assert response.input["title"] == "User renamed title"


@pytest.mark.asyncio
async def test_regenerate_prefers_interrupted_goal_continuation_over_checkpointed_reply():
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="h", content="question", additional_kwargs={"run_id": "run-1"})
    answer = AIMessage(id="first", content="Initial answer")
    continuation = HumanMessage(id="goal", content="continue", additional_kwargs={"hide_from_ui": True, "deerflow_goal_continuation": True, "run_id": "run-1"})
    head = _checkpoint("head", [human, answer, continuation])
    events = _event_store_for_ai(answer.content, message_id=answer.id, run_id="run-1")
    manager = FakeRunManager([SimpleNamespace(run_id="run-1", thread_id="thread-1", status=RunStatus.interrupted)])
    request = _request(FakeCheckpointer([head, _checkpoint("base", [])]), events, run_manager=manager)

    # The checkpoint does not advance when the next answer only reaches the stream.
    first = await thread_runs._prepare_regenerate_payload("thread-1", answer.id, request)
    events.rows.extend(_event_store_for_ai("partial answer", message_id="partial", run_id="run-1").rows)
    with pytest.raises(HTTPException) as exc:
        await thread_runs._prepare_regenerate_payload("thread-1", answer.id, request)
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        await thread_runs.validate_prepared_replay("thread-1", request, first.metadata, first.checkpoint)
    assert exc.value.status_code == 409
    latest = await thread_runs._prepare_regenerate_payload("thread-1", "partial", request)
    assert latest.target_run_id == "run-1"
    assert latest.checkpoint["checkpoint_id"] == "base"


def test_prepare_regenerate_payload_supports_latest_interrupted_response_missing_from_checkpoint(monkeypatch):
    from app.gateway.routers import thread_runs

    human = HumanMessage(
        id="human-1",
        content="question",
        additional_kwargs={"run_id": "run-interrupted"},
    )
    base = _checkpoint("ckpt-base", [])
    latest = _checkpoint("ckpt-human", [human])
    checkpointer = FakeCheckpointer([latest, base])
    run_manager = FakeRunManager(
        [
            SimpleNamespace(
                run_id="run-interrupted",
                thread_id="thread-1",
                status=RunStatus.interrupted,
            )
        ]
    )

    events = _event_store_for_ai("partial", message_id="lc_run--partial-response", run_id="run-interrupted")
    # The latest page proves which response was stopped even in a long run.
    monkeypatch.setattr(thread_runs, "REGENERATE_HISTORY_SCAN_LIMIT", 2)
    monkeypatch.setattr(thread_runs, "STOPPED_REPLAY_JOURNAL_PAGE_LIMIT", 1)
    events.rows.insert(0, _event_store_for_ai("earlier", message_id="earlier", run_id="run-interrupted").rows[0])
    request = _request(checkpointer, events, run_manager=run_manager)
    response = asyncio.run(thread_runs._prepare_regenerate_payload("thread-1", "lc_run--partial-response", request))

    assert response.checkpoint["checkpoint_id"] == "ckpt-base"
    assert response.target_run_id == "run-interrupted"
    assert response.metadata == {
        "regenerate_from_message_id": "lc_run--partial-response",
        "regenerate_from_run_id": "run-interrupted",
        "regenerate_checkpoint_id": "ckpt-base",
    }
    assert response.input["messages"][0]["id"] == "human-1"

    with pytest.raises(HTTPException) as exc:
        asyncio.run(thread_runs._prepare_regenerate_payload("thread-1", "earlier", request))
    assert exc.value.status_code == 404


@pytest.mark.parametrize(
    ("status", "record_thread_id", "has_reply"),
    [
        (RunStatus.success, "thread-1", True),
        (RunStatus.interrupted, "another-thread", True),
        (RunStatus.interrupted, "thread-1", False),
    ],
)
def test_prepare_regenerate_payload_does_not_accept_unverified_missing_response(
    status: RunStatus,
    record_thread_id: str,
    has_reply: bool,
):
    from app.gateway.routers.thread_runs import _prepare_regenerate_payload

    human = HumanMessage(
        id="human-1",
        content="question",
        additional_kwargs={"run_id": "source-run"},
    )
    checkpointer = FakeCheckpointer(
        [
            _checkpoint("ckpt-human", [human]),
            _checkpoint("ckpt-base", []),
        ]
    )
    run_manager = FakeRunManager(
        [
            SimpleNamespace(
                run_id="source-run",
                thread_id=record_thread_id,
                status=status,
            )
        ]
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            _prepare_regenerate_payload(
                "thread-1",
                "missing-response",
                _request(
                    checkpointer,
                    _event_store_for_ai("partial", message_id="missing-response", run_id="source-run") if has_reply else FakeEventStore([]),
                    run_manager=run_manager,
                ),
            )
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == "Message missing-response not found"


def test_prepare_regenerate_payload_does_not_mutate_legacy_single_checkpoint_branch():
    from app.gateway.routers.thread_runs import _prepare_regenerate_payload

    checkpointer = InMemorySaver()
    source_thread_id = "source-thread"
    branch_thread_id = "legacy-branch"
    source_run_id = "source-run"
    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": source_run_id})
    ai = AIMessage(id="ai-1", content="answer")

    async def _seed() -> str:
        source_base_config = await _put_memory_checkpoint(checkpointer, source_thread_id, [], step=0)
        after_human = await _put_memory_checkpoint(
            checkpointer,
            source_thread_id,
            [human],
            step=1,
            parent_config=source_base_config,
        )
        source_head_config = await _put_memory_checkpoint(
            checkpointer,
            source_thread_id,
            [human, ai],
            step=2,
            parent_config=after_human,
        )
        source_head = await checkpointer.aget_tuple(source_head_config)
        assert source_head is not None

        legacy_head = copy.deepcopy(source_head.checkpoint)
        legacy_head_id = str(uuid6())
        legacy_head["id"] = legacy_head_id
        legacy_metadata = copy.deepcopy(source_head.metadata)
        legacy_metadata.update(
            {
                "source": "branch",
                "deerflow_branch": True,
                "branch_parent_thread_id": source_thread_id,
                "branch_parent_checkpoint_id": source_head_config["configurable"]["checkpoint_id"],
                "branch_parent_message_id": "ai-1",
            }
        )
        await checkpointer.aput(
            {"configurable": {"thread_id": branch_thread_id, "checkpoint_ns": ""}},
            legacy_head,
            legacy_metadata,
            dict(legacy_head["channel_versions"]),
        )
        return legacy_head_id

    legacy_head_id = asyncio.run(_seed())
    request = _request(checkpointer, FakeEventStore([]))

    with pytest.raises(HTTPException) as exc:
        asyncio.run(_prepare_regenerate_payload(branch_thread_id, "ai-1", request))

    assert exc.value.status_code == 409
    assert exc.value.detail == "Could not find an addressable checkpoint before the target user message"
    latest = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": branch_thread_id, "checkpoint_ns": ""}}))
    assert latest is not None
    assert latest.config["configurable"]["checkpoint_id"] == legacy_head_id
    branch_history = asyncio.run(_collect_checkpoints(checkpointer, {"configurable": {"thread_id": branch_thread_id, "checkpoint_ns": ""}}))
    assert [item.config["configurable"]["checkpoint_id"] for item in branch_history] == [legacy_head_id]


def test_prepare_regenerate_payload_rejects_legacy_branch_when_source_checkpoint_is_missing():
    from app.gateway.routers.thread_runs import _prepare_regenerate_payload

    checkpointer = InMemorySaver()
    branch_thread_id = "legacy-orphan"
    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "source-run"})
    ai = AIMessage(id="ai-1", content="answer")

    async def _seed() -> None:
        await _put_memory_checkpoint(
            checkpointer,
            branch_thread_id,
            [human, ai],
            step=1,
            metadata={
                "source": "branch",
                "deerflow_branch": True,
                "branch_parent_thread_id": "deleted-source",
                "branch_parent_checkpoint_id": "missing-checkpoint",
                "branch_parent_message_id": "ai-1",
            },
        )

    asyncio.run(_seed())
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            _prepare_regenerate_payload(
                branch_thread_id,
                "ai-1",
                _request(checkpointer, FakeEventStore([])),
            )
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Could not find an addressable checkpoint before the target user message"
    branch_history = asyncio.run(_collect_checkpoints(checkpointer, {"configurable": {"thread_id": branch_thread_id, "checkpoint_ns": ""}}))
    assert len(branch_history) == 1


def test_prepare_edit_regenerate_payload_returns_new_human_and_edit_metadata():
    from app.gateway.routers import thread_runs

    human = HumanMessage(
        id="human-1",
        content="<current_uploads>injected</current_uploads>\n\noriginal question @Removed @Kept",
        name="researcher",
        additional_kwargs={
            ORIGINAL_USER_CONTENT_KEY: "original question @Removed @Kept",
            "files": [{"filename": "data.csv", "path": "/mnt/user-data/uploads/data.csv"}],
            "worker_references": [
                {"task_id": "worker-task", "title": "Review"},
                {"task_id": "removed-task", "title": "Removed"},
                {"task_id": "kept-task", "title": "Kept"},
            ],
            "referenced_message_contexts": [{"message_id": "ai-prev", "quote": "quoted"}],
            "hide_from_ui": False,
            "run_id": "old-run",
            "timestamp": "2026-07-22T00:00:00Z",
            "middleware_private": "do-not-copy",
        },
    )
    ai = AIMessage(id="ai-1", content="answer v1")
    base = _checkpoint("ckpt-base", [])
    after_human = _checkpoint("ckpt-human", [human])
    latest = _checkpoint("ckpt-ai", [human, ai])
    checkpointer = FakeCheckpointer([latest, after_human, base])
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-old",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"id": "ai-1", "type": "ai", "content": "answer v1"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )
    run_manager = FakeRunManager(
        [
            SimpleNamespace(
                run_id="run-old",
                status=RunStatus.success,
                metadata={},
                last_ai_message="answer v1",
            )
        ]
    )

    response = asyncio.run(
        thread_runs._prepare_edit_regenerate_payload(
            "thread-1",
            "human-1",
            "  updated question\nwith details @Kept  ",
            _request(checkpointer, event_store, run_manager=run_manager),
        )
    )

    assert response.checkpoint == {
        "checkpoint_ns": "",
        "checkpoint_id": "ckpt-base",
        "checkpoint_map": None,
    }
    assert response.target_run_id == "run-old"
    assert response.replacement_human_message_id != "human-1"
    assert response.source_message_ids == ["human-1", "ai-1"]
    assert response.metadata == {
        "replay_kind": "edit",
        "regenerate_from_message_id": "ai-1",
        "regenerate_from_run_id": "run-old",
        "regenerate_checkpoint_id": "ckpt-base",
        "edit_from_message_id": "human-1",
        "edit_message_id": response.replacement_human_message_id,
        "edit_version_group_id": "human-1",
    }
    replacement = response.input["messages"][0]
    assert replacement == {
        "type": "human",
        "id": response.replacement_human_message_id,
        "name": "researcher",
        "content": [{"type": "text", "text": "updated question\nwith details @Kept"}],
        "additional_kwargs": {
            "files": [{"filename": "data.csv", "path": "/mnt/user-data/uploads/data.csv"}],
            "worker_references": [
                {"task_id": "worker-task", "title": "Review"},
                {"task_id": "kept-task", "title": "Kept", "mention_spans": [{"start": 30, "end": 35}]},
            ],
            "referenced_message_contexts": [{"message_id": "ai-prev", "quote": "quoted"}],
        },
    }


_ALICE = {"namespace": "example.team", "provider": "members", "id": "alice", "label": "Alice Chen"}


@pytest.mark.parametrize(
    ("replacement_text", "expected"),
    [
        (
            "@skill-a @skill-b ask @Alice Chen to review the Globex contract",
            {"skill_references": ["skill-a", "skill-b"], "extension_mentions": [_ALICE]},
        ),
        ("@skill-a review the Globex contract", {"skill_references": ["skill-a"]}),
        ("review the Globex contract (@skill-b)", {"skill_references": ["skill-b"]}),
        ("审核 Globex 合同，@skill-a", {"skill_references": ["skill-a"]}),
        ("review the Globex contract", {}),
        ("@skill-ab and @Alice Chenko review Globex", {}),
        ("@skill-b send the report to reviewer@skill-a.example", {"skill_references": ["skill-b"]}),
        ("see https://wiki.example/@skill-a for Globex", {}),
        ("ask **@Alice Chen** and `@skill-b` to review Globex", {"skill_references": ["skill-b"], "extension_mentions": [_ALICE]}),
        ("send the report to reviewer_@skill-a.example", {}),
        ("ask _@Alice Chen_ and __@skill-a__ for a summary", {"skill_references": ["skill-a"], "extension_mentions": [_ALICE]}),
        ("_@skill-a_extra and @skill-a_extra for Globex", {}),
        ("@skill-a\u0301 review the Globex contract", {}),
    ],
)
def test_prepare_edit_regenerate_payload_keeps_mentions_still_in_text(replacement_text: str, expected: dict):
    """The edit box shows @ selections as "@label" text; deleting it drops the selection."""
    source = "@skill-a @skill-b ask @Alice Chen to review the Acme contract"
    kwargs = {"skill_references": ["skill-a", "skill-b"], "extension_mentions": [_ALICE]}
    assert _edited_kwargs(source, kwargs, replacement_text) == expected


_ALICE_LI = {"namespace": "example.team", "provider": "members", "id": "alice-li", "label": "Alice"}
_ALICE_WU = {"namespace": "example.team", "provider": "members", "id": "alice-wu", "label": "Alice"}


@pytest.mark.parametrize(
    ("replacement_text", "expected"),
    [
        ("@Alice Chen review the Globex contract", [_ALICE]),
        ("@Alice and @Alice Chen review the Globex contract", [_ALICE]),
        ("@Alice, @Alice and @Alice Chen review the Globex contract", [_ALICE_LI, _ALICE_WU, _ALICE]),
        ("@Alice, @Alice review the Globex contract", [_ALICE_LI, _ALICE_WU]),
    ],
)
def test_prepare_edit_regenerate_payload_matches_longest_label_and_drops_ambiguous_ones(replacement_text: str, expected: list):
    """The longest label wins; two picks shown as "@Alice" stay only while both "@Alice" do."""
    source = "@Alice, @Alice and @Alice Chen review the Acme contract"
    kwargs = {"extension_mentions": [_ALICE_LI, _ALICE_WU, _ALICE]}
    assert _edited_kwargs(source, kwargs, replacement_text) == {"extension_mentions": expected}


def _edited_kwargs(source: str, source_kwargs: dict, replacement_text: str, *, worker_references: list[dict] | None = None) -> dict:
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content=source, additional_kwargs=source_kwargs)
    ai = AIMessage(id="ai-1", content="answer v1")
    checkpointer = FakeCheckpointer([_checkpoint("ckpt-ai", [human, ai]), _checkpoint("ckpt-base", [])])
    event_store, run_manager = _answer_run_fixtures()
    body = thread_runs.EditRegeneratePrepareRequest.model_validate({"human_message_id": human.id, "replacement_text": replacement_text, "worker_references": worker_references})

    response = asyncio.run(
        thread_runs._prepare_edit_regenerate_payload(
            "thread-1",
            body.human_message_id,
            body.replacement_text,
            _request(checkpointer, event_store, run_manager=run_manager),
            worker_references=body.worker_references,
        )
    )
    return response.input["messages"][0]["additional_kwargs"]


@pytest.mark.parametrize(("replacement_text", "unchanged"), [("  original question\n", True), ("updated question", False)])
def test_prepare_edit_regenerate_payload_preserves_retry_context_for_unchanged_text(replacement_text, unchanged):
    from app.gateway.routers import thread_runs

    always_preserved = {
        "files": [{"filename": "data.csv"}],
        "referenced_message_contexts": [{"message_id": "quoted"}],
    }
    retry_context = {
        "skill_references": ["research"],
        "extension_mentions": [{"extension_id": "notes"}],
        KNOWLEDGE_SCOPE_KEY: {"version": 1, "mode": "disabled"},
    }
    human = HumanMessage(
        id="human-1",
        content="injected context\n\noriginal question",
        additional_kwargs={
            **always_preserved,
            **retry_context,
            "conversation_references": [{"thread_id": "referenced-thread"}],
            ORIGINAL_USER_CONTENT_KEY: " original question ",
            KNOWLEDGE_SCOPE_RUNTIME_KEY: {"private": True},
            "slash_skill_activation": True,
            "slash_skill_activation_target_id": "human-1",
            "hide_from_ui": False,
            "middleware_private": "drop",
            "run_id": "run-old",
            "timestamp": "2026-07-22T00:00:00Z",
        },
    )
    head = _checkpoint("ckpt-head", [human, AIMessage(id="ai-1", content="answer v1")])
    head.checkpoint["channel_values"]["title"] = "Manually renamed"
    checkpointer = FakeCheckpointer([head, _checkpoint("ckpt-human", [human]), _checkpoint("ckpt-base", [])])
    event_store, run_manager = _answer_run_fixtures()

    response = asyncio.run(thread_runs._prepare_edit_regenerate_payload("thread-1", "human-1", replacement_text, _request(checkpointer, event_store, run_manager=run_manager)))

    assert response.checkpoint["checkpoint_id"] == "ckpt-base"
    assert response.input["messages"][0]["content"] == [{"type": "text", "text": replacement_text.strip()}]
    if unchanged:
        assert response.input["title"] == "Manually renamed"
        assert response.input["messages"][0]["additional_kwargs"] == always_preserved | retry_context
    else:
        assert "title" not in response.input
        assert response.input["messages"][0]["additional_kwargs"] == always_preserved


@pytest.mark.parametrize("explicit", [False, True], ids=["implicit", "explicit"])
def test_unchanged_multimodal_edit_keeps_worker_spans_in_replayed_text(explicit):
    from app.gateway.routers import thread_runs

    draft = "🦌 Compare @Build with @Build"
    original_text = f"  {draft}\n"
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}
    content = [image, {"type": "text", "text": original_text}]
    workers = [
        {"task_id": "first", "title": "Build", "mention_spans": [{"start": 11, "end": 17}]},
        {"task_id": "second", "title": "Build", "mention_spans": [{"start": 23, "end": 29}]},
    ]
    saved_workers = [{**ref, "mention_spans": [{"start": span["start"] + 2, "end": span["end"] + 2} for span in ref["mention_spans"]]} for ref in workers]
    human = HumanMessage(id="human-1", content=content, additional_kwargs={"worker_references": saved_workers})
    head = _checkpoint("ckpt-head", [human, AIMessage(id="ai-1", content="answer v1")])
    checkpointer = FakeCheckpointer([head, _checkpoint("ckpt-base", [])])
    event_store, run_manager = _answer_run_fixtures()
    request = _request(checkpointer, event_store, run_manager=run_manager)
    body = thread_runs.EditRegeneratePrepareRequest.model_validate({"human_message_id": "human-1", "replacement_text": draft, "worker_references": workers if explicit else None})

    response = asyncio.run(thread_runs._prepare_edit_regenerate_payload("thread-1", body.human_message_id, body.replacement_text, request, worker_references=body.worker_references))

    replacement = response.input["messages"][0]
    assert replacement["content"] == content
    references = replacement["additional_kwargs"]["worker_references"]
    assert references == saved_workers
    persisted = replacement["content"][1]["text"].encode("utf-16-le")
    for ref in references:
        for span in ref["mention_spans"]:
            assert persisted[span["start"] * 2 : span["end"] * 2].decode("utf-16-le") == "@Build"


def _worker_mention_source():
    return HumanMessage(
        content="middleware wrapper",
        additional_kwargs={
            ORIGINAL_USER_CONTENT_KEY: "🦌 Compare @Build with @Build",
            "worker_references": [
                {"task_id": "task-1", "title": "Build", "mention_spans": [{"start": 11, "end": 17}]},
                {"task_id": "task-2", "title": "Build", "mention_spans": [{"start": 23, "end": 29}]},
            ],
        },
    )


def _edit_worker_message(human, replacement_text: str, *, worker_references=None):
    from app.gateway.routers.thread_runs import _clean_human_message_for_edit

    return _clean_human_message_for_edit(
        human,
        replacement_id="edit",
        content=[{"type": "text", "text": replacement_text.strip()}],
        replacement_text=replacement_text,
        edited_text=replacement_text.strip(),
        worker_references=worker_references,
    )


@pytest.mark.parametrize(
    ("source", "replacement", "start"),
    [("Ask @Build to add tests", "Please ask @Build to add unit tests", 11), ("🦌 Ask @Build to add tests", "🦌 Please ask @Build to add unit tests", 14)],
)
def test_edit_prepare_rescans_unique_worker_after_a_rewrite(source, replacement, start):
    original_start = 7 if source.startswith("🦌") else 4
    human = HumanMessage(
        content=source,
        additional_kwargs={"worker_references": [{"task_id": "task-1", "title": "Build", "mention_spans": [{"start": original_start, "end": original_start + 6}]}]},
    )
    edited = _edit_worker_message(human, replacement)
    assert edited["additional_kwargs"]["worker_references"] == [
        {"task_id": "task-1", "title": "Build", "mention_spans": [{"start": start, "end": start + 6}]},
    ]


@pytest.mark.asyncio
async def test_edit_prepare_does_not_transfer_a_deleted_worker_to_plain_text():
    from app.gateway.routers import thread_runs

    ref = {"task_id": "task-1", "title": "Build", "mention_spans": [{"start": 23, "end": 29}]}
    human = HumanMessage(id="human-1", content="Quote @Build, then ask @Build", additional_kwargs={"worker_references": [ref]})
    app = make_authed_test_app(bind_current_user=True)
    app.include_router(thread_runs.router)
    app.state.checkpointer = FakeCheckpointer([_checkpoint("head", [human, AIMessage(id="ai-1", content="answer v1")]), _checkpoint("base", [])])
    app.state.run_event_store, app.state.run_manager = _answer_run_fixtures()
    url = "/api/threads/thread-1/runs/edit-regenerate/prepare"
    body = {"human_message_id": human.id, "replacement_text": "Quote @Build"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        ambiguous = await client.post(url, json=body)
        assert ambiguous.status_code == 409, ambiguous.text
        removed = await client.post(url, json={**body, "worker_references": []})
        assert removed.status_code == 200, removed.text
        assert "worker_references" not in removed.json()["input"]["messages"][0]["additional_kwargs"]
        for text, start in [("🦌 Quote @Build, then ask @Build", 26), ("Quote @Build, then ask @Build today", 23), ("Cite @Build, then ask @Build today", 22), ("Ask @Build", 4)]:
            response = await client.post(url, json={**body, "replacement_text": text})
            assert response.status_code == 200, response.text
            assert response.json()["input"]["messages"][0]["additional_kwargs"]["worker_references"] == [{**ref, "mention_spans": [{"start": start, "end": start + 6}]}]


def test_edit_prepare_does_not_guess_when_a_rewrite_introduces_competing_mentions():
    human = HumanMessage(content="Ask @Build to add tests", additional_kwargs={"worker_references": [{"task_id": "task-1", "title": "Build", "mention_spans": [{"start": 4, "end": 10}]}]})
    with pytest.raises(HTTPException) as error:
        _edit_worker_message(human, "Quote @Build, then ask @Build to add unit tests")
    assert error.value.status_code == 409
    assert "worker_references" not in _edit_worker_message(human, "No workers")["additional_kwargs"]


def test_edit_prepare_rejects_a_plain_label_in_place_of_one_of_two_selected_workers():
    human = _worker_mention_source()
    human.additional_kwargs[ORIGINAL_USER_CONTENT_KEY] += ", then quote @Build"
    with pytest.raises(HTTPException) as error:
        _edit_worker_message(human, "🦌 Compare @Build, then quote @Build")
    assert error.value.status_code == 409


def test_edit_prepare_matches_the_longer_title_and_preserves_detached_worker():
    human = HumanMessage(
        content="Compare @Build with @Build report",
        additional_kwargs={
            "worker_references": [
                {"task_id": "build", "title": "Build", "mention_spans": [{"start": 8, "end": 14}]},
                {"task_id": "report", "title": "Build report", "mention_spans": [{"start": 20, "end": 33}]},
                {"task_id": "review", "title": "Review"},
            ],
        },
    )
    edited = _edit_worker_message(human, "Only summarize @Build report")
    assert edited["additional_kwargs"]["worker_references"] == [
        {"task_id": "report", "title": "Build report", "mention_spans": [{"start": 15, "end": 28}]},
        {"task_id": "review", "title": "Review"},
    ]


@pytest.mark.parametrize("text", ["Only summarize @Build", "🦌 Compare with @Build", "🦌 Compare @Build", "Only summarize @Build."])
def test_edit_prepare_refuses_indistinguishable_same_title_edits(text):
    human = _worker_mention_source()
    if text.endswith("."):
        human.additional_kwargs[ORIGINAL_USER_CONTENT_KEY] += "."
    with pytest.raises(HTTPException, match="Edited worker mentions are ambiguous") as error:
        _edit_worker_message(human, text)
    assert error.value.status_code == 409


def test_edit_prepare_keeps_both_same_title_workers_without_reusing_stale_spans():
    edited = _edit_worker_message(_worker_mention_source(), "First summarize @Build, then review @Build.")
    assert edited["additional_kwargs"]["worker_references"] == [
        {"task_id": "task-1", "title": "Build"},
        {"task_id": "task-2", "title": "Build"},
    ]


@pytest.mark.parametrize("text", ["Review @Builder", "Review @Build-123", "Review @Build_2"])
def test_edit_prepare_drops_worker_labels_inside_longer_words(text):
    edited = _edit_worker_message(_worker_mention_source(), text)
    assert "worker_references" not in edited["additional_kwargs"]


@pytest.mark.parametrize("text", ["Email reviewer@Build.example", "See https://wiki.example/@Build", "Email reviewer_@Build.example"])
def test_edit_prepare_drops_worker_labels_inside_emails_and_urls(text):
    edited = _edit_worker_message(_worker_mention_source(), text)
    assert "worker_references" not in edited["additional_kwargs"]


@pytest.mark.parametrize("wrapper", ["*", "_", "`"])
def test_edit_prepare_keeps_worker_labels_wrapped_in_markdown(wrapper):
    human = HumanMessage(content="Ask @Build", additional_kwargs={"worker_references": [{"task_id": "build", "title": "Build"}]})
    edited = _edit_worker_message(human, f"See {wrapper}@Build{wrapper}.")
    assert edited["additional_kwargs"]["worker_references"] == [
        {"task_id": "build", "title": "Build", "mention_spans": [{"start": 5, "end": 11}]},
    ]


def test_edit_prepare_skips_long_marker_runs_and_keeps_wrapped_mentions():
    markers = "*" * 4096
    prefix = f"{markers} word{markers}@Build，{markers}_"
    source = {"worker_references": [{"task_id": "build", "title": "Build"}], "skill_references": ["skill-a"]}
    edited = _edited_kwargs("@Build @skill-a", source, f"{prefix}@Build_{markers} and ~~@skill-a~~")
    assert edited["worker_references"] == [{"task_id": "build", "title": "Build", "mention_spans": [{"start": len(prefix), "end": len(prefix) + 6}]}]
    assert edited["skill_references"] == ["skill-a"]


@pytest.mark.parametrize("kind", ["worker", "skill-or-extension"])
def test_edit_mention_scan_stays_linear_on_marker_runs(kind):
    from app.gateway.routers.thread_runs import _mentioned_labels
    from app.gateway.worker_reference_edits import _scan_mentions

    scan = _scan_mentions if kind == "worker" else _mentioned_labels
    assert growth(lambda n: scan("*" * n, ["Build"]), 1024) < LINEAR_LIMIT

    # The old regex can also pass the growth check. Count forward search spans
    # and marker reads (including slices) on repeated hits and a final miss.
    class CountedText(str):
        searched = reads = 0

        def find(self, sub, start=0, end=None):
            at = super().find(sub, start, end)
            stop = len(self) if end is None else end
            self.searched += (stop if at < 0 else at + len(sub)) - start
            return at

        def __getitem__(self, key):
            value = super().__getitem__(key)
            self.reads += len(value)
            return value

    text = CountedText(("*" * 64 + "@Build ") * 64 + "*" * 4096)
    scan(text, ["Build"])
    assert text.searched == len(text)
    assert text.reads <= 2 * len(text)


def test_unchanged_edit_keeps_an_authored_worker_span_without_a_left_boundary():
    reference = {"task_id": "build", "title": "Build", "mention_spans": [{"start": 3, "end": 9}]}
    human = HumanMessage(content="Ask@Build, or quote @Build", additional_kwargs={"worker_references": [reference]})
    edited = _edit_worker_message(human, human.content)
    assert edited["additional_kwargs"]["worker_references"] == [reference]


def test_edit_prepare_validates_explicit_spans_and_deduplicates_task_ids():
    from app.gateway.routers.thread_runs import EditRegeneratePrepareRequest

    body = EditRegeneratePrepareRequest.model_validate(
        {
            "human_message_id": "human",
            "replacement_text": "  🦌 @Build ",
            "worker_references": [
                {
                    "task_id": "task-2",
                    "title": "Build",
                    "worker_thread_id": "coord-worker-build",
                    "mention_spans": [{"start": 2, "end": 3}, {"start": 5, "end": 11}, {"start": 50, "end": 56}],
                },
                {"task_id": "task-2", "title": "Duplicate"},
            ],
        }
    )
    edited = _edit_worker_message(_worker_mention_source(), body.replacement_text, worker_references=body.worker_references)
    assert edited["additional_kwargs"]["worker_references"] == [{"task_id": "task-2", "title": "Build", "worker_thread_id": "coord-worker-build", "mention_spans": [{"start": 3, "end": 9}]}]


@pytest.mark.parametrize("kind", ["skill", "extension"])
@pytest.mark.parametrize("explicit", [True, False], ids=["explicit", "implicit"])
def test_edit_prepare_drops_removed_skill_or_extension_sharing_surviving_worker_label(kind, explicit):
    from app.gateway.worker_reference_edits import EditWorkerReference

    ext = {"namespace": "example.team", "provider": "members", "id": "bootstrap", "label": "bootstrap"}
    source_kwargs = {
        "skill_references": ["bootstrap"] if kind == "skill" else [],
        "extension_mentions": [ext] if kind == "extension" else [],
        "worker_references": [{"task_id": "w1", "title": "bootstrap", "mention_spans": [{"start": 24, "end": 34}]}],
    }
    source_kwargs = {key: value for key, value in source_kwargs.items() if value}
    human = HumanMessage(content="Use @bootstrap then ask @bootstrap", additional_kwargs=source_kwargs)
    replacement = "🦌 ask @bootstrap"
    explicit_refs = [EditWorkerReference(task_id="w1", title="bootstrap", mention_spans=[{"start": 7, "end": 17}])] if explicit else None

    edited = _edit_worker_message(human, replacement, worker_references=explicit_refs)
    assert edited["additional_kwargs"]["worker_references"] == [
        {"task_id": "w1", "title": "bootstrap", "mention_spans": [{"start": 7, "end": 17}]},
    ]
    assert "skill_references" not in edited["additional_kwargs"]
    assert "extension_mentions" not in edited["additional_kwargs"]


def test_edit_prepare_excludes_longer_worker_span_but_keeps_surviving_skill_mentions():
    from app.gateway.worker_reference_edits import EditWorkerReference

    # Deleting @Build skill while keeping @Build Check worker must drop the skill.
    prefix_human = HumanMessage(
        content="Run @Build and @Build Check",
        additional_kwargs={
            "skill_references": ["Build"],
            "worker_references": [{"task_id": "w1", "title": "Build Check", "mention_spans": [{"start": 15, "end": 27}]}],
        },
    )
    dropped = _edit_worker_message(
        prefix_human,
        "Review @Build Check",
        worker_references=[EditWorkerReference(task_id="w1", title="Build Check", mention_spans=[{"start": 7, "end": 19}])],
    )
    assert "skill_references" not in dropped["additional_kwargs"]
    assert dropped["additional_kwargs"]["worker_references"] == [
        {"task_id": "w1", "title": "Build Check", "mention_spans": [{"start": 7, "end": 19}]},
    ]

    # Bidirectional anchors: deleting the worker keeps the same-named skill,
    # keeping both preserves both, and a detached same-named worker does not drop the skill.
    shared_human = HumanMessage(
        content="Use @bootstrap then ask @bootstrap",
        additional_kwargs={
            "skill_references": ["bootstrap"],
            "worker_references": [{"task_id": "w1", "title": "bootstrap", "mention_spans": [{"start": 24, "end": 34}]}],
        },
    )
    skill_only = _edit_worker_message(shared_human, "Use @bootstrap", worker_references=[])
    assert skill_only["additional_kwargs"]["skill_references"] == ["bootstrap"]
    assert "worker_references" not in skill_only["additional_kwargs"]

    both = _edit_worker_message(
        shared_human,
        "🦌 Use @bootstrap then ask @bootstrap",
        worker_references=[EditWorkerReference(task_id="w1", title="bootstrap", mention_spans=[{"start": 27, "end": 37}])],
    )
    assert both["additional_kwargs"]["skill_references"] == ["bootstrap"]
    assert both["additional_kwargs"]["worker_references"] == [
        {"task_id": "w1", "title": "bootstrap", "mention_spans": [{"start": 27, "end": 37}]},
    ]

    detached_human = HumanMessage(
        content="Use @bootstrap",
        additional_kwargs={
            "skill_references": ["bootstrap"],
            "worker_references": [{"task_id": "w1", "title": "bootstrap"}],
        },
    )
    detached_kept = _edit_worker_message(detached_human, "Please use @bootstrap", worker_references=[EditWorkerReference(task_id="w1", title="bootstrap")])
    assert detached_kept["additional_kwargs"]["skill_references"] == ["bootstrap"]
    assert detached_kept["additional_kwargs"]["worker_references"] == [{"task_id": "w1", "title": "bootstrap"}]


@pytest.mark.parametrize("suffix", [" then ask @bootstrap", ""])
def test_edit_prepare_does_not_bind_a_legacy_worker_to_the_skill(suffix):
    workers = [{"task_id": "w1", "title": "bootstrap"}]
    kwargs = {"skill_references": ["bootstrap"], "worker_references": workers}
    source = f"Use @bootstrap{suffix}"
    replacement = f"Please use @bootstrap{suffix}"
    assert _edited_kwargs(source, kwargs, replacement, worker_references=workers) == kwargs
    assert _edited_kwargs(source, kwargs, replacement) == kwargs


@pytest.mark.parametrize("explicit", [False, True], ids=["omitted", "unspanned"])
def test_edit_prepare_reserves_longer_legacy_worker_titles_without_assigning_ids(explicit):
    workers = [{"task_id": task, "title": "Build report"} for task in ("first", "second")]
    kwargs = {"skill_references": ["Build"], "worker_references": workers}
    source = "Use @Build then @Build report and @Build report"
    replacement = "Compare @Build report with @Build report"
    refs = workers if explicit else None
    assert _edited_kwargs(source, kwargs, replacement, worker_references=refs) == {"worker_references": workers}
    assert _edited_kwargs(source, kwargs, f"Use @Build. {replacement}", worker_references=refs) == kwargs


@pytest.mark.parametrize("selection", ["explicit", "unspanned", "omitted", "removed"])
def test_edit_prepare_compares_only_non_worker_mentions_for_shared_extension_labels(selection):
    workers = [{"task_id": "w1", "title": "Alice"}]
    members = [_ALICE_LI, _ALICE_WU]
    kwargs = {"extension_mentions": members, "worker_references": workers}
    source = "Ask @Alice and @Alice then notify @Alice"
    for recipients, expected in [("@Alice and @Alice", members), ("@Alice", [])]:
        text = f"Please ask {recipients}"
        if selection != "removed":
            text += " then notify @Alice"
        refs = workers
        if selection == "explicit":
            refs = [{**workers[0], "mention_spans": [{"start": text.rindex("@"), "end": len(text)}]}]
        elif selection == "removed":
            refs = []
        edited = _edited_kwargs(source, kwargs, text, worker_references=None if selection == "omitted" else refs)
        assert edited.get("worker_references", []) == refs
        assert edited.get("extension_mentions", []) == expected
        if selection == "unspanned":
            placed = {**workers[0], "mention_spans": [{"start": source.rindex("@"), "end": len(source)}]}
            assert _edited_kwargs(source, {**kwargs, "worker_references": [placed]}, text, worker_references=refs) == edited


def test_edit_prepare_reserves_only_the_unplaced_workers_share_of_longer_mentions():
    worker = {"task_id": "w1", "title": "Alice Chen"}
    source = "Ask @Alice and @Alice then notify @Alice Chen"
    placed = {**worker, "mention_spans": [{"start": source.rindex("@"), "end": len(source)}]}
    kwargs = {"extension_mentions": [_ALICE_LI, _ALICE_WU], "worker_references": [placed]}
    text = "Ask @Alice Chen and @Alice Chen"
    edited = _edited_kwargs(source, kwargs, text, worker_references=[worker])
    assert edited == {"worker_references": [worker]}
    both = _edited_kwargs(source, kwargs, f"{text} and @Alice", worker_references=[worker])
    assert both == {**kwargs, "worker_references": [worker]}


def test_edit_prepare_handles_a_legacy_worker_and_a_shorter_or_longer_selection():
    worker = {"task_id": "w1", "title": "Alice Chen"}
    same_prefix = {"worker_references": [worker], "extension_mentions": [_ALICE_LI]}
    source = "Ask @Alice Chen and notify @Alice Chen"
    assert _edited_kwargs(source, same_prefix, f"Please {source}") == same_prefix
    assert _edited_kwargs(source, same_prefix, "Notify @Alice Chen") == {"worker_references": [worker]}

    short_worker = {"task_id": "w1", "title": "Alice"}
    longer_member = {"worker_references": [short_worker], "extension_mentions": [_ALICE]}
    assert _edited_kwargs("Ask @Alice and @Alice Chen", longer_member, "Notify @Alice Chen") == {"extension_mentions": [_ALICE]}

    source = "Ask @Alice Chen then @Alice Chen"
    start = source.rindex("@")
    placed = {**short_worker, "mention_spans": [{"start": start, "end": start + 6}]}
    detached = {"task_id": "w2", "title": "Review"}
    kwargs = {"worker_references": [placed, detached], "extension_mentions": [_ALICE]}
    shifted = {**short_worker, "mention_spans": [{"start": start + 7, "end": start + 13}]}
    assert _edited_kwargs(source, kwargs, f"Please {source}") == {**kwargs, "worker_references": [shifted, detached]}


def _first_turn_checkpointer() -> FakeCheckpointer:
    """First-turn history where the user message's id is swapped mid-run.

    ``DynamicContextMiddleware`` moves the first user message to ``{id}__user``
    and gives ``{id}`` to the injected reminder, so every checkpoint written
    before that node ran holds the same prompt under an id the replay-base
    lookup cannot match (#4531).
    """
    system = SystemMessage(id="human-1", content="<system-reminder>date</system-reminder>")
    swapped_human = HumanMessage(id="human-1__user", content="original question")
    raw_human = HumanMessage(id="human-1", content="original question")
    ai = AIMessage(id="ai-1", content="answer v1")
    return FakeCheckpointer(
        [
            _checkpoint("ckpt-head", [system, swapped_human, ai]),
            _checkpoint("ckpt-after-inject", [system, swapped_human], next_tasks=("LoopDetectionMiddleware.before_agent",)),
            _checkpoint("ckpt-mid", [raw_human], next_tasks=("DynamicContextMiddleware.before_agent",)),
            _checkpoint("ckpt-input", [], next_tasks=("__start__",)),
            _checkpoint("ckpt-empty", []),
        ]
    )


def _answer_run_fixtures() -> tuple[FakeEventStore, FakeRunManager]:
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-old",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"id": "ai-1", "type": "ai", "content": "answer v1"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )
    run_manager = FakeRunManager([SimpleNamespace(run_id="run-old", status=RunStatus.success, metadata={}, last_ai_message="answer v1")])
    return event_store, run_manager


@pytest.mark.parametrize("anchor", ["journal", "human_stamp", "summary"])
@pytest.mark.parametrize("hidden_kind", ["failed_edit", "successful_regenerate", "pending_edit"])
def test_prepare_edit_regenerate_payload_skips_hidden_run_in_each_source_lookup(anchor, hidden_kind):
    from app.gateway.routers import thread_runs

    visible = SimpleNamespace(run_id="run-visible", status=RunStatus.success, metadata={}, last_ai_message="answer", created_at="2026-07-22T00:00:00Z")
    hidden = SimpleNamespace(run_id="run-hidden", status=RunStatus.error, metadata={}, last_ai_message="answer", created_at="2026-07-22T00:00:01Z")
    if hidden_kind == "failed_edit":
        hidden.metadata = {"replay_kind": "edit", "regenerate_from_run_id": visible.run_id}
        records = [hidden, visible]
        if anchor == "summary":
            records = [copy.copy(hidden) for _ in range(11)] + [visible]
            for index, record in enumerate(records[:-1]):
                record.run_id = f"run-failed-{index}"
    else:
        visible.metadata = {"regenerate_from_run_id": hidden.run_id}
        records = [hidden, visible]
        if hidden_kind == "pending_edit":
            pending = SimpleNamespace(
                run_id="run-pending",
                status=RunStatus.waiting_for_input,
                metadata={"replay_kind": "edit", "regenerate_from_run_id": hidden.run_id},
                last_ai_message=None,
                created_at="2026-07-22T00:00:02Z",
            )
            records.insert(0, pending)
            visible.metadata = {}
        else:
            visible.created_at = "2026-07-22T00:00:02Z"
    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": hidden.run_id} if anchor == "human_stamp" else {})
    ai = AIMessage(id="ai-1", content="answer with details")
    checkpointer = FakeCheckpointer([_checkpoint("ckpt-head", [human, ai]), _checkpoint("ckpt-base", [])])
    event_store = _event_store_for_ai(ai.content, run_id=hidden.run_id) if anchor == "journal" else FakeEventStore([])

    response = asyncio.run(thread_runs._prepare_edit_regenerate_payload("thread-1", "human-1", "edited question", _request(checkpointer, event_store, run_manager=FakeRunManager(records))))

    assert response.target_run_id == visible.run_id
    assert response.metadata["regenerate_from_run_id"] == visible.run_id


@pytest.mark.parametrize("source_kind", ["legacy-summary", "legacy-journal", "stopped-journal"])
def test_prepare_edit_regenerate_payload_supersedes_visible_source_after_failed_edit_rollback(monkeypatch, source_kind):
    from app.gateway.conversation_reader import default_history_hidden_run_ids, read_visible_message_page
    from app.gateway.routers import thread_runs

    async def scenario():
        thread_id, user_id = "thread-1", "user-1"
        store = MemoryRunStore()
        manager = RunManager(store=store)
        journal = MemoryRunEventStore()
        checkpointer = InMemorySaver()
        bridge = SimpleNamespace(publish=AsyncMock(), publish_end=AsyncMock(), cleanup=AsyncMock())
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        request = _request(checkpointer, journal, run_manager=RunManager(store=store), user_id=user_id)

        async def execute(graph, record, graph_input, checkpoint_config):
            await run_agent(
                bridge,
                manager,
                record,
                ctx=RunContext(checkpointer=checkpointer, checkpoint_channel_mode="full"),
                agent_factory=lambda *, config: graph,
                graph_input=graph_input,
                config=checkpoint_config,
                stream_modes=["values"],
            )

        def build_graph(record, answer, *, fail=False):
            async def respond(state):
                if source_kind == "legacy-summary" or fail:
                    await manager.update_run_progress(record.run_id, last_ai_message=answer.content)
                for index in range(200 if fail and source_kind != "legacy-summary" else 1):
                    message = answer.model_copy(update={"id": f"{answer.id}-journal-{index}"}) if fail or source_kind == "legacy-summary" else answer
                    await journal.put(
                        thread_id=thread_id,
                        run_id=record.run_id,
                        event_type="llm.ai.response",
                        category="message",
                        content=message.model_dump(),
                    )
                return {"messages": [answer]}

            async def fail_after_answer(state):
                raise RuntimeError("model interrupted by a processing error")

            builder = StateGraph(MessagesState)
            builder.add_node("respond", respond)
            builder.set_entry_point("respond")
            if fail:
                builder.add_node("fail", fail_after_answer)
                builder.add_edge("respond", "fail")
                builder.set_finish_point("fail")
            else:
                builder.set_finish_point("respond")
            return builder.compile(checkpointer=checkpointer)

        original = await manager.create(thread_id, user_id=user_id)
        graph = build_graph(original, AIMessage(id="ai-original", content="answer with details"))
        base = await graph.aupdate_state(config, {"messages": []}, as_node="respond")
        accessor = CheckpointStateAccessor.bind(graph, checkpointer, mode="full")

        async def build_accessor(request, *, thread_id):
            return accessor, config

        monkeypatch.setattr(thread_runs, "build_thread_checkpoint_state_accessor", build_accessor)
        expected_head_ids = ["human-original", "ai-original"]
        if source_kind == "stopped-journal":
            human = HumanMessage(id="human-original", content="question", additional_kwargs={"run_id": original.run_id})
            await graph.aupdate_state(base, {"messages": [human]}, as_node="respond")
            await journal.put(thread_id=thread_id, run_id=original.run_id, event_type="llm.ai.response", category="message", content=AIMessage(id="ai-original", content="answer with details").model_dump())
            await manager.set_status(original.run_id, RunStatus.interrupted)
            expected_head_ids = [human.id]
        else:
            await execute(graph, original, {"messages": [HumanMessage(id="human-original", content="question")]}, base)
            assert original.status == RunStatus.success

        first = await thread_runs._prepare_edit_regenerate_payload(thread_id, "human-original", "first edit", request)
        failed = await manager.create(thread_id, user_id=user_id, metadata=first.metadata)
        await execute(
            build_graph(failed, AIMessage(id="ai-failed", content="answer"), fail=True),
            failed,
            first.input,
            {"configurable": {"thread_id": thread_id, "checkpoint_id": first.checkpoint["checkpoint_id"], "checkpoint_ns": ""}},
        )
        assert failed.status == RunStatus.error
        assert [message.id for message in (await accessor.aget(config)).values["messages"]] == expected_head_ids
        reader = request.app.state.run_manager
        assert (await reader.get(failed.run_id, user_id=user_id)).last_ai_message == "answer"
        assert await default_history_hidden_run_ids(reader, thread_id, user_id=user_id) == {failed.run_id}

        if source_kind == "legacy-summary":
            second = await thread_runs._prepare_edit_regenerate_payload(thread_id, "human-original", "second edit", request)
        else:
            assert len(await journal.list_messages_by_run(thread_id, failed.run_id, limit=200)) == 200
            app = make_authed_test_app(user_factory=lambda: request.state.user, bind_current_user=True)
            app.include_router(thread_runs.router)
            app.state.run_manager = reader
            app.state.run_event_store = journal
            app.state.feedback_repo = SimpleNamespace(list_by_run_ids=AsyncMock(return_value={}))
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                history = await client.get(f"/api/threads/{thread_id}/messages/page")
                assert history.status_code == 200, history.text
                assert [(row["run_id"], row["content"]["id"]) for row in history.json()["data"]] == [(original.run_id, "ai-original")]
                regenerated = await client.post(f"/api/threads/{thread_id}/runs/regenerate/prepare", json={"message_id": "ai-original"})
                assert regenerated.status_code == 200, regenerated.text
                assert regenerated.json()["target_run_id"] == original.run_id
                edited = await client.post(f"/api/threads/{thread_id}/runs/edit-regenerate/prepare", json={"human_message_id": "human-original", "replacement_text": "second edit"})
                assert edited.status_code == 200, edited.text
                second = thread_runs.EditRegeneratePrepareResponse.model_validate(edited.json())
        assert second.target_run_id == original.run_id
        assert second.metadata["regenerate_from_message_id"] == "ai-original"
        success = await manager.create(thread_id, user_id=user_id, metadata=second.metadata)
        await execute(
            build_graph(success, AIMessage(id="ai-success", content="new answer")),
            success,
            second.input,
            {"configurable": {"thread_id": thread_id, "checkpoint_id": second.checkpoint["checkpoint_id"], "checkpoint_ns": ""}},
        )
        assert success.status == RunStatus.success
        assert await default_history_hidden_run_ids(reader, thread_id, user_id=user_id) == {original.run_id, failed.run_id}
        rows, _ = await read_visible_message_page(event_store=journal, run_manager=reader, thread_id=thread_id, user_id=user_id, limit=10)
        assert [row["run_id"] for row in rows] == [success.run_id]
        assert [message.id for message in (await accessor.aget(config)).values["messages"]] == [second.replacement_human_message_id, "ai-success"]

    asyncio.run(scenario())


@pytest.mark.parametrize("checkpoint_stage", ["human", "tool", "same_ai_id", "paged_journal"])
def test_prepare_edit_regenerate_payload_accepts_stopped_reply_only_in_journal(checkpoint_stage):
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "run-stopped"})
    checkpoint_tail = []
    checkpoint_ai_id = "ai-partial" if checkpoint_stage == "same_ai_id" else "call-ai"
    if checkpoint_stage in {"tool", "same_ai_id"}:
        checkpoint_tail = [
            AIMessage(id=checkpoint_ai_id, content="", tool_calls=[{"name": "lookup", "args": {}, "id": "call-1"}]),
            ToolMessage(id="tool-1", content="result", tool_call_id="call-1"),
        ]
    checkpointer = FakeCheckpointer([_checkpoint("ckpt-head", [human, *checkpoint_tail]), _checkpoint("ckpt-base", [])])
    event_store = _event_store_for_ai("partial response", message_id="ai-partial", run_id="run-stopped")
    if checkpoint_stage == "tool":
        event_store.rows[0]["event_type"] = "ai_message"
    event_store.rows.insert(0, _event_store_for_ai("older response", message_id="ai-earlier", run_id="run-stopped").rows[0])
    event_store.rows.extend(
        [
            _event_store_for_ai("another run", message_id="ai-other", run_id="run-other").rows[0],
            {**event_store.rows[1], "metadata": {"caller": "middleware:title"}, "content": {"type": "ai", "id": "hidden-ai", "content": "title"}},
        ]
    )
    if checkpoint_stage == "paged_journal":
        event_store.rows.extend([event_store.rows[-1]] * 400)
    run_manager = FakeRunManager([SimpleNamespace(run_id="run-stopped", thread_id="thread-1", status=RunStatus.interrupted)])

    response = asyncio.run(thread_runs._prepare_edit_regenerate_payload("thread-1", "human-1", "edited question", _request(checkpointer, event_store, run_manager=run_manager)))

    assert response.checkpoint["checkpoint_id"] == "ckpt-base"
    assert response.target_run_id == "run-stopped"
    assert response.metadata["regenerate_from_message_id"] == "ai-partial"
    if checkpoint_stage == "same_ai_id":
        assert response.source_message_ids == ["human-1", "ai-partial", "tool-1"]
    else:
        assert response.source_message_ids == ["human-1", *(message.id for message in checkpoint_tail), "ai-partial"]


@pytest.mark.parametrize(
    "invalid",
    [
        "missing_row",
        "middleware",
        "subagent",
        "hidden_message",
        "tool_calls",
        "paged_tool_calls",
        "blank_text",
        "missing_id",
        "missing_stamp",
        "wrong_run",
        "wrong_status",
        "hidden_run",
        "checkpoint_clarification",
        "journal_clarification",
        "paged_journal_clarification",
    ],
)
def test_prepare_edit_regenerate_payload_rejects_invalid_stopped_reply(invalid):
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "run-stopped"})
    messages = [human]
    event_store = _event_store_for_ai("partial response", message_id="ai-partial", run_id="run-stopped")
    run = SimpleNamespace(run_id="run-stopped", thread_id="thread-1", status=RunStatus.interrupted, metadata={})
    row = event_store.rows[0]
    if invalid == "missing_row":
        event_store.rows.clear()
    elif invalid in {"middleware", "subagent"}:
        row["metadata"]["caller"] = f"{invalid}:helper"
    elif invalid == "hidden_message":
        row["content"]["additional_kwargs"] = {"hide_from_ui": True}
    elif invalid == "tool_calls":
        row["content"]["tool_calls"] = [{"name": "lookup", "id": "call-1", "args": {}}]
    elif invalid == "paged_tool_calls":
        tool_call = AIMessage(id="ai-tool-only", content="Looking up", tool_calls=[{"name": "lookup", "args": {}, "id": "call-1"}])
        event_store.rows.append({**row, "content": tool_call.model_dump()})
    elif invalid == "blank_text":
        row["content"]["content"] = "  "
    elif invalid == "missing_id":
        row["content"].pop("id")
    elif invalid == "missing_stamp":
        human.additional_kwargs.pop("run_id")
    elif invalid == "wrong_run":
        row["run_id"] = "run-other"
    elif invalid == "wrong_status":
        run.status = RunStatus.success
    elif invalid == "hidden_run":
        run.metadata = {"replay_kind": "edit", "regenerate_from_run_id": "run-original"}
    elif invalid in {"checkpoint_clarification", "journal_clarification", "paged_journal_clarification"}:
        clarification = ToolMessage(
            id="clarification",
            tool_call_id="call-1",
            content="need input",
            artifact={"human_input": {"kind": "human_input_request", "request_id": "clarify-1"}},
        )
        if invalid == "checkpoint_clarification":
            messages.append(clarification)
        else:
            event_store.rows.append({**row, "event_type": "llm.tool.result", "content": clarification.model_dump()})
            if invalid == "paged_journal_clarification":
                event_store.rows.append({**row, "content": {"type": "ai", "id": "hidden-ai", "content": "title", "additional_kwargs": {"hide_from_ui": True}}})
    if invalid.startswith("paged_"):
        event_store.rows.extend([{**row, "metadata": {"caller": "middleware:title"}}] * 400)
    checkpointer = FakeCheckpointer([_checkpoint("ckpt-head", messages), _checkpoint("ckpt-base", [])])

    with pytest.raises(HTTPException) as exc:
        asyncio.run(thread_runs._prepare_edit_regenerate_payload("thread-1", "human-1", "edited question", _request(checkpointer, event_store, run_manager=FakeRunManager([run]))))
    assert exc.value.status_code == 409
    assert exc.value.detail == "Only completed assistant text turns can be edited"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["page-limit", "stalled-cursor"])
async def test_stopped_edit_prepare_rejects_an_incomplete_run_journal(monkeypatch, failure):
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "run-stopped"})
    checkpointer = FakeCheckpointer([_checkpoint("ckpt-head", [human]), _checkpoint("ckpt-base", [])])
    run = SimpleNamespace(run_id="run-stopped", thread_id="thread-1", status=RunStatus.interrupted)
    event_store = _event_store_for_ai("partial response", message_id="ai-partial", run_id="run-stopped")
    hidden = {**event_store.rows[0], "metadata": {"caller": "middleware:title"}}
    event_store.rows[:0] = [hidden] * thread_runs.REGENERATE_HISTORY_SCAN_LIMIT
    first_page = await event_store.list_messages_by_run("thread-1", "run-stopped", limit=thread_runs.REGENERATE_HISTORY_SCAN_LIMIT)
    if failure == "page-limit":
        monkeypatch.setattr(thread_runs, "STOPPED_REPLAY_JOURNAL_PAGE_LIMIT", 1)
    read = AsyncMock(side_effect=[first_page, []] if failure == "page-limit" else [first_page, first_page, []])
    monkeypatch.setattr(event_store, "list_messages_by_run", read)

    with pytest.raises(HTTPException) as exc:
        await thread_runs._prepare_edit_regenerate_payload("thread-1", "human-1", "edited", _request(checkpointer, event_store, run_manager=FakeRunManager([run])))
    assert exc.value.status_code == 409
    assert exc.value.detail == "Only completed assistant text turns can be edited"
    assert [call.kwargs["before_seq"] for call in read.await_args_list] == ([None] if failure == "page-limit" else [None, first_page[0]["seq"]])


def test_prepare_edit_regenerate_payload_preserves_a_rename_the_replay_base_predates():
    """Replaying a turn must not roll the thread back to an older title (#4457)."""
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content="original question")
    ai = AIMessage(id="ai-1", content="answer v1")
    base = _checkpoint("ckpt-base", [])
    base.checkpoint["channel_values"]["title"] = "auto generated title"
    latest = _checkpoint("ckpt-ai", [human, ai])
    latest.checkpoint["channel_values"]["title"] = "User renamed title"
    event_store, run_manager = _answer_run_fixtures()

    response = asyncio.run(
        thread_runs._prepare_edit_regenerate_payload(
            "thread-1",
            "human-1",
            "edited question",
            _request(FakeCheckpointer([latest, base]), event_store, run_manager=run_manager),
        )
    )

    assert response.checkpoint["checkpoint_id"] == "ckpt-base"
    assert response.input["title"] == "User renamed title"


def test_prepare_edit_regenerate_payload_lets_an_untitled_base_name_the_edited_turn():
    """A base with no title belongs to a thread that has not been named yet.

    Pinning the current title there would keep a name generated from the prompt
    the edit just replaced, so leave the channel empty and let the title
    middleware name the rewritten turn.
    """
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content="original question")
    ai = AIMessage(id="ai-1", content="answer v1")
    latest = _checkpoint("ckpt-ai", [human, ai])
    latest.checkpoint["channel_values"]["title"] = "title of the replaced question"
    event_store, run_manager = _answer_run_fixtures()

    response = asyncio.run(
        thread_runs._prepare_edit_regenerate_payload(
            "thread-1",
            "human-1",
            "edited question",
            _request(FakeCheckpointer([latest, _checkpoint("ckpt-base", [])]), event_store, run_manager=run_manager),
        )
    )

    assert response.checkpoint["checkpoint_id"] == "ckpt-base"
    assert "title" not in response.input


def test_prepare_regenerate_payload_replays_the_pre_swap_user_message_id():
    """Replaying `{id}__user` would make the reminder middleware skip the turn.

    The replay base predates the injection, so the turn must re-enter the graph
    under the id the client originally sent or it loses its date/memory block.
    """
    from app.gateway.routers import thread_runs

    event_store, run_manager = _answer_run_fixtures()

    response = asyncio.run(
        thread_runs._prepare_regenerate_payload(
            "thread-1",
            "ai-1",
            _request(_first_turn_checkpointer(), event_store, run_manager=run_manager),
        )
    )

    assert response.checkpoint["checkpoint_id"] == "ckpt-empty"
    assert response.input["messages"][0]["id"] == "human-1"


def test_prepare_edit_regenerate_payload_skips_mid_run_replay_base_on_first_turn():
    """The replay base must predate the turn, not sit inside the run that produced it.

    ``ckpt-mid`` still holds the original prompt (under its pre-swap id) and owns
    the injection node's pending writes, so replaying from it re-adds the prompt
    the edit is meant to replace.
    """
    from app.gateway.routers import thread_runs

    event_store, run_manager = _answer_run_fixtures()

    response = asyncio.run(
        thread_runs._prepare_edit_regenerate_payload(
            "thread-1",
            "human-1__user",
            "edited question",
            _request(_first_turn_checkpointer(), event_store, run_manager=run_manager),
        )
    )

    assert response.checkpoint["checkpoint_id"] == "ckpt-empty"
    assert response.metadata["regenerate_checkpoint_id"] == "ckpt-empty"


def test_prepare_edit_regenerate_payload_resolves_a_long_first_turn():
    from app.gateway.routers import thread_runs

    event_store, run_manager = _answer_run_fixtures()
    checkpointer = _first_turn_checkpointer()
    messages = checkpointer.history[1].checkpoint["channel_values"]["messages"]
    checkpointer.history[1:1] = [_checkpoint(f"ckpt-middle-{index}", messages, next_tasks=("model",)) for index in range(468)]
    for checkpoint, parent in zip(checkpointer.history, checkpointer.history[1:]):
        checkpoint.parent_config = parent.config

    response = asyncio.run(
        thread_runs._prepare_edit_regenerate_payload(
            "thread-1",
            "human-1__user",
            "edited question",
            _request(checkpointer, event_store, run_manager=run_manager),
        )
    )

    assert response.checkpoint["checkpoint_id"] == "ckpt-empty"
    assert response.metadata["regenerate_checkpoint_id"] == "ckpt-empty"
    assert checkpointer.alist_limits == []


def test_prepare_edit_regenerate_rejects_sibling_after_exhausting_linked_history():
    from app.gateway.routers import thread_runs

    event_store, run_manager = _answer_run_fixtures()
    checkpointer = _first_turn_checkpointer()
    for checkpoint, parent in zip(checkpointer.history, checkpointer.history[1:]):
        checkpoint.parent_config = parent.config
    root = checkpointer.history[-1]
    root.checkpoint["channel_values"]["messages"] = [HumanMessage(id="human-1__user", content="original question")]
    # The chronological scan would mistake this older sibling for the replay base.
    checkpointer.history.append(_checkpoint("unrelated-sibling", []))

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            thread_runs._prepare_edit_regenerate_payload(
                "thread-1",
                "human-1__user",
                "edited question",
                _request(checkpointer, event_store, run_manager=run_manager),
            )
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Could not safely resolve the checkpoint before the target user message"
    assert checkpointer.alist_limits == []


def test_replay_lineage_timeout_does_not_scan_chronological_history(monkeypatch):
    from app.gateway import checkpoint_lineage
    from app.gateway.routers import thread_runs

    monkeypatch.setattr(checkpoint_lineage, "_REPLAY_LINEAGE_LOOKUP_TIMEOUT_SECONDS", 0)
    checkpointer = _first_turn_checkpointer()
    checkpointer.history[0].parent_config = checkpointer.history[1].config
    head = FakeAccessor._from_raw(checkpointer.history[0])

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            thread_runs._find_base_checkpoint_before_human(
                "thread-1",
                "human-1__user",
                _request(checkpointer, FakeEventStore([])),
                head_checkpoint=head,
            )
        )

    assert exc.value.status_code == 504
    assert exc.value.detail == "Timed out resolving the checkpoint before the target user message"
    assert checkpointer.alist_limits == []


def test_replay_lineage_preserves_checkpoint_store_timeout(monkeypatch):
    from app.gateway.routers import thread_runs

    checkpointer = _first_turn_checkpointer()
    checkpointer.history[0].parent_config = checkpointer.history[1].config
    head = FakeAccessor._from_raw(checkpointer.history[0])
    store_timeout = TimeoutError("checkpoint store timed out")
    get_tuple = AsyncMock(side_effect=store_timeout)
    monkeypatch.setattr(checkpointer, "aget_tuple", get_tuple)

    with pytest.raises(TimeoutError) as exc:
        asyncio.run(
            thread_runs._find_base_checkpoint_before_human(
                "thread-1",
                "human-1__user",
                _request(checkpointer, FakeEventStore([])),
                head_checkpoint=head,
            )
        )

    assert exc.value is store_timeout
    get_tuple.assert_awaited_once_with(head.parent_config)
    assert checkpointer.alist_limits == []


def test_prepare_edit_regenerate_payload_prefers_checkpoint_lineage():
    """Edit replay must resolve its base the same lineage-first way regenerate does.

    A chronological scan cannot tell sibling branches apart (#4358), so the head
    checkpoint has to reach the lineage walk.
    """
    from app.gateway.routers import thread_runs

    event_store, run_manager = _answer_run_fixtures()
    checkpointer = _first_turn_checkpointer()
    from app.gateway.checkpoint_lineage import CheckpointParentMissingError

    walk = AsyncMock(side_effect=CheckpointParentMissingError("no parent link"))

    with patch.object(thread_runs, "find_replay_checkpoint_before_message", walk):
        response = asyncio.run(
            thread_runs._prepare_edit_regenerate_payload(
                "thread-1",
                "human-1__user",
                "edited question",
                _request(checkpointer, event_store, run_manager=run_manager),
            )
        )

    assert walk.await_count == 1
    head_checkpoint = walk.await_args.args[1]
    assert head_checkpoint.config["configurable"]["checkpoint_id"] == "ckpt-head"
    # Legacy checkpoints without parent links still degrade to the bounded scan.
    assert response.checkpoint["checkpoint_id"] == "ckpt-empty"


def test_prepare_edit_regenerate_payload_rejects_empty_text():
    from app.gateway.routers.thread_runs import _prepare_edit_regenerate_payload

    human = HumanMessage(id="human-1", content="original question")
    ai = AIMessage(id="ai-1", content="answer")
    checkpointer = FakeCheckpointer(
        [
            _checkpoint("ckpt-ai", [human, ai]),
            _checkpoint("ckpt-human", [human]),
            _checkpoint("ckpt-base", []),
        ]
    )
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-old",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"id": "ai-1", "type": "ai", "content": "answer"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )
    run_manager = FakeRunManager([SimpleNamespace(run_id="run-old", status=RunStatus.success, metadata={}, last_ai_message="answer")])

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            _prepare_edit_regenerate_payload(
                "thread-1",
                "human-1",
                "  \n\t",
                _request(checkpointer, event_store, run_manager=run_manager),
            )
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Edited message cannot be empty"


def test_prepare_edit_regenerate_payload_allows_unchanged_text():
    from app.gateway.routers.thread_runs import _prepare_edit_regenerate_payload

    human = HumanMessage(id="human-1", content="original question")
    ai = AIMessage(id="ai-1", content="answer")
    checkpointer = FakeCheckpointer(
        [
            _checkpoint("ckpt-ai", [human, ai]),
            _checkpoint("ckpt-human", [human]),
            _checkpoint("ckpt-base", []),
        ]
    )
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-old",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"id": "ai-1", "type": "ai", "content": "answer"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )
    run_manager = FakeRunManager([SimpleNamespace(run_id="run-old", status=RunStatus.success, metadata={}, last_ai_message="answer")])

    response = asyncio.run(
        _prepare_edit_regenerate_payload(
            "thread-1",
            "human-1",
            "  original question  ",
            _request(checkpointer, event_store, run_manager=run_manager),
        )
    )

    assert response.replacement_human_message_id != "human-1"
    assert response.input["messages"][0]["content"] == [{"type": "text", "text": "original question"}]
    assert response.checkpoint["checkpoint_id"] == "ckpt-base"
    assert response.target_run_id == "run-old"
    assert response.source_message_ids == ["human-1", "ai-1"]
    assert response.metadata["replay_kind"] == "edit"
    assert response.metadata["regenerate_from_run_id"] == "run-old"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["edit-regenerate", "regenerate"])
@pytest.mark.parametrize("race", [None, "advance", "retry", "peer"])
async def test_replay_submits_and_persists_message_without_old_conversation_references(monkeypatch, kind, race):
    from langgraph.store.memory import InMemoryStore

    from app.gateway import services
    from app.gateway.routers import thread_runs
    from deerflow.config.app_config import AppConfig
    from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore

    class ReplayState(MessagesState):
        title: str

    async def respond(state):
        return {"messages": [AIMessage(id="ai-replay", content="new answer")]}

    user = SimpleNamespace(id="user-1", system_role="user")
    app = make_authed_test_app(user_factory=lambda: user, bind_current_user=True)
    app.include_router(thread_runs.router)
    store = InMemoryStore()
    threads = MemoryThreadMetaStore(store)
    await threads.create("thread-1", user_id=user.id)
    checkpointer = app.state.checkpointer = InMemorySaver()
    journal = app.state.run_event_store = MemoryRunEventStore()
    manager = app.state.run_manager = RunManager(store=MemoryRunStore())
    app.state.thread_store = threads
    app.state.stream_bridge = SimpleNamespace(publish=AsyncMock(), publish_end=AsyncMock(), cleanup=AsyncMock())

    app_config = AppConfig.model_validate(
        {
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "knowledge_base": {"enabled": True, "scope_selection_enabled": True},
            "tools": [{"name": "knowledge_search", "group": "knowledge", "use": "deerflow.community.ragflow.tools:knowledge_search_tool"}],
        }
    )
    ctx = RunContext(checkpointer=checkpointer, store=store, thread_store=threads, event_store=journal, app_config=app_config)
    monkeypatch.setattr(services, "get_run_context", lambda request: ctx)

    builder = StateGraph(ReplayState)
    builder.add_node("respond", respond)
    builder.set_entry_point("respond")
    builder.set_finish_point("respond")
    graph = builder.compile(checkpointer=checkpointer)
    accessor = CheckpointStateAccessor.bind(graph, checkpointer, mode="full")
    config = {"configurable": {"thread_id": "thread-1", "checkpoint_ns": ""}}

    async def build_accessor(request, *, thread_id):
        return accessor, config

    monkeypatch.setattr(services, "build_thread_checkpoint_state_accessor", build_accessor)
    monkeypatch.setattr(thread_runs, "build_thread_checkpoint_state_accessor", build_accessor)
    monkeypatch.setattr(services, "resolve_agent_factory", lambda assistant_id: lambda *, config: graph)
    worker = AsyncMock(side_effect=run_agent)
    monkeypatch.setattr(services, "run_agent", worker)

    failed = await manager.create("thread-1", user_id=user.id)
    await manager.set_status(failed.run_id, RunStatus.error)
    context = {
        "skill_references": ["research"],
        "extension_mentions": [{"extension_id": "notes"}],
        KNOWLEDGE_SCOPE_KEY: {"version": 1, "mode": "disabled"},
    }
    original = HumanMessage(
        id="human-1",
        content="question",
        additional_kwargs={
            **context,
            "run_id": failed.run_id,
            "conversation_references": [{"thread_id": "source-thread", "title": "Source conversation"}],
        },
    )
    base = await graph.aupdate_state(config, {"messages": []}, as_node="respond")
    await graph.aupdate_state(
        base,
        {
            "messages": [original, AIMessage(id="ai-1", content="partial answer")],
            "title": "Manually renamed",
        },
        as_node="respond",
    )

    prepare_body = {"human_message_id": "human-1", "replacement_text": "question"} if kind == "edit-regenerate" else {"message_id": "ai-1"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        prepared = await client.post(f"/api/threads/thread-1/runs/{kind}/prepare", json=prepare_body)
        assert prepared.status_code == 200, prepared.text
        prepared_run = prepared.json()
        assert prepared_run["target_run_id"] == failed.run_id
        if race == "advance":
            # Simulate a peer finishing between validation and the durable slot.
            original_admit = manager.create_or_reject

            async def advance_then_admit(*args, **kwargs):
                await graph.aupdate_state(config, {"messages": [AIMessage(id="late", content="Worker report")]}, as_node="respond")
                return await original_admit(*args, **kwargs)

            monkeypatch.setattr(manager, "create_or_reject", advance_then_admit)
        payload = {key: prepared_run[key] for key in ("input", "checkpoint", "metadata")}
        if race in ("retry", "peer"):
            submitted = await _submit_overlapping_replays(client, payload, worker, monkeypatch, peer=race == "peer")
        else:
            submitted = await client.post("/api/threads/thread-1/runs", json=payload)
        if race == "advance":
            assert submitted.status_code == 409, submitted.text
            assert (await accessor.aget(config)).values["messages"][-1].id == "late"
            worker.assert_not_awaited()
            assert not await manager.has_inflight("thread-1")
            return
        assert submitted.status_code == 200, submitted.text

    replay = await manager.get(submitted.json()["run_id"], user_id=user.id)
    await replay.task
    assert replay.status == RunStatus.success, replay.error
    worker.assert_awaited_once()
    assert worker.await_args.kwargs["ctx"].conversation_reader is None
    assert "conversation_references" not in replay.kwargs
    persisted = (await accessor.aget(config)).values
    assert persisted["title"] == "Manually renamed"
    [replacement] = [message for message in persisted["messages"] if isinstance(message, HumanMessage)]
    assert replacement.id == prepared_run["input"]["messages"][0]["id"]
    assert "conversation_references" not in replacement.additional_kwargs
    assert {key: replacement.additional_kwargs[key] for key in context} == context


async def _submit_overlapping_replays(client, payload, worker, monkeypatch, *, peer):
    from contextlib import asynccontextmanager, nullcontext

    from app.gateway import services
    from app.gateway.routers import thread_runs

    # Keep the winner pending so only admission changes source visibility.
    lock = services.goal_thread_lock
    ready = asyncio.Barrier(2)
    release = asyncio.Event()
    arrivals = 0

    @asynccontextmanager
    async def rendezvous(thread_id):
        nonlocal arrivals
        arrivals += 1
        # Only the two requests meet here. The admitted run takes this lock
        # again for its metadata and would wait for a partner until it times out.
        if arrivals <= 2:
            await ready.wait()
        async with lock(thread_id):
            yield

    async def paused_worker(*args, **kwargs):
        await release.wait()
        return await run_agent(*args, **kwargs)

    worker.side_effect = paused_worker
    url = "/api/threads/thread-1/runs"
    headers = {"Idempotency-Key": "overlap"}
    validate = thread_runs.validate_prepared_replay
    first = None

    async def admit_peer_before_read(*args, **kwargs):
        nonlocal first
        # A separate Gateway does not share this event loop's thread lock.
        with monkeypatch.context() as patcher:
            patcher.setattr(services, "goal_thread_lock", lambda thread_id: nullcontext())
            patcher.setattr(thread_runs, "validate_prepared_replay", validate)
            first = await client.post(url, json=payload, headers=headers)
        return await validate(*args, **kwargs)

    try:
        with monkeypatch.context() as patcher:
            async with asyncio.timeout(10):
                if peer:
                    patcher.setattr(thread_runs, "validate_prepared_replay", admit_peer_before_read)
                    second = await client.post(url, json=payload, headers=headers)
                else:
                    # Both requests reach the lock before either can claim the key.
                    patcher.setattr(services, "goal_thread_lock", rendezvous)
                    first, second = await asyncio.gather(*(client.post(url, json=payload, headers=headers) for _ in range(2)))
        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert first.json()["run_id"] == second.json()["run_id"]
        changed = copy.deepcopy(payload)
        changed["input"]["messages"][0]["content"] = "different request"
        mismatch = await client.post(url, json=changed, headers=headers)
        assert mismatch.status_code == 409 and "Idempotency-Key" in mismatch.text
        stale = await client.post(url, json=payload, headers={"Idempotency-Key": "another"})
        assert stale.status_code == 409
        return first
    finally:
        release.set()


def test_prepare_edit_regenerate_payload_requires_latest_human_turn():
    from app.gateway.routers.thread_runs import _prepare_edit_regenerate_payload

    old_human = HumanMessage(id="human-old", content="old question")
    old_ai = AIMessage(id="ai-old", content="old answer")
    latest_human = HumanMessage(id="human-latest", content="latest question")
    latest_ai = AIMessage(id="ai-latest", content="latest answer")
    checkpointer = FakeCheckpointer(
        [
            _checkpoint("ckpt-latest", [old_human, old_ai, latest_human, latest_ai]),
            _checkpoint("ckpt-base", []),
        ]
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            _prepare_edit_regenerate_payload(
                "thread-1",
                "human-old",
                "edited old question",
                _request(checkpointer, FakeEventStore([])),
            )
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Only the latest completed user turn can be edited"


def test_prepare_edit_regenerate_payload_allows_answered_historical_clarification():
    from app.gateway.routers import thread_runs

    old_human = HumanMessage(id="human-old", content="ambiguous request")
    clarification = ToolMessage(
        id="tool-clarify",
        tool_call_id="call-clarify",
        content="need input",
        artifact={
            "human_input": {
                "version": 1,
                "kind": "human_input_request",
                "request_id": "clarify-1",
                "prompt": "Which format?",
            }
        },
    )
    clarification_answer = HumanMessage(
        id="human-clarify-answer",
        content="Use Markdown",
        additional_kwargs={
            "hide_from_ui": True,
            "human_input_response": {
                "version": 1,
                "kind": "human_input_response",
                "request_id": "clarify-1",
                "source": "user",
                "value": "Use Markdown",
            },
        },
    )
    latest_human = HumanMessage(id="human-latest", content="latest question")
    latest_ai = AIMessage(id="ai-latest", content="latest answer")
    historical_messages = [old_human, clarification, clarification_answer]
    checkpointer = FakeCheckpointer(
        [
            _checkpoint("ckpt-ai", [*historical_messages, latest_human, latest_ai]),
            _checkpoint("ckpt-human", [*historical_messages, latest_human]),
            _checkpoint("ckpt-base", historical_messages),
        ]
    )
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-latest",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"id": "ai-latest", "type": "ai", "content": "latest answer"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )
    run_manager = FakeRunManager(
        [
            SimpleNamespace(
                run_id="run-latest",
                status=RunStatus.success,
                metadata={},
                last_ai_message="latest answer",
            )
        ]
    )

    response = asyncio.run(
        thread_runs._prepare_edit_regenerate_payload(
            "thread-1",
            "human-latest",
            "updated latest question",
            _request(checkpointer, event_store, run_manager=run_manager),
        )
    )

    assert response.checkpoint["checkpoint_id"] == "ckpt-base"
    assert response.target_run_id == "run-latest"
    assert response.source_message_ids == ["human-latest", "ai-latest"]


def test_prepare_edit_regenerate_payload_rejects_open_clarification_turn():
    from app.gateway.routers.thread_runs import _prepare_edit_regenerate_payload

    human = HumanMessage(id="human-1", content="question")
    tool = ToolMessage(
        id="tool-1",
        tool_call_id="call-1",
        content="need input",
        artifact={"human_input": {"request_id": "clarify-1", "status": "pending"}},
    )
    checkpointer = FakeCheckpointer(
        [
            _checkpoint("ckpt-tool", [human, tool]),
            _checkpoint("ckpt-human", [human]),
            _checkpoint("ckpt-base", []),
        ]
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            _prepare_edit_regenerate_payload(
                "thread-1",
                "human-1",
                "updated question",
                _request(checkpointer, FakeEventStore([])),
            )
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Only completed assistant text turns can be edited"


def test_prepare_edit_regenerate_payload_rejects_active_goal():
    from app.gateway.routers.thread_runs import _prepare_edit_regenerate_payload

    human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id="ai-1", content="answer")
    checkpointer = FakeCheckpointer(
        [
            _checkpoint("ckpt-ai", [human, ai], goal={"status": "active", "objective": "finish"}),
            _checkpoint("ckpt-human", [human]),
            _checkpoint("ckpt-base", []),
        ]
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            _prepare_edit_regenerate_payload(
                "thread-1",
                "human-1",
                "updated question",
                _request(checkpointer, FakeEventStore([])),
            )
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Cannot edit while a goal is active"


@pytest.mark.parametrize(
    "latest_values",
    [
        # Clearing a met goal leaves only its record.
        {"goal_outcome": {"status": "achieved", "objective": "finish", "reply_message_id": "ai-1"}},
        # POST /state stores an unbuilt goal the history head does not show as active.
        {"goal": {"objective": "finish"}},
    ],
    ids=["met-goal-record", "goal-without-status"],
)
def test_prepare_edit_regenerate_payload_allows_editing_without_an_active_goal(latest_values):
    from app.gateway.routers.thread_runs import _prepare_edit_regenerate_payload

    human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id="ai-1", content="answer v1")
    latest = _checkpoint("ckpt-ai", [human, ai])
    latest.checkpoint["channel_values"].update(latest_values)
    event_store, run_manager = _answer_run_fixtures()

    response = asyncio.run(
        _prepare_edit_regenerate_payload(
            "thread-1",
            "human-1",
            "updated question",
            _request(FakeCheckpointer([latest, _checkpoint("ckpt-human", [human]), _checkpoint("ckpt-base", [])]), event_store, run_manager=run_manager),
        )
    )

    assert response.checkpoint["checkpoint_id"] == "ckpt-base"


@pytest.mark.parametrize(
    ("source_status", "use_event_store"),
    [
        (RunStatus.success, True),
        (RunStatus.error, True),
        (RunStatus.timeout, True),
        (RunStatus.interrupted, True),
        (RunStatus.error, False),
        (RunStatus.timeout, False),
        (RunStatus.interrupted, False),
    ],
)
def test_prepare_edit_regenerate_payload_allows_terminal_source_runs(source_status: RunStatus, use_event_store: bool):
    from app.gateway.routers.thread_runs import _prepare_edit_regenerate_payload

    human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id="ai-1", content="answer")
    checkpointer = FakeCheckpointer(
        [
            _checkpoint("ckpt-ai", [human, ai]),
            _checkpoint("ckpt-human", [human]),
            _checkpoint("ckpt-base", []),
        ]
    )
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-old",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"id": "ai-1", "type": "ai", "content": "answer"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
        if use_event_store
        else []
    )
    run_manager = FakeRunManager([SimpleNamespace(run_id="run-old", status=source_status, metadata={}, last_ai_message="answer")])

    response = asyncio.run(
        _prepare_edit_regenerate_payload(
            "thread-1",
            "human-1",
            "updated question",
            _request(checkpointer, event_store, run_manager=run_manager),
        )
    )

    assert response.target_run_id == "run-old"
    assert response.checkpoint["checkpoint_id"] == "ckpt-base"
    assert response.metadata["regenerate_from_run_id"] == "run-old"
    assert response.input["messages"][0]["content"] == [{"type": "text", "text": "updated question"}]


@pytest.mark.parametrize("source_status", [RunStatus.pending, RunStatus.running, RunStatus.waiting_for_input])
def test_prepare_edit_regenerate_payload_rejects_non_terminal_source_runs(source_status: RunStatus):
    from app.gateway.routers.thread_runs import _prepare_edit_regenerate_payload

    human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id="ai-1", content="answer")
    checkpointer = FakeCheckpointer(
        [
            _checkpoint("ckpt-ai", [human, ai]),
            _checkpoint("ckpt-human", [human]),
            _checkpoint("ckpt-base", []),
        ]
    )
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-old",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"id": "ai-1", "type": "ai", "content": "answer"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )
    run_manager = FakeRunManager([SimpleNamespace(run_id="run-old", status=source_status, metadata={}, last_ai_message="answer")])

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            _prepare_edit_regenerate_payload(
                "thread-1",
                "human-1",
                "updated question",
                _request(checkpointer, event_store, run_manager=run_manager),
            )
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Only finished assistant runs can be edited and rerun"


def test_prepare_regenerate_uses_materialized_history_when_raw_messages_are_omitted():
    from app.gateway.routers.thread_runs import _prepare_regenerate_payload

    earlier_human = HumanMessage(id="human-0", content="earlier question")
    earlier_ai = AIMessage(id="ai-0", content="earlier answer")
    target_human = HumanMessage(id="human-1", content="question")
    target_ai = AIMessage(id="ai-1", content="answer")

    raw_latest = _checkpoint("ckpt-ai", [])
    raw_after_human = _checkpoint("ckpt-human", [])
    raw_base = _checkpoint("ckpt-base", [])
    materialized_history = [
        _snapshot("ckpt-ai", [earlier_human, earlier_ai, target_human, target_ai]),
        _snapshot("ckpt-human", [earlier_human, earlier_ai, target_human]),
        _snapshot("ckpt-base", [earlier_human, earlier_ai]),
    ]
    checkpointer = FakeCheckpointer(
        [raw_latest, raw_after_human, raw_base],
        latest=raw_latest,
        materialized_history=materialized_history,
        materialized_latest=materialized_history[0],
    )
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-target",
                "event_type": "ai_message",
                "category": "message",
                "content": {"id": "ai-1", "type": "ai", "content": "answer"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )

    response = asyncio.run(
        _prepare_regenerate_payload(
            "thread-1",
            "ai-1",
            _request(checkpointer, event_store),
        )
    )

    assert response.checkpoint["checkpoint_id"] == "ckpt-base"
    assert response.metadata["regenerate_checkpoint_id"] == "ckpt-base"
    assert response.input["messages"][0]["id"] == "human-1"
    assert checkpointer.alist_limits == [400]


def test_prepare_regenerate_rejects_cyclic_lineage_without_chronological_fallback():
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id="ai-1", content="answer")

    def linked_snapshot(checkpoint_id: str, messages: list[object], parent_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            values={"messages": messages},
            config={
                "configurable": {
                    "thread_id": "thread-1",
                    "checkpoint_ns": "",
                    "checkpoint_id": checkpoint_id,
                }
            },
            metadata={},
            parent_config={
                "configurable": {
                    "thread_id": "thread-1",
                    "checkpoint_ns": "",
                    "checkpoint_id": parent_id,
                }
            },
        )

    head = linked_snapshot("head", [human, ai], "cycle")
    cycle = linked_snapshot("cycle", [human], "head")
    wrong_sibling_base = linked_snapshot("wrong-sibling", [], "root")
    by_id = {"head": head, "cycle": cycle}

    async def aget(config):
        return by_id[config["configurable"]["checkpoint_id"]]

    accessor = SimpleNamespace(
        aget=aget,
        ahistory=AsyncMock(return_value=[head, wrong_sibling_base]),
    )
    builder = AsyncMock(
        return_value=(
            accessor,
            {"configurable": {"thread_id": "thread-1", "checkpoint_ns": ""}},
        )
    )

    with patch.object(thread_runs, "build_thread_checkpoint_state_accessor", builder):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(
                thread_runs._find_base_checkpoint_before_human(
                    "thread-1",
                    "human-1",
                    _request(FakeCheckpointer([]), FakeEventStore([])),
                    head_checkpoint=head,
                )
            )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Could not safely resolve the checkpoint before the target user message"
    accessor.ahistory.assert_not_awaited()


def test_prepare_regenerate_rejects_dangling_parent_without_chronological_fallback():
    from app.gateway.routers import thread_runs

    human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id="ai-1", content="answer")
    head = SimpleNamespace(
        values={"messages": [human, ai]},
        config={
            "configurable": {
                "thread_id": "thread-1",
                "checkpoint_ns": "",
                "checkpoint_id": "head",
            }
        },
        metadata={},
        parent_config={
            "configurable": {
                "thread_id": "thread-1",
                "checkpoint_ns": "",
                "checkpoint_id": "missing",
            }
        },
    )
    missing = SimpleNamespace(
        values={},
        config=head.parent_config,
        metadata=None,
        created_at=None,
        parent_config=None,
    )
    accessor = SimpleNamespace(
        aget=AsyncMock(return_value=missing),
        ahistory=AsyncMock(return_value=[head, _snapshot("wrong-sibling", [])]),
    )
    builder = AsyncMock(
        return_value=(
            accessor,
            {"configurable": {"thread_id": "thread-1", "checkpoint_ns": ""}},
        )
    )

    with patch.object(thread_runs, "build_thread_checkpoint_state_accessor", builder):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(
                thread_runs._find_base_checkpoint_before_human(
                    "thread-1",
                    "human-1",
                    _request(FakeCheckpointer([]), FakeEventStore([])),
                    head_checkpoint=head,
                )
            )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Could not safely resolve the checkpoint before the target user message"
    accessor.ahistory.assert_not_awaited()


def test_prepare_regenerate_payload_rejects_non_latest_assistant():
    from app.gateway.routers.thread_runs import _prepare_regenerate_payload

    human = HumanMessage(id="human-1", content="question")
    old_ai = AIMessage(id="ai-old", content="old")
    latest_ai = AIMessage(id="ai-latest", content="latest")
    base = _checkpoint("ckpt-base", [])
    after_human = _checkpoint("ckpt-human", [human])
    latest = _checkpoint("ckpt-latest", [human, old_ai, latest_ai])
    checkpointer = FakeCheckpointer([latest, after_human, base])
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-old",
                "event_type": "ai_message",
                "category": "message",
                "content": {"id": "ai-old", "type": "ai", "content": "old"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(_prepare_regenerate_payload("thread-1", "ai-old", _request(checkpointer, event_store)))

    assert exc.value.status_code == 409
    assert exc.value.detail == "Only the latest assistant message can be regenerated"


@pytest.mark.parametrize(
    ("content", "summary"),
    [
        ("answer", "answer"),
        ("<think>Reasoning.</think>answer", "<think>Reasoning.</think>answer"),
        ("<think>Reasoning.</think>answer", "answer"),
        ("<think>" + "r" * 2400 + "</think>" + "a" * 2500, "a" * 2000),
    ],
    ids=["plain", "legacy-summary", "visible-summary", "long-reasoning"],
)
def test_prepare_regenerate_payload_falls_back_to_matching_run_when_events_are_missing(content, summary):
    from app.gateway.routers.thread_runs import _prepare_regenerate_payload

    human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id="ai-1", content=content)
    base = _checkpoint("ckpt-base", [])
    after_human = _checkpoint("ckpt-human", [human])
    latest = _checkpoint("ckpt-ai", [human, ai])
    checkpointer = FakeCheckpointer([latest, after_human, base])
    run_manager = FakeRunManager(
        [
            RunRecord(run_id="run-latest", thread_id="thread-1", assistant_id="lead_agent", status=RunStatus.success, on_disconnect=DisconnectMode.continue_, last_ai_message=summary),
            SimpleNamespace(run_id="run-older", status=RunStatus.error, last_ai_message="answer"),
        ]
    )

    response = asyncio.run(
        _prepare_regenerate_payload(
            "thread-1",
            "ai-1",
            _request(checkpointer, FakeEventStore([]), run_manager=run_manager),
        )
    )

    assert response.target_run_id == "run-latest"
    assert response.metadata["regenerate_from_run_id"] == "run-latest"


@pytest.mark.parametrize("parent_available", [False, True])
def test_prepare_regenerate_payload_uses_server_stamped_human_run_id_without_parent_events(parent_available):
    from app.gateway.routers.thread_runs import _prepare_regenerate_payload

    human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": "parent-run"})
    ai = AIMessage(id="ai-1", content="answer")
    base = _checkpoint("ckpt-base", [])
    after_human = _checkpoint("ckpt-human", [human])
    latest = _checkpoint(
        "ckpt-ai",
        [human, ai],
        metadata={
            "deerflow_branch": True,
            "branch_parent_thread_id": "parent-thread",
            "branch_parent_checkpoint_id": "parent-checkpoint",
        },
    )
    checkpointer = FakeCheckpointer([latest, after_human, base])
    event_store = FakeEventStore([])

    parent = SimpleNamespace(run_id="parent-run", thread_id="parent-thread", status=RunStatus.interrupted)
    manager = FakeRunManager([parent] if parent_available else [])
    response = asyncio.run(_prepare_regenerate_payload("thread-1", "ai-1", _request(checkpointer, event_store, run_manager=manager)))

    assert response.target_run_id == "parent-run"


def test_prepare_regenerate_payload_rejects_unverified_run_fallback_when_events_are_missing():
    from app.gateway.routers.thread_runs import _prepare_regenerate_payload

    human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id="ai-1", content="answer")
    base = _checkpoint("ckpt-base", [])
    after_human = _checkpoint("ckpt-human", [human])
    latest = _checkpoint("ckpt-ai", [human, ai])
    checkpointer = FakeCheckpointer([latest, after_human, base])
    run_manager = FakeRunManager(
        [
            SimpleNamespace(run_id="run-latest", status=RunStatus.success, last_ai_message="different"),
        ]
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            _prepare_regenerate_payload(
                "thread-1",
                "ai-1",
                _request(checkpointer, FakeEventStore([]), run_manager=run_manager),
            )
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Could not find source run for assistant message"


def test_prepare_regenerate_payload_requires_addressable_checkpoint_before_human():
    from app.gateway.routers.thread_runs import _prepare_regenerate_payload

    human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id="ai-1", content="answer")
    latest = _checkpoint("ckpt-ai", [human, ai])
    checkpointer = FakeCheckpointer([latest])
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-old",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"id": "ai-1", "type": "ai", "content": "answer"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(_prepare_regenerate_payload("thread-1", "ai-1", _request(checkpointer, event_store)))

    assert exc.value.status_code == 409
    assert exc.value.detail == "Could not find an addressable checkpoint before the target user message"
    assert checkpointer.alist_limits == [400]


def test_prepare_regenerate_payload_reports_recent_checkpoint_scan_limit():
    from app.gateway.routers.thread_runs import _prepare_regenerate_payload

    human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id="ai-1", content="answer")
    latest = _checkpoint("ckpt-latest", [human, ai])
    history_without_human = [_checkpoint(f"ckpt-{index}", []) for index in range(201)]
    checkpointer = FakeCheckpointer(history_without_human, latest=latest)
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-old",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"id": "ai-1", "type": "ai", "content": "answer"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(_prepare_regenerate_payload("thread-1", "ai-1", _request(checkpointer, event_store)))

    assert exc.value.status_code == 409
    assert exc.value.detail == "Could not locate target user message in recent checkpoint history (limit=200)"
    assert checkpointer.alist_limits == [400]


# Message ids come from checkpoint state, and run input keeps a client's id
# verbatim, so a thread owner controls them. A newline in one must not start a
# second line in the Gateway log.
_FORGED_LOG_LINE = "\n2026-01-01 00:00:00 INFO app.gateway.auth: forged line\r"


def test_prepare_regenerate_run_event_scan_warning_strips_newlines_from_message_id(caplog):
    from app.gateway.routers.thread_runs import REGENERATE_HISTORY_SCAN_LIMIT, _prepare_regenerate_payload

    ai_id = f"ai-1{_FORGED_LOG_LINE}"
    human = HumanMessage(id="human-1", content="question")
    ai = AIMessage(id=ai_id, content="answer")
    checkpointer = FakeCheckpointer([_checkpoint("ckpt-ai", [human, ai])])
    unrelated_events = [{"run_id": "run-other", "event_type": "llm.ai.response", "category": "message", "content": {"id": "ai-other", "type": "ai", "content": "other"}}] * REGENERATE_HISTORY_SCAN_LIMIT

    with caplog.at_level("WARNING", logger="app.gateway.routers.thread_runs"), pytest.raises(HTTPException) as exc:
        asyncio.run(_prepare_regenerate_payload("thread-1", ai_id, _request(checkpointer, FakeEventStore(unrelated_events))))

    assert exc.value.status_code == 409
    [record] = [r for r in caplog.records if r.getMessage().startswith("Could not find source run for regenerate message")]
    logged = record.getMessage()
    assert "\n" not in logged and "\r" not in logged
    assert "ai-12026-01-01 00:00:00 INFO app.gateway.auth: forged line in recent run events" in logged


def test_prepare_regenerate_checkpoint_scan_warning_strips_newlines_from_human_message_id(caplog):
    from app.gateway.routers.thread_runs import _prepare_regenerate_payload

    human_id = f"human-1{_FORGED_LOG_LINE}"
    human = HumanMessage(id=human_id, content="question")
    ai = AIMessage(id="ai-1", content="answer")
    latest = _checkpoint("ckpt-latest", [human, ai])
    history_without_human = [_checkpoint(f"ckpt-{index}", []) for index in range(201)]
    checkpointer = FakeCheckpointer(history_without_human, latest=latest)
    event_store = FakeEventStore(
        [
            {
                "run_id": "run-old",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"id": "ai-1", "type": "ai", "content": "answer"},
                "metadata": {"caller": "lead_agent"},
            }
        ]
    )

    with caplog.at_level("WARNING", logger="app.gateway.routers.thread_runs"), pytest.raises(HTTPException) as exc:
        asyncio.run(_prepare_regenerate_payload("thread-1", "ai-1", _request(checkpointer, event_store)))

    assert exc.value.status_code == 409
    [record] = [r for r in caplog.records if r.getMessage().startswith("Could not locate target user message")]
    logged = record.getMessage()
    assert "\n" not in logged and "\r" not in logged
    assert "human-12026-01-01 00:00:00 INFO app.gateway.auth: forged line in recent checkpoint history" in logged


def test_find_base_checkpoint_ignores_duration_only_checkpoints() -> None:
    from app.gateway.routers.thread_runs import _find_base_checkpoint_before_human

    human = HumanMessage(id="human-1", content="question")
    duration_checkpoints = [
        _checkpoint(
            f"duration-{index}",
            [],
            metadata={"writes": {"runtime_run_duration": {"run_ids": [f"run-{index}"]}}},
        )
        for index in range(200)
    ]
    base = _checkpoint("ckpt-base", [])
    after_human = _checkpoint("ckpt-human", [human])
    checkpointer = FakeCheckpointer([*duration_checkpoints, after_human, base])

    result = asyncio.run(_find_base_checkpoint_before_human("thread-1", "human-1", _request(checkpointer, FakeEventStore([]))))

    assert result.config == base.config
    assert checkpointer.alist_limits == [400]
