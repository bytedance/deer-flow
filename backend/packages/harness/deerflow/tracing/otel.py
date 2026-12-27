"""OpenTelemetry GenAI tracing for DeerFlow agent runs.

``OTEL_TRACING`` enables a LangChain callback handler that exports OTLP/HTTP
spans following the OpenTelemetry GenAI semantic conventions: the graph root is
an ``invoke_agent`` span, each chat model call is a ``chat`` span, and each
tool call (including MCP tools) is an ``execute_tool`` span. Spans record
structural metadata and provider-reported token usage only. Prompt text, model
output, tool arguments and tool results enter a span only when the operator sets
``OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT``.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage
from langgraph.types import Command

from deerflow.trace_context import DEERFLOW_TRACE_METADATA_KEY
from deerflow.tracing.metadata import (
    OTEL_AGENT_NAME_METADATA_KEY,
    OTEL_CONVERSATION_ID_METADATA_KEY,
    OTEL_MODEL_NAME_METADATA_KEY,
)

logger = logging.getLogger(__name__)

_INSTRUMENTATION_SCOPE = "deerflow.harness"
_OPERATION_INVOKE_AGENT = "invoke_agent"
_OPERATION_CHAT = "chat"
_OPERATION_EXECUTE_TOOL = "execute_tool"

_tracer_lock = threading.Lock()
_tracer_provider: Any | None = None
_tracer: Any | None = None


def get_otel_tracer(config: Any) -> Any:
    """Return the process-wide OTLP tracer, creating its provider on first use.

    DeerFlow owns its own ``TracerProvider`` rather than installing the global
    one: Monocle and Langfuse already arbitrate the global provider, so a
    separate provider lets this exporter run beside them without taking over.
    """
    global _tracer_provider, _tracer
    if _tracer is not None:
        return _tracer
    with _tracer_lock:
        if _tracer is not None:
            return _tracer
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
        except ImportError as exc:
            raise RuntimeError("OTEL_TRACING is enabled but the OpenTelemetry SDK is not installed. Install the 'otel' extra: `uv sync --extra otel` in backend/, or `pip install 'deerflow-harness[otel]'`.") from exc
        provider = TracerProvider(resource=Resource.create({"service.name": config.service_name}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=config.endpoint, headers=config.headers or None)))
        _tracer_provider = provider
        _tracer = provider.get_tracer(_INSTRUMENTATION_SCOPE)
    return _tracer


def reset_otel_tracing() -> None:
    """Shut down the cached tracer provider and forget it (used by tests)."""
    global _tracer_provider, _tracer
    with _tracer_lock:
        provider = _tracer_provider
        _tracer_provider = None
        _tracer = None
    if provider is not None:
        try:
            provider.shutdown()
        except Exception:  # pragma: no cover - best effort teardown
            logger.debug("OpenTelemetry tracer provider shutdown failed", exc_info=True)


def create_otel_callback_handler(config: Any) -> OtelGenAiCallbackHandler:
    """Build the per-run GenAI callback handler over the shared OTLP tracer."""
    return OtelGenAiCallbackHandler(get_otel_tracer(config), capture_content=config.capture_content)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


_SAFE_ERROR_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def _safe_error_type(error: Any) -> str:
    name = type(error).__name__ if error is not None else "Exception"
    return name if _SAFE_ERROR_TYPE_RE.fullmatch(name) else "Exception"


def _first_str(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


_MESSAGE_ROLES = {"human": "user", "ai": "assistant", "AIMessageChunk": "assistant", "function": "tool"}


def _to_json(value: Any) -> str:
    # A value JSON cannot express is written as its type name, never as its
    # repr: runtime objects must not carry their state into a span.
    return json.dumps(value, ensure_ascii=False, default=lambda item: f"<{type(item).__name__}>")


def _content_parts(content: Any) -> list[dict[str, Any]]:
    """Return text parts; other blocks (images, files) are named by type, without their data."""
    parts: list[dict[str, Any]] = []
    for block in content if isinstance(content, list) else [content]:
        if isinstance(block, dict) and block.get("type", "text") != "text":
            parts.append({"type": str(block["type"])})
            continue
        text = block.get("text") if isinstance(block, dict) else block
        if isinstance(text, str) and text:
            parts.append({"type": "text", "content": text})
    return parts


def _message_payload(message: Any, finish_reason: str | None = None) -> dict[str, Any]:
    """Convert a LangChain message to the GenAI semantic-convention message shape."""
    message_type = str(getattr(message, "type", "user"))
    content = getattr(message, "content", None)
    if message_type == "tool":
        response = content if isinstance(content, str) else _content_parts(content)
        parts = [{"type": "tool_call_response", "id": getattr(message, "tool_call_id", None), "response": response}]
    else:
        # Some providers repeat a tool call as a content block; the parsed call below is the complete one.
        parts = [part for part in _content_parts(content) if part["type"] not in ("tool_use", "tool_call", "function_call")]
    for call in getattr(message, "tool_calls", None) or []:
        parts.append({"type": "tool_call", "id": call.get("id"), "name": call.get("name"), "arguments": call.get("args")})
    payload: dict[str, Any] = {"role": _MESSAGE_ROLES.get(message_type, message_type), "parts": parts}
    if finish_reason:
        payload["finish_reason"] = finish_reason
    return payload


def _input_messages(inputs: Any) -> str:
    """Serialize chat message batches or plain prompts as ``gen_ai.input.messages``."""
    messages: list[dict[str, Any]] = []
    for item in inputs or []:
        if isinstance(item, str):
            messages.append({"role": "user", "parts": _content_parts(item)})
        else:
            messages.extend(_message_payload(message) for message in item)
    return _to_json(messages)


def _output_messages(response: Any) -> str:
    """Serialize an ``LLMResult`` as ``gen_ai.output.messages``."""
    messages: list[dict[str, Any]] = []
    for generation in (item for batch in getattr(response, "generations", None) or [] for item in batch):
        info = _as_dict(getattr(generation, "generation_info", None))
        message = getattr(generation, "message", None)
        if message is None:
            messages.append({"role": "assistant", "parts": _content_parts(getattr(generation, "text", "")), "finish_reason": _first_str(info.get("finish_reason")) or "unknown"})
            continue
        details = _as_dict(getattr(message, "response_metadata", None))
        finish_reason = _first_str(details.get("finish_reason"), details.get("stop_reason"), info.get("finish_reason"), info.get("stop_reason"))
        messages.append(_message_payload(message, (finish_reason or "unknown").lower()))
    return _to_json(messages)


def _tool_result(output: Any) -> str:
    """Serialize a tool's result; a ``Command`` contributes its messages, not its state update."""
    if isinstance(output, Command):
        messages = _as_dict(output.update).get("messages") or []
        texts = [part["content"] for message in messages for part in _content_parts(getattr(message, "content", None)) if part["type"] == "text"]
        return "\n".join(texts)
    if isinstance(output, BaseMessage):
        output = output.content if isinstance(output.content, str) else _content_parts(output.content)
    return output if isinstance(output, str) else _to_json(output)


