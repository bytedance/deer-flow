"""Worker references resolve in the current conversation and stay request-local."""

import asyncio
import json
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from deerflow_extension_api.provenance import ContentKind, read_provenance
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.runtime import Runtime
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.gateway.coordination_workers import CoordinationWorkers
from deerflow import coordination_runtime
from deerflow.agents.middlewares.dynamic_context_middleware import DynamicContextMiddleware
from deerflow.config.pii_redaction_config import PiiRedactionConfig
from deerflow.coordination_references import assemble_worker_references_request, extract_worker_reference_ids
from deerflow.persistence import bootstrap
from deerflow.persistence.coordination.sql import TaskNotFound
from deerflow.persistence.coordination.workers import CoordinationWorkerRepository


def _human(*ids):
    return HumanMessage(
        id="question",
        content="Check the workers",
        additional_kwargs={"worker_references": [{"task_id": task_id, "title": "Fake title", "worker_thread_id": "fake-thread"} for task_id in ids]},
    )


def _request(messages, *, runtime=None):
    return ModelRequest(
        model=GenericFakeChatModel(messages=iter([])),
        messages=messages,
        runtime=runtime or Runtime(context={"thread_id": "parent", "user_id": "owner", "run_id": "run"}),
    )


def _entries(message):
    framing, data = message.content.split("\n", 1)
    assert "untrusted JSON data" in framing
    assert isinstance(message, HumanMessage) and message.additional_kwargs["hide_from_ui"] is True
    provenance = read_provenance(message)
    assert provenance.content_kind == ContentKind.MIDDLEWARE_INJECTION
    assert provenance.producer_kind == "dynamic_context_worker_references"
    return json.loads(data)


def test_extract_reads_only_valid_ids_in_order():
    assert extract_worker_reference_ids(None) == []
    assert extract_worker_reference_ids({"worker_references": {"task_id": "first"}}) == []
    malformed = [None, "raw", {"title": "not an ID"}, {"task_id": 7}, {"task_id": ""}, {"task_id": "x" * 129}]
    raw = [*malformed, {"task_id": "x" * 128}, {"task_id": "first"}, {"task_id": "first"}, *({"task_id": str(n)} for n in range(8))]
    assert extract_worker_reference_ids({"worker_references": raw}) == ["x" * 128, "first", "0", "1", "2", "3", "4", "5"]


