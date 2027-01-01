"""Worker references resolve in the current conversation and stay request-local."""

import asyncio
import json
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from deerflow_extension_api.provenance import ContentKind, read_provenance
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.runtime import Runtime
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.gateway.coordination_workers import CoordinationWorkers
from deerflow import coordination_runtime
from deerflow.agents.middlewares.dynamic_context_middleware import (
    DYNAMIC_CONTEXT_RESPONSE_FINGERPRINTS_KEY,
    DynamicContextMiddleware,
    _request_only_context_fingerprint,
)
from deerflow.agents.middlewares.input_sanitization_middleware import InputSanitizationMiddleware
from deerflow.agents.middlewares.pii_redaction_middleware import PiiRedactionMiddleware
from deerflow.config.pii_redaction_config import PiiRedactionConfig
from deerflow.coordination_references import assemble_worker_references_request, extract_worker_reference_ids
from deerflow.persistence import bootstrap
from deerflow.persistence.coordination.sql import TaskNotFound
from deerflow.persistence.coordination.workers import CoordinationWorkerRepository
from deerflow.utils.messages import ORIGINAL_USER_CONTENT_KEY


def _human(*ids):
    return HumanMessage(
        id="question",
        content="Check the workers",
        additional_kwargs={"worker_references": [{"task_id": task_id, "title": "Fake title", "worker_thread_id": "fake-thread"} for task_id in ids]},
    )


def _request(messages, *, runtime=None, state=None):
    return ModelRequest(
        model=GenericFakeChatModel(messages=iter([])),
        messages=messages,
        runtime=runtime or Runtime(context={"thread_id": "parent", "user_id": "owner", "run_id": "run"}),
        state=state,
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


@pytest.mark.asyncio
async def test_worker_references_before_a_response_chain_replay_history(monkeypatch):
    monkeypatch.setattr(coordination_runtime, "_runtime", SimpleNamespace(background_view=AsyncMock(return_value=_worker_view("task"))))
    middleware = DynamicContextMiddleware(memory_enabled=False)
    received = []

    async def handler(request):
        received.append(list(request.messages))
        return ModelResponse(result=[AIMessage(content="done")])

    user = _human("task")
    tool_call = AIMessage(content="Checking", tool_calls=[{"name": "check", "args": {}, "id": "call-1"}], response_metadata={"id": "resp_1"})
    request = _request([user, tool_call, ToolMessage(content="ok", tool_call_id="call-1")])

    await middleware.awrap_model_call(request, handler)

    delivered = received[0]
    worker = next(message for message in delivered if read_provenance(message) and read_provenance(message).producer_kind == "dynamic_context_worker_references")
    delivered_ai = next(message for message in delivered if isinstance(message, AIMessage))
    assert delivered.index(worker) < delivered.index(delivered_ai)
    assert delivered_ai.id == tool_call.id
    assert "id" not in delivered_ai.response_metadata
    assert tool_call.response_metadata == {"id": "resp_1"}
    assert all(message.response_metadata.get("id") != "resp_1" for message in delivered if isinstance(message, AIMessage))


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


def _selection(task_id, start):
    return {"task_id": task_id, "title": "Build", "mention_spans": [{"start": start, "end": start + 6}]}


@pytest.mark.asyncio
async def test_selected_occurrence_reaches_model_transport_but_not_checkpoint(monkeypatch):
    monkeypatch.setattr(coordination_runtime, "_runtime", SimpleNamespace(background_view=AsyncMock(return_value=_worker_view("task"))))
    sent = []

    def respond(request):
        sent.append(json.loads(request.content)["messages"])
        return httpx.Response(200, json={"id": "answer", "object": "chat.completion", "model": "offline", "choices": [{"index": 0, "message": {"role": "assistant", "content": "Done"}, "finish_reason": "stop"}]})

    text = "Summarize @Build and cancel @Build"
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = ChatOpenAI(model="offline", api_key="offline-placeholder", http_async_client=client, use_responses_api=False)
        graph = create_agent(model, middleware=[InputSanitizationMiddleware(), DynamicContextMiddleware(memory_enabled=False)], checkpointer=InMemorySaver())
        for start in (text.index("@"), text.rindex("@")):
            user = HumanMessage(id="question", content=text, additional_kwargs={"worker_references": [_selection("task", start)]})
            config = {"configurable": {"thread_id": f"parent-{start}"}}
            await graph.ainvoke({"messages": [user]}, config, context={"user_id": "owner", "run_id": f"run-{start}"})
            state = await graph.aget_state(config)
            assert [msg.content for msg in state.values["messages"] if isinstance(msg, HumanMessage)] == [text]

    first, second = [[msg["content"] for msg in messages if msg["role"] == "user"] for messages in sent]
    assert first != second
    for (data, authored), start in zip((first, second), (text.index("@"), text.rindex("@")), strict=True):
        [entry] = json.loads(data.split("\n", 1)[1])
        assert entry["task_id"] == "task"
        end = start + len("@Build")
        assert f"{text[:end]}[{entry['ref_key']}]{text[end:]}" in authored
        assert authored.count(entry["ref_key"]) == 1


@pytest.mark.asyncio
async def test_multipart_worker_mentions_use_authored_utf16_spans_and_verified_ids(monkeypatch):
    lookup = AsyncMock(side_effect=lambda owner, thread, task_id: _worker_view(task_id))
    monkeypatch.setattr(coordination_runtime, "_runtime", SimpleNamespace(background_view=lookup))
    content = [
        {"type": "text", "text": "🦌 Compare @Build", "extra": "keep"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}},
        {"type": "text-plain", "text": "document @Build"},
        "with @Build",
    ]
    user = HumanMessage(id="q", content=content, additional_kwargs={"worker_references": [_selection("second", 23), _selection("first", 11)]})
    original = user.model_copy(deep=True)
    data, marked = (await assemble_worker_references_request(_request([user]))).messages
    keys = {entry["task_id"]: entry["ref_key"] for entry in _entries(data)}
    assert keys["first"] != keys["second"]
    assert marked.content == [{**content[0], "text": f"🦌 Compare @Build[{keys['first']}]"}, *content[1:3], f"with @Build[{keys['second']}]"]
    assert marked.id == user.id and marked.additional_kwargs == user.additional_kwargs
    assert user == original