def _model_details(serialized: Any, metadata: dict[str, Any], invocation_params: Any) -> tuple[str | None, str | None]:
    """Resolve the requested model name and provider from LangChain callback data."""
    serialized_dict = _as_dict(serialized)
    serialized_kwargs = _as_dict(serialized_dict.get("kwargs"))
    params = _as_dict(invocation_params)
    model = _first_str(
        metadata.get("ls_model_name"),
        params.get("model"),
        params.get("model_name"),
        params.get("model_id"),
        serialized_kwargs.get("model"),
        serialized_kwargs.get("model_name"),
        serialized_kwargs.get("model_id"),
    )
    provider = _first_str(metadata.get("ls_provider"))
    if provider is None:
        identifier = serialized_dict.get("id")
        if isinstance(identifier, (list, tuple)) and len(identifier) >= 2:
            provider = _first_str(identifier[-2])
    return model, provider.lower() if provider else None


def _extract_usage(response: Any) -> tuple[int | None, int | None]:
    """Read input/output token counts from a LangChain ``LLMResult``."""
    input_tokens = 0
    output_tokens = 0
    found = False
    for generation_list in getattr(response, "generations", None) or []:
        if not isinstance(generation_list, (list, tuple)):
            continue
        for generation in generation_list:
            message = getattr(generation, "message", None)
            usage = _as_dict(getattr(message, "usage_metadata", None)) if message is not None else {}
            in_tokens = _int_or_none(usage.get("input_tokens"))
            out_tokens = _int_or_none(usage.get("output_tokens"))
            if in_tokens is None and out_tokens is None:
                continue
            found = True
            if in_tokens is not None:
                input_tokens += in_tokens
            if out_tokens is not None:
                output_tokens += out_tokens
    if found:
        return input_tokens, output_tokens

    llm_output = _as_dict(getattr(response, "llm_output", None))
    token_usage = _as_dict(llm_output.get("token_usage")) or _as_dict(llm_output.get("usage"))
    if token_usage:
        in_tokens = _int_or_none(token_usage.get("input_tokens"))
        if in_tokens is None:
            in_tokens = _int_or_none(token_usage.get("prompt_tokens"))
        out_tokens = _int_or_none(token_usage.get("output_tokens"))
        if out_tokens is None:
            out_tokens = _int_or_none(token_usage.get("completion_tokens"))
        if in_tokens is not None or out_tokens is not None:
            return in_tokens, out_tokens
    return None, None


