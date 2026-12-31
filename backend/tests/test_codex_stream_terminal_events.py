"""Offline HTTP-stream regressions for Codex terminal response events."""

from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace

import httpx
import pytest
from langchain.agents import create_agent
from langchain_core.messages import HumanMessage

from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
from deerflow.config.app_config import AppConfig, LlmCallConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.models import openai_codex_provider as provider
from deerflow.models.credential_loader import CodexCliCredential


class EventStream(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, events: list[dict], tail_error: Exception | None = None):
        self.events = events
        self.tail_error = tail_error
        self.closed = False
        self.read_past_events = False

    def __iter__(self) -> Iterator[bytes]:
        for event in self.events:
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode()
        self.read_past_events = True
        if self.tail_error is not None:
            raise self.tail_error

    def close(self) -> None:
        self.closed = True

    async def __aiter__(self):
        for chunk in self:
            yield chunk

    async def aclose(self) -> None:
        self.close()


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(provider, "load_codex_cli_credential", lambda: CodexCliCredential("fake-token", "fake-account"))
    return provider.CodexChatModel(retry_max_attempts=3)


@pytest.fixture
def serve_events(monkeypatch):
    client_class = httpx.Client
    async_client_class = httpx.AsyncClient

    def install(events: list[dict], *, tail_error: Exception | None = None, status_code: int = 200):
        stream = EventStream(events, tail_error)
        requests = []

        def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(status_code, headers={"content-type": "text/event-stream"}, stream=stream)

        transport = httpx.MockTransport(handle)
        monkeypatch.setattr(provider.httpx, "Client", lambda **kwargs: client_class(transport=transport, **kwargs))
        monkeypatch.setattr(provider.httpx, "AsyncClient", lambda **kwargs: async_client_class(transport=transport, **kwargs))
        return stream, requests

    return install


def message_item(text: str) -> dict:
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


def refusal_item(text: str) -> dict:
    return {"type": "message", "role": "assistant", "status": "completed", "content": [{"type": "refusal", "refusal": text}]}


def completed_refusal_events(text: str, recover_streamed_output: bool) -> list[dict]:
    item = refusal_item(text)
    response = {
        "id": "resp-refusal",
        "status": "completed",
        "model": "gpt-5.4",
        "output": [] if recover_streamed_output else [item],
        "usage": {"input_tokens": 4, "output_tokens": 3, "total_tokens": 7},
    }
    events = [{"type": "response.output_item.done", "output_index": 0, "item": item}] if recover_streamed_output else []
    return [*events, {"type": "response.completed", "response": response}]


def _error_middleware():
    return LLMErrorHandlingMiddleware(
        app_config=AppConfig(
            sandbox=SandboxConfig(use="test"),
            llm_call=LlmCallConfig(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1),
        )
    )


@pytest.mark.parametrize("recover_streamed_output", [False, True])
def test_completed_response_does_not_wait_for_transport_eof(model, serve_events, recover_streamed_output):
    item = message_item("Report ready")
    response = {
        "id": "resp-complete",
        "status": "completed",
        "output": [] if recover_streamed_output else [item],
        "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
    }
    events = [
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": response},
    ]
    stream, requests = serve_events(events, tail_error=httpx.ReadTimeout("Connection stayed open after completion"))

    result = model.invoke([HumanMessage(content="Prepare a report")])

    assert result.content == "Report ready"
    assert result.usage_metadata == {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}
    assert len(requests) == 1
    assert stream.closed
    assert not stream.read_past_events


@pytest.mark.parametrize(
    ("event", "diagnostics"),
    [
        ({"type": "error", "code": "invalid_request", "message": "Unsupported model"}, ["error", "invalid_request", "Unsupported model"]),
        (
            {"type": "error", "error": {"code": "flex_unavailable", "message": "Service tier unavailable"}},
            ["error", "flex_unavailable", "Service tier unavailable"],
        ),
        (
            {"type": "response.failed", "response": {"status": "failed", "error": {"code": "server_error", "message": "Generation failed"}}},
            ["response.failed", "server_error", "Generation failed"],
        ),
        (
            {"type": "response.incomplete", "response": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}},
            ["response.incomplete", "max_output_tokens"],
        ),
    ],
)
def test_terminal_failure_keeps_diagnostics_and_closes_without_retry(model, serve_events, monkeypatch, event, diagnostics):
    events = [{"type": "response.output_item.done", "output_index": 0, "item": message_item("Partial answer")}, event]
    stream, requests = serve_events(events, tail_error=httpx.ReadTimeout("Connection stayed open after failure"))
    monkeypatch.setattr(provider.time, "sleep", lambda _: pytest.fail("SSE terminal errors must not trigger an HTTP retry"))

    with pytest.raises(RuntimeError) as caught:
        model.invoke([HumanMessage(content="Prepare a report")])

    for diagnostic in diagnostics:
        assert diagnostic in str(caught.value)
    assert "Partial answer" not in str(caught.value)
    assert len(requests) == 1
    assert stream.closed
    assert not stream.read_past_events