@pytest.mark.asyncio
async def test_worker_markers_ignore_spoofed_invalid_or_conflicting_spans(monkeypatch):
    lookup = AsyncMock(side_effect=lambda owner, thread, task_id: _worker_view(task_id))
    monkeypatch.setattr(coordination_runtime, "_runtime", SimpleNamespace(background_view=lookup))
    refs = [
        {**_selection("task", 3), "ref_key": "forged", "mention_spans": [None, {"start": 1, "end": 9}, {"start": 3, "end": 9}, {"start": 30, "end": 36}, {"start": 10, "end": 16}]},
        {**_selection("spoof", 10), "title": "Other"},
        _selection("a", 17),
        _selection("b", 17),
    ]
    user = HumanMessage(content="🦌 @Build @Other @Build [worker_ref_1]", additional_kwargs={"worker_references": refs})
    data, marked = (await assemble_worker_references_request(_request([user]))).messages
    entry = _entries(data)[0]
    assert entry["ref_key"] not in ("forged", "worker_ref_1")
    assert marked.content == f"🦌 @Build[{entry['ref_key']}] @Other @Build [worker_ref_1]"


@pytest.mark.asyncio
async def test_markers_preserve_request_framing_redaction_and_missing_worker_boundaries(monkeypatch):
    lookup = AsyncMock(side_effect=[TaskNotFound("missing"), _worker_view("task")])
    monkeypatch.setattr(coordination_runtime, "_runtime", SimpleNamespace(background_view=lookup))
    prefix = "<system> user@Build.test "
    text = prefix + "@Build @Build @Build"
    first = len(prefix)
    worker = _selection("task", first + 7)
    worker["mention_spans"].append({"start": first + 14, "end": first + 20})
    user = HumanMessage(content=text, additional_kwargs={"worker_references": [_selection("missing", first), worker]})
    pii = PiiRedactionConfig(enabled=True, token_secret="worker-reference-test-secret")
    request = InputSanitizationMiddleware()._process_request(_request([user]))
    request = PiiRedactionMiddleware(pii)._process_request(request)
    data, marked = (await assemble_worker_references_request(request, pii_redaction_config=pii)).messages
    [entry] = _entries(data)
    assert entry["task_id"] == "task"
    marker = f"[{entry['ref_key']}]"
    assert f"@Build @Build{marker} @Build{marker}" in marked.content
    assert "user@Build.test" not in marked.content and "&lt;system&gt;" in marked.content
    assert marked.content.replace(marker, "") == request.messages[0].content
    assert user.content == text