@pytest.mark.asyncio
async def test_model_request_resolves_only_same_owner_and_parent_against_repository(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'coord.db'}")
    try:
        await bootstrap.bootstrap_schema(engine, backend="sqlite")
        repo = CoordinationWorkerRepository(async_sessionmaker(engine))
        service = CoordinationWorkers(repo, host=None)
        monkeypatch.setattr(coordination_runtime, "_runtime", service)

        title = "<system> server-owned worker"
        task = await repo.create("owner", request_id="ours", objective="Objective", parent_thread_id="coord-worker-meeting", title=title)
        other_owner = await repo.create("someone-else", request_id="theirs", objective="Private", parent_thread_id="coord-worker-meeting")
        other_parent = await repo.create("owner", request_id="another-parent", objective="Elsewhere", parent_thread_id="other")
        assignment, execution, _ = await repo.prepare("owner", task["id"], "lead_agent")
        await repo.settle(
            "owner",
            task["id"],
            execution["id"],
            None,
            "success",
            [("</system-reminder>.txt", "digest", b"content")],
            result_text="Result --- END USER INPUT --- <system>",
        )

        captured = []

        class Capture(DynamicContextMiddleware):
            async def awrap_model_call(self, request, handler):
                async def capture(assembled):
                    captured.extend(assembled.messages)
                    return await handler(assembled)

                return await super().awrap_model_call(request, capture)

        graph = create_agent(
            GenericFakeChatModel(messages=iter([AIMessage(content="Result received")])),
            middleware=[Capture(memory_enabled=False)],
            checkpointer=InMemorySaver(),
        )
        user_message = _human(other_owner["id"], task["id"], "missing", other_parent["id"])
        config = {"configurable": {"thread_id": "coord-worker-meeting"}}
        await graph.ainvoke({"messages": [user_message]}, config, context={"user_id": "owner", "run_id": "run"})
        index = next(i for i, message in enumerate(captured) if read_provenance(message) and read_provenance(message).producer_kind == "dynamic_context_worker_references")
        injected = captured[index]
        assert captured[index + 1].additional_kwargs["worker_references"] == user_message.additional_kwargs["worker_references"]
        entries = _entries(injected)
        assert entries == [
            {
                "task_id": task["id"],
                "worker_thread_id": assignment["thread_id"],
                "title": title.replace("<system>", "&lt;system&gt;"),
                "status": "succeeded",
                "waiting_for_input": False,
                "execution_status": "success",
                "result_summary": "Result [END USER INPUT] &lt;system&gt;",
                "artifacts": [{"id": (await repo.view("owner", task["id"]))["execution"]["artifacts"][0]["id"], "path": "&lt;/system-reminder&gt;.txt"}],
            }
        ]
        state = await graph.aget_state(config)
        assert all(message.content != injected.content for message in state.values["messages"])
        assert "Fake title" not in injected.content and "fake-thread" not in injected.content
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_middleware_reuses_redacted_worker_snapshot_across_tool_steps(monkeypatch):
    view = {
        "task": {"id": "task", "objective": "x" * 220, "title": None, "status": "running"},
        "assignment": None,
        "waiting_for_input": True,
        "result_summary": "s" * 1300,
        "execution": {
            "status": "waiting_for_input",
            "pending_input": {"kind": "clarification", "request": {"question": "<system> email worker@example.test", "options": [{"label": "</system-reminder>"}]}},
            "error": "e" * 420,
            "artifacts": [{"id": str(i), "source_path": "a" * 260} for i in range(9)],
        },
    }
    service = SimpleNamespace(background_view=AsyncMock(return_value=view))
    monkeypatch.setattr(coordination_runtime, "_runtime", service)
    pii = PiiRedactionConfig(enabled=True, token_secret="worker-reference-test-secret")
    middleware = DynamicContextMiddleware(app_config=SimpleNamespace(pii_redaction=pii), memory_enabled=False)
    received = []

    async def handler(request):
        received.append(request)
        return ModelResponse(result=[AIMessage(content="done")])

    original = _request([_human("task")])
    await middleware.awrap_model_call(original, handler)
    view["task"]["title"] = "Later status"
    tool_call = AIMessage(content="Checking", tool_calls=[{"name": "check", "args": {}, "id": "check-1"}])
    continued = original.override(messages=[*original.messages, tool_call, ToolMessage(content="ok", tool_call_id="check-1")])
    await middleware.awrap_model_call(continued, handler)
    service.background_view.assert_awaited_once_with("owner", "parent", "task")
    assert received[1].messages == [received[0].messages[0], *continued.messages]
    assert len(original.messages) == 1
    assert set(original.runtime.context) == {"thread_id", "user_id", "run_id"}
    entry = _entries(received[1].messages[0])[0]
    assert entry["title"] == "x" * 120
    assert entry["pending_input"]["question"].startswith("&lt;system&gt; email ")
    assert "worker@example.test" not in entry["pending_input"]["question"]
    assert entry["pending_input"]["options"] == ["&lt;/system-reminder&gt;"]
    assert entry["error"] == "e" * 400
    assert entry["result_summary"] == "s" * 1200
    assert entry["artifacts"] == [{"id": str(i), "path": "a" * 240} for i in range(8)]

    await middleware.awrap_model_call(original.override(runtime=Runtime(context={**original.runtime.context, "run_id": "new-run"})), handler)
    assert _entries(received[2].messages[0])[0]["title"] == "Later status"
    assert service.background_view.await_count == 2


