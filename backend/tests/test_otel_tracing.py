"""Tests for the OpenTelemetry GenAI tracing provider (``deerflow.tracing.otel``)."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from langchain.tools import ToolRuntime
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import tool
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import Command
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from deerflow.config.tracing_config import reset_tracing_config
from deerflow.trace_context import DEERFLOW_TRACE_METADATA_KEY
from deerflow.tracing.metadata import (
    OTEL_AGENT_NAME_METADATA_KEY,
    OTEL_CONVERSATION_ID_METADATA_KEY,
    OTEL_MODEL_NAME_METADATA_KEY,
    build_otel_trace_metadata,
    inject_langfuse_metadata,
)
from deerflow.tracing.otel import OtelGenAiCallbackHandler, reset_otel_tracing

_TRACING_ENV = (
    "LANGSMITH_TRACING",
    "LANGCHAIN_TRACING_V2",
    "LANGCHAIN_TRACING",
    "LANGSMITH_API_KEY",
    "LANGCHAIN_API_KEY",
    "LANGFUSE_TRACING",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "MONOCLE_TRACING",
    "MONOCLE_EXPORTERS",
    "OKAHU_API_KEY",
    "OTEL_TRACING",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
    "OTEL_SERVICE_NAME",
    "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT",
)


@pytest.fixture(autouse=True)
def clear_tracing_env(monkeypatch):
    for name in _TRACING_ENV:
        monkeypatch.delenv(name, raising=False)
    reset_tracing_config()
    reset_otel_tracing()
    yield
    reset_tracing_config()
    reset_otel_tracing()


@pytest.fixture
def span_exporter():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        yield exporter, provider.get_tracer("test")
    finally:
        provider.shutdown()


def _metadata(**overrides: Any) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        OTEL_CONVERSATION_ID_METADATA_KEY: "thread-1",
        OTEL_AGENT_NAME_METADATA_KEY: "lead-agent",
        OTEL_MODEL_NAME_METADATA_KEY: "gpt-4o",
        DEERFLOW_TRACE_METADATA_KEY: "trace-abc",
    }
    metadata.update(overrides)
    return metadata


def _by_name(exporter: InMemorySpanExporter) -> dict[str, Any]:
    return {span.name: span for span in exporter.get_finished_spans()}


def test_graph_run_exports_agent_chat_and_tool_spans(span_exporter):
    exporter, tracer = span_exporter
    handler = OtelGenAiCallbackHandler(tracer)
    root_run, node_run, llm_run, tool_run = (uuid.uuid4() for _ in range(4))
    metadata = _metadata()

    handler.on_chain_start({"name": "LangGraph"}, {}, run_id=root_run, parent_run_id=None, metadata=metadata)
    handler.on_chain_start({"name": "agent"}, {}, run_id=node_run, parent_run_id=root_run, metadata=metadata)
    handler.on_chat_model_start(
        {"id": ["langchain", "chat_models", "openai", "ChatOpenAI"], "kwargs": {"model_name": "gpt-4o"}},
        [[HumanMessage(content="secret prompt")]],
        run_id=llm_run,
        parent_run_id=node_run,
        metadata={**metadata, "ls_model_name": "gpt-4o-mini", "ls_provider": "openai"},
        invocation_params={"model": "gpt-4o-mini"},
    )
    handler.on_llm_end(
        LLMResult(
            generations=[
                [
                    ChatGeneration(
                        message=AIMessage(
                            content="secret answer",
                            usage_metadata={"input_tokens": 12, "output_tokens": 5, "total_tokens": 17},
                            response_metadata={"model_name": "gpt-4o-mini-2024-07-18", "finish_reason": "stop", "id": "resp_123"},
                        )
                    )
                ]
            ]
        ),
        run_id=llm_run,
        parent_run_id=node_run,
    )
    handler.on_tool_start(
        {"name": "web_search"},
        "query",
        run_id=tool_run,
        parent_run_id=node_run,
        metadata={**metadata, "tool_call_id": "call_1"},
    )
    handler.on_tool_end("result", run_id=tool_run, parent_run_id=node_run)
    handler.on_chain_end({}, run_id=node_run, parent_run_id=root_run)
    handler.on_chain_end({}, run_id=root_run, parent_run_id=None)

    spans = exporter.get_finished_spans()
    assert sorted(span.name for span in spans) == [
        "chat gpt-4o-mini",
        "execute_tool web_search",
        "invoke_agent lead-agent",
    ]
    agent = _by_name(exporter)["invoke_agent lead-agent"]
    chat = _by_name(exporter)["chat gpt-4o-mini"]
    tool = _by_name(exporter)["execute_tool web_search"]

    # Intermediate graph chains do not get spans; model and tool attach to the agent span.
    assert chat.parent is not None and chat.parent.span_id == agent.context.span_id
    assert tool.parent is not None and tool.parent.span_id == agent.context.span_id

    assert agent.attributes["gen_ai.operation.name"] == "invoke_agent"
    assert agent.attributes["gen_ai.agent.name"] == "lead-agent"
    assert agent.attributes["gen_ai.conversation.id"] == "thread-1"
    assert agent.attributes["deerflow.model_name"] == "gpt-4o"
    assert agent.attributes["deerflow.trace_id"] == "trace-abc"
    assert agent.attributes["gen_ai.usage.input_tokens"] == 12
    assert agent.attributes["gen_ai.usage.output_tokens"] == 5

    assert chat.attributes["gen_ai.operation.name"] == "chat"
    assert chat.attributes["gen_ai.provider.name"] == "openai"
    assert chat.attributes["gen_ai.request.model"] == "gpt-4o-mini"
    assert chat.attributes["gen_ai.response.model"] == "gpt-4o-mini-2024-07-18"
    assert chat.attributes["gen_ai.response.id"] == "resp_123"
    assert list(chat.attributes["gen_ai.response.finish_reasons"]) == ["stop"]
    assert chat.attributes["gen_ai.usage.input_tokens"] == 12
    assert chat.attributes["gen_ai.usage.output_tokens"] == 5
    assert chat.attributes["gen_ai.conversation.id"] == "thread-1"

    assert tool.attributes["gen_ai.operation.name"] == "execute_tool"
    assert tool.attributes["gen_ai.tool.name"] == "web_search"
    assert tool.attributes["gen_ai.tool.type"] == "function"
    assert tool.attributes["gen_ai.tool.call.id"] == "call_1"
    assert tool.attributes["gen_ai.conversation.id"] == "thread-1"

    # Prompt, answer and tool payloads are never copied onto spans.
    assert "gen_ai.input.messages" not in chat.attributes
    assert "gen_ai.output.messages" not in chat.attributes
    assert "gen_ai.tool.call.result" not in tool.attributes


def test_llm_end_reads_llm_output_usage_and_provider_from_serialized(span_exporter):
    exporter, tracer = span_exporter
    handler = OtelGenAiCallbackHandler(tracer)
    llm_run = uuid.uuid4()

    handler.on_chat_model_start(
        {"id": ["langchain", "chat_models", "anthropic", "ChatAnthropic"]},
        [[HumanMessage(content="hi")]],
        run_id=llm_run,
        parent_run_id=None,
        metadata={},
        invocation_params={"model": "claude-sonnet-4"},
    )
    handler.on_llm_end(
        LLMResult(
            generations=[[ChatGeneration(message=AIMessage(content="hello"))]],
            llm_output={
                "token_usage": {"prompt_tokens": 7, "completion_tokens": 3},
                "model_name": "claude-sonnet-4-20250514",
                "finish_reason": "end_turn",
                "id": "msg_1",
            },
        ),
        run_id=llm_run,
        parent_run_id=None,
    )

    (span,) = exporter.get_finished_spans()
    assert span.name == "chat claude-sonnet-4"
    assert span.attributes["gen_ai.provider.name"] == "anthropic"
    assert span.attributes["gen_ai.request.model"] == "claude-sonnet-4"
    assert span.attributes["gen_ai.response.model"] == "claude-sonnet-4-20250514"
    assert span.attributes["gen_ai.response.id"] == "msg_1"
    assert list(span.attributes["gen_ai.response.finish_reasons"]) == ["end_turn"]
    assert span.attributes["gen_ai.usage.input_tokens"] == 7
    assert span.attributes["gen_ai.usage.output_tokens"] == 3


def test_errors_mark_spans_failed_and_end_them(span_exporter):
    exporter, tracer = span_exporter
    handler = OtelGenAiCallbackHandler(tracer)
    root_run, llm_run, tool_run = (uuid.uuid4() for _ in range(3))

    handler.on_chain_start({}, {}, run_id=root_run, parent_run_id=None, metadata=_metadata())
    handler.on_chat_model_start({"id": ["langchain", "chat_models", "openai", "ChatOpenAI"]}, [[]], run_id=llm_run, parent_run_id=root_run, metadata=_metadata())
    handler.on_llm_error(RuntimeError("model down"), run_id=llm_run, parent_run_id=root_run)
    handler.on_tool_start({"name": "bash"}, "ls", run_id=tool_run, parent_run_id=root_run, metadata=_metadata())
    handler.on_tool_error(ValueError("tool failed"), run_id=tool_run, parent_run_id=root_run)
    handler.on_chain_error(RuntimeError("graph failed"), run_id=root_run, parent_run_id=None)

    spans = exporter.get_finished_spans()
    assert len(spans) == 3
    for span in spans:
        assert span.status.status_code is StatusCode.ERROR
        assert any(event.name == "exception" for event in span.events)


def test_root_chain_without_known_parent_starts_its_own_agent_span(span_exporter):
    exporter, tracer = span_exporter
    handler = OtelGenAiCallbackHandler(tracer)
    subagent_run = uuid.uuid4()

    # A subagent handler attached on its own graph sees an unknown parent run id.
    handler.on_chain_start(
        {},
        {},
        run_id=subagent_run,
        parent_run_id=uuid.uuid4(),
        metadata=_metadata(**{OTEL_AGENT_NAME_METADATA_KEY: "subagent:general-purpose"}),
    )
    handler.on_chain_end({}, run_id=subagent_run, parent_run_id=None)

    (span,) = exporter.get_finished_spans()
    assert span.name == "invoke_agent subagent:general-purpose"
    assert span.attributes["gen_ai.agent.name"] == "subagent:general-purpose"
    assert span.parent is None


def test_langchain_sync_and_async_runs_emit_spans(span_exporter):
    exporter, tracer = span_exporter
    model = FakeListChatModel(responses=["hello"])
    chain = RunnableLambda(lambda messages: messages) | model
    metadata = _metadata()

    chain.invoke([HumanMessage(content="hi")], config={"callbacks": [OtelGenAiCallbackHandler(tracer)], "metadata": metadata})
    asyncio.run(chain.ainvoke([HumanMessage(content="hi")], config={"callbacks": [OtelGenAiCallbackHandler(tracer)], "metadata": metadata}))

    spans = exporter.get_finished_spans()
    agent_spans = [span for span in spans if span.name == "invoke_agent lead-agent"]
    chat_spans = [span for span in spans if span.name == "chat"]
    assert len(agent_spans) == 2
    assert len(chat_spans) == 2
    assert {chat.parent.span_id for chat in chat_spans if chat.parent is not None} == {span.context.span_id for span in agent_spans}
    for chat in chat_spans:
        assert chat.attributes["gen_ai.operation.name"] == "chat"
        assert chat.attributes["gen_ai.conversation.id"] == "thread-1"


def test_inject_langfuse_metadata_also_injects_otel_metadata_when_enabled(monkeypatch):
    monkeypatch.setenv("OTEL_TRACING", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    reset_tracing_config()

    config: dict[str, Any] = {"metadata": {"deerflow_trace_id": "caller-trace"}}
    inject_langfuse_metadata(
        config,
        thread_id="thread-client",
        user_id="alice",
        assistant_id="lead-agent",
        model_name="gpt-4o",
        deerflow_trace_id="generated-trace",
    )

    metadata = config["metadata"]
    assert metadata["deerflow_conversation_id"] == "thread-client"
    assert metadata[OTEL_AGENT_NAME_METADATA_KEY] == "lead-agent"
    assert metadata["deerflow_model_name"] == "gpt-4o"
    assert "deerflow_agent_name" not in metadata
    # Caller-supplied metadata wins over the tracing builder.
    assert metadata[DEERFLOW_TRACE_METADATA_KEY] == "caller-trace"
    assert "langfuse_session_id" not in metadata


def test_inject_langfuse_metadata_preserves_checkpoint_agent_binding(monkeypatch):
    monkeypatch.setenv("OTEL_TRACING", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    reset_tracing_config()

    config: dict[str, Any] = {"metadata": {"deerflow_agent_name": "__default__"}}
    inject_langfuse_metadata(
        config,
        thread_id="thread-worker",
        assistant_id="lead-agent",
        model_name="gpt-4o",
        deerflow_trace_id="generated-trace",
    )

    assert config["metadata"]["deerflow_agent_name"] == "__default__"
    assert config["metadata"][OTEL_AGENT_NAME_METADATA_KEY] == "lead-agent"


def test_handler_uses_distinct_agent_name_key_over_checkpoint_binding(span_exporter):
    exporter, tracer = span_exporter
    handler = OtelGenAiCallbackHandler(tracer)
    run = uuid.uuid4()

    handler.on_chain_start(
        {},
        {},
        run_id=run,
        parent_run_id=None,
        metadata=_metadata(**{"deerflow_agent_name": "__default__"}),
    )
    handler.on_chain_end({}, run_id=run, parent_run_id=None)

    (span,) = exporter.get_finished_spans()
    assert span.name == "invoke_agent lead-agent"
    assert span.attributes["gen_ai.agent.name"] == "lead-agent"


def test_chain_error_keeps_accumulated_agent_usage(span_exporter):
    exporter, tracer = span_exporter
    handler = OtelGenAiCallbackHandler(tracer)
    root_run = uuid.uuid4()
    handler.on_chain_start({}, {}, run_id=root_run, parent_run_id=None, metadata=_metadata())
    for input_tokens, output_tokens in ((12, 5), (12, 5)):
        llm_run = uuid.uuid4()
        handler.on_chat_model_start(
            {"id": ["langchain", "chat_models", "openai", "ChatOpenAI"]},
            [[]],
            run_id=llm_run,
            parent_run_id=root_run,
            metadata=_metadata(),
        )
        handler.on_llm_end(
            LLMResult(
                generations=[
                    [
                        ChatGeneration(
                            message=AIMessage(
                                content="secret",
                                usage_metadata={
                                    "input_tokens": input_tokens,
                                    "output_tokens": output_tokens,
                                    "total_tokens": input_tokens + output_tokens,
                                },
                            )
                        )
                    ]
                ]
            ),
            run_id=llm_run,
            parent_run_id=root_run,
        )
    handler.on_chain_error(RuntimeError("tool failed with secret input"), run_id=root_run, parent_run_id=None)

    agent = _by_name(exporter)["invoke_agent lead-agent"]
    assert agent.status.status_code is StatusCode.ERROR
    assert agent.attributes["gen_ai.usage.input_tokens"] == 24
    assert agent.attributes["gen_ai.usage.output_tokens"] == 10
    assert [dict(event.attributes) for event in agent.events if event.name == "exception"] == [{"exception.type": "RuntimeError"}]


def test_chain_error_before_any_usage_omits_usage_attributes(span_exporter):
    exporter, tracer = span_exporter
    handler = OtelGenAiCallbackHandler(tracer)
    root_run = uuid.uuid4()

    handler.on_chain_start({}, {}, run_id=root_run, parent_run_id=None, metadata=_metadata())
    handler.on_chain_error(ValueError("failed before model call"), run_id=root_run, parent_run_id=None)

    (span,) = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert "gen_ai.usage.input_tokens" not in span.attributes
    assert "gen_ai.usage.output_tokens" not in span.attributes


def test_tool_error_events_exclude_exception_message_and_stacktrace(span_exporter):
    exporter, tracer = span_exporter
    handler = OtelGenAiCallbackHandler(tracer)
    secret = "secret-tool-argument-42"
    tool_run = uuid.uuid4()

    handler.on_tool_start({"name": "typed_tool"}, secret, run_id=tool_run, parent_run_id=None, metadata=_metadata())
    try:
        raise ValueError(f"invalid integer: {secret}")
    except ValueError as exc:
        handler.on_tool_error(exc, run_id=tool_run, parent_run_id=None)

    (span,) = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description == "ValueError"
    assert span.attributes["error.type"] == "ValueError"
    assert not any("exception.message" in key or "exception.stacktrace" in key for key in span.attributes)
    exception_events = [event for event in span.events if event.name == "exception"]
    assert len(exception_events) == 1
    assert dict(exception_events[0].attributes) == {"exception.type": "ValueError"}
    assert secret not in repr(dict(span.attributes))
    assert secret not in repr([dict(event.attributes) for event in span.events])


def test_inject_langfuse_metadata_is_noop_when_only_otel_is_disabled():
    config: dict[str, Any] = {"metadata": {"existing": "value"}}
    inject_langfuse_metadata(config, thread_id="thread-1", assistant_id="lead-agent", model_name="gpt-4o", deerflow_trace_id="trace-1")
    assert config["metadata"] == {"existing": "value"}


def test_build_otel_trace_metadata_returns_empty_when_otel_disabled():
    assert build_otel_trace_metadata(thread_id="thread-1", assistant_id="lead-agent", deerflow_trace_id="trace-1") == {}


class _SecretState(MessagesState):
    secret: str


def _run_tool_graph(tracer, *, capture_content: bool) -> None:
    """Run model and tools in a real graph whose state, context and config hold a secret."""

    @tool
    def lookup(query: str, runtime: ToolRuntime) -> str:
        """Look something up."""
        assert runtime.state["secret"] == "STATE-SECRET"
        return f"found {query}"

    @tool
    def handoff(query: str, runtime: ToolRuntime) -> Command:
        """Return a state update."""
        return Command(update={"secret": "STATE-SECRET", "messages": [ToolMessage("handed off", tool_call_id=runtime.tool_call_id)]})

    def call_model(state, config):
        FakeListChatModel(responses=["the answer"]).invoke([SystemMessage("be brief"), HumanMessage("the question")], config)
        calls = [{"name": "lookup", "args": {"query": "Köln"}, "id": "c1"}, {"name": "handoff", "args": {"query": "b"}, "id": "c2"}]
        return {"messages": [AIMessage("", tool_calls=calls)]}

    graph = StateGraph(_SecretState)
    graph.add_node("model", call_model)
    graph.add_node("tools", ToolNode([lookup, handoff]))
    graph.add_edge(START, "model")
    graph.add_edge("model", "tools")
    graph.add_edge("tools", END)
    handler = OtelGenAiCallbackHandler(tracer, capture_content=capture_content)
    graph.compile().invoke({"messages": [], "secret": "STATE-SECRET"}, {"callbacks": [handler], "metadata": _metadata(), "configurable": {"token": "STATE-SECRET"}})


_CONTENT_KEYS = {"gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.tool.call.arguments", "gen_ai.tool.call.result"}


def test_content_is_not_recorded_by_default(span_exporter):
    exporter, tracer = span_exporter
    _run_tool_graph(tracer, capture_content=False)

    spans = exporter.get_finished_spans()
    assert len(spans) == 4
    assert not any(_CONTENT_KEYS & set(span.attributes) for span in spans)


def test_opt_in_records_messages_and_tool_content_without_injected_state(span_exporter):
    exporter, tracer = span_exporter
    _run_tool_graph(tracer, capture_content=True)

    spans = _by_name(exporter)
    chat = next(span for name, span in spans.items() if name.startswith("chat"))
    assert json.loads(chat.attributes["gen_ai.input.messages"]) == [
        {"role": "system", "parts": [{"type": "text", "content": "be brief"}]},
        {"role": "user", "parts": [{"type": "text", "content": "the question"}]},
    ]
    assert json.loads(chat.attributes["gen_ai.output.messages"]) == [{"role": "assistant", "parts": [{"type": "text", "content": "the answer"}], "finish_reason": "unknown"}]
    assert spans["execute_tool lookup"].attributes["gen_ai.tool.call.arguments"] == '{"query": "Köln"}'
    assert spans["execute_tool lookup"].attributes["gen_ai.tool.call.result"] == "found Köln"
    assert spans["execute_tool handoff"].attributes["gen_ai.tool.call.result"] == "handed off"
    assert "STATE-SECRET" not in str([dict(span.attributes) for span in exporter.get_finished_spans()])


def test_opt_in_keeps_tool_calls_and_names_media_without_data(span_exporter):
    exporter, tracer = span_exporter
    handler = OtelGenAiCallbackHandler(tracer, capture_content=True)
    run_id = uuid.uuid4()
    call = {"name": "web_search", "args": {"q": "x"}, "id": "c1"}
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,PIXELS"}}
    history = [
        HumanMessage([{"type": "text", "text": "what is this?"}, image]),
        AIMessage([{"type": "tool_use", "id": "c1", "name": "web_search", "input": {"q": "x"}}], tool_calls=[call]),
        ToolMessage("a cat", tool_call_id="c1"),
    ]
    handler.on_chat_model_start({}, [history], run_id=run_id, metadata={"ls_model_name": "m"})
    handler.on_llm_end(LLMResult(generations=[[ChatGeneration(message=AIMessage("", tool_calls=[call], response_metadata={"finish_reason": "tool_calls"}))]]), run_id=run_id)

    attributes = _by_name(exporter)["chat m"].attributes
    recorded_call = {"type": "tool_call", "id": "c1", "name": "web_search", "arguments": {"q": "x"}}
    assert json.loads(attributes["gen_ai.input.messages"]) == [
        {"role": "user", "parts": [{"type": "text", "content": "what is this?"}, {"type": "image_url"}]},
        {"role": "assistant", "parts": [recorded_call]},
        {"role": "tool", "parts": [{"type": "tool_call_response", "id": "c1", "response": "a cat"}]},
    ]
    assert json.loads(attributes["gen_ai.output.messages"]) == [{"role": "assistant", "parts": [recorded_call], "finish_reason": "tool_calls"}]


def test_opt_in_keeps_error_events_free_of_content_and_objects_opaque(span_exporter):
    exporter, tracer = span_exporter
    handler = OtelGenAiCallbackHandler(tracer, capture_content=True)

    class Connection:
        def __repr__(self) -> str:
            return "Connection(password=hunter2)"

    run_id = uuid.uuid4()
    handler.on_tool_start({"name": "query"}, "", inputs={"sql": "select 1", "conn": Connection()}, run_id=run_id, metadata=_metadata())
    handler.on_tool_error(ValueError("failed for hunter2"), run_id=run_id)

    span = _by_name(exporter)["execute_tool query"]
    assert json.loads(span.attributes["gen_ai.tool.call.arguments"]) == {"sql": "select 1", "conn": "<Connection>"}
    assert "gen_ai.tool.call.result" not in span.attributes
    assert dict(span.events[0].attributes) == {"exception.type": "ValueError"}
    assert "hunter2" not in f"{dict(span.attributes)} {span.status.description}"


def test_span_length_limit_of_the_sdk_cuts_content(monkeypatch):
    monkeypatch.setenv("OTEL_SPAN_ATTRIBUTE_VALUE_LENGTH_LIMIT", "10")
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    handler = OtelGenAiCallbackHandler(provider.get_tracer("test"), capture_content=True)
    run_id = uuid.uuid4()
    handler.on_tool_start({"name": "bash"}, "x" * 50, run_id=run_id)
    handler.on_tool_end("y" * 50, run_id=run_id)

    assert _by_name(exporter)["execute_tool bash"].attributes["gen_ai.tool.call.result"] == "y" * 10
