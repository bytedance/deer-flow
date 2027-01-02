"""Unit tests for ViewImageMiddleware.

Tests cover the middleware's ability to inject image details (including base64
payloads) into the model request, triggered only when the previous assistant
turn contained `view_image` tool calls that have all been completed with
corresponding ToolMessages.

Covered behavior:
- `_get_last_assistant_message` returns the most recent AIMessage (or None).
- `_has_view_image_tool` only matches assistant messages with `view_image` tool calls.
- `_all_tools_completed` verifies every tool call id has a matching ToolMessage.
- `_create_image_details_message` produces correctly structured content blocks,
  reading image files on-demand from disk (no base64 stored in state).
- `_should_inject_image_message` gates injection on all preconditions, including
  deduplication when an image-details message is already in the request.
- `_inject` rebuilds the request's image context: it sweeps out any copy left
  in the message list by an interrupted run before deciding whether to append a
  freshly built one.
- `wrap_model_call` and `awrap_model_call` expose the same behavior sync/async,
  handing the payload to the model without ever writing it to state — so no
  checkpoint retains it, even if the run is interrupted mid-call.
"""

import base64
import hashlib
import json
import os
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest
from langchain.tools import tool
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from PIL import Image
from support.symlinks import symlink_or_skip

from deerflow.agents.middlewares.dynamic_context_middleware import DynamicContextMiddleware
from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware
from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
from deerflow.agents.middlewares.view_image_middleware import (
    _IMAGE_CONTEXT_MESSAGE_MARKER_KEY,
    ViewImageMiddleware,
)
from deerflow.agents.thread_state import get_thread_state_schema, merge_viewed_images, normalize_middleware_state_schemas
from deerflow.config.paths import Paths
from deerflow.runtime.checkpoint_mode import inject_checkpoint_mode
from deerflow.storage import BlobRef
from deerflow.tools.builtins.view_image_tool import VIEW_IMAGE_SUCCESS_TEXT, view_image_tool


@pytest.fixture
def budget_image_runtime(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: None)
    outputs = paths.sandbox_outputs_dir("thread-test", user_id="user-test")
    outputs.mkdir(parents=True)
    payloads = {}
    for index in range(5):
        buffer = BytesIO()
        Image.new("RGB", (2, 2), (index * 40, 80, 160)).save(buffer, format="PNG")
        payloads[f"/mnt/user-data/outputs/{index}.png"] = buffer.getvalue()
        (outputs / f"{index}.png").write_bytes(buffer.getvalue())
    runtime = SimpleNamespace(
        state={"thread_data": {"outputs_path": str(outputs)}},
        context={"user_id": "user-test", "thread_id": "thread-test"},
        config={},
    )
    return runtime, payloads


def _view_budget_image(runtime, image_path, call_id):
    result = view_image_tool.func(runtime=runtime, image_path=image_path, tool_call_id=call_id)
    assert result.update["messages"][0].content == "Successfully read image"
    runtime.state["viewed_images"] = merge_viewed_images(runtime.state.get("viewed_images"), result.update["viewed_images"])
    request = _model_request([AIMessage(content="", tool_calls=[_view_image_call(call_id, image_path)]), *result.update["messages"]])
    return request.override(state={**runtime.state, "messages": request.messages}, runtime=runtime)


async def _capture_budget_request(request, use_async):
    seen = []

    def handler(prepared):
        seen.append(prepared)
        return AIMessage(content="ok")

    async def async_handler(prepared):
        return handler(prepared)

    middleware = ViewImageMiddleware()
    if use_async:
        await middleware.awrap_model_call(request, async_handler)
    else:
        middleware.wrap_model_call(request, handler)
    assert len(seen) == 1
    assert _image_context_messages(request.messages) == []
    assert _image_context_messages(request.state["messages"]) == []
    return _image_urls(seen[0])


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("budget_delta", [0, -1], ids=["exact-fit", "one-byte-short"])
async def test_cumulative_image_bytes_reach_model_within_budget(budget_image_runtime, monkeypatch, use_async, budget_delta):
    from deerflow.agents.middlewares import view_image_middleware as module

    runtime, payloads = budget_image_runtime
    selected_paths = list(payloads)[:3]
    for index, path in enumerate(selected_paths):
        request = _view_budget_image(runtime, path, f"view-{index}")
    encoded = [base64.b64encode(payloads[path]).decode("ascii") for path in selected_paths]
    budget = len(encoded[1]) + len(encoded[2]) + budget_delta
    assert all(len(data) <= budget for data in encoded)
    # Add attributes on the unfixed baseline too: RED must be behavioral,
    # not an AttributeError caused by a missing budget constant.
    monkeypatch.setattr(module, "_MAX_CONTEXT_IMAGES", 4, raising=False)
    monkeypatch.setattr(module, "_MAX_CONTEXT_BASE64_BYTES", budget, raising=False)
    reads = []
    original_open = open

    def record_open(file, *args, **kwargs):
        if isinstance(file, (str, Path)) and Path(file).suffix == ".png":
            reads.append(Path(file).name)
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", record_open)
    urls = await _capture_budget_request(request, use_async)
    expected = selected_paths[1:] if budget_delta == 0 else selected_paths[2:]
    actual = [url.split(",", 1)[1] for url in urls]
    assert sum(len(data) for data in actual) <= budget
    assert [base64.b64decode(data) for data in actual] == [payloads[path] for path in expected]
    assert reads == [Path(path).name for path in reversed(expected)]


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True])
async def test_revisited_image_returns_to_model_context(budget_image_runtime, use_async):
    runtime, payloads = budget_image_runtime
    paths = list(payloads)
    for index, path in enumerate(paths):
        request = _view_budget_image(runtime, path, f"initial-{index}")
    before = await _capture_budget_request(request, use_async)
    assert [base64.b64decode(url.split(",", 1)[1]) for url in before] == [payloads[path] for path in paths[1:]]
    saved = runtime.state["viewed_images"]
    request = _view_budget_image(runtime, paths[0], "revisit-oldest")
    after = await _capture_budget_request(request, use_async)
    assert [base64.b64decode(url.split(",", 1)[1]) for url in after] == [payloads[path] for path in [*paths[2:], paths[0]]]
    assert runtime.state["viewed_images"] == saved
    assert list(saved) == paths


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("same_turn", [False, True], ids=["new-turn", "same-turn"])
async def test_failed_view_image_batch_respects_turn_boundary(budget_image_runtime, use_async, same_turn):
    """A later failed batch keeps A visible only if the user turn has not changed (#9756)."""
    runtime, payloads = budget_image_runtime
    image_a = next(iter(payloads))
    first = _view_budget_image(runtime, image_a, "a")
    first_urls = await _capture_budget_request(first, use_async)
    assert [base64.b64decode(url.split(",", 1)[1]) for url in first_urls] == [payloads[image_a]]

    path = "/mnt/user-data/outputs/B.png"
    result = view_image_tool.func(runtime=runtime, image_path=path, tool_call_id="b")
    error = result.update["messages"][0]
    assert error.status == "error"
    messages = [
        HumanMessage(content="Compare A and B"),
        *first.messages,
        *([] if same_turn else [AIMessage(content="Done"), HumanMessage(content="View B.png")]),
        AIMessage(content="", tool_calls=[_view_image_call("b", path)]),
        error,
    ]
    request = first.override(messages=messages, state={**runtime.state, "messages": messages})
    assert await _capture_budget_request(request, use_async) == (first_urls if same_turn else [])
    assert list(runtime.state["viewed_images"]) == [image_a]


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
async def test_mixed_view_image_batch_keeps_image_context(budget_image_runtime, use_async):
    """A batch with at least one successful read keeps the existing
    multi-image behavior, including images from earlier turns (#9756)."""
    runtime, payloads = budget_image_runtime
    paths = list(payloads)
    first = _view_budget_image(runtime, paths[0], "a")
    assert await _capture_budget_request(first, use_async)

    missing = "/mnt/user-data/outputs/B-missing.png"
    ok_result = view_image_tool.func(runtime=runtime, image_path=paths[1], tool_call_id="b")
    assert ok_result.update["messages"][0].content == "Successfully read image"
    runtime.state["viewed_images"] = merge_viewed_images(runtime.state.get("viewed_images"), ok_result.update["viewed_images"])
    error_result = view_image_tool.func(runtime=runtime, image_path=missing, tool_call_id="c")
    error = error_result.update["messages"][0]
    assert error.status == "error"
    messages = [
        *first.messages,
        AIMessage(content="Done"),
        HumanMessage(content="View both"),
        AIMessage(content="", tool_calls=[_view_image_call("b", paths[1]), _view_image_call("c", missing)]),
        ok_result.update["messages"][0],
        error,
    ]
    request = first.override(messages=messages, state={**runtime.state, "messages": messages})
    urls = await _capture_budget_request(request, use_async)
    assert [base64.b64decode(url.split(",", 1)[1]) for url in urls] == [payloads[paths[0]], payloads[paths[1]]]


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("failure", ["corrupt.png", "unsupported.txt", "directory.png", "missing.png"])
async def test_failed_image_read_in_new_turn_does_not_reinject_history(budget_image_runtime, use_async, failure):
    """Both native and normalized errors from real tool calls keep old A out."""
    runtime, payloads = budget_image_runtime
    outputs = Path(runtime.state["thread_data"]["outputs_path"])
    (outputs / "corrupt.png").write_bytes(b"not a PNG")
    (outputs / "unsupported.txt").write_bytes(b"text")
    (outputs / "directory.png").mkdir()
    image_a = next(iter(payloads))
    calls = [_view_image_call("a", image_a), None, _view_image_call("b", f"/mnt/user-data/outputs/{failure}"), None]
    requests, states = await _run_image_graph(runtime, calls, [HumanMessage(content="Read A", id="turn-a"), HumanMessage(content="Read B", id="turn-b")], use_async)
    assert _wire_images(requests[1]) == [payloads[image_a]]
    assert _wire_images(requests[2]) == []
    assert _wire_images(requests[3]) == []
    assert set(states[-1]["viewed_images"]) == {image_a}
    assert states[-1]["viewed_images"][image_a]["viewed_turn_id"] == "turn-a"
    failed = next(message for message in states[-1]["messages"] if isinstance(message, ToolMessage) and message.tool_call_id == "b")
    assert failed.additional_kwargs[TOOL_META_KEY]["status"] == "error"


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
async def test_successful_image_read_survives_real_same_turn_compaction(budget_image_runtime, use_async):
    runtime, payloads = budget_image_runtime
    image_a = next(iter(payloads))
    calls = [
        _view_image_call("a", image_a),
        *[{"id": f"filler-{i}", "name": "large_result", "args": {}} for i in range(9)],
        _view_image_call("b", "/mnt/user-data/outputs/missing.png"),
        None,
        _view_image_call("c", "/mnt/user-data/outputs/still-missing.png"),
        None,
    ]
    requests, states = await _run_image_graph(runtime, calls, [HumanMessage(content="Read A then B", id="turn-a"), HumanMessage(content="Read C", id="turn-c")], use_async, compact=True)
    assert _wire_images(requests[1]) == [payloads[image_a]]
    after_b = requests[-3]
    assert any(message["role"] == "tool" and message["tool_call_id"] == "b" for message in after_b)
    assert not any(message["role"] == "tool" and message["tool_call_id"] == "a" for message in after_b)
    assert not any(isinstance(message, ToolMessage) and message.tool_call_id == "a" for message in states[0]["messages"])
    assert states[0]["summary_text"]
    assert any(isinstance(message, HumanMessage) and message.id == "turn-a" for message in states[0]["messages"])
    assert _wire_images(after_b) == [payloads[image_a]]
    assert _wire_images(requests[-1]) == []
    assert set(states[-1]["viewed_images"]) == {image_a}
    assert states[-1]["viewed_images"][image_a]["viewed_turn_id"] == "turn-a"


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
async def test_parallel_image_batches_and_revisit_keep_correct_turn_context(budget_image_runtime, use_async):
    runtime, payloads = budget_image_runtime
    image_a, image_c = list(payloads)[:2]
    missing = "/mnt/user-data/outputs/missing.png"
    calls = [
        _view_image_call("a", image_a),
        None,
        [_view_image_call("revisit", image_a), _view_image_call("c", image_c), _view_image_call("b", missing)],
        _view_image_call("d", missing),
        None,
        [_view_image_call("e", missing), _view_image_call("f", missing), {"id": "other", "name": "large_result", "args": {}}],
        None,
    ]
    turns = [HumanMessage(content="Read A", id="turn-a"), HumanMessage(content="Read A, B and C", id="turn-b"), HumanMessage(content="Read missing files", id="turn-c")]
    requests, states = await _run_image_graph(runtime, calls, turns, use_async)
    assert _wire_images(requests[1]) == [payloads[image_a]]
    assert sorted(_wire_images(requests[3])) == sorted([payloads[image_a], payloads[image_c]])
    assert sorted(_wire_images(requests[4])) == sorted([payloads[image_a], payloads[image_c]])
    assert _wire_images(requests[-1]) == []
    assert set(states[-1]["viewed_images"]) == {image_a, image_c}
    assert all(image["viewed_turn_id"] == "turn-b" for image in states[-1]["viewed_images"].values())


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("checkpoint_mode", ["full", "delta"])
async def test_image_turn_evidence_survives_checkpoint_resume(budget_image_runtime, use_async, checkpoint_mode):
    runtime, payloads = budget_image_runtime
    image_a = next(iter(payloads))
    calls = [_view_image_call("a", image_a), _view_image_call("b", "/mnt/user-data/outputs/missing.png"), None]
    requests, states = await _run_image_graph(runtime, calls, [HumanMessage(content="Read A and B", id="turn-a")], use_async, interrupt_after_tools=True, checkpoint_mode=checkpoint_mode, dynamic_context=True)
    assert _wire_images(requests[1]) == [payloads[image_a]]
    assert _wire_images(requests[2]) == [payloads[image_a]]
    # Dynamic context swaps the first user message ID before tools run.
    assert states[0]["viewed_images"][image_a]["viewed_turn_id"] == "turn-a__user"