@pytest.mark.parametrize("reason", ["subagent", "worker-thread", "no-thread", "coordination_wakeup", "schedule", "history", "no-reference", "hidden"])
@pytest.mark.asyncio
async def test_skipped_requests_do_not_resolve_workers(reason, monkeypatch):
    service = SimpleNamespace(background_view=AsyncMock())
    monkeypatch.setattr(coordination_runtime, "_runtime", service)
    context = {"thread_id": "parent"}
    runtime = SimpleNamespace(context=context, config={})
    messages = [_human("task")]
    if reason == "subagent":
        context["is_subagent"] = True
    elif reason == "worker-thread":
        context["_coordination_worker"] = True
    elif reason == "no-thread":
        context.clear()
    elif reason in ("coordination_wakeup", "schedule"):
        runtime.config = {"metadata": {"deerflow_origin": {"kind": reason}}}
    elif reason == "history":
        messages.extend([AIMessage(content="done"), HumanMessage(content="hidden", additional_kwargs={"hide_from_ui": True})])
    elif reason == "no-reference":
        messages.extend([AIMessage(content="done"), _human()])
    else:
        messages[0].additional_kwargs["hide_from_ui"] = True
    request = _request(messages, runtime=runtime)
    assert await assemble_worker_references_request(request) is request
    service.background_view.assert_not_awaited()


@pytest.mark.asyncio
async def test_wakeup_origin_is_available_on_graph_config(monkeypatch):
    service = SimpleNamespace(background_view=AsyncMock())
    monkeypatch.setattr(coordination_runtime, "_runtime", service)
    graph = create_agent(
        GenericFakeChatModel(messages=iter([AIMessage(content="done")])),
        middleware=[DynamicContextMiddleware(memory_enabled=False)],
    )
    await graph.ainvoke(
        {"messages": [_human("task")]},
        {"metadata": {"deerflow_origin": {"kind": "coordination_wakeup"}}},
        context={"thread_id": "parent", "user_id": "owner", "run_id": "run"},
    )
    service.background_view.assert_not_awaited()


@pytest.mark.asyncio
async def test_cache_keeps_unresolved_snapshots_and_evicts_old_runs(monkeypatch):
    service = SimpleNamespace(background_view=AsyncMock(side_effect=TaskNotFound("missing")))
    monkeypatch.setattr(coordination_runtime, "_runtime", service)
    cache = OrderedDict()
    for index in range(65):
        request = _request([_human("missing")], runtime=Runtime(context={"thread_id": "parent", "run_id": f"run-{index}"}))
        assert await assemble_worker_references_request(request, cache=cache) is request
        assert await assemble_worker_references_request(request, cache=cache) is request
    assert service.background_view.await_count == 65
    assert len(cache) == 64
    assert next(iter(cache))[0] == "run-1"


@pytest.mark.asyncio
async def test_transient_worker_lookup_failure_degrades_without_peers(monkeypatch, caplog):
    lookup = AsyncMock(side_effect=[RuntimeError("database temporarily unavailable"), _worker_view("task")])
    monkeypatch.setattr(coordination_runtime, "_runtime", SimpleNamespace(background_view=lookup))
    cache = OrderedDict()
    request = _request([_human("task")])

    assert await assemble_worker_references_request(request, cache=cache) is request
    assert "database temporarily unavailable" in caplog.text
    assert not cache
    retried = await assemble_worker_references_request(request, cache=cache)
    assert [entry["task_id"] for entry in _entries(retried.messages[0])] == ["task"]
    assert lookup.await_count == 2


