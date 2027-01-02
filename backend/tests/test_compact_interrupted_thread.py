"""Manual compaction must refuse a thread paused at a static breakpoint.

A thread interrupted via ``interrupt_before=["tools"]`` still owns a pending
tool task: the Send for the tools node sits in the checkpoint's
``__pregel_tasks`` channel. Manual compaction writes the new checkpoint head
through the state-mutation graph, which schedules no tasks and does not carry
that pending Send across — a resumed run then finishes ``success`` without
ever executing the tool or producing an answer. Until compaction can preserve
the pending position, ``POST /api/threads/{id}/compact`` must fail closed
with 409 instead of silently dropping the pending execution.

The graph, checkpointer, static-interrupt mechanism, compaction route and
state accessor are all real; only the external model service is faked.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from _router_auth_helpers import make_authed_test_app
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import tool
from langgraph._internal._constants import NULL_TASK_ID
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command, interrupt

from app.gateway.auth.models import User
from app.gateway.routers import threads
from deerflow.agents.thread_state import get_thread_state_schema
from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
from deerflow.runtime import RunManager, context_compaction
from deerflow.runtime.checkpoint_mode import inject_checkpoint_mode
from deerflow.runtime.checkpoint_state import CheckpointStateAccessor, build_state_mutation_graph

THREAD_ID = "thread-compact-interrupted"
TOOL_CALL_ID = "call_probe_1"
FINAL_ANSWER = "probe observed"


class _ScriptedToolModel(FakeMessagesListChatModel):
    """State-aware fake lead model: plain answer on turn 1, one tool call on
    turn 2, final answer once a ToolMessage exists."""

    invocations: int = 0

    def bind_tools(self, tools: Any, *, tool_choice: Any = None, **kwargs: Any) -> Runnable:
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.invocations += 1
        if any(isinstance(m, ToolMessage) for m in messages):
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=FINAL_ANSWER, id="a-final"))])
        if sum(1 for m in messages if isinstance(m, HumanMessage)) >= 2:
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="",
                            id="a-call",
                            tool_calls=[{"name": "probe_tool", "args": {"query": "probe-v1"}, "id": TOOL_CALL_ID, "type": "tool_call"}],
                        )
                    )
                ]
            )
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="turn one answer", id="a1"))])


def _build_agent_graph(mode: str, checkpointer: Any, tool_calls: list[str]):
    @tool
    def probe_tool(query: str) -> str:
        """Record the invocation and return a fixed result."""
        tool_calls.append(query)
        return f"probe result: {query}"

    return create_agent(
        model=_ScriptedToolModel(responses=[]),
        tools=[probe_tool],
        state_schema=get_thread_state_schema(mode),
        checkpointer=checkpointer,
    )


@pytest.fixture
def _summarization_app_config():
    set_app_config(
        AppConfig.model_validate(
            {
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "summarization": {"enabled": True},
            }
        )
    )
    yield
    reset_app_config()


@pytest.fixture
def _fake_summary_model(monkeypatch: pytest.MonkeyPatch):
    def fake_create_chat_model(*args: Any, **kwargs: Any) -> FakeMessagesListChatModel:
        return FakeMessagesListChatModel(responses=[AIMessage(content="Summary of prior turns.")])

    monkeypatch.setattr("deerflow.agents.middlewares.summarization_middleware.create_chat_model", fake_create_chat_model)


def _make_compact_app(mode: str, checkpointer: Any) -> Any:
    user = User(email="compact-guard@example.com", password_hash="x", system_role="user", id="3f1c2a10-7b8e-4d2a-9c1f-5e6a7b8c9d0e")
    app = make_authed_test_app(user_factory=lambda: user, bind_current_user=True)
    app.state.store = InMemoryStore()
    app.state.checkpointer = checkpointer
    app.state.checkpoint_channel_mode = mode
    app.state.run_manager = RunManager()
    app.include_router(threads.router)
    return app


def _config(mode: str) -> dict[str, Any]:
    config: dict[str, Any] = {"configurable": {"thread_id": THREAD_ID}}
    inject_checkpoint_mode(config, mode)
    return config


def _run_two_turns_to_static_pause(graph: Any, config: dict[str, Any]) -> None:
    """Turn 1 completes; turn 2 pauses statically before the tools node."""
    graph.invoke({"messages": [HumanMessage(content="hello", id="h1")]}, config)
    graph.interrupt_before_nodes = ["tools"]
    try:
        graph.invoke({"messages": [HumanMessage(content="please probe", id="h2")]}, config)
    finally:
        graph.interrupt_before_nodes = None


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_compact_rejects_thread_paused_before_tools(mode: str, _summarization_app_config, _fake_summary_model):
    """A statically interrupted thread owns a pending tool task; compaction must
    fail closed (409) and leave the pending execution intact."""
    checkpointer = InMemorySaver()
    tool_calls: list[str] = []
    graph = _build_agent_graph(mode, checkpointer, tool_calls)
    config = _config(mode)
    _run_two_turns_to_static_pause(graph, config)

    paused = graph.get_state(config)
    assert list(paused.next) == ["tools"], f"expected pending tools task, got {paused.next!r}"
    assert tool_calls == []
    paused_checkpoint_id = paused.config["configurable"]["checkpoint_id"]
    paused_task_ids = [task.id for task in paused.tasks]
    assert paused_task_ids, "expected the paused tools task in the snapshot"

    app = _make_compact_app(mode, checkpointer)
    with TestClient(app) as client:
        response = client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."

    # The rejected compaction wrote nothing: head checkpoint, pending position
    # and pending task identity are exactly as before the attempt.
    after_reject = graph.get_state(config)
    assert after_reject.config["configurable"]["checkpoint_id"] == paused_checkpoint_id
    assert list(after_reject.next) == ["tools"]
    assert [task.id for task in after_reject.tasks] == paused_task_ids

    # The thread is still resumable: the pending tool executes exactly once and
    # the model then produces the final answer.
    graph.invoke(Command(resume="go"), config)
    assert tool_calls == ["probe-v1"]
    final_messages = graph.get_state(config).values["messages"]
    assert any(isinstance(m, ToolMessage) and m.tool_call_id == TOOL_CALL_ID for m in final_messages)
    assert any(isinstance(m, AIMessage) and m.content == FINAL_ANSWER for m in final_messages)


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_compact_rejects_dynamic_interrupt_through_mutation_accessor(mode, _summarization_app_config, _fake_summary_model):
    """The node-restricted mutation graph cannot expose the agent's pending
    task, so compaction must use the raw interrupt write as its pause signal."""
    checkpointer = InMemorySaver()

    def pause(state):
        answer = interrupt({"question": "Continue?"})
        return {"messages": [AIMessage(content=f"resumed:{answer}", id="resumed")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("pause", pause)
    builder.set_entry_point("pause")
    builder.set_finish_point("pause")
    graph = builder.compile(checkpointer=checkpointer)
    config = _config(mode)
    graph.invoke({"messages": [HumanMessage(content="hello", id="h1")]}, config)

    paused = graph.get_state(config)
    assert list(paused.next) == ["pause"]
    paused_checkpoint_id = paused.config["configurable"]["checkpoint_id"]
    raw_tuple = checkpointer.get_tuple(config)
    assert raw_tuple is not None
    assert any(write[1] == "__interrupt__" for write in raw_tuple.pending_writes or ())

    mutation_graph = build_state_mutation_graph("manual_compaction", mode, get_thread_state_schema(mode))
    mutation_accessor = CheckpointStateAccessor.bind(mutation_graph, checkpointer, mode=mode, direct_namespace=True)
    mutation_snapshot = mutation_accessor.get(config)
    assert not mutation_snapshot.next
    assert not mutation_snapshot.tasks

    app = _make_compact_app(mode, checkpointer)
    with TestClient(app) as client:
        response = client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."
    assert graph.get_state(config).config["configurable"]["checkpoint_id"] == paused_checkpoint_id

    graph.invoke(Command(resume="yes"), config)
    assert any(isinstance(message, AIMessage) and message.content == "resumed:yes" for message in graph.get_state(config).values["messages"])


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_compact_rejects_off_head_dynamic_interrupt_after_state_update(mode, _summarization_app_config, _fake_summary_model):
    checkpointer = InMemorySaver()

    def pause(state):
        answer = interrupt({"question": "Continue?"})
        return {"messages": [AIMessage(content=f"resumed:{answer}", id="resumed")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("pause", pause)
    builder.set_entry_point("pause")
    builder.set_finish_point("pause")
    graph = builder.compile(checkpointer=checkpointer)
    config = _config(mode)
    graph.invoke({"messages": [HumanMessage(content="hello", id="h1")]}, config)

    mutation_graph = build_state_mutation_graph("manual_compaction", mode, get_thread_state_schema(mode))
    mutation_accessor = CheckpointStateAccessor.bind(mutation_graph, checkpointer, mode=mode, direct_namespace=True)
    mutation_accessor.update(config, {"messages": [AIMessage(content="head move", id="head-move")]}, as_node="manual_compaction")

    moved = graph.get_state(config)
    assert list(moved.next) == ["pause"]
    moved_checkpoint_id = moved.config["configurable"]["checkpoint_id"]
    raw_head = checkpointer.get_tuple(config)
    assert raw_head is not None
    assert not any(write[1] == "__interrupt__" for write in raw_head.pending_writes or ())

    app = _make_compact_app(mode, checkpointer)
    with TestClient(app) as client:
        response = client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."
    assert graph.get_state(config).config["configurable"]["checkpoint_id"] == moved_checkpoint_id

    graph.invoke(Command(resume="yes"), config)
    assert any(isinstance(message, AIMessage) and message.content == "resumed:yes" for message in graph.get_state(config).values["messages"])


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_compact_allows_answered_off_head_interrupt_after_state_update(mode, _summarization_app_config, _fake_summary_model):
    from app.gateway.hitl_approval import has_any_pending_interrupt

    checkpointer = InMemorySaver()

    def pause(state):
        answer = interrupt({"question": "Continue?"})
        return {"messages": [AIMessage(content=f"resumed:{answer}", id="resumed")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("pause", pause)
    builder.set_entry_point("pause")
    builder.set_finish_point("pause")
    graph = builder.compile(checkpointer=checkpointer)
    config = _config(mode)
    graph.invoke({"messages": [HumanMessage(content="hello", id="h1")]}, config)

    mutation_graph = build_state_mutation_graph("manual_compaction", mode, get_thread_state_schema(mode))
    mutation_accessor = CheckpointStateAccessor.bind(mutation_graph, checkpointer, mode=mode, direct_namespace=True)
    assert asyncio.run(has_any_pending_interrupt(mutation_accessor, config)) is True

    graph.invoke(Command(resume="yes"), config)
    mutation_accessor.update(config, {"messages": [AIMessage(content="head move", id="head-move")]}, as_node="manual_compaction")

    moved = graph.get_state(config)
    assert not moved.next
    raw_head = checkpointer.get_tuple(config)
    assert raw_head is not None
    assert not any(write[1] in {"__interrupt__", "__resume__"} for write in raw_head.pending_writes or ())
    # The current HITL middleware makes one interrupt() call per after_model
    # task, so [__interrupt__, __resume__, __interrupt__] cannot occur in one
    # saver checkpoint; the newest checkpoint carrying either marker is decisive.
    assert asyncio.run(has_any_pending_interrupt(mutation_accessor, config)) is False

    app = _make_compact_app(mode, checkpointer)
    with TestClient(app) as client:
        response = client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})

    assert response.status_code == 200, response.text
    assert response.json()["compacted"] is True


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_compact_rejects_unavailable_checkpoint(mode: str, monkeypatch, _summarization_app_config, _fake_summary_model):
    """A valid snapshot alone cannot prove the raw checkpoint has no pending work."""
    checkpointer = InMemorySaver()
    graph = _build_agent_graph(mode, checkpointer, [])
    config = _config(mode)
    graph.invoke({"messages": [HumanMessage(content="hello", id="h1")]}, config)
    graph.invoke({"messages": [HumanMessage(content="again", id="h2")]}, config)
    before = graph.get_state(config)
    checkpoint_ids = [item.config["configurable"]["checkpoint_id"] for item in checkpointer.list(config)]

    missing_tuple = AsyncMock(return_value=None)
    monkeypatch.setattr(CheckpointStateAccessor, "aget_tuple", missing_tuple)
    create_middleware = MagicMock(wraps=context_compaction._create_compaction_middleware)
    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", create_middleware)
    write_checkpoint = AsyncMock(wraps=checkpointer.aput)
    monkeypatch.setattr(checkpointer, "aput", write_checkpoint)

    app = _make_compact_app(mode, checkpointer)
    with TestClient(app) as client:
        response = client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Thread checkpoint is unavailable. Cannot verify pending execution before compacting."
    missing_tuple.assert_awaited_once()
    create_middleware.assert_not_called()
    write_checkpoint.assert_not_awaited()
    assert graph.get_state(config) == before
    assert [item.config["configurable"]["checkpoint_id"] for item in checkpointer.list(config)] == checkpoint_ids


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_compact_still_accepts_idle_completed_thread(mode: str, _summarization_app_config, _fake_summary_model):
    """The guard must not overreach: a thread with no pending tasks compacts."""
    checkpointer = InMemorySaver()
    tool_calls: list[str] = []
    graph = _build_agent_graph(mode, checkpointer, tool_calls)
    config = _config(mode)
    graph.invoke({"messages": [HumanMessage(content="hello", id="h1")]}, config)
    graph.invoke({"messages": [HumanMessage(content="again", id="h2")]}, config)

    idle = graph.get_state(config)
    assert list(idle.next) == []

    app = _make_compact_app(mode, checkpointer)
    with TestClient(app) as client:
        response = client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
    assert response.status_code == 200, response.text
    assert response.json()["compacted"] is True


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_compact_rejects_partially_resumed_parallel_interrupts(mode: str, _summarization_app_config, _fake_summary_model):
    """Resuming one parallel interrupt must not let compaction drop its paused sibling."""
    checkpointer = InMemorySaver()

    def pause_a(state):
        answer = interrupt({"branch": "a"})
        return {"messages": [AIMessage(content=f"resumed-a:{answer}", id="resumed-a")]}

    def pause_b(state):
        answer = interrupt({"branch": "b"})
        return {"messages": [AIMessage(content=f"resumed-b:{answer}", id="resumed-b")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("pause_a", pause_a)
    builder.add_node("pause_b", pause_b)
    builder.add_edge(START, "pause_a")
    builder.add_edge(START, "pause_b")
    builder.add_edge("pause_a", END)
    builder.add_edge("pause_b", END)
    graph = builder.compile(checkpointer=checkpointer)
    config = _config(mode)

    graph.invoke({"messages": [HumanMessage(content="hello", id="h1")]}, config)
    paused = graph.get_state(config)
    assert len(paused.interrupts) == 2
    interrupt_a = next(item for item in paused.interrupts if item.value["branch"] == "a")
    interrupt_b = next(item for item in paused.interrupts if item.value["branch"] == "b")

    graph.invoke(Command(resume={interrupt_a.id: "yes-a"}), config)
    partially_resumed = graph.get_state(config)
    assert len(partially_resumed.interrupts) == 1
    partially_resumed_checkpoint_id = partially_resumed.config["configurable"]["checkpoint_id"]

    app = _make_compact_app(mode, checkpointer)
    with TestClient(app) as client:
        response = client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."
    assert graph.get_state(config).config["configurable"]["checkpoint_id"] == partially_resumed_checkpoint_id

    graph.invoke(Command(resume={interrupt_b.id: "yes-b"}), config)
    final_state = graph.get_state(config)
    assert not final_state.next
    contents = [message.content for message in final_state.values["messages"] if isinstance(message, AIMessage)]
    assert "resumed-a:yes-a" in contents
    assert "resumed-b:yes-b" in contents

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
    assert response.status_code == 200, response.text
    assert response.json()["compacted"] is True


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("action", ["resume", "clear", "metadata"])
def test_compact_rejects_second_sequential_interrupt_in_same_task(mode: str, action: str, _summarization_app_config, _fake_summary_model):
    """An earlier ``__resume__`` write must not hide a later ``interrupt()`` in the same task."""
    checkpointer = InMemorySaver()

    def two_step_pause(state):
        first = interrupt({"step": 1})
        second = interrupt({"step": 2})
        return {"messages": [AIMessage(content=f"done:{first}+{second}", id="done")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("two_step_pause", two_step_pause)
    builder.add_edge(START, "two_step_pause")
    builder.add_edge("two_step_pause", END)
    graph = builder.compile(checkpointer=checkpointer)
    config = _config(mode)

    graph.invoke({"messages": [HumanMessage(content="hello", id="h1"), AIMessage(content="ack", id="a1"), HumanMessage(content="continue", id="h2")]}, config)
    graph.invoke(Command(resume="one"), config)
    second_pause = graph.get_state(config)
    assert len(second_pause.interrupts) == 1
    second_pause_checkpoint_id = second_pause.config["configurable"]["checkpoint_id"]

    app = _make_compact_app(mode, checkpointer)
    with TestClient(app) as client:
        response = client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."
    assert graph.get_state(config).config["configurable"]["checkpoint_id"] == second_pause_checkpoint_id

    if action == "resume":
        graph.invoke(Command(resume="two"), config)
    else:
        graph.update_state(config, None, as_node=END if action == "clear" else None)
    final_state = graph.get_state(config)
    with TestClient(app) as client:
        response = client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
    if action == "metadata":
        assert final_state.next == ("two_step_pause",)
        assert response.status_code == 409, response.text
        assert graph.get_state(config).config == final_state.config
        return
    assert not final_state.next and not final_state.interrupts
    if action == "resume":
        assert any(isinstance(message, AIMessage) and message.content == "done:one+two" for message in final_state.values["messages"])
    assert response.status_code == 200, response.text
    assert response.json()["compacted"] is True


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.asyncio
async def test_compact_rejects_fresh_interrupt_after_prior_attempt_error(mode: str, tmp_path: Path, _summarization_app_config, _fake_summary_model):
    """A leftover ``__error__`` write from an earlier failed attempt must not hide a retried fresh pause."""
    attempts = 0

    def pause(state):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient error before interrupt")
        answer = interrupt({"question": "Continue?"})
        return {"messages": [AIMessage(content=f"resumed:{answer}", id="resumed")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("pause", pause)
    builder.add_edge(START, "pause")
    builder.add_edge("pause", END)

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.sqlite")) as checkpointer:
        graph = builder.compile(checkpointer=checkpointer)
        config = _config(mode)

        with pytest.raises(RuntimeError, match="transient error before interrupt"):
            await graph.ainvoke({"messages": [HumanMessage(content="hello", id="h1"), AIMessage(content="ack", id="a1")]}, config)

        await graph.ainvoke(None, config)
        paused = await graph.aget_state(config)
        assert list(paused.next) == ["pause"]
        assert len(paused.interrupts) == 1
        paused_checkpoint_id = paused.config["configurable"]["checkpoint_id"]

        raw_tuple = await checkpointer.aget_tuple(config)
        assert raw_tuple is not None
        writes = list(raw_tuple.pending_writes or ())
        error_task_ids = {write[0] for write in writes if write[1] == "__error__"}
        interrupt_task_ids = {write[0] for write in writes if write[1] == "__interrupt__"}
        assert error_task_ids & interrupt_task_ids
        assert not any(write[1] == "__resume__" for write in writes)

        app = _make_compact_app(mode, checkpointer)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."
            assert (await graph.aget_state(config)).config["configurable"]["checkpoint_id"] == paused_checkpoint_id

            await graph.ainvoke(Command(resume="yes"), config)
            final_state = await graph.aget_state(config)
            assert not final_state.next
            assert any(isinstance(message, AIMessage) and message.content == "resumed:yes" for message in final_state.values["messages"])

            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 200, response.text
            assert response.json()["compacted"] is True


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.asyncio
async def test_compact_rejects_second_interrupt_after_prior_attempt_error(mode: str, tmp_path: Path, _summarization_app_config, _fake_summary_model):
    """A leftover ``__error__`` plus an earlier ``__resume__`` must not hide a second sequential ``interrupt()``."""
    attempts = 0

    def two_step_pause(state):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient error before first interrupt")
        first = interrupt({"step": 1})
        second = interrupt({"step": 2})
        return {"messages": [AIMessage(content=f"done:{first}+{second}", id="done")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("two_step_pause", two_step_pause)
    builder.add_edge(START, "two_step_pause")
    builder.add_edge("two_step_pause", END)

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.sqlite")) as checkpointer:
        graph = builder.compile(checkpointer=checkpointer)
        config = _config(mode)

        with pytest.raises(RuntimeError, match="transient error before first interrupt"):
            await graph.ainvoke({"messages": [HumanMessage(content="hello", id="h1"), AIMessage(content="ack", id="a1")]}, config)

        await graph.ainvoke(None, config)
        await graph.ainvoke(Command(resume="one"), config)
        paused = await graph.aget_state(config)
        assert list(paused.next) == ["two_step_pause"]
        assert len(paused.interrupts) == 1
        paused_checkpoint_id = paused.config["configurable"]["checkpoint_id"]

        raw_tuple = await checkpointer.aget_tuple(config)
        assert raw_tuple is not None
        writes = list(raw_tuple.pending_writes or ())
        error_task_ids = {write[0] for write in writes if write[1] == "__error__"}
        resume_task_ids = {write[0] for write in writes if write[1] == "__resume__"}
        interrupt_task_ids = {write[0] for write in writes if write[1] == "__interrupt__"}
        shared_task_ids = error_task_ids & resume_task_ids & interrupt_task_ids
        assert shared_task_ids
        assert not any(write[0] in shared_task_ids and write[1] not in {"__error__", "__error_source_node__", "__interrupt__", "__resume__"} for write in writes)

        app = _make_compact_app(mode, checkpointer)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."
            assert (await graph.aget_state(config)).config["configurable"]["checkpoint_id"] == paused_checkpoint_id

            await graph.ainvoke(Command(resume="two"), config)
            final_state = await graph.aget_state(config)
            assert not final_state.next
            assert any(isinstance(message, AIMessage) and message.content == "done:one+two" for message in final_state.values["messages"])

            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 200, response.text
            assert response.json()["compacted"] is True


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.asyncio
async def test_compact_allows_completed_fresh_turn_after_partial_resume(mode: str, tmp_path: Path, _summarization_app_config, _fake_summary_model):
    """A completed fresh input turn supersedes an older partially resumed interrupt."""

    def two_step_or_fresh(state):
        if any(getattr(message, "content", None) == "fresh turn" for message in state["messages"]):
            return {"messages": [AIMessage(content="fresh-turn-done", id="fresh-done")]}
        first = interrupt({"step": 1})
        second = interrupt({"step": 2})
        return {"messages": [AIMessage(content=f"done:{first}+{second}", id="done")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("two_step_or_fresh", two_step_or_fresh)
    builder.add_edge(START, "two_step_or_fresh")
    builder.add_edge("two_step_or_fresh", END)

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.sqlite")) as checkpointer:
        graph = builder.compile(checkpointer=checkpointer)
        config = _config(mode)

        await graph.ainvoke({"messages": [HumanMessage(content="hello", id="h1"), AIMessage(content="ack", id="a1")]}, config)
        await graph.ainvoke(Command(resume="one"), config)
        assert len((await graph.aget_state(config)).interrupts) == 1

        await graph.ainvoke({"messages": [HumanMessage(content="fresh turn", id="h2")]}, config)
        completed = await graph.aget_state(config)
        assert not completed.next
        assert not completed.interrupts
        assert any(isinstance(message, AIMessage) and message.content == "fresh-turn-done" for message in completed.values["messages"])

        app = _make_compact_app(mode, checkpointer)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 200, response.text
            assert response.json()["compacted"] is True


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.asyncio
async def test_compact_allows_legacy_completed_no_output_resume_without_no_writes_marker(mode: str, tmp_path: Path, _summarization_app_config, _fake_summary_model):
    """A committed ``source="loop"`` successor settles a legacy no-output resume that lacks ``__no_writes__``."""

    def pause(state):
        interrupt({"question": "Continue?"})
        return None

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("pause", pause)
    builder.add_edge(START, "pause")
    builder.add_edge("pause", END)

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.sqlite")) as checkpointer:
        graph = builder.compile(checkpointer=checkpointer)
        config = _config(mode)

        await graph.ainvoke(
            {"messages": [HumanMessage(content="hello", id="h1"), AIMessage(content="ack", id="a1"), HumanMessage(content="follow-up", id="h2")]},
            config,
        )
        await graph.ainvoke(Command(resume="yes"), config)

        # Simulate a LangGraph 1.2.9 checkpoint DB where completing a no-output
        # node did not persist a ``__no_writes__`` marker on the parent step.
        await checkpointer.conn.execute("DELETE FROM writes WHERE channel = ?", ("__no_writes__",))
        await checkpointer.conn.commit()

        completed = await graph.aget_state(config)
        assert not completed.next
        assert not completed.interrupts

        history = [item async for item in checkpointer.alist(config)]
        head, parent = history[0], history[1]
        assert head.metadata["source"] == "loop"
        assert not list(head.pending_writes or ())
        parent_writes = list(parent.pending_writes or ())
        assert any(write[1] == "__interrupt__" for write in parent_writes)
        assert any(write[0] == NULL_TASK_ID and write[1] == "__resume__" for write in parent_writes)
        assert any(write[0] != NULL_TASK_ID and write[1] == "__resume__" for write in parent_writes)
        assert not any(write[1] == "__no_writes__" for write in parent_writes)

        app = _make_compact_app(mode, checkpointer)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 200, response.text
            assert response.json()["compacted"] is True


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.asyncio
async def test_compact_rejects_interrupt_hidden_by_metadata_only_update(mode: str, tmp_path: Path, _summarization_app_config, _fake_summary_model):
    """A metadata-only ``source="update"`` head must not hide a live interrupt on its parent."""

    def pause(state):
        answer = interrupt({"question": "Continue?"})
        return {"messages": [AIMessage(content=f"resumed:{answer}", id="resumed")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("pause", pause)
    builder.add_edge(START, "pause")
    builder.add_edge("pause", END)

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.sqlite")) as checkpointer:
        graph = builder.compile(checkpointer=checkpointer)
        config = _config(mode)

        await graph.ainvoke({"messages": [HumanMessage(content="hello", id="h1"), AIMessage(content="ack", id="a1")]}, config)
        await graph.aupdate_state(config, None)

        raw_head = await checkpointer.aget_tuple(config)
        assert raw_head is not None
        assert raw_head.metadata["source"] == "update"
        assert not list(raw_head.pending_writes or ())
        paused_checkpoint_id = raw_head.config["configurable"]["checkpoint_id"]

        app = _make_compact_app(mode, checkpointer)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."
            assert (await graph.aget_state(config)).config["configurable"]["checkpoint_id"] == paused_checkpoint_id

            await graph.ainvoke(Command(resume="yes"), config)
            final_state = await graph.aget_state(config)
            assert not final_state.next
            assert any(isinstance(message, AIMessage) and message.content == "resumed:yes" for message in final_state.values["messages"])

            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 200, response.text
            assert response.json()["compacted"] is True


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.asyncio
async def test_compact_rejects_copied_paused_checkpoint_and_allows_copied_completed_checkpoint(
    mode: str,
    tmp_path: Path,
    _summarization_app_config,
    _fake_summary_model,
):
    """A ``__copy__`` fork of a paused checkpoint keeps its pending trigger while a copy of a completed checkpoint compacts."""

    def pause(state):
        answer = interrupt({"question": "Continue?"})
        return {"messages": [AIMessage(content=f"resumed:{answer}", id="resumed")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("pause", pause)
    builder.add_edge(START, "pause")
    builder.add_edge("pause", END)

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.sqlite")) as checkpointer:
        graph = builder.compile(checkpointer=checkpointer)
        config = _config(mode)
        copy_graph = build_state_mutation_graph("__copy__", mode, get_thread_state_schema(mode))
        copy_accessor = CheckpointStateAccessor.bind(copy_graph, checkpointer, mode=mode, direct_namespace=True)

        await graph.ainvoke({"messages": [HumanMessage(content="hello", id="h1"), AIMessage(content="ack", id="a1")]}, config)
        paused_raw = await checkpointer.aget_tuple(config)
        assert paused_raw is not None

        await copy_accessor.aupdate(config, {}, as_node="__copy__")
        copied_head = await checkpointer.aget_tuple(config)
        assert copied_head is not None
        assert copied_head.metadata["source"] == "fork"
        assert not list(copied_head.pending_writes or ())
        assert copied_head.parent_config == paused_raw.parent_config
        copied_checkpoint_id = copied_head.config["configurable"]["checkpoint_id"]
        assert list((await graph.aget_state(config)).next) == ["pause"]

        app = _make_compact_app(mode, checkpointer)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."
            assert (await graph.aget_state(config)).config["configurable"]["checkpoint_id"] == copied_checkpoint_id

            await graph.ainvoke(Command(resume="yes"), config)
            final_state = await graph.aget_state(config)
            assert not final_state.next
            assert any(isinstance(message, AIMessage) and message.content == "resumed:yes" for message in final_state.values["messages"])
            completed_checkpoint_id = final_state.config["configurable"]["checkpoint_id"]

            await copy_accessor.aupdate(config, {}, as_node="__copy__")
            completed_copy = await checkpointer.aget_tuple(config)
            assert completed_copy is not None
            assert completed_copy.metadata["source"] == "fork"
            assert not (await graph.aget_state(config)).next

            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 200, response.text
            assert response.json()["compacted"] is True

            # Start a second turn that pauses, then copy the earlier completed
            # checkpoint by ID; the off-lineage paused sibling must not block
            # compaction of the completed fork.
            await graph.ainvoke({"messages": [HumanMessage(content="turn-2", id="h2")]}, config)
            assert list((await graph.aget_state(config)).next) == ["pause"]
            completed_config = {
                "configurable": {
                    "thread_id": THREAD_ID,
                    "checkpoint_id": completed_checkpoint_id,
                }
            }
            inject_checkpoint_mode(completed_config, mode)
            await copy_accessor.aupdate(completed_config, {}, as_node="__copy__")
            assert not (await graph.aget_state(config)).next

            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 200, response.text
            assert response.json()["compacted"] is True


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.asyncio
async def test_compact_rejects_interrupt_hidden_beyond_default_history_window(
    mode: str,
    tmp_path: Path,
    _summarization_app_config,
    _fake_summary_model,
):
    """Follow two pages of metadata updates for both paused and idle threads."""
    from deerflow.runtime.runs.worker import persist_run_history_metadata

    def pause(state):
        answer = interrupt({"question": "Continue?"})
        return {"messages": [AIMessage(content=f"resumed:{answer}", id="resumed")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("pause", pause)
    builder.add_edge(START, "pause")
    builder.add_edge("pause", END)

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.sqlite")) as checkpointer:
        graph = builder.compile(checkpointer=checkpointer)
        config = _config(mode)

        await graph.ainvoke({"messages": [HumanMessage(content="hello", id="h1"), AIMessage(content="ack", id="a1")]}, config)
        for index in range(40):
            await persist_run_history_metadata(
                checkpointer=checkpointer,
                thread_id=THREAD_ID,
                durations={f"run-paused-{index}": index + 1},
            )

        pages = MagicMock(wraps=checkpointer.alist)
        checkpointer.alist = pages
        app = _make_compact_app(mode, checkpointer)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."

            assert sum("before" in call.kwargs for call in pages.call_args_list) == 2
            await graph.ainvoke(Command(resume="yes"), config)
            final_state = await graph.aget_state(config)
            assert not final_state.next
            assert any(isinstance(message, AIMessage) and message.content == "resumed:yes" for message in final_state.values["messages"])

            for index in range(40):
                await persist_run_history_metadata(
                    checkpointer=checkpointer,
                    thread_id=THREAD_ID,
                    durations={f"run-done-{index}": index + 1},
                )

            pages.reset_mock()
            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 200, response.text
            assert response.json()["compacted"] is True
            assert sum("before" in call.kwargs for call in pages.call_args_list) == 2


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["model", "routing"])
async def test_compact_allows_terminal_model_failure_after_prior_turn(
    mode: str,
    failure: str,
    tmp_path: Path,
    _summarization_app_config,
    _fake_summary_model,
):
    """A terminal error can leave a trigger behind even if the task already wrote output."""
    from deerflow.runtime.runs.schemas import RunStatus
    from deerflow.runtime.runs.worker import RunContext, run_agent
    from deerflow.runtime.stream_bridge import MemoryStreamBridge

    class _FailOnSecondTurnModel(FakeMessagesListChatModel):
        def bind_tools(self, tools: Any, *, tool_choice: Any = None, **kwargs: Any) -> Runnable:
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if sum(1 for message in messages if isinstance(message, HumanMessage)) >= 2:
                raise RuntimeError("model failed on turn 2")
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="turn 1 ok", id="a1"))])

    @tool
    def dummy_tool(query: str) -> str:
        """No-op tool for agent graph construction."""
        return query

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.sqlite")) as checkpointer:

        def route(state):
            if sum(isinstance(m, HumanMessage) for m in state["messages"]) >= 2:
                raise RuntimeError("routing failed after writing the answer")
            return END

        def make_agent(**_kwargs: Any):
            if failure == "routing":
                builder = StateGraph(get_thread_state_schema(mode))
                builder.add_node("model", lambda state: {"messages": [AIMessage(content="answer")]})
                builder.add_edge(START, "model")
                builder.add_conditional_edges("model", route)
                return builder.compile(checkpointer=checkpointer)
            return create_agent(
                model=_FailOnSecondTurnModel(responses=[]),
                tools=[dummy_tool],
                state_schema=get_thread_state_schema(mode),
                checkpointer=checkpointer,
            )

        run_manager = RunManager()
        config = _config(mode)

        first_run = await run_manager.create(thread_id=THREAD_ID, assistant_id="lead_agent")
        await run_agent(
            MemoryStreamBridge(),
            run_manager,
            first_run,
            ctx=RunContext(checkpointer=checkpointer, checkpoint_channel_mode=mode),
            agent_factory=make_agent,
            graph_input={"messages": [HumanMessage(content="turn 1", id="h1")]},
            config=config,
        )
        assert first_run.status == RunStatus.success

        second_run = await run_manager.create(thread_id=THREAD_ID, assistant_id="lead_agent")
        await run_agent(
            MemoryStreamBridge(),
            run_manager,
            second_run,
            ctx=RunContext(checkpointer=checkpointer, checkpoint_channel_mode=mode),
            agent_factory=make_agent,
            graph_input={"messages": [HumanMessage(content="turn 2 boom", id="h2")]},
            config=config,
        )
        assert second_run.status == RunStatus.error

        raw_head = await checkpointer.aget_tuple(config)
        assert raw_head is not None
        assert raw_head.metadata["source"] == "loop"
        channel_values = raw_head.checkpoint["channel_values"]
        assert "branch:to:model" in channel_values
        assert not channel_values.get("__pregel_tasks")
        writes = list(raw_head.pending_writes or ())
        if failure == "routing":
            failed = {task for task, channel, _ in writes if channel == "__error__"}
            assert failed & {task for task, channel, _ in writes if channel == "messages"}
            state = await make_agent().aget_state(config)
            assert not state.next and not state.interrupts
        else:
            assert writes and all(write[1] == "__error__" for write in writes)

        app = _make_compact_app(mode, checkpointer)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 200, response.text
            assert response.json()["compacted"] is True


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.asyncio
async def test_compact_rejects_copied_pause_on_join_with_plus_in_node_name(
    mode: str,
    tmp_path: Path,
    _summarization_app_config,
    _fake_summary_model,
):
    """A copied pause on a join whose predecessor name contains ``+`` must stay protected."""

    def fetch_and_parse(state):
        return {}

    def rank(state):
        return {}

    def joiner(state):
        answer = interrupt({"question": "Continue?"})
        return {"messages": [AIMessage(content=f"joined:{answer}", id="joined")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("fetch+parse", fetch_and_parse)
    builder.add_node("rank", rank)
    builder.add_node("joiner", joiner)
    builder.add_edge(START, "fetch+parse")
    builder.add_edge(START, "rank")
    builder.add_edge(["fetch+parse", "rank"], "joiner")
    builder.add_edge("joiner", END)

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.sqlite")) as checkpointer:
        graph = builder.compile(checkpointer=checkpointer)
        config = _config(mode)
        copy_graph = build_state_mutation_graph("__copy__", mode, get_thread_state_schema(mode))
        copy_accessor = CheckpointStateAccessor.bind(copy_graph, checkpointer, mode=mode, direct_namespace=True)

        await graph.ainvoke({"messages": [HumanMessage(content="hello", id="h1"), AIMessage(content="ack", id="a1")]}, config)
        await copy_accessor.aupdate(config, {}, as_node="__copy__")

        copied_head = await checkpointer.aget_tuple(config)
        assert copied_head is not None
        assert copied_head.metadata["source"] == "fork"
        assert copied_head.checkpoint["channel_values"]["join:fetch+parse+rank:joiner"] == {"fetch+parse", "rank"}
        copied_checkpoint_id = copied_head.config["configurable"]["checkpoint_id"]
        assert list((await graph.aget_state(config)).next) == ["joiner"]

        app = _make_compact_app(mode, checkpointer)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."
            assert (await graph.aget_state(config)).config["configurable"]["checkpoint_id"] == copied_checkpoint_id

            await graph.ainvoke(Command(resume="yes"), config)
            final_state = await graph.aget_state(config)
            assert not final_state.next
            assert any(isinstance(message, AIMessage) and message.content == "joined:yes" for message in final_state.values["messages"])

            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 200, response.text
            assert response.json()["compacted"] is True


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.asyncio
async def test_compact_handles_deferred_join_paused_copied_and_completed(
    mode: str,
    tmp_path: Path,
    _summarization_app_config,
    _fake_summary_model,
):
    """Deferred joins (``NamedBarrierValueAfterFinish``) reject direct/copied pauses and compact once completed."""

    def branch_a(state):
        return {}

    def branch_b(state):
        return {}

    def joiner(state):
        answer = interrupt({"question": "Continue?"})
        return {"messages": [AIMessage(content=f"deferred:{answer}", id="deferred")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("a", branch_a)
    builder.add_node("b", branch_b)
    builder.add_node("joiner", joiner, defer=True)
    builder.add_edge(START, "a")
    builder.add_edge(START, "b")
    builder.add_edge(["a", "b"], "joiner")
    builder.add_edge("joiner", END)

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.sqlite")) as checkpointer:
        graph = builder.compile(checkpointer=checkpointer)
        config = _config(mode)
        copy_graph = build_state_mutation_graph("__copy__", mode, get_thread_state_schema(mode))
        copy_accessor = CheckpointStateAccessor.bind(copy_graph, checkpointer, mode=mode, direct_namespace=True)

        await graph.ainvoke({"messages": [HumanMessage(content="hello", id="h1"), AIMessage(content="ack", id="a1")]}, config)
        paused_head = await checkpointer.aget_tuple(config)
        assert paused_head is not None
        assert paused_head.checkpoint["channel_values"]["join:a+b:joiner"] == [{"a", "b"}, True]

        app = _make_compact_app(mode, checkpointer)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."

            await copy_accessor.aupdate(config, {}, as_node="__copy__")
            copied_head = await checkpointer.aget_tuple(config)
            assert copied_head is not None
            assert copied_head.metadata["source"] == "fork"
            copied_checkpoint_id = copied_head.config["configurable"]["checkpoint_id"]
            assert list((await graph.aget_state(config)).next) == ["joiner"]

            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "Thread has resumable pending execution. Resume the paused run before compacting."
            assert (await graph.aget_state(config)).config["configurable"]["checkpoint_id"] == copied_checkpoint_id

            await graph.ainvoke(Command(resume="yes"), config)
            final_state = await graph.aget_state(config)
            assert not final_state.next
            assert any(isinstance(message, AIMessage) and message.content == "deferred:yes" for message in final_state.values["messages"])
            completed_head = await checkpointer.aget_tuple(config)
            assert completed_head is not None
            assert completed_head.checkpoint["channel_values"]["join:a+b:joiner"] == [set(), False]

            response = await client.post(f"/api/threads/{THREAD_ID}/compact", json={"force": True, "keep": {"type": "messages", "value": 1}})
            assert response.status_code == 200, response.text
            assert response.json()["compacted"] is True