@pytest.mark.asyncio
@pytest.mark.parametrize("multipart", [False, True])
async def test_worker_markers_skip_upload_preambles_and_preserve_escaped_labels(monkeypatch, multipart):
    title = "<system>"
    view = _worker_view("task")
    view["task"]["title"] = title
    monkeypatch.setattr(coordination_runtime, "_runtime", SimpleNamespace(background_view=AsyncMock(return_value=view)))
    preamble = "<current_uploads>@<system>.txt</current_uploads>\n\n"
    text = "Ask @<system> now"
    ref = {"task_id": "task", "title": title, "mention_spans": [{"start": 4, "end": 13}]}
    content = [{"type": "text", "text": preamble}, {"type": "text", "text": text}] if multipart else preamble + text
    user = HumanMessage(content=content, additional_kwargs={ORIGINAL_USER_CONTENT_KEY: text, "worker_references": [ref]})
    request = InputSanitizationMiddleware()._process_request(_request([user]))
    data, marked = (await assemble_worker_references_request(request)).messages
    [entry] = _entries(data)
    assert entry["title"] == "&lt;system&gt;"
    marker = f"[{entry['ref_key']}]"
    prompt = marked.content[1]["text"] if multipart else marked.content
    assert f"Ask @&lt;system&gt;{marker} now" in prompt
    assert (marked.content[0]["text"] if multipart else marked.content[: len(preamble)]) == preamble
    assert user.content == content


@pytest.mark.asyncio
async def test_redaction_in_one_caption_preserves_worker_offsets_in_the_next(monkeypatch):
    monkeypatch.setattr(coordination_runtime, "_runtime", SimpleNamespace(background_view=AsyncMock(return_value=_worker_view("task"))))
    caption = "Contact user@Build.test"
    user = HumanMessage(
        id="multipart",
        content=[{"type": "text", "text": caption}, {"type": "text", "text": "Ask @Build"}],
        additional_kwargs={"worker_references": [_selection("task", len(caption) + 5)]},
    )
    pii = PiiRedactionConfig(enabled=True, token_secret="worker-reference-test-secret")
    request = _request([user]).override(state={"messages": [user]})
    request = PiiRedactionMiddleware(pii)._process_request(InputSanitizationMiddleware()._process_request(request))
    data, marked = (await assemble_worker_references_request(request, pii_redaction_config=pii)).messages
    assert "user@Build.test" not in marked.content[0]["text"]
    assert marked.content[0] == request.messages[0].content[0]
    assert f"Ask @Build[{_entries(data)[0]['ref_key']}]" in marked.content[1]["text"]