@pytest.mark.parametrize("details", ["rate limited", ["rate limited"], 429])
@pytest.mark.parametrize(
    ("event_type", "detail_key"),
    [("error", "error"), ("response.failed", "error"), ("response.incomplete", "incomplete_details")],
)
def test_terminal_failure_preserves_nonobject_details(model, serve_events, monkeypatch, event_type, detail_key, details):
    event = {"type": event_type}
    if event_type == "error":
        event[detail_key] = details
    else:
        event["response"] = {detail_key: details}
    stream, requests = serve_events([event], tail_error=httpx.ReadTimeout("Connection stayed open after failure"))
    monkeypatch.setattr(provider.time, "sleep", lambda _: pytest.fail("SSE terminal errors must not trigger an HTTP retry"))

    with pytest.raises(RuntimeError) as caught:
        model.invoke([HumanMessage(content="Hello")])

    assert str(caught.value) == f"Codex API {event_type}: {details}"
    assert len(requests) == 1
    assert stream.closed
    assert not stream.read_past_events


@pytest.mark.parametrize("event_type", ["response.failed", "response.incomplete"])
def test_terminal_failure_preserves_nonobject_response(model, serve_events, event_type):
    stream, requests = serve_events([{"type": event_type, "response": "rate limited"}])

    with pytest.raises(RuntimeError) as caught:
        model.invoke([HumanMessage(content="Hello")])

    assert str(caught.value) == f"Codex API {event_type}: rate limited"
    assert len(requests) == 1
    assert stream.closed
    assert not stream.read_past_events


@pytest.mark.parametrize(
    "event",
    [
        {"type": "error", "code": None, "message": "Request rejected"},
        {"type": "response.failed", "response": {"error": None}},
        {"type": "response.incomplete", "response": {"incomplete_details": None}},
    ],
)
def test_terminal_failure_with_unavailable_details_still_names_event(model, serve_events, event):
    stream, _ = serve_events([event])

    with pytest.raises(RuntimeError, match=event["type"].replace(".", r"\.")):
        model.invoke([HumanMessage(content="Hello")])

    assert stream.closed
    assert not stream.read_past_events


def test_transport_eof_without_terminal_event_remains_an_error(model, serve_events):
    stream, _ = serve_events([{"type": "response.output_item.done", "output_index": 0, "item": message_item("Partial")}])

    with pytest.raises(RuntimeError, match="without response.completed"):
        model.invoke([HumanMessage(content="Hello")])

    assert stream.closed
    assert stream.read_past_events


def test_http_status_failure_is_not_replaced_by_sse_error(model, serve_events):
    stream, requests = serve_events([], status_code=400)

    with pytest.raises(httpx.HTTPStatusError) as caught:
        model.invoke([HumanMessage(content="Hello")])

    assert caught.value.response.status_code == 400
    assert len(requests) == 1
    assert stream.closed