def _extract_response_details(response: Any) -> tuple[str | None, str | None, list[str]]:
    """Read the provider-reported response model, id and finish reasons."""
    response_model: str | None = None
    response_id: str | None = None
    finish_reasons: list[str] = []
    for generation_list in getattr(response, "generations", None) or []:
        if not isinstance(generation_list, (list, tuple)):
            continue
        for generation in generation_list:
            message = getattr(generation, "message", None)
            response_metadata = _as_dict(getattr(message, "response_metadata", None)) if message is not None else {}
            generation_info = _as_dict(getattr(generation, "generation_info", None))
            response_model = response_model or _first_str(response_metadata.get("model_name"), response_metadata.get("model"), response_metadata.get("model_id"))
            response_id = response_id or _first_str(response_metadata.get("id"), response_metadata.get("response_id"))
            finish_reason = _first_str(response_metadata.get("finish_reason"), response_metadata.get("stop_reason"), generation_info.get("finish_reason"), generation_info.get("stop_reason"))
            if finish_reason is not None:
                normalized = finish_reason.lower()
                if normalized not in finish_reasons:
                    finish_reasons.append(normalized)

    llm_output = _as_dict(getattr(response, "llm_output", None))
    response_model = response_model or _first_str(llm_output.get("model_name"), llm_output.get("model"))
    response_id = response_id or _first_str(llm_output.get("id"), llm_output.get("response_id"))
    if not finish_reasons:
        finish_reason = _first_str(llm_output.get("finish_reason"))
        if finish_reason is not None:
            finish_reasons.append(finish_reason.lower())
    return response_model, response_id, finish_reasons


@dataclass
class _OwnedSpan:
    span: Any
    kind: str
    agent_run_id: Any = None