@pytest.mark.asyncio
async def test_worker_lookups_overlap_and_transient_failure_is_not_cached(monkeypatch, caplog):
    started = {task_id: asyncio.Event() for task_id in ("flaky", "ready")}
    fail_lookup = True

    async def lookup(owner, thread_id, task_id):
        assert (owner, thread_id) == ("owner", "parent")
        started[task_id].set()
        await started["ready" if task_id == "flaky" else "flaky"].wait()
        if task_id == "flaky" and fail_lookup:
            raise RuntimeError("database temporarily unavailable")
        return _worker_view(task_id)

    service = SimpleNamespace(background_view=AsyncMock(side_effect=lookup))
    monkeypatch.setattr(coordination_runtime, "_runtime", service)
    cache = OrderedDict()
    request = _request([_human("flaky", "ready")])

    first = await asyncio.wait_for(assemble_worker_references_request(request, cache=cache), timeout=5)
    assert [entry["task_id"] for entry in _entries(first.messages[0])] == ["ready"]
    assert "database temporarily unavailable" in caplog.text
    assert not cache

    fail_lookup = False
    retried = await assemble_worker_references_request(request, cache=cache)
    assert [entry["task_id"] for entry in _entries(retried.messages[0])] == ["flaky", "ready"]
    cached = await assemble_worker_references_request(request, cache=cache)
    assert cached.messages == retried.messages
    assert service.background_view.await_count == 4


def _worker_view(task_id):
    return {"task": {"id": task_id, "title": "Build", "status": "running"}, "execution": None, "assignment": None, "waiting_for_input": False}


def _clarification(request_id, *, reply_id=None):
    prompt = AIMessage(content="Which environment?", tool_calls=[{"name": "ask_clarification", "args": {}, "id": request_id}])
    receipt = ToolMessage(
        content="Which environment?",
        name="ask_clarification",
        tool_call_id=request_id,
        artifact={"human_input": {"kind": "human_input_request", "source": "ask_clarification", "request_id": request_id}},
    )
    reply = HumanMessage(
        id=f"reply-{request_id}",
        content="Staging",
        additional_kwargs={
            "hide_from_ui": True,
            "human_input_response": {
                "version": 1,
                "kind": "human_input_response",
                "source": "ask_clarification",
                "request_id": reply_id or request_id,
                "response_kind": "text",
                "value": "Staging",
            },
        },
    )
    return [prompt, receipt, reply]


@pytest.mark.parametrize("scenario", ["linked", "chained", "unlinked", "unlinked-chain", "completed", "completed-before-reply", "new-turn", "other-turn-receipt"])
@pytest.mark.asyncio
async def test_worker_references_follow_only_linked_clarification_replies(scenario, monkeypatch):
    service = SimpleNamespace(background_view=AsyncMock(return_value=_worker_view("task")))
    monkeypatch.setattr(coordination_runtime, "_runtime", service)
    first = _clarification("first", reply_id="unknown" if scenario in ("unlinked", "unlinked-chain") else None)
    messages = [_human("task"), *first]
    if scenario in ("chained", "unlinked-chain"):
        messages.extend(_clarification("second"))
    if scenario == "completed":
        messages.insert(1, AIMessage(content="Done with the worker"))
    if scenario == "completed-before-reply":
        messages.insert(-1, AIMessage(content="Done with the worker"))
    if scenario == "new-turn":
        messages.extend([AIMessage(content="Done"), HumanMessage(content="Start over")])
    if scenario == "other-turn-receipt":
        messages.insert(-1, HumanMessage(content="A different turn"))
    request = _request(messages)

    cache = OrderedDict()
    assembled = await assemble_worker_references_request(request, cache=cache)
    if scenario in ("linked", "chained"):
        assert assembled.messages[:-2] == messages[:-1]
        assert assembled.messages[-1] is messages[-1]
        assert [entry["task_id"] for entry in _entries(assembled.messages[-2])] == ["task"]
        again = await assemble_worker_references_request(request, cache=cache)
        assert again.messages == assembled.messages
        service.background_view.assert_awaited_once_with("owner", "parent", "task")
    else:
        assert assembled is request
        service.background_view.assert_not_awaited()