def _wire_images(messages):
    return [base64.b64decode(block["image_url"]["url"].split(",", 1)[1]) for message in messages if isinstance(message.get("content"), list) for block in message["content"] if block.get("type") == "image_url"]


async def _run_image_graph(runtime, calls, turns, use_async, *, compact=False, interrupt_after_tools=False, checkpoint_mode="full", dynamic_context=False):
    """Real graph and SDK; only the provider responses and large tool data are scripted."""
    requests = []
    states = []

    @tool
    def large_result() -> str:
        """Return a large tool result to force context compaction."""
        return "log entry " * 2400

    def respond(request):
        requests.append(json.loads(request.content)["messages"])
        call = calls[len(requests) - 1]
        reply = {"role": "assistant", "content": "Done" if call is None else None}
        if call is not None:
            batch = call if isinstance(call, list) else [call]
            reply["tool_calls"] = [{"id": item["id"], "type": "function", "function": {"name": item["name"], "arguments": json.dumps(item["args"])}} for item in batch]
        return httpx.Response(200, json={"id": "offline", "object": "chat.completion", "created": 1, "model": "offline", "choices": [{"index": 0, "message": reply, "finish_reason": "stop" if call is None else "tool_calls"}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as async_client:
            model = ChatOpenAI(model="offline", api_key="offline-placeholder", base_url="https://offline.invalid/v1", http_client=client, http_async_client=async_client, use_responses_api=False, max_retries=0)
            middleware = [ToolErrorHandlingMiddleware(), ViewImageMiddleware()]
            if compact:
                summary_model = FakeMessagesListChatModel(responses=[AIMessage(content="Compacted earlier tool results")])
                middleware.insert(0, DeerFlowSummarizationMiddleware(model=summary_model, trigger=("tokens", 32_000), keep=("messages", 10), token_counter=count_tokens_approximately))
            if dynamic_context:
                middleware.insert(0, DynamicContextMiddleware(memory_enabled=False))
            graph = create_agent(
                model,
                tools=[view_image_tool, large_result],
                middleware=normalize_middleware_state_schemas(middleware, checkpoint_mode, 2),
                state_schema=get_thread_state_schema(checkpoint_mode, 2),
                checkpointer=InMemorySaver(),
                interrupt_after=["tools"] if interrupt_after_tools else None,
            )
            config = {"configurable": {"thread_id": runtime.context["thread_id"]}}
            inject_checkpoint_mode(config, checkpoint_mode)
            for turn in turns:
                state = {"thread_data": runtime.state["thread_data"], "messages": [turn]}
                result = await graph.ainvoke(state, config, context=runtime.context) if use_async else graph.invoke(state, config, context=runtime.context)
                if interrupt_after_tools:
                    while True:
                        snapshot = await graph.aget_state(config) if use_async else graph.get_state(config)
                        if not snapshot.next:
                            break
                        result = await graph.ainvoke(None, config, context=runtime.context) if use_async else graph.invoke(None, config, context=runtime.context)
                states.append(result)
    assert len(requests) == len(calls)
    return requests, states


def _view_image_call(call_id: str = "call_1", path: str = "/mnt/user-data/uploads/img.png") -> dict:
    return {"name": "view_image", "id": call_id, "args": {"image_path": path}}


def _other_tool_call(call_id: str = "call_other", name: str = "bash") -> dict:
    return {"name": name, "id": call_id, "args": {"command": "ls"}}


def _model_request(messages: list[AnyMessage], viewed_images: dict | None = None) -> ModelRequest:
    """Build a real ModelRequest so `.override()` behaves as it does in the graph."""
    return ModelRequest(
        model=FakeMessagesListChatModel(responses=[AIMessage(content="ok")]),
        messages=list(messages),
        system_message=None,
        tool_choice=None,
        tools=[],
        response_format=None,
        state={"messages": list(messages), "viewed_images": viewed_images or {}},
        runtime=MagicMock(),
        model_settings={},
    )


class _CaptureChatMessages(BaseCallbackHandler):
    def __init__(self):
        self.messages = []

    def on_chat_model_start(self, serialized, messages, **kwargs):
        self.messages = messages[0]


def _image_context_messages(messages: list[AnyMessage]) -> list[HumanMessage]:
    return [message for message in messages if isinstance(message, HumanMessage) and message.id and message.id.startswith("view-image-context:")]


def _make_viewed_image(tmp_path, filename="img.png", mime_type="image/png", data=b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
    """Create a real image file and return viewed_images metadata dict."""
    img_path = tmp_path / filename
    img_path.write_bytes(data)
    return {
        "mime_type": mime_type,
        "size": len(data),
        "actual_path": str(img_path),
    }


def _authorized_host_view(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    outputs = paths.sandbox_outputs_dir("thread-test", user_id="user-test")
    outputs.mkdir(parents=True)
    virtual_path = "/mnt/user-data/outputs/img.png"
    return virtual_path, _make_viewed_image(outputs)


def _blob_backed_request(monkeypatch):
    from deerflow.authz import sandbox_authz

    image_bytes = b"\x89PNG\r\n\x1a\nshared-model-image"
    ref = BlobRef(
        sha256=hashlib.sha256(image_bytes).hexdigest(),
        size=len(image_bytes),
        kind="viewed-image",
        content_type="image/png",
    )

    class SharedStore:
        def get_bytes(self, requested: BlobRef) -> bytes:
            assert requested == ref
            return image_bytes

    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: SharedStore())
    monkeypatch.setattr(sandbox_authz, "authorize_sandbox_execution", lambda **kwargs: None)
    virtual_path = "/mnt/user-data/outputs/shared.png"
    assistant = AIMessage(content="", tool_calls=[_view_image_call("c1", virtual_path)])
    request = _model_request(
        [assistant, ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1")],
        {
            virtual_path: {
                "mime_type": "image/png",
                "size": len(image_bytes),
                "actual_path": "Z:/writer-only/shared.png",
                "sha256": ref.sha256,
                "blob_ref": ref.model_dump(exclude_none=True),
            }
        },
    )
    request.runtime.context = {"user_id": "user-test", "thread_id": "thread-test"}
    return request, "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")


class TestGetLastAssistantMessage:
    def test_returns_none_on_empty_list(self):
        mw = ViewImageMiddleware()
        assert mw._get_last_assistant_message([]) is None

    def test_returns_none_when_no_ai_message(self):
        mw = ViewImageMiddleware()
        messages = [
            SystemMessage(content="sys"),
            HumanMessage(content="hi"),
        ]
        assert mw._get_last_assistant_message(messages) is None

    def test_returns_most_recent_ai_message(self):
        mw = ViewImageMiddleware()
        older = AIMessage(content="older")
        newer = AIMessage(content="newer")
        messages = [HumanMessage(content="q"), older, HumanMessage(content="q2"), newer]
        assert mw._get_last_assistant_message(messages) is newer


class TestHasViewImageTool:
    def test_returns_false_when_tool_calls_attr_missing(self):
        """Exercise the `not hasattr(message, "tool_calls")` guard.

        AIMessage always has a `tool_calls` attribute, so we use a plain
        object that truly lacks the attribute to cover this branch.
        """
        mw = ViewImageMiddleware()
        msg = SimpleNamespace(content="just text")  # no tool_calls attribute
        assert not hasattr(msg, "tool_calls")  # precondition
        assert mw._has_view_image_tool(msg) is False

    def test_returns_false_when_ai_message_has_no_tool_calls(self):
        """AIMessage without tool_calls kwarg defaults to an empty list."""
        mw = ViewImageMiddleware()
        msg = AIMessage(content="just text")
        assert mw._has_view_image_tool(msg) is False

    def test_returns_false_when_tool_calls_empty(self):
        mw = ViewImageMiddleware()
        msg = AIMessage(content="", tool_calls=[])
        assert mw._has_view_image_tool(msg) is False

    def test_returns_true_when_view_image_present(self):
        mw = ViewImageMiddleware()
        msg = AIMessage(content="", tool_calls=[_view_image_call()])
        assert mw._has_view_image_tool(msg) is True

    def test_returns_true_when_view_image_mixed_with_others(self):
        mw = ViewImageMiddleware()
        msg = AIMessage(
            content="",
            tool_calls=[_other_tool_call(), _view_image_call(call_id="call_vi")],
        )
        assert mw._has_view_image_tool(msg) is True

    def test_returns_false_when_only_other_tools(self):
        mw = ViewImageMiddleware()
        msg = AIMessage(content="", tool_calls=[_other_tool_call()])
        assert mw._has_view_image_tool(msg) is False


class TestAllToolsCompleted:
    def test_returns_false_when_no_tool_calls(self):
        mw = ViewImageMiddleware()
        assistant = AIMessage(content="", tool_calls=[])
        assert mw._all_tools_completed([assistant], assistant) is False

    def test_returns_true_when_all_completed(self):
        mw = ViewImageMiddleware()
        assistant = AIMessage(
            content="",
            tool_calls=[_view_image_call("c1"), _view_image_call("c2", "/p2.png")],
        )
        messages = [
            assistant,
            ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1"),
            ToolMessage(content="ok", tool_call_id="c2"),
        ]
        assert mw._all_tools_completed(messages, assistant) is True

    def test_returns_false_when_some_tool_call_unanswered(self):
        mw = ViewImageMiddleware()
        assistant = AIMessage(
            content="",
            tool_calls=[_view_image_call("c1"), _view_image_call("c2", "/p2.png")],
        )
        messages = [assistant, ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1")]
        assert mw._all_tools_completed(messages, assistant) is False

    def test_returns_false_when_assistant_not_in_messages(self):
        mw = ViewImageMiddleware()
        assistant = AIMessage(content="", tool_calls=[_view_image_call("c1")])
        # assistant is not part of the list, so messages.index() will raise and be caught
        messages = [HumanMessage(content="hi")]
        assert mw._all_tools_completed(messages, assistant) is False

    def test_ignores_tool_messages_before_assistant(self):
        mw = ViewImageMiddleware()
        assistant = AIMessage(content="", tool_calls=[_view_image_call("c1")])
        # A stale ToolMessage with matching id appears BEFORE the assistant turn.
        # It should not count — only ToolMessages after the assistant close the call.
        messages = [
            ToolMessage(content="stale", tool_call_id="c1"),
            assistant,
        ]
        assert mw._all_tools_completed(messages, assistant) is False


class TestCreateImageDetailsMessage:
    def test_keeps_recent_images_within_count_and_byte_budget(self, tmp_path, monkeypatch):
        from deerflow.agents.middlewares import view_image_middleware as module

        monkeypatch.setattr(module, "_MAX_CONTEXT_IMAGES", 2)
        monkeypatch.setattr(module, "_MAX_CONTEXT_BASE64_BYTES", 16)
        viewed = {f"/{name}.png": _make_viewed_image(tmp_path, f"{name}.png", data=b"123456") for name in ("old", "middle", "new")}
        reads = []

        def read(_cls, _state, image_path, *_args, **_kwargs):
            reads.append(image_path)
            return "data:image/png;base64,MTIzNDU2"

        monkeypatch.setattr(ViewImageMiddleware, "_read_image_as_data_url", classmethod(read))
        blocks = ViewImageMiddleware()._create_image_details_message({"viewed_images": viewed})

        assert reads == ["/new.png", "/middle.png"]
        assert [block["type"] for block in blocks].count("image_url") == 2
        assert "Omitted viewed images: 1." in str(blocks)

    @pytest.mark.parametrize("omitted_count", [1, 2])
    def test_skips_oversized_image_without_reading_it(self, tmp_path, monkeypatch, omitted_count):
        from deerflow.agents.middlewares import view_image_middleware as module

        monkeypatch.setattr(module, "_MAX_CONTEXT_BASE64_BYTES", 8)
        viewed = {f"/large-{i}.png": _make_viewed_image(tmp_path, f"large-{i}.png", data=b"1234567") for i in range(omitted_count)}
        monkeypatch.setattr(
            ViewImageMiddleware,
            "_read_image_as_data_url",
            lambda *_args, **_kwargs: pytest.fail("oversized image was read"),
        )
        blocks = ViewImageMiddleware()._create_image_details_message({"viewed_images": viewed})
        assert all(block["type"] != "image_url" for block in blocks)
        assert f"Omitted viewed images: {omitted_count}." in str(blocks)

    def test_omission_notice_does_not_assume_omitted_image_is_older(self, tmp_path, monkeypatch):
        from deerflow.agents.middlewares import view_image_middleware as module

        monkeypatch.setattr(module, "_MAX_CONTEXT_BASE64_BYTES", 8)
        viewed = {
            "/old.png": _make_viewed_image(tmp_path, "old.png", data=b"123456"),
            "/new.png": _make_viewed_image(tmp_path, "new.png", data=b"1234567"),
        }
        blocks = ViewImageMiddleware()._create_image_details_message({"viewed_images": viewed}, host_path_allowed=lambda _, actual: Path(actual).is_relative_to(tmp_path))
        urls = [block["image_url"]["url"] for block in blocks if block["type"] == "image_url"]
        assert [base64.b64decode(url.split(",", 1)[1]) for url in urls] == [b"123456"]
        assert blocks[1] == {"type": "text", "text": "Omitted viewed images: 1. Call view_image again to inspect a specific image."}

    def test_failed_reads_consume_slots_before_readable_older_image(self, tmp_path, monkeypatch):
        viewed = {"/old.png": _make_viewed_image(tmp_path, "old.png")}
        viewed.update({f"/stale-{i}.png": {"mime_type": "image/png", "size": 1} for i in range(4)})
        middleware = ViewImageMiddleware()
        original_read = middleware._read_image_as_data_url
        reads = []

        def record_read(state, image_path, *args, **kwargs):
            reads.append(image_path)
            return original_read(state, image_path, *args, **kwargs)

        monkeypatch.setattr(middleware, "_read_image_as_data_url", record_read)
        blocks = middleware._create_image_details_message({"viewed_images": viewed}, host_path_allowed=lambda _, actual: Path(actual).is_relative_to(tmp_path))
        assert reads == [f"/stale-{i}.png" for i in reversed(range(4))]
        assert sum("file unavailable or changed" in block.get("text", "") for block in blocks) == 4
        assert all(block["type"] != "image_url" for block in blocks)
        assert "Omitted viewed images: 1." in str(blocks)

    def test_returns_placeholder_when_no_images(self):
        mw = ViewImageMiddleware()
        state = {"viewed_images": {}}
        blocks = mw._create_image_details_message(state)
        assert blocks == [{"type": "text", "text": "No images have been viewed."}]

    def test_returns_placeholder_when_state_missing_key(self):
        mw = ViewImageMiddleware()
        blocks = mw._create_image_details_message({})
        assert blocks == [{"type": "text", "text": "No images have been viewed."}]

    def test_builds_blocks_for_single_image(self, tmp_path):
        mw = ViewImageMiddleware()
        img_meta = _make_viewed_image(tmp_path, "cat.png")
        state = {
            "viewed_images": {
                "/path/to/cat.png": img_meta,
            }
        }
        blocks = mw._create_image_details_message(state, host_path_allowed=lambda _, actual: Path(actual).is_relative_to(tmp_path))

        # header text + per-image description text + per-image image_url block
        assert len(blocks) == 3
        assert blocks[0] == {"type": "text", "text": "Here are the images you've viewed:"}
        assert blocks[1]["type"] == "text"
        assert "/path/to/cat.png" in blocks[1]["text"]
        assert "image/png" in blocks[1]["text"]
        assert blocks[2]["type"] == "image_url"
        assert blocks[2]["image_url"]["url"].startswith("data:image/png;base64,")

    def test_resolves_blob_ref_when_writer_host_copy_is_absent(self, tmp_path, monkeypatch):
        image_bytes = b"\x89PNG\r\n\x1a\nshared-image"
        ref = BlobRef(
            sha256=hashlib.sha256(image_bytes).hexdigest(),
            size=len(image_bytes),
            kind="viewed-image",
            content_type="image/png",
        )
        reads: list[BlobRef] = []

        class SharedStore:
            def get_bytes(self, requested: BlobRef) -> bytes:
                reads.append(requested)
                return image_bytes

        monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: SharedStore())
        state = {
            "viewed_images": {
                "/mnt/user-data/outputs/shared.png": {
                    "mime_type": "image/png",
                    "size": len(image_bytes),
                    "actual_path": str(tmp_path / "writer-only" / "shared.png"),
                    "sha256": ref.sha256,
                    "blob_ref": ref.model_dump(exclude_none=True),
                }
            }
        }

        blocks = ViewImageMiddleware()._create_image_details_message(state)

        image_blocks = [block for block in blocks if isinstance(block, dict) and block.get("type") == "image_url"]
        assert len(image_blocks) == 1
        assert image_blocks[0]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")
        assert reads == [ref]

    def test_blob_store_factory_failure_falls_back_to_validated_host_copy(self, tmp_path, monkeypatch):
        image_bytes = b"\x89PNG\r\n\x1a\nlocal-fallback"
        img_path = tmp_path / "fallback.png"
        img_path.write_bytes(image_bytes)
        ref = BlobRef(
            sha256=hashlib.sha256(image_bytes).hexdigest(),
            size=len(image_bytes),
            kind="viewed-image",
            content_type="image/png",
        )

        def fail_to_resolve_store():
            raise ValueError("misconfigured backend")

        monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", fail_to_resolve_store)
        state = {
            "viewed_images": {
                "/mnt/user-data/outputs/fallback.png": {
                    "mime_type": "image/png",
                    "size": len(image_bytes),
                    "actual_path": str(img_path),
                    "sha256": ref.sha256,
                    "blob_ref": ref.model_dump(exclude_none=True),
                }
            }
        }

        blocks = ViewImageMiddleware()._create_image_details_message(
            state,
            host_path_allowed=lambda _virtual, actual: actual == str(img_path),
        )

        image_blocks = [block for block in blocks if isinstance(block, dict) and block.get("type") == "image_url"]
        assert len(image_blocks) == 1
        assert image_blocks[0]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")

    def test_raw_blob_read_failure_falls_back_to_validated_host_copy(self, tmp_path, monkeypatch):
        image_bytes = b"\x89PNG\r\n\x1a\nlocal-fallback"
        img_path = tmp_path / "fallback.png"
        img_path.write_bytes(image_bytes)
        ref = BlobRef(
            sha256=hashlib.sha256(image_bytes).hexdigest(),
            size=len(image_bytes),
            kind="viewed-image",
            content_type="image/png",
        )

        class FailingStore:
            def get_bytes(self, requested: BlobRef) -> bytes:
                raise RuntimeError("raw SDK failure")

        monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: FailingStore())
        state = {
            "viewed_images": {
                "/mnt/user-data/outputs/fallback.png": {
                    "mime_type": "image/png",
                    "size": len(image_bytes),
                    "actual_path": str(img_path),
                    "sha256": ref.sha256,
                    "blob_ref": ref.model_dump(exclude_none=True),
                }
            }
        }

        blocks = ViewImageMiddleware()._create_image_details_message(
            state,
            host_path_allowed=lambda _virtual, actual: actual == str(img_path),
        )

        image_blocks = [block for block in blocks if isinstance(block, dict) and block.get("type") == "image_url"]
        assert len(image_blocks) == 1
        assert image_blocks[0]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")

    def test_malformed_blob_ref_falls_back_to_validated_host_copy(self, tmp_path):
        image_bytes = b"\x89PNG\r\n\x1a\nlocal-fallback"
        img_path = tmp_path / "fallback.png"
        img_path.write_bytes(image_bytes)
        state = {
            "viewed_images": {
                "/mnt/user-data/outputs/fallback.png": {
                    "mime_type": "image/png",
                    "size": len(image_bytes),
                    "actual_path": str(img_path),
                    "sha256": hashlib.sha256(image_bytes).hexdigest(),
                    "blob_ref": {"sha256": "not-a-digest", "size": len(image_bytes), "kind": "viewed-image"},
                }
            }
        }

        blocks = ViewImageMiddleware()._create_image_details_message(
            state,
            host_path_allowed=lambda _virtual, actual: actual == str(img_path),
        )

        assert any(isinstance(block, dict) and block.get("type") == "image_url" for block in blocks)

    def test_blob_ref_must_match_checkpoint_metadata_before_read(self, tmp_path, monkeypatch):
        image_bytes = b"\x89PNG\r\n\x1a\nshared-image"
        ref = BlobRef(
            sha256=hashlib.sha256(image_bytes).hexdigest(),
            size=len(image_bytes),
            kind="viewed-image",
            content_type="image/png",
        )

        class StoreMustNotBeRead:
            def get_bytes(self, requested: BlobRef) -> bytes:
                raise AssertionError(f"unexpected blob read: {requested}")

        monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: StoreMustNotBeRead())
        state = {
            "viewed_images": {
                "/mnt/user-data/outputs/shared.png": {
                    "mime_type": "image/png",
                    "size": len(image_bytes) + 1,
                    "actual_path": str(tmp_path / "missing.png"),
                    "sha256": ref.sha256,
                    "blob_ref": ref.model_dump(exclude_none=True),
                }
            }
        }

        blocks = ViewImageMiddleware()._create_image_details_message(state)

        assert all(not (isinstance(block, dict) and block.get("type") == "image_url") for block in blocks)

    def test_builds_blocks_for_multiple_images(self, tmp_path):
        mw = ViewImageMiddleware()
        img1 = _make_viewed_image(tmp_path, "a.png", data=b"\x89PNG\r\n\x1a\nfake-png")
        img2 = _make_viewed_image(tmp_path, "b.jpg", mime_type="image/jpeg", data=b"\xff\xd8\xff\xe0fake-jpeg")
        state = {
            "viewed_images": {
                "/a.png": img1,
                "/b.jpg": img2,
            }
        }
        blocks = mw._create_image_details_message(state, host_path_allowed=lambda _, actual: Path(actual).is_relative_to(tmp_path))

        # 1 header + (1 description + 1 image_url) per image = 5 blocks
        assert len(blocks) == 5
        image_url_blocks = [b for b in blocks if isinstance(b, dict) and b.get("type") == "image_url"]
        assert len(image_url_blocks) == 2
        urls = {b["image_url"]["url"] for b in image_url_blocks}
        assert any(u.startswith("data:image/png;base64,") for u in urls)
        assert any(u.startswith("data:image/jpeg;base64,") for u in urls)

    def test_omits_image_url_block_when_file_missing(self, tmp_path):
        mw = ViewImageMiddleware()
        state = {
            "viewed_images": {
                "/broken.png": {
                    "mime_type": "image/png",
                    "size": 0,
                    "actual_path": str(tmp_path / "nonexistent.png"),
                },
            }
        }
        blocks = mw._create_image_details_message(state)
        # header + description + error text (file no longer available)
        assert len(blocks) == 3
        assert all(not (isinstance(b, dict) and b.get("type") == "image_url") for b in blocks)

    def test_uses_unknown_mime_type_when_missing(self, tmp_path):
        mw = ViewImageMiddleware()
        img_meta = _make_viewed_image(tmp_path, "mystery.bin", mime_type="unknown")
        state = {
            "viewed_images": {
                "/mystery.bin": img_meta,
            }
        }
        blocks = mw._create_image_details_message(state, host_path_allowed=lambda _, actual: Path(actual).is_relative_to(tmp_path))
        # The description block should mention unknown
        description_blocks = [b for b in blocks if b.get("type") == "text" and "/mystery.bin" in b.get("text", "")]
        assert len(description_blocks) == 1
        assert "unknown" in description_blocks[0]["text"]

    def test_omits_image_url_when_read_raises_oserror(self, tmp_path, monkeypatch):
        """A failure during on-demand read must not crash the middleware."""
        img_meta = _make_viewed_image(tmp_path, "ok.png")
        state = {
            "viewed_images": {
                "/ok.png": img_meta,
            }
        }

        def _raise(*args, **kwargs):
            raise OSError("disk error")

        monkeypatch.setattr("builtins.open", _raise)

        mw = ViewImageMiddleware()
        blocks = mw._create_image_details_message(state)
        # header + description + 'unavailable' text, no image_url block
        assert all(not (isinstance(b, dict) and b.get("type") == "image_url") for b in blocks)
        unavailable = [b for b in blocks if isinstance(b, dict) and b.get("type") == "text" and "unavailable" in b.get("text", "")]
        assert len(unavailable) == 1

    def test_omits_image_url_when_size_changes_between_view_and_inject(self, tmp_path):
        """Defense against TOCTOU growth: skip if current size differs from recorded size."""
        img_meta = _make_viewed_image(tmp_path, "shrinking.png", data=b"original-larger-content")
        # Grow the file after the metadata was written
        img_meta_path = Path(img_meta["actual_path"])
        img_meta_path.write_bytes(b"much-much-much-larger-content-bytes")

        state = {"viewed_images": {"/shrinking.png": img_meta}}
        mw = ViewImageMiddleware()
        blocks = mw._create_image_details_message(state)
        assert all(not (isinstance(b, dict) and b.get("type") == "image_url") for b in blocks)

    def test_omits_image_url_when_size_exceeds_cap(self, tmp_path):
        """Records a small size but the actual file is large - the cap kicks in regardless."""
        img_meta = _make_viewed_image(tmp_path, "huge.png", data=b"x" * 100)
        img_meta_path = Path(img_meta["actual_path"])
        # Grow past the cap (20 MB)
        img_meta_path.write_bytes(b"y" * (21 * 1024 * 1024))

        state = {"viewed_images": {"/huge.png": img_meta}}
        mw = ViewImageMiddleware()
        blocks = mw._create_image_details_message(state)
        assert all(not (isinstance(b, dict) and b.get("type") == "image_url") for b in blocks)


class TestShouldInjectImageMessage:
    def test_false_when_no_messages(self):
        mw = ViewImageMiddleware()
        assert mw._should_inject_image_message([]) is False

    def test_false_when_no_assistant_message(self):
        mw = ViewImageMiddleware()
        assert mw._should_inject_image_message([HumanMessage(content="hello")]) is False

    def test_false_when_no_view_image_tool_call(self):
        mw = ViewImageMiddleware()
        assistant = AIMessage(content="", tool_calls=[_other_tool_call()])
        messages = [assistant, ToolMessage(content="ok", tool_call_id="call_other")]
        assert mw._should_inject_image_message(messages) is False

    def test_false_when_tool_not_completed(self):
        mw = ViewImageMiddleware()
        assistant = AIMessage(content="", tool_calls=[_view_image_call("c1")])
        assert mw._should_inject_image_message([assistant]) is False  # no ToolMessage yet

    def test_true_when_all_preconditions_met(self):
        mw = ViewImageMiddleware()
        assistant = AIMessage(content="", tool_calls=[_view_image_call("c1")])
        messages = [assistant, ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1")]
        assert mw._should_inject_image_message(messages) is True

    @pytest.mark.parametrize(
        "result",
        [
            ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1", additional_kwargs={TOOL_META_KEY: {"status": "error"}}),
            ToolMessage(content="Error: bad image", tool_call_id="c1"),
            ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1", status="error", additional_kwargs={TOOL_META_KEY: {"status": "success"}}),
            ToolMessage(content="Error reading image file: read failed", tool_call_id="c1", additional_kwargs={TOOL_META_KEY: {"status": "success"}}),
            ToolMessage(content="Error reading image file: read failed", tool_call_id="c1"),
        ],
        ids=["normalized-error", "unstamped-error", "native-error", "inferred-success-for-error", "unstamped-legacy-error"],
    )
    def test_legacy_result_cannot_use_default_success_for_failed_read(self, result):
        messages = [HumanMessage(content="View A", id="turn-a"), AIMessage(content="", tool_calls=[_view_image_call("c1")]), result]
        original = result.model_dump()
        assert not ViewImageMiddleware()._should_inject_image_message(messages)
        assert result.model_dump() == original

    def test_same_turn_marker_ignores_hidden_context_but_not_new_user(self):
        mw = ViewImageMiddleware()
        image = {"/img.png": {"viewed_turn_id": "turn-a"}}
        messages = [
            HumanMessage(content="Compare images", id="turn-a"),
            HumanMessage(content="Summary", name="summary", id="summary"),
            AIMessage(content="", tool_calls=[_view_image_call("c1")]),
            ToolMessage(content="missing", tool_call_id="c1", status="error"),
        ]
        assert mw._should_inject_image_message(messages, image)
        messages.insert(2, HumanMessage(content="Read another image", id="turn-b"))
        assert not mw._should_inject_image_message(messages, image)
        messages[2] = HumanMessage(content="No usable turn id")
        assert not mw._should_inject_image_message(messages, image)

    def test_false_when_already_injected(self):
        """A checkpoint written by an older version (or by a run that died before
        its `RemoveMessage` cleanup landed) can still carry image details. Do not
        add a duplicate on top of one."""
        mw = ViewImageMiddleware()
        assistant = AIMessage(content="", tool_calls=[_view_image_call("c1")])
        already_injected = HumanMessage(content="Here are the images you've viewed: /img.png")
        messages = [
            assistant,
            ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1"),
            already_injected,
        ]
        assert mw._should_inject_image_message(messages) is False

    def test_false_when_already_injected_with_list_content(self, tmp_path):
        """Deduplication must recognize the real injected payload shape.

        An unmarked leftover carries `.content` as a *list* of dicts (text +
        image_url blocks), not a plain string. This test reuses
        `_create_image_details_message` output to reproduce the realistic shape
        and confirms the marker is still detected via `str(msg.content)`.
        """
        mw = ViewImageMiddleware()
        assistant = AIMessage(content="", tool_calls=[_view_image_call("c1")])
        viewed_images = {"/img.png": _make_viewed_image(tmp_path)}
        # Build content the same way the middleware would.
        real_injected_content = mw._create_image_details_message({"viewed_images": viewed_images})
        # Sanity: this is a list of blocks, not a plain string.
        assert isinstance(real_injected_content, list)

        messages = [
            assistant,
            ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1"),
            HumanMessage(content=real_injected_content),
        ]
        assert mw._should_inject_image_message(messages) is False

    def test_false_when_legacy_details_marker_present(self):
        """The middleware also recognizes the legacy 'Here are the details of the
        images you've viewed' marker as an already-injected signal."""
        mw = ViewImageMiddleware()
        assistant = AIMessage(content="", tool_calls=[_view_image_call("c1")])
        legacy = HumanMessage(content="Here are the details of the images you've viewed: ...")
        messages = [
            assistant,
            ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1"),
            legacy,
        ]
        assert mw._should_inject_image_message(messages) is False


class TestInject:
    def test_request_projection_does_not_change_checkpoint_turn(self):
        mw = ViewImageMiddleware()
        old_turn = HumanMessage(content="Read A", id="turn-a")
        current_turn = HumanMessage(content="Read B", id="turn-b")
        latest_batch = [AIMessage(content="", tool_calls=[_view_image_call("b")]), ToolMessage(content="missing", tool_call_id="b", status="error")]
        request = _model_request([old_turn, *latest_batch], viewed_images={"/img.png": {"viewed_turn_id": "turn-a"}})
        # A request admission/projection can drop the most recent visible user
        # message; the canonical graph history identifies the actual new turn.
        request = request.override(state={**request.state, "messages": [old_turn, current_turn, *latest_batch]})
        assert mw._inject(request) is request

    def test_returns_request_unchanged_when_should_not_inject(self):
        mw = ViewImageMiddleware()
        request = _model_request([HumanMessage(content="hi")])
        assert mw._inject(request) is request

    def test_appends_image_context_message_to_request(self, tmp_path, monkeypatch):
        mw = ViewImageMiddleware()
        virtual_path, image_metadata = _authorized_host_view(tmp_path, monkeypatch)
        assistant = AIMessage(content="", tool_calls=[_view_image_call("c1", virtual_path)])
        original = [assistant, ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1")]
        request = _model_request(original, {virtual_path: image_metadata})
        request.runtime.context = {"user_id": "user-test", "thread_id": "thread-test"}

        injected_request = mw._inject(request)

        assert injected_request is not request
        # The payload is appended last, so it directly follows the tool results.
        assert injected_request.messages[:-1] == original
        injected = injected_request.messages[-1]
        assert isinstance(injected, HumanMessage)
        # Mixed-content payload: list of text + image_url blocks
        assert isinstance(injected.content, list)
        assert any(isinstance(b, dict) and b.get("type") == "image_url" for b in injected.content)
        # Internal injection: must be hidden from the chat UI (and IM channels),
        # like the other middleware-injected context messages.
        assert injected.additional_kwargs.get("hide_from_ui") is True
        assert injected.additional_kwargs.get(_IMAGE_CONTEXT_MESSAGE_MARKER_KEY) is True
        assert injected.id is not None
        assert injected.id.startswith("view-image-context:")

    def test_replaces_a_stranded_payload_instead_of_stacking_a_second_one(self, tmp_path, monkeypatch):
        """A run that died during the model call can leave the old
        before_model/after_model pair's message checkpointed. Rebuild it rather
        than adding a second copy on top."""
        mw = ViewImageMiddleware()
        virtual_path, image_metadata = _authorized_host_view(tmp_path, monkeypatch)
        assistant = AIMessage(content="", tool_calls=[_view_image_call("c1", virtual_path)])
        stranded = ViewImageMiddleware._create_image_context_message([{"type": "text", "text": "stale"}])
        request = _model_request(
            [assistant, ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1"), stranded],
            {virtual_path: image_metadata},
        )
        request.runtime.context = {"user_id": "user-test", "thread_id": "thread-test"}

        injected = _image_context_messages(mw._inject(request).messages)

        assert len(injected) == 1
        assert injected[0].id != stranded.id
        assert any(isinstance(b, dict) and b.get("type") == "image_url" for b in injected[0].content)

    def test_drops_a_stranded_payload_even_when_no_injection_is_warranted(self):
        """Otherwise the stale base64 would ride along in every later request for
        the life of the thread -- the old `after_model` swept it, so dropping the
        hook must not lose that."""
        mw = ViewImageMiddleware()
        stranded = ViewImageMiddleware._create_image_context_message([{"type": "text", "text": "stale"}])
        request = _model_request([HumanMessage(content="hi"), stranded, AIMessage(content="done")])

        prepared = mw._inject(request)

        assert prepared is not request
        assert _image_context_messages(prepared.messages) == []
        assert [type(m) for m in prepared.messages] == [HumanMessage, AIMessage]

    def test_never_drops_a_client_message_wearing_the_reserved_prefix(self):
        """The prefix alone is not enough — Gateway strips the server-owned
        marker from client input, and both are required to match."""
        mw = ViewImageMiddleware()
        client_message = HumanMessage(id="view-image-context:client-supplied", content="client-authored", additional_kwargs={"hide_from_ui": True})
        request = _model_request([client_message, AIMessage(content="done")])

        assert mw._inject(request) is request

    def test_does_not_mutate_the_incoming_request(self, tmp_path):
        mw = ViewImageMiddleware()
        assistant = AIMessage(content="", tool_calls=[_view_image_call("c1")])
        request = _model_request(
            [assistant, ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1")],
            {"/img.png": _make_viewed_image(tmp_path)},
        )

        mw._inject(request)

        assert _image_context_messages(request.messages) == []


class TestWrapModelCall:
    def test_blob_backed_image_reaches_sync_model_without_writer_disk(self, monkeypatch):
        request, expected = _blob_backed_request(monkeypatch)
        seen: list[ModelRequest] = []

        ViewImageMiddleware().wrap_model_call(
            request,
            lambda prepared: seen.append(prepared) or AIMessage(content="ok"),
        )

        assert _image_urls(seen[0]) == [expected]

    def test_handler_receives_the_image_context_message(self, tmp_path):
        mw = ViewImageMiddleware()
        assistant = AIMessage(content="", tool_calls=[_view_image_call("c1")])
        request = _model_request(
            [assistant, ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1")],
            {"/img.png": _make_viewed_image(tmp_path)},
        )
        seen: list[ModelRequest] = []

        def handler(prepared: ModelRequest) -> AIMessage:
            seen.append(prepared)
            return AIMessage(content="I can see the image.")

        result = mw.wrap_model_call(request, handler)

        assert result.content == "I can see the image."
        assert len(_image_context_messages(seen[0].messages)) == 1

    def test_handler_receives_request_unchanged_when_not_warranted(self):
        mw = ViewImageMiddleware()
        request = _model_request([HumanMessage(content="hi")])
        seen: list[ModelRequest] = []

        mw.wrap_model_call(request, lambda prepared: seen.append(prepared) or AIMessage(content="ok"))

        assert seen[0] is request

    @pytest.mark.anyio
    async def test_awrap_model_call_matches_sync_behavior(self, tmp_path):
        mw = ViewImageMiddleware()
        assistant = AIMessage(content="", tool_calls=[_view_image_call("c1")])
        request = _model_request(
            [assistant, ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1")],
            {"/img.png": _make_viewed_image(tmp_path)},
        )
        seen: list[ModelRequest] = []

        async def handler(prepared: ModelRequest) -> AIMessage:
            seen.append(prepared)
            return AIMessage(content="I can see the image.")

        result = await mw.awrap_model_call(request, handler)

        assert result.content == "I can see the image."
        assert len(_image_context_messages(seen[0].messages)) == 1

    @pytest.mark.anyio
    async def test_blob_backed_image_reaches_async_model_without_writer_disk(self, monkeypatch):
        from deerflow.authz import sandbox_authz

        request, expected = _blob_backed_request(monkeypatch)
        seen: list[ModelRequest] = []

        request.runtime.server_info = SimpleNamespace(user={"identity": "server"})
        principals = []

        async def authorize(**kwargs):
            principals.append(kwargs["context"]["user_id"])

        monkeypatch.setattr(sandbox_authz, "authorize_sandbox_execution_async", authorize)

        async def handler(prepared: ModelRequest) -> AIMessage:
            seen.append(prepared)
            return AIMessage(content="ok")

        await ViewImageMiddleware().awrap_model_call(request, handler)

        assert principals == ["server"]
        assert _image_urls(seen[0]) == [expected]


class TestGraphIntegration:
    def _graph_and_capture(self):
        capture = _CaptureChatMessages()
        model = FakeMessagesListChatModel(
            responses=[AIMessage(content="I can see the image.")],
            callbacks=[capture],
        )
        return create_agent(model=model, tools=[], middleware=[ViewImageMiddleware()]), capture

    def _input(self, tmp_path, monkeypatch):
        virtual_path, image_metadata = _authorized_host_view(tmp_path, monkeypatch)
        return {
            "messages": [
                AIMessage(content="", tool_calls=[_view_image_call("c1", virtual_path)]),
                ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="c1"),
            ],
            "viewed_images": {virtual_path: image_metadata},
        }

    def test_image_context_reaches_the_model_but_never_the_state(self, tmp_path, monkeypatch):
        graph, capture = self._graph_and_capture()

        result = graph.invoke(
            self._input(tmp_path, monkeypatch),
            config={"configurable": {"thread_id": "thread-test"}},
            context={"user_id": "user-test"},
        )

        model_image_messages = _image_context_messages(capture.messages)
        assert len(model_image_messages) == 1
        assert any(block.get("type") == "image_url" for block in model_image_messages[0].content)
        # Nothing is written back, so the payload is absent from every checkpoint
        # rather than being added and then removed again.
        assert _image_context_messages(result["messages"]) == []

    @pytest.mark.anyio
    async def test_async_graph_matches_sync_behavior(self, tmp_path, monkeypatch):
        graph, capture = self._graph_and_capture()

        result = await graph.ainvoke(
            self._input(tmp_path, monkeypatch),
            config={"configurable": {"thread_id": "thread-test"}},
            context={"user_id": "user-test"},
        )

        assert len(_image_context_messages(capture.messages)) == 1
        assert any(block.get("type") == "image_url" for block in _image_context_messages(capture.messages)[0].content)
        assert _image_context_messages(result["messages"]) == []

    def test_context_thread_id_cannot_override_configured_thread(self, tmp_path, monkeypatch):
        graph, capture = self._graph_and_capture()

        graph.invoke(
            self._input(tmp_path, monkeypatch),
            config={"configurable": {"thread_id": "another-thread"}},
            context={"user_id": "user-test", "thread_id": "thread-test"},
        )

        model_image_messages = _image_context_messages(capture.messages)
        assert len(model_image_messages) == 1
        assert all(block.get("type") != "image_url" for block in model_image_messages[0].content)

    def test_graph_preserves_normalized_client_message_with_reserved_prefix(self, tmp_path, monkeypatch):
        from app.gateway.services import normalize_input

        client_id = "view-image-context:client-supplied"
        normalized = normalize_input(
            {
                "messages": [
                    {
                        "role": "user",
                        "id": client_id,
                        "content": "client-authored message",
                        "additional_kwargs": {
                            _IMAGE_CONTEXT_MESSAGE_MARKER_KEY: True,
                            "custom": "keep-me",
                        },
                    }
                ]
            }
        )
        client_message = normalized["messages"][0]
        assert _IMAGE_CONTEXT_MESSAGE_MARKER_KEY not in client_message.additional_kwargs

        graph, capture = self._graph_and_capture()
        graph_input = self._input(tmp_path, monkeypatch)

        result = graph.invoke({**graph_input, "messages": [client_message, *graph_input["messages"]]}, context={"user_id": "user-test", "thread_id": "thread-test"})

        assert any(message.id == client_id for message in capture.messages)
        assert any(message.id != client_id and message.additional_kwargs.get(_IMAGE_CONTEXT_MESSAGE_MARKER_KEY) is True for message in _image_context_messages(capture.messages))
        persisted_client = next(message for message in result["messages"] if message.id == client_id)
        assert persisted_client.content == "client-authored message"
        assert persisted_client.additional_kwargs == {"custom": "keep-me"}
        assert all(message.additional_kwargs.get(_IMAGE_CONTEXT_MESSAGE_MARKER_KEY) is not True for message in result["messages"] if isinstance(message, HumanMessage))


def test_host_image_copy_is_scoped_to_current_user_and_thread(tmp_path, monkeypatch):
    """A stale viewed_images entry must not open another user's host copy."""
    from deerflow.authz import sandbox_authz

    monkeypatch.setattr(sandbox_authz, "authorize_sandbox_execution", lambda **kwargs: None)
    paths = Paths(tmp_path)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", lambda: SimpleNamespace(get=lambda sandbox_id: None))

    image_bytes = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    virtual_path = "/mnt/user-data/outputs/canary.png"
    owner_path = paths.sandbox_outputs_dir("thread-b", user_id="user-b") / "canary.png"
    owner_path.parent.mkdir(parents=True)
    owner_path.write_bytes(image_bytes)
    metadata = {"mime_type": "image/png", "size": len(image_bytes), "actual_path": str(owner_path)}
    messages = [AIMessage(content="", tool_calls=[_view_image_call("call-image", virtual_path)]), ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="call-image")]

    def model_payloads(user_id: str, thread_id: str | None, actual_path: Path = owner_path) -> list[str]:
        request = _model_request(messages, {virtual_path: {**metadata, "actual_path": str(actual_path)}})
        request.runtime.context = {"user_id": user_id, "thread_id": thread_id}
        prepared = ViewImageMiddleware()._inject(request)
        return [block["image_url"]["url"] for message in _image_context_messages(prepared.messages) for block in message.content if isinstance(block, dict) and block.get("type") == "image_url"]

    expected = "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")
    assert model_payloads("user-b", "thread-b") == [expected]
    assert model_payloads("user-a", "thread-a") == []
    assert model_payloads("user-b", "thread-a") == []
    assert model_payloads("user-b", None) == []

    alias_path = paths.sandbox_outputs_dir("thread-a", user_id="user-a") / "canary.png"
    alias_path.parent.mkdir(parents=True)
    symlink_or_skip(alias_path, owner_path)
    assert model_payloads("user-a", "thread-a", alias_path) == []


def _custom_base_view_request(tmp_path, monkeypatch):
    """Use the real tool to record a host copy under a non-global Paths base."""
    from deerflow.authz import sandbox_authz
    from deerflow.tools.builtins.view_image_tool import _view_image_authorized

    monkeypatch.setattr(sandbox_authz, "authorize_sandbox_execution", lambda **kwargs: None)
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", lambda: SimpleNamespace(get=lambda sandbox_id: None))

    paths = Paths(tmp_path / "custom-base")
    virtual_path = "/mnt/user-data/outputs/canary.png"
    image_bytes = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    actual_path = paths.sandbox_outputs_dir("thread-test", user_id="user-test") / "canary.png"
    actual_path.parent.mkdir(parents=True)
    actual_path.write_bytes(image_bytes)
    thread_data = {
        "workspace_path": str(paths.sandbox_work_dir("thread-test", user_id="user-test")),
        "uploads_path": str(paths.sandbox_uploads_dir("thread-test", user_id="user-test")),
        "outputs_path": str(actual_path.parent),
    }
    tool_runtime = SimpleNamespace(
        state={"thread_data": thread_data},
        context={"user_id": "user-test", "thread_id": "thread-test"},
    )
    result = _view_image_authorized(tool_runtime, virtual_path, "call-image")
    metadata = result.update["viewed_images"][virtual_path]
    assert metadata["actual_path"] == str(actual_path)

    messages = [
        AIMessage(content="", tool_calls=[_view_image_call("call-image", virtual_path)]),
        ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="call-image"),
    ]
    request = _model_request(messages, {virtual_path: metadata})
    request.state["thread_data"] = thread_data
    request.runtime.context = tool_runtime.context
    expected = "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")
    return request, expected


def _image_urls(request: ModelRequest) -> list[str]:
    return [block["image_url"]["url"] for message in _image_context_messages(request.messages) for block in message.content if isinstance(block, dict) and block.get("type") == "image_url"]


def test_custom_base_host_copy_reaches_sync_model(tmp_path, monkeypatch):
    request, expected = _custom_base_view_request(tmp_path, monkeypatch)
    prepared: list[ModelRequest] = []

    ViewImageMiddleware().wrap_model_call(request, lambda value: prepared.append(value) or AIMessage(content="ok"))

    assert _image_urls(prepared[0]) == [expected]


@pytest.mark.anyio
async def test_custom_base_host_copy_reaches_async_model(tmp_path, monkeypatch):
    request, expected = _custom_base_view_request(tmp_path, monkeypatch)
    prepared: list[ModelRequest] = []

    async def handler(value: ModelRequest) -> AIMessage:
        prepared.append(value)
        return AIMessage(content="ok")

    await ViewImageMiddleware().awrap_model_call(request, handler)

    assert _image_urls(prepared[0]) == [expected]


def test_custom_base_host_copy_still_requires_matching_user_and_thread(tmp_path, monkeypatch):
    request, _ = _custom_base_view_request(tmp_path, monkeypatch)
    middleware = ViewImageMiddleware()

    for user_id, thread_id in (("other-user", "thread-test"), ("user-test", "other-thread"), ("user-test", None)):
        request.runtime.context = {"user_id": user_id, "thread_id": thread_id}
        assert _image_urls(middleware._inject(request)) == []


def test_custom_base_host_copy_rejects_unscoped_thread_data_root(tmp_path, monkeypatch):
    request, _ = _custom_base_view_request(tmp_path, monkeypatch)
    virtual_path = "/mnt/user-data/outputs/canary.png"
    unscoped_path = tmp_path / "unscoped" / "canary.png"
    unscoped_path.parent.mkdir()
    unscoped_path.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="))
    request.state["thread_data"] = {**request.state["thread_data"], "outputs_path": str(unscoped_path.parent)}
    request.state["viewed_images"][virtual_path] = {
        **request.state["viewed_images"][virtual_path],
        "actual_path": str(unscoped_path),
    }

    assert _image_urls(ViewImageMiddleware()._inject(request)) == []


def _text_blocks(blocks: list) -> list[str]:
    return [block["text"] for block in blocks if isinstance(block, dict) and block.get("type") == "text"]


def test_injection_budget_keeps_newest_images_and_omits_oldest(tmp_path):
    """The image cap admits newest-first; omitted entries keep a placeholder bullet (see #6825)."""
    viewed_images = {}
    for i in range(4):
        viewed_images[f"/mnt/user-data/outputs/img_{i}.png"] = _make_viewed_image(tmp_path, f"img_{i}.png", data=bytes([i]) + b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    state = {"viewed_images": viewed_images}

    mw = ViewImageMiddleware(max_injected_images=2)
    blocks = mw._create_image_details_message(state, host_path_allowed=lambda _, actual: Path(actual).is_relative_to(tmp_path))

    image_urls = [b["image_url"]["url"] for b in blocks if isinstance(b, dict) and b.get("type") == "image_url"]
    assert len(image_urls) == 2

    # The two newest entries (img_2, img_3) are injected; the two oldest keep a placeholder.
    # Walk the raw block list so each bullet's successor block is checked in place.
    for i, block in enumerate(blocks):
        if not (isinstance(block, dict) and block.get("type") == "text"):
            continue
        text = block["text"]
        for omitted in ("img_0.png", "img_1.png"):
            if omitted in text:
                assert "omitted: image injection budget reached" in blocks[i + 1]["text"]
        for injected in ("img_2.png", "img_3.png"):
            if injected in text:
                assert blocks[i + 1].get("type") == "image_url"

    # Distinct payloads prove which entries made it.
    assert base64.b64decode(image_urls[0].split(",", 1)[1]).startswith(bytes([2]))
    assert base64.b64decode(image_urls[1].split(",", 1)[1]).startswith(bytes([3]))


def test_injection_byte_budget_drops_oldest_when_total_exceeded(tmp_path):
    """The byte cap evicts the oldest oversized entry while a newer small one still fits."""
    big = b"\x89PNG\r\n\x1a\n" + b"\x00" * (900_000 - 8)
    small = b"\x89PNG\r\n\x1a\n" + b"\x00" * (100_000 - 8)
    state = {
        "viewed_images": {
            "/mnt/user-data/outputs/big_0.png": _make_viewed_image(tmp_path, "big_0.png", data=big),
            "/mnt/user-data/outputs/big_1.png": _make_viewed_image(tmp_path, "big_1.png", data=big),
            "/mnt/user-data/outputs/small_2.png": _make_viewed_image(tmp_path, "small_2.png", data=small),
        }
    }

    mw = ViewImageMiddleware(max_injected_total_chars=2_000_000)
    blocks = mw._create_image_details_message(state, host_path_allowed=lambda _, actual: Path(actual).is_relative_to(tmp_path))

    image_urls = [b["image_url"]["url"] for b in blocks if isinstance(b, dict) and b.get("type") == "image_url"]
    assert len(image_urls) == 2
    for i, block in enumerate(blocks):
        if not (isinstance(block, dict) and block.get("type") == "text"):
            continue
        if "big_0.png" in block["text"]:
            assert "omitted: image injection budget reached" in blocks[i + 1]["text"]
        if "small_2.png" in block["text"]:
            assert blocks[i + 1].get("type") == "image_url"


def test_injection_budget_defaults_keep_small_threads_unbounded(tmp_path):
    """Defaults must not change threads whose image count and sizes stay small."""
    viewed_images = {}
    for i in range(3):
        viewed_images[f"/mnt/user-data/outputs/img_{i}.png"] = _make_viewed_image(tmp_path, f"img_{i}.png")
    state = {"viewed_images": viewed_images}

    blocks = ViewImageMiddleware()._create_image_details_message(state, host_path_allowed=lambda _, actual: Path(actual).is_relative_to(tmp_path))

    assert len([b for b in blocks if isinstance(b, dict) and b.get("type") == "image_url"]) == 3
    assert not any("omitted" in t for t in _text_blocks(blocks))


def test_injection_budget_skips_reads_for_omitted_entries(tmp_path):
    """Entries over budget are never read from disk or sandbox."""
    viewed_images = {}
    for i in range(3):
        viewed_images[f"/mnt/user-data/outputs/img_{i}.png"] = _make_viewed_image(tmp_path, f"img_{i}.png", data=bytes([i]) + b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    state = {"viewed_images": viewed_images}

    mw = ViewImageMiddleware(max_injected_images=1)
    calls = []

    def _fake_read(*args, **kwargs):
        calls.append(args)
        return "data:image/png;base64,QUJD"

    mw._read_image_as_data_url = _fake_read
    blocks = mw._create_image_details_message(state)

    assert len([b for b in blocks if isinstance(b, dict) and b.get("type") == "image_url"]) == 1
    assert len(calls) == 1


def test_injection_budget_skips_resolver_for_omitted_entries(tmp_path):
    """Entries over budget must not even resolve a host path (see #6825)."""
    viewed_images = {}
    for i in range(3):
        viewed_images[f"/mnt/user-data/outputs/img_{i}.png"] = _make_viewed_image(tmp_path, f"img_{i}.png", data=bytes([i]) + b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    state = {"viewed_images": viewed_images}

    mw = ViewImageMiddleware(max_injected_images=1)
    resolved = []

    def _fake_resolver(image_path, actual_path, expected_sha256):
        resolved.append(image_path)
        return None

    blocks = mw._create_image_details_message(state, resolve_host_path=_fake_resolver)

    assert len([b for b in blocks if isinstance(b, dict) and b.get("type") == "image_url"]) == 0
    # Admission runs newest first, so only img_2 is inside the budget.
    assert resolved == ["/mnt/user-data/outputs/img_2.png"]


def test_reviewing_omitted_image_rescues_it_from_budget(tmp_path):
    """Re-viewing an omitted image must move it to the newest slot so the
    placeholder's recovery advice actually works (see #6829 review)."""
    viewed_images = {}
    for i in range(4):
        viewed_images[f"/mnt/user-data/outputs/img_{i}.png"] = _make_viewed_image(tmp_path, f"img_{i}.png", data=bytes([i]) + b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

    mw = ViewImageMiddleware(max_injected_images=2)

    def host_ok(_, actual):
        return Path(actual).is_relative_to(tmp_path)

    blocks = mw._create_image_details_message({"viewed_images": viewed_images}, host_path_allowed=host_ok)
    injected = [b for b in blocks if isinstance(b, dict) and b.get("type") == "image_url"]
    assert len(injected) == 2  # img_2, img_3 admitted; img_0/img_1 omitted

    # The model follows the placeholder advice and re-views img_0; the reducer
    # re-inserts the updated key at the end, making it the newest entry.
    updated = merge_viewed_images(
        viewed_images,
        {"/mnt/user-data/outputs/img_0.png": _make_viewed_image(tmp_path, "img_0.png", data=bytes([0]) + b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)},
    )
    assert list(updated.keys())[-1] == "/mnt/user-data/outputs/img_0.png"

    blocks = mw._create_image_details_message({"viewed_images": updated}, host_path_allowed=host_ok)
    urls = [b["image_url"]["url"] for b in blocks if isinstance(b, dict) and b.get("type") == "image_url"]
    assert len(urls) == 2
    # Render order is oldest-first, so the admitted slots are img_3 then the
    # re-viewed img_0; img_1/img_2 stay omitted.
    payloads = [base64.b64decode(url.split(",", 1)[1]) for url in urls]
    assert payloads[0].startswith(bytes([3]))
    assert payloads[1].startswith(bytes([0]))


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True])
async def test_custom_mount_host_copy_reaches_model(tmp_path, monkeypatch, use_async):
    """Images viewed from a read-only custom mount are injected by ViewImageMiddleware."""
    from deerflow.authz import sandbox_authz
    from deerflow.config.sandbox_config import VolumeMountConfig
    from deerflow.tools.builtins.view_image_tool import _view_image_authorized

    monkeypatch.setattr(sandbox_authz, "authorize_sandbox_execution", lambda **kwargs: None)

    async def _allow_async(**kwargs):
        return None

    monkeypatch.setattr(sandbox_authz, "authorize_sandbox_execution_async", _allow_async)
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", lambda: SimpleNamespace(get=lambda sandbox_id: None))
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: None)

    media_dir = tmp_path / "superagent-media"
    media_dir.mkdir()
    image_bytes = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    (media_dir / "photo.png").write_bytes(image_bytes)
    mounts = [VolumeMountConfig(host_path=str(media_dir), container_path="/mnt/superagent-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)

    virtual_path = "/mnt/superagent-media/photo.png"
    thread_data = {
        "workspace_path": str(tmp_path / "ws"),
        "uploads_path": str(tmp_path / "up"),
        "outputs_path": str(tmp_path / "out"),
    }
    tool_runtime = SimpleNamespace(state={"thread_data": thread_data}, context={"user_id": "user-test", "thread_id": "thread-test"})
    result = _view_image_authorized(tool_runtime, virtual_path, "call-custom")
    metadata = result.update["viewed_images"][virtual_path]

    messages = [
        AIMessage(content="", tool_calls=[_view_image_call("call-custom", virtual_path)]),
        ToolMessage(content="Successfully read image", tool_call_id="call-custom"),
    ]
    request = _model_request(messages, {virtual_path: metadata})
    request.state["thread_data"] = thread_data
    request.runtime.context = tool_runtime.context

    expected = "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")
    assert await _capture_budget_request(request, use_async) == [expected]

    # Tampering actual_path to a different host file must be rejected.
    other_file = tmp_path / "other.png"
    other_file.write_bytes(image_bytes)
    tampered = _model_request(messages, {virtual_path: {**metadata, "actual_path": str(other_file)}})
    tampered.state["thread_data"] = thread_data
    tampered.runtime.context = tool_runtime.context
    assert _image_urls(ViewImageMiddleware()._inject(tampered)) == []


_BRANCH_VIRTUAL_PATH = "/mnt/user-data/uploads/sample.png"


def _branch_png_bytes() -> bytes:
    """Return real PNG bytes, so nothing downstream depends on a fake image."""
    buffer = BytesIO()
    Image.new("RGB", (8, 8), (10, 120, 200)).save(buffer, format="PNG")
    return buffer.getvalue()


def _different_png_same_length(original: bytes) -> bytes:
    """Return a real PNG that differs from *original* but has the same length.

    The branch-copy mismatch case has to keep ``size`` equal to the recorded
    metadata: a same-size check alone must never authorize the branch copy.
    """
    for shift in range(256):
        buffer = BytesIO()
        Image.new("RGB", (8, 8), (shift, 255 - shift, (shift * 7) % 256)).save(buffer, format="PNG")
        candidate = buffer.getvalue()
        if len(candidate) == len(original) and candidate != original:
            return candidate
    raise AssertionError("could not build a same-length PNG fixture")


def _isolate_sandbox_gate(monkeypatch) -> None:
    """Keep the suite offline: no app config, no blob store, no live sandbox."""
    from deerflow.authz import sandbox_authz

    async def authorize_nothing(**kwargs):
        return None

    async def no_app_config():
        return None

    monkeypatch.setattr(sandbox_authz, "authorize_sandbox_execution", lambda **kwargs: None)
    monkeypatch.setattr(sandbox_authz, "authorize_sandbox_execution_async", authorize_nothing)
    monkeypatch.setattr(sandbox_authz, "safe_app_config", lambda: None)
    monkeypatch.setattr(sandbox_authz, "safe_app_config_async", no_app_config)


def _branch_rebind_scenario(
    tmp_path,
    monkeypatch,
    *,
    parent_thread_id: str = "parent-thread",
    branch_thread_id: str = "branch-thread",
    branch_user_id: str = "worker-1",
    with_thread_data: bool = False,
    branch_copy: bool = True,
    branch_data: bytes | None = None,
):
    """Record a viewed image under a parent thread, then run under its branch.

    A branch/fork inherits the parent's ``viewed_images``, so ``actual_path``
    still points at the parent thread's host copy while the run executes as the
    branch thread, which owns its own identical copy of the same upload (see
    issue #9134).
    """
    _isolate_sandbox_gate(monkeypatch)
    paths = Paths(tmp_path)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: None)
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", lambda: SimpleNamespace(get=lambda sandbox_id: None))

    data = _branch_png_bytes()
    parent_uploads = paths.sandbox_uploads_dir(parent_thread_id, user_id="worker-1")
    parent_uploads.mkdir(parents=True)
    parent_image = parent_uploads / "sample.png"
    parent_image.write_bytes(data)

    branch_uploads = paths.sandbox_uploads_dir(branch_thread_id, user_id=branch_user_id)
    branch_uploads.mkdir(parents=True)
    branch_image = branch_uploads / "sample.png"
    if branch_copy:
        branch_image.write_bytes(branch_data if branch_data is not None else data)

    thread_data = None
    if with_thread_data:
        thread_data = {
            "workspace_path": str(paths.sandbox_work_dir(branch_thread_id, user_id=branch_user_id)),
            "uploads_path": str(branch_uploads),
            "outputs_path": str(paths.sandbox_outputs_dir(branch_thread_id, user_id=branch_user_id)),
        }

    sha256 = hashlib.sha256(data).hexdigest()
    return SimpleNamespace(
        paths=paths,
        data=data,
        sha256=sha256,
        expected_url="data:image/png;base64," + base64.b64encode(data).decode("ascii"),
        virtual_path=_BRANCH_VIRTUAL_PATH,
        parent_image=parent_image,
        branch_image=branch_image,
        branch_thread_id=branch_thread_id,
        branch_user_id=branch_user_id,
        thread_data=thread_data,
        # The inherited metadata still describes the parent's host copy.
        metadata={"mime_type": "image/png", "size": len(data), "sha256": sha256, "actual_path": str(parent_image)},
        messages=[
            AIMessage(content="", tool_calls=[_view_image_call("call-image", _BRANCH_VIRTUAL_PATH)]),
            ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="call-image"),
        ],
    )


def _branch_rebind_request(scenario, *, metadata: dict | None = None) -> ModelRequest:
    request = _model_request(scenario.messages, {scenario.virtual_path: metadata or scenario.metadata})
    request.runtime.context = {"user_id": scenario.branch_user_id, "thread_id": scenario.branch_thread_id}
    if scenario.thread_data is not None:
        request.state["thread_data"] = scenario.thread_data
    return request


def _record_opened_files(monkeypatch) -> list[Path]:
    """Record every path passed to ``open``, so a wrong-copy read is visible."""
    import builtins

    opened: list[Path] = []
    original_open = builtins.open

    def record_open(file, *args, **kwargs):
        if isinstance(file, (str, Path)):
            try:
                opened.append(Path(file).resolve())
            except (OSError, ValueError):
                pass
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", record_open)
    return opened


def _middleware_prepared_request(request: ModelRequest) -> ModelRequest:
    """Drive the sync entry point and return what the model would have seen."""
    seen: list[ModelRequest] = []

    ViewImageMiddleware().wrap_model_call(request, lambda prepared: seen.append(prepared) or AIMessage(content="ok"))

    assert len(seen) == 1
    return seen[0]


async def _async_middleware_prepared_request(request: ModelRequest, *, use_async: bool) -> ModelRequest:
    """Drive the entry point selected by *use_async* and return the model request."""
    seen: list[ModelRequest] = []
    middleware = ViewImageMiddleware()

    if use_async:

        async def async_handler(prepared: ModelRequest) -> AIMessage:
            seen.append(prepared)
            return AIMessage(content="ok")

        await middleware.awrap_model_call(request, async_handler)
    else:
        middleware.wrap_model_call(request, lambda prepared: seen.append(prepared) or AIMessage(content="ok"))

    assert len(seen) == 1
    return seen[0]


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("with_thread_data", [False, True], ids=["without-thread-data", "with-thread-data"])
async def test_branch_rebinds_inherited_image_when_branch_copy_matches_sha256(tmp_path, monkeypatch, use_async, with_thread_data):
    """A branch reads its own copy of an inherited upload, never the parent's file."""
    scenario = _branch_rebind_scenario(tmp_path, monkeypatch, with_thread_data=with_thread_data)
    opened = _record_opened_files(monkeypatch)

    prepared = await _async_middleware_prepared_request(_branch_rebind_request(scenario), use_async=use_async)

    assert _image_urls(prepared) == [scenario.expected_url]
    assert scenario.branch_image.resolve() in opened
    assert scenario.parent_image.resolve() not in opened


@pytest.mark.anyio
async def test_branch_graph_rebinds_inherited_image_via_create_agent(tmp_path, monkeypatch):
    """The graph path of issue #9134: a branch re-runs with inherited state."""
    scenario = _branch_rebind_scenario(tmp_path, monkeypatch)
    capture = _CaptureChatMessages()
    model = FakeMessagesListChatModel(responses=[AIMessage(content="I can see the image.")], callbacks=[capture])
    graph = create_agent(model=model, tools=[], middleware=[ViewImageMiddleware()])

    result = await graph.ainvoke(
        {"messages": scenario.messages, "viewed_images": {scenario.virtual_path: scenario.metadata}},
        config={"configurable": {"thread_id": scenario.branch_thread_id}},
        context={"user_id": scenario.branch_user_id},
    )

    image_urls = [block["image_url"]["url"] for message in capture.messages if isinstance(message.content, list) for block in message.content if isinstance(block, dict) and block.get("type") == "image_url"]
    assert image_urls == [scenario.expected_url]
    # Still model-only: the payload must not be written into the branch history.
    assert _image_context_messages(result["messages"]) == []


def test_branch_rebinds_inherited_image_after_parent_copy_is_deleted(tmp_path, monkeypatch):
    """The branch copy is the only copy left once the parent thread is deleted."""
    scenario = _branch_rebind_scenario(tmp_path, monkeypatch)
    scenario.parent_image.unlink()
    assert not scenario.parent_image.exists()
    assert hashlib.sha256(scenario.branch_image.read_bytes()).hexdigest() == scenario.sha256
    opened = _record_opened_files(monkeypatch)

    prepared = _middleware_prepared_request(_branch_rebind_request(scenario))

    assert _image_urls(prepared) == [scenario.expected_url]
    assert scenario.branch_image.resolve() in opened


def test_branch_rebinds_inherited_image_with_mixed_case_parent_thread_id(tmp_path, monkeypatch):
    """A mixed-case parent thread lives under its ``~hex`` directory spelling."""
    scenario = _branch_rebind_scenario(tmp_path, monkeypatch, parent_thread_id="Parent-Thread")
    assert scenario.parent_image.parent.parent.parent.name == "~" + "Parent-Thread".encode("ascii").hex()
    assert scenario.branch_image.parent.parent.parent.name == scenario.branch_thread_id
    assert hashlib.sha256(scenario.branch_image.read_bytes()).hexdigest() == scenario.sha256

    prepared = _middleware_prepared_request(_branch_rebind_request(scenario))

    assert _image_urls(prepared) == [scenario.expected_url]


def test_branch_drops_inherited_image_when_branch_copy_sha256_mismatches(tmp_path, monkeypatch):
    """An equal length is not proof: only the recorded digest authorizes a rebind."""
    original = _branch_png_bytes()
    mismatch = _different_png_same_length(original)
    assert len(mismatch) == len(original)
    assert mismatch != original
    scenario = _branch_rebind_scenario(tmp_path, monkeypatch, branch_data=mismatch)
    assert hashlib.sha256(scenario.parent_image.read_bytes()).hexdigest() == scenario.sha256
    opened = _record_opened_files(monkeypatch)

    prepared = _middleware_prepared_request(_branch_rebind_request(scenario))

    assert _image_urls(prepared) == []
    assert scenario.parent_image.resolve() not in opened


def test_branch_drops_inherited_image_when_branch_copy_is_missing(tmp_path, monkeypatch):
    """No branch copy means no image: the parent thread's file stays untouched."""
    scenario = _branch_rebind_scenario(tmp_path, monkeypatch, branch_copy=False)
    assert not scenario.branch_image.exists()
    assert hashlib.sha256(scenario.parent_image.read_bytes()).hexdigest() == scenario.sha256
    opened = _record_opened_files(monkeypatch)

    prepared = _middleware_prepared_request(_branch_rebind_request(scenario))

    assert _image_urls(prepared) == []
    assert scenario.parent_image.resolve() not in opened


def test_branch_drops_legacy_inherited_image_without_sha256(tmp_path, monkeypatch):
    """Legacy metadata without a digest never authorizes a cross-thread rebind."""
    scenario = _branch_rebind_scenario(tmp_path, monkeypatch)
    assert scenario.branch_image.read_bytes() == scenario.parent_image.read_bytes()
    legacy_metadata = {"mime_type": "image/png", "size": len(scenario.data), "actual_path": str(scenario.parent_image)}
    assert "sha256" not in legacy_metadata
    opened = _record_opened_files(monkeypatch)

    prepared = _middleware_prepared_request(_branch_rebind_request(scenario, metadata=legacy_metadata))

    assert _image_urls(prepared) == []
    assert scenario.parent_image.resolve() not in opened
    assert scenario.branch_image.resolve() not in opened


def test_branch_rejects_cross_user_and_wrong_virtual_path_rebind(tmp_path, monkeypatch):
    """A matching branch copy cannot launder another user's file or a wrong root."""
    scenario = _branch_rebind_scenario(tmp_path, monkeypatch)
    opened = _record_opened_files(monkeypatch)

    other_user_uploads = scenario.paths.sandbox_uploads_dir("parent-thread", user_id="other-user")
    other_user_uploads.mkdir(parents=True)
    other_user_image = other_user_uploads / "sample.png"
    other_user_image.write_bytes(scenario.data)
    other_user_request = _branch_rebind_request(scenario, metadata={**scenario.metadata, "actual_path": str(other_user_image)})
    assert _image_urls(_middleware_prepared_request(other_user_request)) == []

    parent_outputs = scenario.paths.sandbox_outputs_dir("parent-thread", user_id=scenario.branch_user_id)
    parent_outputs.mkdir(parents=True)
    outputs_image = parent_outputs / "sample.png"
    outputs_image.write_bytes(scenario.data)
    wrong_root_request = _branch_rebind_request(scenario, metadata={**scenario.metadata, "actual_path": str(outputs_image)})
    assert _image_urls(_middleware_prepared_request(wrong_root_request)) == []

    assert other_user_image.resolve() not in opened
    assert outputs_image.resolve() not in opened


def test_branch_rejects_symlink_to_parent_image(tmp_path, monkeypatch):
    """A branch copy that is a symlink to the parent file is not a branch copy."""
    scenario = _branch_rebind_scenario(tmp_path, monkeypatch, branch_copy=False)
    symlink_or_skip(scenario.branch_image, scenario.parent_image)
    assert hashlib.sha256(scenario.branch_image.read_bytes()).hexdigest() == scenario.sha256

    prepared = _middleware_prepared_request(_branch_rebind_request(scenario))

    assert _image_urls(prepared) == []


_BACKSLASH_VIRTUAL_PATH = "/mnt/user-data/uploads/a\\b.png"


def _backslash_view_request(tmp_path, monkeypatch, *, stored_thread: str = "thread-test"):
    """Record a viewed image whose virtual name holds a literal backslash.

    POSIX stores ``a\\b.png`` as one file name; Windows resolves it as a nested
    path. Either way both copies sit inside this user's own thread mounts, so the
    middleware must still hand the image to the model (see #9187).
    """
    from deerflow.sandbox.tools import resolve_and_validate_user_data_path

    _isolate_sandbox_gate(monkeypatch)
    paths = Paths(tmp_path)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)

    def thread_data(thread_id: str) -> dict:
        return {
            "workspace_path": str(paths.sandbox_work_dir(thread_id, user_id="user-test")),
            "uploads_path": str(paths.sandbox_uploads_dir(thread_id, user_id="user-test")),
            "outputs_path": str(paths.sandbox_outputs_dir(thread_id, user_id="user-test")),
        }

    request_thread_data = thread_data("thread-test")
    data = _branch_png_bytes()
    current_copy = Path(resolve_and_validate_user_data_path(_BACKSLASH_VIRTUAL_PATH, request_thread_data))
    stored_path = Path(resolve_and_validate_user_data_path(_BACKSLASH_VIRTUAL_PATH, thread_data(stored_thread)))
    current_copy.parent.mkdir(parents=True, exist_ok=True)
    current_copy.write_bytes(data)
    if stored_path != current_copy:
        stored_path.parent.mkdir(parents=True, exist_ok=True)
        stored_path.write_bytes(data)

    messages = [
        AIMessage(content="", tool_calls=[_view_image_call("call-image", _BACKSLASH_VIRTUAL_PATH)]),
        ToolMessage(content=VIEW_IMAGE_SUCCESS_TEXT, tool_call_id="call-image"),
    ]
    metadata = {
        "mime_type": "image/png",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "actual_path": str(stored_path),
    }
    request = _model_request(messages, {_BACKSLASH_VIRTUAL_PATH: metadata})
    request.runtime.context = {"user_id": "user-test", "thread_id": "thread-test"}
    request.state["thread_data"] = request_thread_data
    expected_url = "data:image/png;base64," + base64.b64encode(data).decode("ascii")
    return SimpleNamespace(request=request, expected_url=expected_url, stored_path=stored_path, current_copy=current_copy)


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
async def test_same_thread_host_copy_with_backslash_name_reaches_model(tmp_path, monkeypatch, use_async):
    """A same-thread name with a literal backslash must not drop its image (#9187)."""
    scenario = _backslash_view_request(tmp_path, monkeypatch)
    opened = _record_opened_files(monkeypatch)

    prepared = await _async_middleware_prepared_request(scenario.request, use_async=use_async)

    assert _image_urls(prepared) == [scenario.expected_url]
    assert scenario.current_copy.resolve() in opened


@pytest.mark.skipif(os.name == "nt", reason="only POSIX stores a backslash as one name component")
def test_cross_thread_rebind_still_rejects_backslash_name(tmp_path, monkeypatch):
    """The rebind keeps the backslash refusal, because it rebuilds another thread's root.

    The branch owns an identical copy of the same virtual path, so a rebind that
    did not refuse the name would read it; the inherited parent path must stay
    declined. Windows resolves the name into more path parts, so its refusal
    comes from the suffix check instead and this case cannot distinguish them.
    """
    scenario = _backslash_view_request(tmp_path, monkeypatch, stored_thread="parent-thread")
    opened = _record_opened_files(monkeypatch)

    prepared = _middleware_prepared_request(scenario.request)

    assert _image_urls(prepared) == []
    assert scenario.current_copy.resolve() not in opened
    assert scenario.stored_path.resolve() not in opened