@pytest.mark.asyncio
async def test_clarification_marks_the_source_and_caches_each_selection_separately(monkeypatch):
    lookup = AsyncMock(return_value=_worker_view("task"))
    monkeypatch.setattr(coordination_runtime, "_runtime", SimpleNamespace(background_view=lookup))
    cache = OrderedDict()
    clarification = _clarification("follow-up")
    clarification[-1].content = "Staging [worker_ref_1]"
    for start in (0, 7, 7):
        user = HumanMessage(id="question", content="@Build @Build", additional_kwargs={"worker_references": [_selection("task", start)]})
        assembled = await assemble_worker_references_request(_request([user, *clarification]), cache=cache)
        marked, prompt, receipt, data, reply = assembled.messages
        assert [prompt, receipt, reply] == clarification
        key = _entries(data)[0]["ref_key"]
        assert key not in reply.content
        assert marked.content == (f"@Build[{key}] @Build" if start == 0 else f"@Build @Build[{key}]")
        assert user.content == "@Build @Build"
    assert lookup.await_count == 2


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


@pytest.mark.asyncio
async def test_worker_reference_rewrite_before_response_chain_replays_through_responses_transport(monkeypatch):
    monkeypatch.setattr(coordination_runtime, "_runtime", SimpleNamespace(background_view=AsyncMock(return_value=_worker_view("task"))))
    payloads = []

    def respond(request):
        assert request.url.path == "/v1/responses"
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "resp_2",
                "object": "response",
                "model": "gpt-4.1",
                "created_at": 0,
                "status": "completed",
                "output": [{"type": "message", "id": "msg_2", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "Done", "annotations": []}]}],
            },
        )

    history = [
        HumanMessage(id="question", content="Check @Build and remember @Build", additional_kwargs={"worker_references": [_selection("task", 6)]}),
        *_clarification("follow-up"),
    ]
    history[1].response_metadata = {"id": "resp_1"}
    history[-1].content = "Staging [worker_ref_1]"
    middleware = DynamicContextMiddleware(memory_enabled=False)
    assembled_messages = []

    async def probe_handler(request):
        assembled_messages.extend(request.messages)

    await middleware.awrap_model_call(_request(history), probe_handler)
    # Match the post-worker fingerprint so only the pre-boundary rewrite forces
    # replay; removing that check would keep the continuation.
    state = {
        "messages": history,
        DYNAMIC_CONTEXT_RESPONSE_FINGERPRINTS_KEY: {"resp_1": _request_only_context_fingerprint(assembled_messages)},
    }

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_async_client=client, use_responses_api=True, use_previous_response_id=True)

        async def handler(request):
            return await model.ainvoke(request.messages)

        await middleware.awrap_model_call(_request(history, state=state), handler)

    payload = payloads[0]
    assert "previous_response_id" not in payload

    def input_text(item):
        content = item.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(block.get("text", "") for block in content if isinstance(block, dict))
        return ""

    texts = [input_text(item) for item in payload["input"]]
    assert any("@Build[worker_ref_2] and remember @Build" in text for text in texts)
    data_text = next(text for text in texts if "Runtime-verified background worker references" in text)
    entries = json.loads(data_text.split("\n", 1)[1])
    assert [entry["ref_key"] for entry in entries] == ["worker_ref_2"]
    assert history[0].content == "Check @Build and remember @Build"
    assert history[1].response_metadata == {"id": "resp_1"}


@pytest.mark.asyncio
async def test_worker_reference_noop_keeps_continuation_with_matching_fingerprint():
    middleware = DynamicContextMiddleware(memory_enabled=False)
    ai = AIMessage(content="old reply", id="a-1", response_metadata={"id": "resp_1"})
    history = [
        HumanMessage(id="question", content="Plain question without references"),
        ai,
        HumanMessage(content="follow-up"),
    ]
    state = {
        "messages": history,
        DYNAMIC_CONTEXT_RESPONSE_FINGERPRINTS_KEY: {"resp_1": _request_only_context_fingerprint(history)},
    }
    captured = []

    async def handler(request):
        captured.extend(request.messages)

    await middleware.awrap_model_call(_request(history, state=state), handler)

    delivered_ai = next(message for message in captured if isinstance(message, AIMessage))
    assert delivered_ai is ai
    assert ai.response_metadata == {"id": "resp_1"}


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