def test_completed_response_recovers_tool_calls_and_reasoning_before_closing(model, serve_events):
    tool_call = {"type": "function_call", "name": "save_report", "call_id": "call-report", "arguments": '{"name": "report.md"}'}
    reasoning = {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Save the completed report"}]}
    stream, _ = serve_events(
        [
            {"type": "response.output_item.done", "output_index": 1, "item": tool_call},
            {"type": "response.output_item.done", "output_index": 0, "item": reasoning},
            {"type": "response.completed", "response": {"status": "completed", "output": [], "usage": {}}},
        ],
        tail_error=httpx.ReadTimeout("Connection stayed open after tool-call completion"),
    )

    result = model.invoke([HumanMessage(content="Save the report")])

    assert result.tool_calls == [{"type": "tool_call", "name": "save_report", "id": "call-report", "args": {"name": "report.md"}}]
    assert result.additional_kwargs["reasoning_content"] == "Save the completed report"
    assert stream.closed
    assert not stream.read_past_events


@pytest.mark.parametrize("usage_shape", ["null", "omitted", "empty"])
@pytest.mark.parametrize("output_kind", ["text", "tool", "mixed"])
@pytest.mark.parametrize("recover_streamed_output", [False, True])
def test_completed_response_without_usage_preserves_output(model, serve_events, usage_shape, output_kind, recover_streamed_output):
    tool_call = {"type": "function_call", "name": "save_report", "call_id": "call-report", "arguments": '{"name": "report.md"}'}
    reasoning = {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Save the completed report"}]}
    items = {
        "text": [message_item("Report ready")],
        "tool": [tool_call],
        "mixed": [reasoning, message_item("Report ready"), tool_call],
    }[output_kind]
    response = {"id": "resp-no-usage", "status": "completed", "model": "gpt-5.4", "output": [] if recover_streamed_output else items}
    if usage_shape != "omitted":
        response["usage"] = None if usage_shape == "null" else {}
    events = [{"type": "response.output_item.done", "output_index": index, "item": item} for index, item in enumerate(items)] if recover_streamed_output else []
    events.append({"type": "response.completed", "response": response})
    stream, requests = serve_events(events, tail_error=httpx.ReadTimeout("Connection stayed open after completion"))

    result = model.invoke([HumanMessage(content="Prepare a report")])

    assert result.content == ("Report ready" if output_kind != "tool" else "")
    expected_calls = [{"type": "tool_call", "name": "save_report", "id": "call-report", "args": {"name": "report.md"}}] if output_kind != "text" else []
    assert result.tool_calls == expected_calls
    assert result.invalid_tool_calls == []
    assert result.additional_kwargs == ({"reasoning_content": "Save the completed report"} if output_kind == "mixed" else {})
    assert result.usage_metadata is None
    assert result.response_metadata["usage"] == {}
    assert result.response_metadata["model"] == "gpt-5.4"
    assert result.response_metadata["token_usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    assert len(requests) == 1
    assert stream.closed
    assert not stream.read_past_events


@pytest.mark.asyncio
@pytest.mark.parametrize("invocation", ["invoke", "ainvoke"])
@pytest.mark.parametrize("recover_streamed_output", [False, True])
async def test_unicode_separators_inside_codex_output_are_not_sse_line_breaks(model, serve_events, invocation, recover_streamed_output):
    text = "First\u2028second\u2029third\u0085last"
    item = message_item(text)
    events = [{"type": "response.output_item.done", "output_index": 0, "item": item}] if recover_streamed_output else []
    events.append({"type": "response.completed", "response": {"status": "completed", "output": [] if recover_streamed_output else [item]}})
    stream, requests = serve_events(events)
    messages = [HumanMessage(content="Read the report")]

    result = model.invoke(messages) if invocation == "invoke" else await model.ainvoke(messages)

    assert result.content == text
    assert len(requests) == 1
    assert stream.closed
    assert not stream.read_past_events


@pytest.mark.asyncio
async def test_async_completed_response_without_usage_preserves_output(model, serve_events):
    stream, requests = serve_events([{"type": "response.completed", "response": {"status": "completed", "output": [message_item("Report ready")], "usage": None}}])

    result = await model.ainvoke([HumanMessage(content="Prepare a report")])

    assert result.content == "Report ready"
    assert result.usage_metadata is None
    assert result.response_metadata["usage"] == {}
    assert len(requests) == 1
    assert stream.closed
    assert not stream.read_past_events


@pytest.mark.parametrize("tokens", [0, 7])
def test_completed_response_usage_mapping_preserves_counts(model, serve_events, tokens):
    usage = {"input_tokens": tokens, "output_tokens": tokens, "total_tokens": 2 * tokens, "input_tokens_details": {"cached_tokens": tokens}, "output_tokens_details": {"reasoning_tokens": tokens}}
    stream, _ = serve_events([{"type": "response.completed", "response": {"status": "completed", "output": [message_item("Report ready")], "usage": usage}}])

    result = model.invoke([HumanMessage(content="Prepare a report")])

    assert result.usage_metadata == {"input_tokens": tokens, "output_tokens": tokens, "total_tokens": 2 * tokens, "input_token_details": {"cache_read": tokens}, "output_token_details": {"reasoning": tokens}}
    assert result.response_metadata["usage"] == usage
    assert result.response_metadata["token_usage"] == {"prompt_tokens": tokens, "completion_tokens": tokens, "total_tokens": 2 * tokens}
    assert stream.closed
    assert not stream.read_past_events


REFUSAL_TEXT = "I cannot help with that request."


@pytest.mark.parametrize("recover_streamed_output", [False, True])
def test_completed_refusal_preserves_visible_explanation(model, serve_events, recover_streamed_output):
    stream, requests = serve_events(
        completed_refusal_events(REFUSAL_TEXT, recover_streamed_output),
        tail_error=httpx.ReadTimeout("Connection stayed open after refusal"),
    )

    result = model.invoke([HumanMessage(content="Hello")])

    assert result.content == REFUSAL_TEXT
    assert result.additional_kwargs == {"refusal": REFUSAL_TEXT}
    assert result.response_metadata["finish_reason"] == "refusal"
    assert result.usage_metadata == {"input_tokens": 4, "output_tokens": 3, "total_tokens": 7}
    assert result.tool_calls == []
    assert len(requests) == 1
    assert stream.closed
    assert not stream.read_past_events


@pytest.mark.asyncio
@pytest.mark.parametrize("recover_streamed_output", [False, True])
async def test_async_completed_refusal_preserves_visible_explanation(model, serve_events, recover_streamed_output):
    stream, requests = serve_events(
        completed_refusal_events(REFUSAL_TEXT, recover_streamed_output),
        tail_error=httpx.ReadTimeout("Connection stayed open after refusal"),
    )

    result = await model.ainvoke([HumanMessage(content="Hello")])

    assert result.content == REFUSAL_TEXT
    assert result.additional_kwargs == {"refusal": REFUSAL_TEXT}
    assert result.response_metadata["finish_reason"] == "refusal"
    assert result.usage_metadata == {"input_tokens": 4, "output_tokens": 3, "total_tokens": 7}
    assert result.tool_calls == []
    assert len(requests) == 1
    assert stream.closed
    assert not stream.read_past_events


@pytest.mark.parametrize("recover_streamed_output", [False, True])
def test_completed_refusal_is_not_retried_by_error_middleware(model, serve_events, recover_streamed_output):
    stream, requests = serve_events(completed_refusal_events(REFUSAL_TEXT, recover_streamed_output))
    middleware = _error_middleware()

    result = middleware.wrap_model_call(SimpleNamespace(), lambda _request: model.invoke([HumanMessage(content="Hello")]))

    assert result.content == REFUSAL_TEXT
    assert result.additional_kwargs["refusal"] == REFUSAL_TEXT
    assert "deerflow_error_fallback" not in result.additional_kwargs
    assert len(requests) == 1
    assert stream.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("recover_streamed_output", [False, True])
async def test_async_completed_refusal_is_not_retried_by_error_middleware(model, serve_events, recover_streamed_output):
    stream, requests = serve_events(completed_refusal_events(REFUSAL_TEXT, recover_streamed_output))
    middleware = _error_middleware()

    async def handler(_request):
        return await model.ainvoke([HumanMessage(content="Hello")])

    result = await middleware.awrap_model_call(SimpleNamespace(), handler)

    assert result.content == REFUSAL_TEXT
    assert result.additional_kwargs["refusal"] == REFUSAL_TEXT
    assert "deerflow_error_fallback" not in result.additional_kwargs
    assert len(requests) == 1
    assert stream.closed


def test_agent_turn_preserves_completed_codex_refusal(model, serve_events):
    stream, requests = serve_events(completed_refusal_events(REFUSAL_TEXT, recover_streamed_output=False))
    agent = create_agent(model=model, tools=[], middleware=[_error_middleware()], context_schema=dict)

    state = agent.invoke(
        {"messages": [HumanMessage(content="Hello")]},
        context={"thread_id": "refusal-thread", "run_id": "refusal-run"},
    )

    final_message = state["messages"][-1]
    assert final_message.content == REFUSAL_TEXT
    assert final_message.additional_kwargs["refusal"] == REFUSAL_TEXT
    assert "deerflow_error_fallback" not in final_message.additional_kwargs
    assert len(requests) == 1
    assert stream.closed