class OtelGenAiCallbackHandler(BaseCallbackHandler):
    """Export graph, model and tool runs as OTel GenAI semantic-convention spans.

    ``build_tracing_callbacks()`` creates one handler per graph invocation. The
    graph root chain becomes an ``invoke_agent`` span; intermediate LangGraph
    node chains do not get spans of their own, so model and tool spans attach
    directly to the enclosing agent span. LangChain run ids map each run to its
    span because parallel branches may interleave start and end callbacks.
    """

    raise_error = False
    run_inline = True

    def __init__(self, tracer: Any, *, capture_content: bool = False) -> None:
        super().__init__()
        self._tracer = tracer
        self._capture_content = capture_content
        self._lock = threading.RLock()
        self._span_by_run: dict[Any, Any] = {}
        self._agent_run_by_run: dict[Any, Any] = {}
        self._owned: dict[Any, _OwnedSpan] = {}
        self._agent_tokens: dict[Any, list[int]] = {}

    def _parent_context(self, parent_run_id: Any) -> Any:
        from opentelemetry import trace as trace_api
        from opentelemetry.context import get_current

        if parent_run_id is not None:
            with self._lock:
                parent_span = self._span_by_run.get(parent_run_id)
            if parent_span is not None:
                return trace_api.set_span_in_context(parent_span)
        return get_current()

    def _open_span(self, name: str, *, kind: Any, parent_run_id: Any, attributes: dict[str, Any]) -> Any:
        span = self._tracer.start_span(
            name,
            context=self._parent_context(parent_run_id),
            kind=kind,
            attributes={key: value for key, value in attributes.items() if value is not None},
        )
        return span

    def _finish_span(self, span: Any, error: Any = None) -> None:
        if error is not None:
            from opentelemetry.trace import Status, StatusCode

            try:
                error_type = _safe_error_type(error)
                # ``record_exception`` copies exception.message and
                # exception.stacktrace onto a span event; tool errors can
                # contain tool arguments, violating the metadata-only contract.
                # Keep the error status and emit only the sanitized type.
                span.set_attribute("error.type", error_type)
                span.add_event("exception", {"exception.type": error_type})
                span.set_status(Status(StatusCode.ERROR, error_type))
            except Exception:  # pragma: no cover - defensive
                logger.debug("Failed to record error on OpenTelemetry span", exc_info=True)
        span.end()

    def _record_content(self, span: Any, key: str, build: Any, value: Any) -> None:
        """Attach content when the operator opted in; a failure never drops the span."""
        if not self._capture_content:
            return
        try:
            span.set_attribute(key, build(value))
        except Exception:
            logger.debug("Failed to record %s on OpenTelemetry span", key, exc_info=True)

    # -- chains -----------------------------------------------------------

    def _handle_chain_start(self, serialized: Any, inputs: Any, run_id: Any, parent_run_id: Any, metadata: Any) -> None:
        if run_id is None:
            return
        with self._lock:
            is_root = parent_run_id is None or parent_run_id not in self._span_by_run
        if not is_root:
            with self._lock:
                self._span_by_run[run_id] = self._span_by_run.get(parent_run_id)
                self._agent_run_by_run[run_id] = self._agent_run_by_run.get(parent_run_id)
            return

        from opentelemetry.trace import SpanKind

        meta = _as_dict(metadata)
        agent_name = _first_str(meta.get(OTEL_AGENT_NAME_METADATA_KEY))
        attributes = {
            "gen_ai.operation.name": _OPERATION_INVOKE_AGENT,
            "gen_ai.agent.name": agent_name,
            "gen_ai.conversation.id": _first_str(meta.get(OTEL_CONVERSATION_ID_METADATA_KEY)),
            "deerflow.model_name": _first_str(meta.get(OTEL_MODEL_NAME_METADATA_KEY)),
            "deerflow.trace_id": _first_str(meta.get(DEERFLOW_TRACE_METADATA_KEY)),
        }
        name = f"{_OPERATION_INVOKE_AGENT} {agent_name}" if agent_name else _OPERATION_INVOKE_AGENT
        span = self._open_span(name, kind=SpanKind.INTERNAL, parent_run_id=parent_run_id, attributes=attributes)
        with self._lock:
            self._span_by_run[run_id] = span
            self._agent_run_by_run[run_id] = run_id
            self._owned[run_id] = _OwnedSpan(span=span, kind="agent", agent_run_id=run_id)

    def _finish_owned(self, owned: _OwnedSpan, tokens: list[int] | None, error: Any = None) -> None:
        try:
            if owned.kind == "agent" and tokens is not None:
                owned.span.set_attribute("gen_ai.usage.input_tokens", tokens[0])
                owned.span.set_attribute("gen_ai.usage.output_tokens", tokens[1])
        finally:
            if error is None:
                owned.span.end()
            else:
                self._finish_span(owned.span, error)

    def _handle_chain_end(self, run_id: Any) -> None:
        if run_id is None:
            return
        with self._lock:
            owned = self._owned.pop(run_id, None)
            self._span_by_run.pop(run_id, None)
            self._agent_run_by_run.pop(run_id, None)
            tokens = self._agent_tokens.pop(run_id, None) if owned is not None else None
        if owned is not None:
            self._finish_owned(owned, tokens)

    def _handle_chain_error(self, error: Any, run_id: Any) -> None:
        if run_id is None:
            return
        with self._lock:
            owned = self._owned.pop(run_id, None)
            self._span_by_run.pop(run_id, None)
            self._agent_run_by_run.pop(run_id, None)
            tokens = self._agent_tokens.pop(run_id, None) if owned is not None else None
        if owned is not None:
            self._finish_owned(owned, tokens, error)

    # -- chat / LLM calls -------------------------------------------------

    def _handle_model_start(self, serialized: Any, inputs: Any, run_id: Any, parent_run_id: Any, metadata: Any, kwargs: dict[str, Any]) -> None:
        if run_id is None:
            return
        from opentelemetry.trace import SpanKind

        meta = _as_dict(metadata)
        model, provider = _model_details(serialized, meta, kwargs.get("invocation_params"))
        attributes = {
            "gen_ai.operation.name": _OPERATION_CHAT,
            "gen_ai.provider.name": provider,
            "gen_ai.request.model": model,
            "gen_ai.conversation.id": _first_str(meta.get(OTEL_CONVERSATION_ID_METADATA_KEY)),
            "deerflow.trace_id": _first_str(meta.get(DEERFLOW_TRACE_METADATA_KEY)),
        }
        name = f"{_OPERATION_CHAT} {model}" if model else _OPERATION_CHAT
        span = self._open_span(name, kind=SpanKind.CLIENT, parent_run_id=parent_run_id, attributes=attributes)
        self._record_content(span, "gen_ai.input.messages", _input_messages, inputs)
        with self._lock:
            agent_run_id = self._agent_run_by_run.get(parent_run_id)
            self._span_by_run[run_id] = span
            self._agent_run_by_run[run_id] = agent_run_id
            self._owned[run_id] = _OwnedSpan(span=span, kind="model", agent_run_id=agent_run_id)

    def _handle_llm_end(self, response: Any, run_id: Any) -> None:
        if run_id is None:
            return
        with self._lock:
            owned = self._owned.pop(run_id, None)
            self._span_by_run.pop(run_id, None)
            self._agent_run_by_run.pop(run_id, None)
        if owned is None:
            return
        try:
            input_tokens, output_tokens = _extract_usage(response)
            if input_tokens is not None:
                owned.span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
            if output_tokens is not None:
                owned.span.set_attribute("gen_ai.usage.output_tokens", output_tokens)
            response_model, response_id, finish_reasons = _extract_response_details(response)
            if response_model:
                owned.span.set_attribute("gen_ai.response.model", response_model)
            if response_id:
                owned.span.set_attribute("gen_ai.response.id", response_id)
            if finish_reasons:
                owned.span.set_attribute("gen_ai.response.finish_reasons", finish_reasons)
            self._record_content(owned.span, "gen_ai.output.messages", _output_messages, response)
            if owned.agent_run_id is not None and (input_tokens is not None or output_tokens is not None):
                with self._lock:
                    totals = self._agent_tokens.setdefault(owned.agent_run_id, [0, 0])
                    totals[0] += input_tokens or 0
                    totals[1] += output_tokens or 0
        finally:
            owned.span.end()

    def _handle_llm_error(self, error: Any, run_id: Any) -> None:
        if run_id is None:
            return
        with self._lock:
            owned = self._owned.pop(run_id, None)
            self._span_by_run.pop(run_id, None)
            self._agent_run_by_run.pop(run_id, None)
        if owned is not None:
            self._finish_span(owned.span, error)

    # -- tools ------------------------------------------------------------

    def _handle_tool_start(self, serialized: Any, arguments: Any, run_id: Any, parent_run_id: Any, metadata: Any, kwargs: dict[str, Any]) -> None:
        if run_id is None:
            return
        from opentelemetry.trace import SpanKind

        meta = _as_dict(metadata)
        serialized_dict = _as_dict(serialized)
        tool_name = _first_str(serialized_dict.get("name"), meta.get("tool_name"), kwargs.get("name")) or "tool"
        attributes = {
            "gen_ai.operation.name": _OPERATION_EXECUTE_TOOL,
            "gen_ai.tool.name": tool_name,
            "gen_ai.tool.type": "function",
            "gen_ai.tool.call.id": _first_str(meta.get("tool_call_id"), kwargs.get("tool_call_id")),
            "gen_ai.conversation.id": _first_str(meta.get(OTEL_CONVERSATION_ID_METADATA_KEY)),
            "deerflow.trace_id": _first_str(meta.get(DEERFLOW_TRACE_METADATA_KEY)),
        }
        span = self._open_span(f"{_OPERATION_EXECUTE_TOOL} {tool_name}", kind=SpanKind.INTERNAL, parent_run_id=parent_run_id, attributes=attributes)
        self._record_content(span, "gen_ai.tool.call.arguments", lambda value: value if isinstance(value, str) else _to_json(value), arguments)
        with self._lock:
            self._span_by_run[run_id] = span
            self._agent_run_by_run[run_id] = self._agent_run_by_run.get(parent_run_id)
            self._owned[run_id] = _OwnedSpan(span=span, kind="tool", agent_run_id=self._agent_run_by_run.get(parent_run_id))

    def _handle_tool_end(self, output: Any, run_id: Any) -> None:
        if run_id is None:
            return
        with self._lock:
            owned = self._owned.pop(run_id, None)
            self._span_by_run.pop(run_id, None)
            self._agent_run_by_run.pop(run_id, None)
        if owned is not None:
            self._record_content(owned.span, "gen_ai.tool.call.result", _tool_result, output)
            owned.span.end()

    def _handle_tool_error(self, error: Any, run_id: Any) -> None:
        if run_id is None:
            return
        with self._lock:
            owned = self._owned.pop(run_id, None)
            self._span_by_run.pop(run_id, None)
            self._agent_run_by_run.pop(run_id, None)
        if owned is not None:
            self._finish_span(owned.span, error)

    # -- BaseCallbackHandler sync hooks -----------------------------------

    def on_chain_start(self, serialized: Any, inputs: Any, *, run_id: Any = None, parent_run_id: Any = None, tags: Any = None, metadata: Any = None, **kwargs: Any) -> None:
        self._handle_chain_start(serialized, inputs, run_id, parent_run_id, metadata)

    def on_chain_end(self, outputs: Any, *, run_id: Any = None, parent_run_id: Any = None, **kwargs: Any) -> None:
        self._handle_chain_end(run_id)

    def on_chain_error(self, error: BaseException, *, run_id: Any = None, parent_run_id: Any = None, **kwargs: Any) -> None:
        self._handle_chain_error(error, run_id)

    def on_chat_model_start(self, serialized: Any, messages: Any, *, run_id: Any = None, parent_run_id: Any = None, tags: Any = None, metadata: Any = None, **kwargs: Any) -> None:
        self._handle_model_start(serialized, messages, run_id, parent_run_id, metadata, kwargs)

    def on_llm_start(self, serialized: Any, prompts: Any, *, run_id: Any = None, parent_run_id: Any = None, tags: Any = None, metadata: Any = None, **kwargs: Any) -> None:
        self._handle_model_start(serialized, prompts, run_id, parent_run_id, metadata, kwargs)

    def on_llm_end(self, response: Any, *, run_id: Any = None, parent_run_id: Any = None, **kwargs: Any) -> None:
        self._handle_llm_end(response, run_id)

    def on_llm_error(self, error: BaseException, *, run_id: Any = None, parent_run_id: Any = None, **kwargs: Any) -> None:
        self._handle_llm_error(error, run_id)

    def on_tool_start(self, serialized: Any, input_str: Any, *, run_id: Any = None, parent_run_id: Any = None, tags: Any = None, metadata: Any = None, inputs: Any = None, **kwargs: Any) -> None:
        self._handle_tool_start(serialized, input_str if inputs is None else inputs, run_id, parent_run_id, metadata, kwargs)

    def on_tool_end(self, output: Any, *, run_id: Any = None, parent_run_id: Any = None, **kwargs: Any) -> None:
        self._handle_tool_end(output, run_id)

    def on_tool_error(self, error: BaseException, *, run_id: Any = None, parent_run_id: Any = None, **kwargs: Any) -> None:
        self._handle_tool_error(error, run_id)

    # The handler defines sync hooks only, like the Langfuse handler. In async
    # runs LangChain calls them inline (``run_inline``), so no executor thread
    # hop is added for the start/end events this handler consumes.
