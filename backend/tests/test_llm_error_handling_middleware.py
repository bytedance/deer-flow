from __future__ import annotations

import asyncio
import concurrent.futures
import json
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import anthropic
import httpx
import openai
import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelResponse
from langchain_anthropic import ChatAnthropic
from langchain_anthropic import chat_models as anthropic_chat_models
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphBubbleUp

from deerflow.agents.middlewares.llm_error_handling_middleware import (
    RESPONSE_SOURCE_KEY,
    EmptyModelResponseError,
    LLMErrorHandlingMiddleware,
    _extract_in_band_status,
    _extract_retry_after_ms,
)
from deerflow.config.app_config import AppConfig, LlmCallConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.models.fallbacks import ModelFallback
from deerflow.subagents.batch_service import _has_provider_unavailable_fallback


@pytest.fixture(autouse=True)
def _reset_process_limiter() -> Iterator[None]:
    """Reset the module-global limiter + cap-resolved flag between tests.

    The limiter is a process singleton shared across all middleware instances,
    so cap / in-flight state from one test would otherwise bleed into the next.
    The cap is startup-only (frozen at first ``__init__``), so ``_CAP_RESOLVED``
    must be reset too - otherwise the first test to construct a middleware
    would freeze the cap for every later test regardless of what cap they ask
    for.
    """
    from deerflow.agents.middlewares import llm_error_handling_middleware as mod

    mod._PROCESS_LIMITER = None
    mod._CAP_RESOLVED = False
    yield
    mod._PROCESS_LIMITER = None
    mod._CAP_RESOLVED = False


@pytest.fixture(autouse=True)
def _guard_shared_exception_name() -> Iterator[None]:
    """Fail the test that renames the shared ``FakeError`` class.

    Several tests below drive classification by name (``type(exc).__name__``),
    so they set ``exc.__class__.__name__``. That mutates the *class*, not the
    instance: doing it to ``FakeError`` renames it for the rest of the session
    and every later test asserting ``error_type == "FakeError"`` fails. Use a
    dedicated stand-in (``_ReadError`` and friends) instead. Without this guard
    the damage only surfaces in whichever test happens to run next.
    """
    original_name = FakeError.__name__
    yield
    try:
        assert FakeError.__name__ == "FakeError", "this test renamed the shared FakeError class; rename a dedicated stand-in such as _ReadError instead of exc.__class__ on FakeError"
    finally:
        FakeError.__name__ = original_name


def _make_app_config() -> AppConfig:
    """Minimal AppConfig for middleware tests; circuit_breaker uses defaults."""
    return AppConfig(sandbox=SandboxConfig(use="test"))


class FakeError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        headers: dict[str, str] | None = None,
        body: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.body = body
        self.response = SimpleNamespace(status_code=status_code, headers=headers or {}) if status_code is not None or headers else None


# Middleware-level attribute -> ``LlmCallConfig`` field. ``llm_call`` knobs are
# routed through ``AppConfig`` so ``__init__`` resolves the cap on the process
# limiter (startup-only: the first construction freezes it). Circuit-breaker
# knobs are read per-call from ``self`` (not via the limiter), so setattr after
# ``__init__`` still works for them.
_LLM_CALL_ATTR_MAP: dict[str, str] = {
    "max_concurrent_llm_calls": "max_concurrent_calls",
    "retry_max_attempts": "retry_max_attempts",
    "retry_base_delay_ms": "retry_base_delay_ms",
    "retry_cap_delay_ms": "retry_cap_delay_ms",
    "burst_retry_base_delay_ms": "burst_retry_base_delay_ms",
}


def _build_middleware(**attrs: int) -> LLMErrorHandlingMiddleware:
    llm_call_fields = {_LLM_CALL_ATTR_MAP[key]: value for key, value in attrs.items() if key in _LLM_CALL_ATTR_MAP}
    app_config = AppConfig(
        sandbox=SandboxConfig(use="test"),
        llm_call=LlmCallConfig(**llm_call_fields),
    )
    middleware = LLMErrorHandlingMiddleware(app_config=app_config)
    for key, value in attrs.items():
        if key not in _LLM_CALL_ATTR_MAP:
            setattr(middleware, key, value)
    return middleware


def test_async_model_call_retries_structured_503_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=25, retry_cap_delay_ms=25)
    attempts = 0
    waits: list[float] = []
    events: list[dict] = []
    dispatched_events: list[dict] = []

    async def fake_sleep(delay: float) -> None:
        waits.append(delay)

    def fake_writer():
        return events.append

    async def fake_emit_custom_event(payload, *, writer):
        writer(payload)
        dispatched_events.append(payload)

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise FakeError("当前服务集群负载较高，请稍后重试，感谢您的耐心等待。 (2064)", status_code=503)
        return AIMessage(content="ok")

    monkeypatch.setattr("asyncio.sleep", fake_sleep)
    monkeypatch.setattr(
        "langgraph.config.get_stream_writer",
        fake_writer,
    )
    monkeypatch.setattr(
        "deerflow.agents.middlewares.llm_error_handling_middleware.aemit_custom_event",
        fake_emit_custom_event,
    )

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(), handler))

    assert isinstance(result, AIMessage)
    assert result.content == "ok"
    assert attempts == 3
    assert waits == [0.025, 0.025]
    assert [event["type"] for event in events] == ["llm_retry", "llm_retry"]
    assert dispatched_events == events


def test_async_model_call_returns_user_message_for_quota_errors() -> None:
    middleware = _build_middleware(retry_max_attempts=3)

    async def handler(_request) -> AIMessage:
        raise FakeError(
            "insufficient_quota: account balance is empty",
            status_code=429,
            code="insufficient_quota",
        )

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(), handler))

    assert isinstance(result, AIMessage)
    assert "out of quota" in str(result.content)
    assert result.additional_kwargs["deerflow_error_fallback"] is True
    assert result.additional_kwargs["error_reason"] == "quota"
    assert result.additional_kwargs["error_type"] == "FakeError"


def test_user_fallback_preserves_structured_rate_limit_diagnostics() -> None:
    middleware = _build_middleware()
    exc = FakeError("Too many requests", status_code=429, code="rate_limit_exceeded")

    result = middleware._build_user_fallback_message(exc, reason="transient")

    assert result.additional_kwargs["error_status_code"] == 429
    assert result.additional_kwargs["error_code"] == "rate_limit_exceeded"


def test_async_model_call_marks_transient_retry_exhaustion_as_error_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    middleware = _build_middleware(retry_max_attempts=2, retry_base_delay_ms=25, retry_cap_delay_ms=25)

    async def fake_sleep(_delay: float) -> None:
        return None

    async def handler(_request) -> AIMessage:
        raise FakeError("Connection error.", status_code=503)

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(), handler))

    assert isinstance(result, AIMessage)
    assert "temporarily unavailable" in str(result.content)
    assert result.additional_kwargs["deerflow_error_fallback"] is True
    assert result.additional_kwargs["error_reason"] == "transient"
    assert result.additional_kwargs["error_detail"] == "Connection error."


@pytest.mark.parametrize("stale_outcome", ["success", "failure", "non_retriable", "graph_bubble_up"])
def test_async_stale_completion_cannot_settle_an_owned_half_open_probe(stale_outcome: str) -> None:
    async def run() -> None:
        middleware = _build_middleware(retry_max_attempts=1)
        middleware.circuit_failure_threshold = 1
        middleware.circuit_recovery_timeout_sec = 0
        old_entered = asyncio.Event()
        release_old = asyncio.Event()
        probe_entered = asyncio.Event()
        release_probe = asyncio.Event()
        provider_calls: list[str] = []

        async def handler(request) -> AIMessage:
            name = request.name
            provider_calls.append(name)
            if name == "old":
                old_entered.set()
                await release_old.wait()
                if stale_outcome == "failure":
                    raise FakeError("old request failed", status_code=503)
                if stale_outcome == "non_retriable":
                    raise FakeError("insufficient_quota", status_code=429, code="insufficient_quota")
                if stale_outcome == "graph_bubble_up":
                    raise GraphBubbleUp()
            elif name == "open":
                raise FakeError("provider unavailable", status_code=503)
            elif name == "probe":
                probe_entered.set()
                await release_probe.wait()
            return AIMessage(content=f"{name} success")

        old_task = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(name="old"), handler))
        probe_task: asyncio.Task | None = None
        try:
            await asyncio.wait_for(old_entered.wait(), timeout=10)
            await middleware.awrap_model_call(SimpleNamespace(name="open"), handler)
            assert middleware._circuit_state == "open"

            probe_task = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(name="probe"), handler))
            await asyncio.wait_for(probe_entered.wait(), timeout=10)
            assert middleware._circuit_state == "half_open"
            assert middleware._circuit_probe_in_flight is True

            release_old.set()
            if stale_outcome == "graph_bubble_up":
                with pytest.raises(GraphBubbleUp):
                    await asyncio.wait_for(old_task, timeout=1)
            else:
                await asyncio.wait_for(old_task, timeout=1)

            assert middleware._circuit_state == "half_open"
            assert middleware._circuit_probe_in_flight is True
            calls_before_extra = list(provider_calls)
            extra = await middleware.awrap_model_call(SimpleNamespace(name="extra"), handler)
            assert provider_calls == calls_before_extra
            assert extra.additional_kwargs["error_type"] == "CircuitBreakerOpen"
        finally:
            release_old.set()
            release_probe.set()
            if not old_task.done():
                await old_task
            if probe_task is not None:
                await probe_task

    asyncio.run(run())


@pytest.mark.parametrize("stale_outcome", ["success", "failure", "non_retriable", "graph_bubble_up"])
def test_sync_stale_completion_cannot_settle_an_owned_half_open_probe(stale_outcome: str) -> None:
    middleware = _build_middleware(retry_max_attempts=1)
    middleware.circuit_failure_threshold = 1
    middleware.circuit_recovery_timeout_sec = 0
    old_entered = threading.Event()
    release_old = threading.Event()
    probe_entered = threading.Event()
    release_probe = threading.Event()
    provider_calls: list[str] = []
    provider_lock = threading.Lock()
    failures: list[BaseException] = []

    def handler(request) -> AIMessage:
        name = request.name
        with provider_lock:
            provider_calls.append(name)
        if name == "old":
            old_entered.set()
            assert release_old.wait(10)
            if stale_outcome == "failure":
                raise FakeError("old request failed", status_code=503)
            if stale_outcome == "non_retriable":
                raise FakeError("insufficient_quota", status_code=429, code="insufficient_quota")
            if stale_outcome == "graph_bubble_up":
                raise GraphBubbleUp()
        elif name == "open":
            raise FakeError("provider unavailable", status_code=503)
        elif name == "probe":
            probe_entered.set()
            assert release_probe.wait(10)
        return AIMessage(content=f"{name} success")

    def call(name: str) -> None:
        try:
            middleware.wrap_model_call(SimpleNamespace(name=name), handler)
        except BaseException as exc:
            failures.append(exc)

    old_thread = threading.Thread(target=call, args=("old",), daemon=True)
    probe_thread = threading.Thread(target=call, args=("probe",), daemon=True)
    try:
        old_thread.start()
        assert old_entered.wait(10)
        middleware.wrap_model_call(SimpleNamespace(name="open"), handler)
        assert middleware._circuit_state == "open"

        probe_thread.start()
        assert probe_entered.wait(10)
        assert middleware._circuit_state == "half_open"
        assert middleware._circuit_probe_in_flight is True

        release_old.set()
        old_thread.join(1)
        assert not old_thread.is_alive()
        if stale_outcome == "graph_bubble_up":
            assert len(failures) == 1
            assert isinstance(failures[0], GraphBubbleUp)
        else:
            assert not failures

        assert middleware._circuit_state == "half_open"
        assert middleware._circuit_probe_in_flight is True
        with provider_lock:
            calls_before_extra = list(provider_calls)
        extra = middleware.wrap_model_call(SimpleNamespace(name="extra"), handler)
        with provider_lock:
            assert provider_calls == calls_before_extra
        assert extra.additional_kwargs["error_type"] == "CircuitBreakerOpen"
    finally:
        release_old.set()
        release_probe.set()
        old_thread.join(1)
        probe_thread.join(1)
    if stale_outcome != "graph_bubble_up":
        assert not failures


def test_sync_model_call_uses_retry_after_header(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=2, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    waits: list[float] = []
    events: list[dict] = []
    dispatched_events: list[dict] = []
    attempts = 0

    def fake_sleep(delay: float) -> None:
        waits.append(delay)

    def fake_emit_custom_event(payload, *, writer):
        writer(payload)
        dispatched_events.append(payload)

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FakeError(
                "server busy",
                status_code=503,
                headers={"Retry-After": "2"},
            )
        return AIMessage(content="ok")

    monkeypatch.setattr("time.sleep", fake_sleep)
    monkeypatch.setattr("langgraph.config.get_stream_writer", lambda: events.append)
    monkeypatch.setattr(
        "deerflow.agents.middlewares.llm_error_handling_middleware.emit_custom_event",
        fake_emit_custom_event,
    )

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert isinstance(result, AIMessage)
    assert result.content == "ok"
    assert waits == [2.0]
    assert dispatched_events == events
    assert [event["type"] for event in events] == ["llm_retry"]


def test_sync_empty_stop_retries_before_response_is_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty stop is retried before the failed attempt reaches graph state."""
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    attempts = 0
    monkeypatch.setattr("time.sleep", lambda _delay: None)

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return AIMessage(content="", response_metadata={"finish_reason": "stop"})
        return AIMessage(content="recovered", response_metadata={"finish_reason": "stop"})

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert isinstance(result, AIMessage)
    assert result.content == "recovered"
    assert attempts == 2


def test_persistent_empty_stop_returns_explicit_error_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    attempts = 0
    monkeypatch.setattr("time.sleep", lambda _delay: None)

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        return AIMessage(content="", response_metadata={"finish_reason": "stop"})

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert isinstance(result, AIMessage)
    assert attempts == 2
    assert result.additional_kwargs["deerflow_error_fallback"] is True
    assert result.additional_kwargs["error_reason"] == "empty_response"
    assert result.additional_kwargs["error_type"] == "EmptyModelResponseError"
    assert "empty response" in str(result.content).lower()


@pytest.mark.anyio
async def test_async_empty_stop_retries_once(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    attempts = 0

    async def fake_sleep(_delay: float) -> None:
        return None

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return AIMessage(content="", response_metadata={"finish_reason": "stop"})
        return AIMessage(content="recovered asynchronously", response_metadata={"finish_reason": "stop"})

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    result = await middleware.awrap_model_call(SimpleNamespace(), handler)

    assert result.content == "recovered asynchronously"
    assert attempts == 2


@pytest.mark.parametrize(
    "message",
    [
        AIMessage(
            content="",
            tool_calls=[{"id": "call-1", "name": "bash", "args": {}}],
            response_metadata={"finish_reason": "tool_calls"},
        ),
        AIMessage(content="", response_metadata={"finish_reason": "length"}),
        AIMessage(content="", response_metadata={"done_reason": "length"}),
        AIMessage(
            content=[{"type": "reasoning", "id": "rs-capped", "summary": []}],
            response_metadata={"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
        ),
        AIMessage(
            content=[{"type": "reasoning", "id": "rs-capped", "summary": []}],
            additional_kwargs={"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
        ),
        AIMessage(
            content="",
            response_metadata={"status": "incomplete", "incomplete_details": {"reason": "content_filter"}},
        ),
    ],
)
def test_nonempty_or_non_stop_response_is_not_classified_as_empty(message: AIMessage) -> None:
    middleware = _build_middleware(retry_max_attempts=3)
    attempts = 0

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        return message

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert result is message
    assert attempts == 1


@pytest.mark.parametrize("block_type", [[], {}, ["text"], {"type": "text"}])
def test_unhashable_block_type_does_not_break_empty_response_classification(block_type: object) -> None:
    """A provider may emit ``type: []`` / ``type: {}``; the visible-text probe must skip, not raise."""
    message = AIMessage(
        content=[{"type": block_type, "text": "ignored"}, {"type": "text", "text": "visible answer"}],
        response_metadata={"finish_reason": "stop"},
    )
    middleware = _build_middleware(retry_max_attempts=3)
    attempts = 0

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        return message

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert result is message
    assert attempts == 1


@pytest.mark.parametrize(
    "message",
    [
        AIMessage(content=" ", response_metadata={"finish_reason": "stop"}),
        AIMessage(content=" ", response_metadata={"done_reason": "stop"}),
        AIMessage(content="", response_metadata={"done_reason": "load"}),
        AIMessage(content="", additional_kwargs={"reasoning_content": "thinking"}, response_metadata={"finish_reason": "stop"}),
        AIMessage(content=[{"type": "thinking", "thinking": "thinking"}], response_metadata={"finish_reason": "stop"}),
        AIMessage(content=[{"type": "reasoning", "reasoning": "thinking"}], response_metadata={"finish_reason": "stop"}),
        AIMessage(content=[{"type": "reasoning", "id": "rs-empty", "summary": []}], response_metadata={"status": "completed"}),
        AIMessage(
            content=" ",
            response_metadata={"status": "incomplete", "incomplete_details": {"reason": "MAX_OUTPUT_TOKENS"}},
        ),
        AIMessage(
            content=" ",
            response_metadata={"status": "incomplete"},
            additional_kwargs={"incomplete_details": {"reason": "max_output_tokens"}},
        ),
    ],
)
def test_nonvisible_stop_response_retries_then_returns_marked_fallback(
    message: AIMessage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    attempts = 0
    monkeypatch.setattr("time.sleep", lambda _delay: None)

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        return message

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert attempts == 2
    assert result.additional_kwargs["deerflow_error_fallback"] is True
    assert result.additional_kwargs["error_reason"] == "empty_response"


def test_empty_response_fallback_preserves_reasoning_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    thinking_block = {"type": "thinking", "thinking": "internal reasoning"}
    message = AIMessage(
        content=[thinking_block],
        additional_kwargs={"reasoning_content": "provider reasoning"},
        response_metadata={"finish_reason": "stop"},
    )
    monkeypatch.setattr("time.sleep", lambda _delay: None)

    result = middleware.wrap_model_call(SimpleNamespace(), lambda _request: message)

    assert result.content[0] == thinking_block
    assert result.content[-1]["type"] == "text"
    assert "returned an empty response" in result.content[-1]["text"]
    assert result.additional_kwargs["reasoning_content"] == "provider reasoning"
    assert result.response_metadata == message.response_metadata


def test_empty_model_response_container_retries_before_graph_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """生产环境的 ModelResponse.result 结构也必须在模型边界完成判空。"""
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    attempts = 0
    monkeypatch.setattr("time.sleep", lambda _delay: None)

    def handler(_request) -> ModelResponse:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return ModelResponse(result=[AIMessage(content="", response_metadata={"finish_reason": "stop"})])
        return ModelResponse(result=[AIMessage(content="recovered", response_metadata={"finish_reason": "stop"})])

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert isinstance(result, ModelResponse)
    assert result.result[-1].content == "recovered"
    assert attempts == 2


def test_empty_response_error_uses_one_retry_budget() -> None:
    middleware = _build_middleware(retry_max_attempts=3)

    assert middleware._max_attempts_for(EmptyModelResponseError()) == 2
    assert middleware.release_policy_parameters() == {
        "context_trim_policy": "preserve_injected_context_v1",
        "empty_response_retry_limit": 1,
        "empty_response_retry_scope": "run",
        "error_classification": "structured_evidence_v1",
        "overflow_retry_budget": "provider_scaled_v1",
        "fallback_chain": [],
    }


def test_empty_response_retry_budget_is_shared_across_model_calls_in_one_run(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    request = SimpleNamespace(runtime=SimpleNamespace(context={"thread_id": "thread-1", "run_id": "run-1"}))
    first_attempts = 0
    second_attempts = 0
    monkeypatch.setattr("time.sleep", lambda _delay: None)

    def first_handler(_request) -> AIMessage:
        nonlocal first_attempts
        first_attempts += 1
        if first_attempts == 1:
            return AIMessage(content="", response_metadata={"finish_reason": "stop"})
        return AIMessage(
            content="",
            tool_calls=[{"id": "call-1", "name": "bash", "args": {}}],
            response_metadata={"finish_reason": "tool_calls"},
        )

    def second_handler(_request) -> AIMessage:
        nonlocal second_attempts
        second_attempts += 1
        return AIMessage(content="", response_metadata={"finish_reason": "stop"})

    first_result = middleware.wrap_model_call(request, first_handler)
    second_result = middleware.wrap_model_call(request, second_handler)

    assert first_result.tool_calls
    assert first_attempts == 2
    assert second_attempts == 1
    assert second_result.additional_kwargs["error_reason"] == "empty_response"


def test_caller_cannot_preconsume_empty_response_retry_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    request = SimpleNamespace(runtime=SimpleNamespace(context={"__empty_response_retry_consumed": True}))
    attempts = 0
    monkeypatch.setattr("time.sleep", lambda _delay: None)

    def empty_handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        return AIMessage(content="", response_metadata={"finish_reason": "stop"})

    result = middleware.wrap_model_call(request, empty_handler)

    assert attempts == 2
    assert result.additional_kwargs["error_reason"] == "empty_response"


@pytest.mark.anyio
async def test_async_empty_response_retry_budget_is_shared_across_model_calls_in_one_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    request = SimpleNamespace(runtime=SimpleNamespace(context={"thread_id": "thread-async", "run_id": "run-async"}))
    attempts = 0

    async def fake_sleep(_delay: float) -> None:
        return None

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        return AIMessage(content="", response_metadata={"finish_reason": "stop"})

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    first_result = await middleware.awrap_model_call(request, handler)
    second_result = await middleware.awrap_model_call(request, handler)

    assert attempts == 3
    assert first_result.additional_kwargs["error_reason"] == "empty_response"
    assert second_result.additional_kwargs["error_reason"] == "empty_response"


def test_empty_response_exhaustion_does_not_trip_circuit_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(
        circuit_failure_threshold=2,
        retry_max_attempts=2,
        retry_base_delay_ms=1,
        retry_cap_delay_ms=1,
    )
    monkeypatch.setattr("time.sleep", lambda _delay: None)

    def empty_handler(_request) -> AIMessage:
        return AIMessage(content="", response_metadata={"finish_reason": "stop"})

    for index in range(3):
        request = SimpleNamespace(runtime=SimpleNamespace(context={"run_id": f"run-{index}"}))
        result = middleware.wrap_model_call(request, empty_handler)
        assert result.additional_kwargs["error_reason"] == "empty_response"

    healthy_calls = 0

    def healthy_handler(_request) -> AIMessage:
        nonlocal healthy_calls
        healthy_calls += 1
        return AIMessage(content="healthy")

    result = middleware.wrap_model_call(
        SimpleNamespace(runtime=SimpleNamespace(context={"run_id": "run-healthy"})),
        healthy_handler,
    )

    assert middleware._circuit_failure_count == 0
    assert middleware._circuit_state == "closed"
    assert healthy_calls == 1
    assert result.content == "healthy"


def test_empty_response_exhaustion_releases_half_open_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=2, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    middleware._circuit_state = "half_open"
    monkeypatch.setattr("time.sleep", lambda _delay: None)

    def empty_handler(_request) -> AIMessage:
        return AIMessage(content="", response_metadata={"finish_reason": "stop"})

    result = middleware.wrap_model_call(
        SimpleNamespace(runtime=SimpleNamespace(context={"run_id": "half-open-run"})),
        empty_handler,
    )

    assert result.additional_kwargs["error_reason"] == "empty_response"
    assert middleware._circuit_state == "half_open"
    assert middleware._circuit_probe_in_flight is False


class _EmptyThenRecoveredGraphModel(BaseChatModel):
    call_count: int = 0

    @property
    def _llm_type(self) -> str:
        return "empty-then-recovered"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.call_count += 1
        content = "" if self.call_count == 1 else "recovered through graph stream"
        message = AIMessage(content=content, response_metadata={"finish_reason": "stop"})
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


@pytest.mark.anyio
async def test_empty_response_recovery_runs_through_create_agent_astream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the same create_agent().astream() path used by Gateway."""
    model = _EmptyThenRecoveredGraphModel()
    middleware = _build_middleware(retry_max_attempts=2, retry_base_delay_ms=1, retry_cap_delay_ms=1)

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    agent = create_agent(model=model, tools=[], middleware=[middleware], context_schema=dict)
    states = [
        state
        async for state in agent.astream(
            {"messages": [HumanMessage(content="hello")]},
            stream_mode="values",
            context={"thread_id": "stream-thread", "run_id": "stream-run"},
        )
    ]

    assert model.call_count == 2
    assert states[-1]["messages"][-1].content == "recovered through graph stream"


class _EmptyRetryToolThenEmptyGraphModel(BaseChatModel):
    call_count: int = 0

    @property
    def _llm_type(self) -> str:
        return "empty-retry-tool-then-empty"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.call_count += 1
        if self.call_count == 2:
            message = AIMessage(
                content="",
                tool_calls=[{"id": "call-probe", "name": "probe", "args": {}}],
                response_metadata={"finish_reason": "tool_calls"},
            )
        else:
            message = AIMessage(content="", response_metadata={"finish_reason": "stop"})
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


@pytest.mark.anyio
async def test_empty_response_retry_budget_survives_real_agent_tool_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实工具循环中，整个 run 只能消费一次空响应重试。"""
    model = _EmptyRetryToolThenEmptyGraphModel()
    middleware = _build_middleware(retry_max_attempts=2, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    tool_invocations: list[str] = []

    def probe() -> str:
        tool_invocations.append("probe")
        return "probe-result"

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    tool = StructuredTool.from_function(probe, name="probe", description="Record one deterministic invocation")
    agent = create_agent(model=model, tools=[tool], middleware=[middleware], context_schema=dict)
    states = [
        state
        async for state in agent.astream(
            {"messages": [HumanMessage(content="use the probe")]},
            stream_mode="values",
            context={"thread_id": "tool-loop-thread", "run_id": "tool-loop-run"},
        )
    ]

    final_message = states[-1]["messages"][-1]
    assert model.call_count == 3
    assert tool_invocations == ["probe"]
    assert final_message.additional_kwargs["deerflow_error_fallback"] is True
    assert final_message.additional_kwargs["error_reason"] == "empty_response"


def test_sync_retry_event_preserves_langgraph_control_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware()

    def interrupt_dispatch(*_args, **_kwargs):
        raise GraphBubbleUp

    monkeypatch.setattr("langgraph.config.get_stream_writer", lambda: lambda _payload: None)
    monkeypatch.setattr(
        "deerflow.agents.middlewares.llm_error_handling_middleware.emit_custom_event",
        interrupt_dispatch,
    )

    with pytest.raises(GraphBubbleUp):
        middleware._emit_retry_event(1, 10, "busy", max_attempts=2)


@pytest.mark.anyio
async def test_async_retry_event_preserves_langgraph_control_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware()

    async def interrupt_dispatch(*_args, **_kwargs):
        raise GraphBubbleUp

    monkeypatch.setattr("langgraph.config.get_stream_writer", lambda: lambda _payload: None)
    monkeypatch.setattr(
        "deerflow.agents.middlewares.llm_error_handling_middleware.aemit_custom_event",
        interrupt_dispatch,
    )

    with pytest.raises(GraphBubbleUp):
        await middleware._aemit_retry_event(1, 10, "busy", max_attempts=2)


def test_sync_model_call_propagates_graph_bubble_up() -> None:
    middleware = _build_middleware()

    def handler(_request) -> AIMessage:
        raise GraphBubbleUp()

    with pytest.raises(GraphBubbleUp):
        middleware.wrap_model_call(SimpleNamespace(), handler)


def test_async_model_call_propagates_graph_bubble_up() -> None:
    middleware = _build_middleware()

    async def handler(_request) -> AIMessage:
        raise GraphBubbleUp()

    with pytest.raises(GraphBubbleUp):
        asyncio.run(middleware.awrap_model_call(SimpleNamespace(), handler))


def test_sync_retry_event_graph_bubble_up_releases_half_open_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=2)
    middleware._circuit_state = "half_open"

    def unavailable(_request) -> AIMessage:
        raise FakeError("Service unavailable", status_code=503)

    def interrupt_retry_event(*_args, **_kwargs) -> None:
        raise GraphBubbleUp()

    monkeypatch.setattr(middleware, "_emit_retry_event", interrupt_retry_event)

    with pytest.raises(GraphBubbleUp):
        middleware.wrap_model_call(SimpleNamespace(), unavailable)

    assert middleware._circuit_state == "half_open"
    assert middleware._circuit_probe_in_flight is False


@pytest.mark.anyio
async def test_async_retry_event_graph_bubble_up_releases_half_open_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=2)
    middleware._circuit_state = "half_open"

    async def unavailable(_request) -> AIMessage:
        raise FakeError("Service unavailable", status_code=503)

    async def interrupt_retry_event(*_args, **_kwargs) -> None:
        raise GraphBubbleUp()

    monkeypatch.setattr(middleware, "_aemit_retry_event", interrupt_retry_event)

    with pytest.raises(GraphBubbleUp):
        await middleware.awrap_model_call(SimpleNamespace(), unavailable)

    assert middleware._circuit_state == "half_open"
    assert middleware._circuit_probe_in_flight is False


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_during", ["provider", "backoff", "queue"])
async def test_cancelled_recovery_probe_allows_next_model_call(cancel_during: str, monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=1, circuit_failure_threshold=1, circuit_recovery_timeout_sec=0, max_concurrent_llm_calls=1)

    async def unavailable(_request) -> AIMessage:
        raise FakeError("Service unavailable", status_code=503)

    await middleware.awrap_model_call(SimpleNamespace(), unavailable)
    middleware.retry_max_attempts = 2
    entered = asyncio.Event()

    async def retry_sleep(_delay: float) -> None:
        entered.set()
        await asyncio.Event().wait()

    if cancel_during == "backoff":
        monkeypatch.setattr(asyncio, "sleep", retry_sleep)

    async def recovering(_request) -> AIMessage:
        assert cancel_during != "queue", "A queued request must not reach the provider"
        if cancel_during == "backoff":
            raise FakeError("Service unavailable", status_code=503)
        entered.set()
        await asyncio.Event().wait()
        return AIMessage(content="unreachable")

    occupied = asyncio.Event()
    release_slot = asyncio.Event()

    async def occupying_handler(_request) -> AIMessage:
        occupied.set()
        await release_slot.wait()
        return AIMessage(content="other call finished")

    async def run_probe():
        if cancel_during == "queue":
            entered.set()
        return await middleware.awrap_model_call(SimpleNamespace(), recovering)

    blocker = None
    probe = None
    try:
        if cancel_during == "queue":
            other_middleware = _build_middleware(max_concurrent_llm_calls=1)
            blocker = asyncio.create_task(other_middleware.awrap_model_call(SimpleNamespace(), occupying_handler))
            await asyncio.wait_for(occupied.wait(), timeout=10)
        probe = asyncio.create_task(run_probe())
        await asyncio.wait_for(entered.wait(), timeout=10)
        probe.cancel("user stopped recovery")
        with pytest.raises(asyncio.CancelledError, match="user stopped recovery"):
            await probe
    finally:
        if probe is not None:
            probe.cancel()
            await asyncio.gather(probe, return_exceptions=True)
        release_slot.set()
        if blocker is not None:
            await asyncio.wait_for(blocker, timeout=1)

    async def healthy(_request) -> AIMessage:
        return AIMessage(content="recovered")

    result = await asyncio.wait_for(middleware.awrap_model_call(SimpleNamespace(), healthy), timeout=1)
    assert result.content == "recovered"


@pytest.mark.anyio
async def test_cancelling_older_call_does_not_release_another_recovery_probe() -> None:
    middleware = _build_middleware(retry_max_attempts=1, circuit_failure_threshold=1, circuit_recovery_timeout_sec=0)
    old_entered = asyncio.Event()
    probe_entered = asyncio.Event()
    finish_probe = asyncio.Event()

    async def old_handler(_request) -> AIMessage:
        old_entered.set()
        await asyncio.Event().wait()
        return AIMessage(content="unreachable")

    async def unavailable(_request) -> AIMessage:
        raise FakeError("Service unavailable", status_code=503)

    async def recovering(_request) -> AIMessage:
        probe_entered.set()
        await finish_probe.wait()
        return AIMessage(content="recovered")

    async def extra_handler(_request) -> AIMessage:
        pytest.fail("Only the existing recovery probe may reach the provider")

    old_call = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(), old_handler))
    probe = None
    try:
        await asyncio.wait_for(old_entered.wait(), timeout=10)
        await middleware.awrap_model_call(SimpleNamespace(), unavailable)
        probe = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(), recovering))
        await asyncio.wait_for(probe_entered.wait(), timeout=10)

        old_call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await old_call

        blocked = await middleware.awrap_model_call(SimpleNamespace(), extra_handler)
        assert blocked.additional_kwargs["error_type"] == "CircuitBreakerOpen"
        finish_probe.set()
        result = await probe
        assert result.content == "recovered"
    finally:
        tasks = [old_call] if probe is None else [old_call, probe]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_circuit_half_open_graph_bubble_up_resets_probe() -> None:
    """Verify that GraphBubbleUp in half_open state resets probe_in_flight."""
    middleware = _build_middleware()

    middleware._circuit_state = "half_open"
    middleware._circuit_probe_in_flight = False

    def handler(_request) -> AIMessage:
        raise GraphBubbleUp()

    with pytest.raises(GraphBubbleUp):
        middleware.wrap_model_call(SimpleNamespace(), handler)

    assert middleware._circuit_probe_in_flight is False
    assert middleware._circuit_state == "half_open"


@pytest.mark.anyio
async def test_async_circuit_half_open_graph_bubble_up_resets_probe() -> None:
    """Verify that GraphBubbleUp in half_open state resets probe_in_flight (async version)."""
    middleware = _build_middleware()

    middleware._circuit_state = "half_open"
    middleware._circuit_probe_in_flight = False

    async def handler(_request) -> AIMessage:
        raise GraphBubbleUp()

    with pytest.raises(GraphBubbleUp):
        await middleware.awrap_model_call(SimpleNamespace(), handler)

    assert middleware._circuit_probe_in_flight is False
    assert middleware._circuit_state == "half_open"


def test_circuit_half_open_non_retriable_error_resets_probe() -> None:
    """A non-retriable error during a half-open probe must release the probe.

    Regression: the non-retriable branch neither recorded a failure (correct —
    business errors like quota/auth must not trip the breaker) nor reset
    ``_circuit_probe_in_flight``. So one non-retriable probe left the circuit
    stuck at half_open with probe_in_flight=True, and every subsequent call
    fast-failed forever because no later call could ever run the handler to
    reach ``_record_success`` / ``_record_failure``.
    """
    middleware = _build_middleware()

    middleware._circuit_state = "half_open"
    middleware._circuit_probe_in_flight = False

    def handler(_request) -> AIMessage:
        raise FakeError("insufficient_quota", status_code=429, code="insufficient_quota")

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    # Non-retriable errors still surface a graceful fallback (not a raise) and
    # must NOT trip the breaker.
    assert isinstance(result, AIMessage)
    assert middleware._circuit_state == "half_open"
    # The probe was released, so the real gate re-admits the next probe instead
    # of fast-failing forever.
    assert middleware._circuit_probe_in_flight is False
    assert middleware._check_circuit() is False
    assert middleware._circuit_probe_in_flight is True


@pytest.mark.anyio
async def test_async_circuit_half_open_non_retriable_error_resets_probe() -> None:
    """Async mirror: a non-retriable error during a half-open probe releases it."""
    middleware = _build_middleware()

    middleware._circuit_state = "half_open"
    middleware._circuit_probe_in_flight = False

    async def handler(_request) -> AIMessage:
        raise FakeError("insufficient_quota", status_code=429, code="insufficient_quota")

    result = await middleware.awrap_model_call(SimpleNamespace(), handler)

    assert isinstance(result, AIMessage)
    assert middleware._circuit_state == "half_open"
    assert middleware._circuit_probe_in_flight is False
    assert middleware._check_circuit() is False
    assert middleware._circuit_probe_in_flight is True


# ---------- Circuit Breaker Tests ----------


def transient_failing_handler(request: Any) -> Any:
    raise FakeError("Server Error", status_code=502)  # Used for transient error


def quota_failing_handler(request: Any) -> Any:
    raise FakeError("Quota exceeded", body={"error": {"code": "insufficient_quota"}})  # Used for quota error


def success_handler(request: Any) -> Any:
    return AIMessage(content="Success")


def mock_classify_retriable(exc: BaseException) -> tuple[bool, str]:
    return True, "transient"


def mock_classify_non_retriable(exc: BaseException) -> tuple[bool, str]:
    return False, "quota"


def test_circuit_breaker_trips_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that circuit breaker trips, fast fails, correctly transitions to Half-Open, and recovers or re-opens."""

    # Mock time.sleep to avoid slow tests during retry loops (Speed up from ~4s to 0.1s)
    waits: list[float] = []
    monkeypatch.setattr("time.sleep", lambda d: waits.append(d))

    # Drive the breaker's recovery timing through its injectable monotonic clock
    # so the test can time-travel deterministically. The breaker measures the
    # recovery window on this clock (not wall time), so advancing it is what
    # moves the open->half_open transition.
    current_time = 1000.0

    middleware = _build_middleware(circuit_failure_threshold=3, circuit_recovery_timeout_sec=10)
    middleware._circuit_clock = lambda: current_time
    monkeypatch.setattr(middleware, "_classify_error", mock_classify_retriable)

    request: Any = {"messages": []}

    # --- 0. Test initial state & Success ---
    # Success handler does not increase count. If it's already 0, it stays 0.
    middleware.wrap_model_call(request, success_handler)
    assert middleware._circuit_failure_count == 0
    assert middleware._check_circuit() is False

    # --- 1. Trip the circuit ---
    # Fails 3 overall calls. Threshold (3) is reached.
    middleware.wrap_model_call(request, transient_failing_handler)
    assert middleware._circuit_failure_count == 1
    middleware.wrap_model_call(request, transient_failing_handler)
    assert middleware._circuit_failure_count == 2
    middleware.wrap_model_call(request, transient_failing_handler)
    assert middleware._circuit_failure_count == 3
    assert middleware._check_circuit() is True  # Circuit is OPEN

    # --- 2. Fast Fail ---
    # 2nd call: fast fail immediately without calling handler.
    # Count should not increase during OPEN state.
    result = middleware.wrap_model_call(request, success_handler)
    assert result.content == middleware._build_circuit_breaker_message()
    assert middleware._circuit_failure_count == 3

    # --- 3. Half-Open -> Fail -> Re-Open ---
    # Time travel 11 seconds (timeout is 10s). Current time becomes 1011.0
    current_time += 11.0

    # Verify that the timeout was set EXACTLY relative to current_time + timeout_sec
    assert middleware._circuit_open_until == current_time - 11.0 + middleware.circuit_recovery_timeout_sec

    # Fails again! The request will go through the 3-attempt retry loop again.
    middleware.wrap_model_call(request, transient_failing_handler)
    assert middleware._circuit_failure_count == middleware.circuit_failure_threshold
    assert middleware._circuit_state == "open"  # Re-OPENed

    # --- 4. Half-Open -> Success -> Reset ---
    # Time travel another 11 seconds
    current_time += 11.0

    # Succeeds this time! Should completely reset.
    result = middleware.wrap_model_call(request, success_handler)
    assert result.content == "Success"
    assert middleware._circuit_failure_count == 0  # Fully RESET!
    assert middleware._check_circuit() is False


def test_circuit_breaker_does_not_trip_on_non_retriable_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that circuit breaker ignores business errors like Quota or Auth."""
    waits: list[float] = []
    monkeypatch.setattr("time.sleep", lambda d: waits.append(d))

    middleware = _build_middleware(circuit_failure_threshold=3)
    monkeypatch.setattr(middleware, "_classify_error", mock_classify_non_retriable)

    request: Any = {"messages": []}

    for _ in range(3):
        middleware.wrap_model_call(request, quota_failing_handler)

    assert middleware._circuit_failure_count == 0
    assert middleware._check_circuit() is False


# ---------- ReadError / RemoteProtocolError retriable classification ----------


class _ReadError(httpx.ReadError):
    """Transport failure with the real httpx exception contract."""


class _RemoteProtocolError(httpx.RemoteProtocolError):
    """Protocol failure with the real httpx exception contract."""


_ReadError.__name__ = "ReadError"
_RemoteProtocolError.__name__ = "RemoteProtocolError"


def test_classify_error_read_error_is_retriable() -> None:
    middleware = _build_middleware()
    exc = _ReadError("Connection dropped mid-stream")
    exc.__class__.__name__ = "ReadError"
    retriable, reason = middleware._classify_error(exc)
    assert retriable is True
    assert reason == "transient"


def test_classify_error_remote_protocol_error_is_retriable() -> None:
    middleware = _build_middleware()
    exc = _RemoteProtocolError("Server closed connection unexpectedly")
    exc.__class__.__name__ = "RemoteProtocolError"
    retriable, reason = middleware._classify_error(exc)
    assert retriable is True
    assert reason == "transient"


def test_sync_read_error_triggers_retry_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    attempts = 0
    waits: list[float] = []
    monkeypatch.setattr("time.sleep", lambda d: waits.append(d))

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise _ReadError("Connection dropped mid-stream")

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert isinstance(result, AIMessage)
    assert "streaming response was interrupted" in result.content
    assert "cause is unknown" in result.content
    assert attempts == 3  # exhausted all retries
    assert len(waits) == 2  # slept between attempts 1→2 and 2→3


@pytest.mark.anyio
async def test_async_read_error_triggers_retry_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    attempts = 0
    waits: list[float] = []

    async def fake_sleep(d: float) -> None:
        waits.append(d)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise _ReadError("Connection dropped mid-stream")

    result = await middleware.awrap_model_call(SimpleNamespace(), handler)

    assert isinstance(result, AIMessage)
    assert "streaming response was interrupted" in result.content
    assert "cause is unknown" in result.content
    assert attempts == 3  # exhausted all retries
    assert len(waits) == 2  # slept between attempts 1→2 and 2→3


@pytest.mark.anyio
async def test_async_circuit_breaker_trips_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify async version of circuit breaker correctly handles state transitions."""
    waits: list[float] = []

    async def fake_sleep(d: float) -> None:
        waits.append(d)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    # Time-travel via the breaker's injectable monotonic clock (see the sync twin).
    current_time = 1000.0

    middleware = _build_middleware(circuit_failure_threshold=3, circuit_recovery_timeout_sec=10)
    middleware._circuit_clock = lambda: current_time
    monkeypatch.setattr(middleware, "_classify_error", mock_classify_retriable)

    async def async_failing_handler(request: Any) -> Any:
        raise FakeError("Server Error", status_code=502)

    request: Any = {"messages": []}

    # --- 1. Trip the circuit ---
    # Fails 3 overall calls. Threshold (3) is reached.
    await middleware.awrap_model_call(request, async_failing_handler)
    assert middleware._circuit_failure_count == 1
    await middleware.awrap_model_call(request, async_failing_handler)
    assert middleware._circuit_failure_count == 2
    await middleware.awrap_model_call(request, async_failing_handler)
    assert middleware._circuit_failure_count == 3
    assert middleware._check_circuit() is True

    # --- 2. Fast Fail ---
    # 2nd call: fast fail immediately without calling handler
    async def async_success_handler(request: Any) -> Any:
        return AIMessage(content="Success")

    result = await middleware.awrap_model_call(request, async_success_handler)
    assert result.content == middleware._build_circuit_breaker_message()
    assert middleware._circuit_failure_count == 3  # Unchanged

    # --- 3. Half-Open -> Fail -> Re-Open ---
    # Time travel 11 seconds
    current_time += 11.0

    # Verify timeout formula
    assert middleware._circuit_open_until == current_time - 11.0 + middleware.circuit_recovery_timeout_sec

    # Fails again! The request goes through the 3-attempt retry loop.
    await middleware.awrap_model_call(request, async_failing_handler)
    assert middleware._circuit_failure_count == middleware.circuit_failure_threshold
    assert middleware._circuit_state == "open"  # Re-OPENed

    # --- 4. Half-Open -> Success -> Reset ---
    # Time travel another 11 seconds
    current_time += 11.0

    result = await middleware.awrap_model_call(request, async_success_handler)
    assert result.content == "Success"
    assert middleware._circuit_failure_count == 0  # RESET
    assert middleware._check_circuit() is False


class _StreamChunkTimeoutError(TimeoutError):
    """Timeout subtype matching the adapter watchdog, with a bounded retry budget."""


_StreamChunkTimeoutError.__name__ = "StreamChunkTimeoutError"


class _ReadTimeoutError(httpx.ReadTimeout):
    pass


_ReadTimeoutError.__name__ = "ReadTimeout"


def test_read_timeout_is_retried_and_exhaustion_returns_marked_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    attempts = 0
    monkeypatch.setattr("time.sleep", lambda _delay: None)

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise _ReadTimeoutError("no bytes received before read deadline")

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert attempts == 2
    assert result.additional_kwargs["error_reason"] == "transient"
    assert result.additional_kwargs["error_type"] == "ReadTimeout"


def test_empty_model_result_is_retried_before_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=2, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    attempts = 0
    monkeypatch.setattr("time.sleep", lambda _delay: None)

    def handler(_request) -> ModelResponse:
        nonlocal attempts
        attempts += 1
        return ModelResponse(result=[])

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert attempts == 2
    assert result.additional_kwargs["error_reason"] == "empty_response"


def test_classify_error_stream_chunk_timeout_is_retriable() -> None:
    """StreamChunkTimeoutError must be classified as transient/retriable."""
    middleware = _build_middleware()
    exc = _StreamChunkTimeoutError("No streaming chunk received for 120.0s (model=mimo-v2.5, chunks_received=58).")
    exc.__class__.__name__ = "StreamChunkTimeoutError"
    retriable, reason = middleware._classify_error(exc)
    assert retriable is True
    assert reason == "transient"


def test_sync_stream_chunk_timeout_retries_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sync handler raising StreamChunkTimeoutError is retried exactly once —
    the per-exception override caps it at 2 total attempts (1 first call + 1
    retry) even when retry_max_attempts=3.
    Same-payload retry on a chunk-gap timeout buffers the same way upstream;
    a full 3-attempt loop would stack 6-12 minutes of dead air before
    surfacing failure. We keep one cheap reconnect for genuine transient TCP
    blips, then surface the failure so the model can re-plan on its next turn.
    """
    middleware = _build_middleware(
        retry_max_attempts=3,
        retry_base_delay_ms=10,
        retry_cap_delay_ms=10,
    )
    attempts = 0
    waits: list[float] = []
    monkeypatch.setattr("time.sleep", lambda d: waits.append(d))

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise _StreamChunkTimeoutError("No streaming chunk received for 120.0s")

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert isinstance(result, AIMessage)
    assert "streaming response was interrupted" in result.content
    # Override caps StreamChunkTimeoutError at 2 attempts (1 first call + 1 retry).
    assert attempts == 2
    # Exactly one sleep between the first attempt and the single retry.
    assert len(waits) == 1


@pytest.mark.anyio
async def test_async_stream_chunk_timeout_retries_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Async mirror of the sync test: StreamChunkTimeoutError is capped at
    2 attempts (1 first call + 1 retry) so we don't stack 6-12 minutes of
    dead air on a same-payload buffering failure.
    """
    middleware = _build_middleware(
        retry_max_attempts=3,
        retry_base_delay_ms=10,
        retry_cap_delay_ms=10,
    )
    attempts = 0
    waits: list[float] = []

    async def fake_sleep(d: float) -> None:
        waits.append(d)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise _StreamChunkTimeoutError("No streaming chunk received for 120.0s")

    result = await middleware.awrap_model_call(SimpleNamespace(), handler)

    assert isinstance(result, AIMessage)
    assert "streaming response was interrupted" in result.content
    assert attempts == 2
    # Exactly one sleep between the first attempt and the single retry.
    assert len(waits) == 1


def test_max_attempts_for_returns_override_for_stream_chunk_timeout() -> None:
    """StreamChunkTimeoutError must use the tightened budget (2 = "keep one retry"),
    not the default of 3."""
    middleware = _build_middleware(retry_max_attempts=3)
    exc = _StreamChunkTimeoutError("upstream stalled")
    exc.__class__.__name__ = "StreamChunkTimeoutError"

    assert middleware._max_attempts_for(exc) == 2


def test_max_attempts_for_falls_back_to_default_for_unlisted_exception() -> None:
    """ReadError / RemoteProtocolError keep the full retry budget — only
    StreamChunkTimeoutError pays for stalling upstream for `stream_chunk_timeout`
    seconds per attempt, so only it gets the tighter cap.
    """
    middleware = _build_middleware(retry_max_attempts=3)

    read_err = _ReadError("conn reset")
    read_err.__class__.__name__ = "ReadError"
    proto_err = _RemoteProtocolError("peer closed")
    proto_err.__class__.__name__ = "RemoteProtocolError"

    assert middleware._max_attempts_for(read_err) == 3
    assert middleware._max_attempts_for(proto_err) == 3
    assert middleware._max_attempts_for(FakeError("boom")) == 3


def test_max_attempts_for_override_never_exceeds_user_cap() -> None:
    """If the operator lowered retry_max_attempts below the override default,
    the user-configured cap wins — overrides only ever *tighten*, never loosen.
    """
    middleware = _build_middleware(retry_max_attempts=1)
    exc = _StreamChunkTimeoutError("upstream stalled")
    exc.__class__.__name__ = "StreamChunkTimeoutError"

    assert middleware._max_attempts_for(exc) == 1


def test_user_message_for_stream_timeout_does_not_invent_payload_cause() -> None:
    """A timeout reports interrupted streaming without guessing the cause."""
    middleware = _build_middleware()
    exc = _StreamChunkTimeoutError("No streaming chunk received for 120.0s")
    exc.__class__.__name__ = "StreamChunkTimeoutError"

    message = middleware._build_user_message(exc, reason="transient")

    assert "streaming response was interrupted" in message
    assert "cause is unknown" in message
    assert "split" not in message and "shorten" not in message
    assert "temporarily unavailable" not in message


def test_user_message_for_remote_protocol_error_uses_generic_transient_copy() -> None:
    """Transport failures retain bounded retry and report uncertainty."""
    middleware = _build_middleware()
    exc = _RemoteProtocolError("Server closed connection unexpectedly")
    exc.__class__.__name__ = "RemoteProtocolError"

    message = middleware._build_user_message(exc, reason="transient")

    assert "streaming response was interrupted" in message
    assert "cause is unknown" in message


def test_user_message_for_read_error_uses_generic_transient_copy() -> None:
    """Transport failures retain bounded retry and report uncertainty."""
    middleware = _build_middleware()
    exc = _ReadError("connection dropped mid-stream")

    message = middleware._build_user_message(exc, reason="transient")

    assert "streaming response was interrupted" in message
    assert "cause is unknown" in message


def test_user_message_for_generic_transient_keeps_legacy_copy() -> None:
    """Generic transient errors (HTTP 503, 'cluster busy', etc.) must keep
    the original 'streaming response was interrupted' message — only stream-drop
    exceptions get the new specialized copy. This prevents regression on
    callers who already rely on the legacy wording.
    """
    middleware = _build_middleware()
    exc = FakeError("server busy", status_code=503)

    message = middleware._build_user_message(exc, reason="transient")

    assert "temporarily unavailable" in message
    assert "streaming response was interrupted" not in message


def test_user_message_for_quota_unchanged() -> None:
    """Sanity check: the quota / auth branches must remain untouched by the
    stream-drop refactor.
    """
    middleware = _build_middleware()
    exc = FakeError("insufficient_quota", status_code=429, code="insufficient_quota")

    message = middleware._build_user_message(exc, reason="quota")

    assert "out of quota" in message
    assert "streaming response was interrupted" not in message


def test_arbitrary_index_error_is_not_evidence_of_provider_failure() -> None:
    assert _build_middleware()._classify_error(IndexError("list index out of range")) == (False, "generic")


def test_async_index_error_does_not_retry_without_provider_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use structured evidence and preserve a bounded, marked fallback."""
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    attempts = 0

    async def fake_sleep(_delay: float) -> None:
        return None

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            raise IndexError("list index out of range")
        return AIMessage(content="ok")

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(), handler))

    assert isinstance(result, AIMessage)
    assert result.additional_kwargs["error_reason"] == "generic"
    assert attempts == 1


def test_async_index_error_returns_marked_generic_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use structured evidence and preserve a bounded, marked fallback."""
    middleware = _build_middleware(retry_max_attempts=2, retry_base_delay_ms=10, retry_cap_delay_ms=10)

    async def fake_sleep(_delay: float) -> None:
        return None

    async def handler(_request) -> AIMessage:
        raise IndexError("list index out of range")

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(), handler))

    assert isinstance(result, AIMessage)
    assert result.additional_kwargs["deerflow_error_fallback"] is True
    assert result.additional_kwargs["error_reason"] == "generic"
    assert result.additional_kwargs["error_type"] == "IndexError"
    assert "LLM request failed" in str(result.content)


def test_classify_error_empty_stream_value_error_is_retriable_transient() -> None:
    """The streaming path reports an HTTP-200-but-empty response as
    ``ValueError("No generations found in stream.")`` (raised by
    ``langchain_core...generate_from_stream``). It is the same upstream glitch
    as the non-streaming empty-``generations`` IndexError and must be retried.
    """
    from langchain_core.language_models.chat_models import generate_from_stream

    middleware = _build_middleware()
    with pytest.raises(ValueError) as excinfo:
        generate_from_stream(iter(()))
    retriable, reason = middleware._classify_error(excinfo.value)
    assert retriable is True
    assert reason == "transient"


def test_classify_error_unrelated_value_error_stays_generic() -> None:
    middleware = _build_middleware()
    retriable, reason = middleware._classify_error(ValueError("invalid literal for int()"))
    assert retriable is False
    assert reason == "generic"


def test_async_empty_stream_retries_with_configured_budget_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    attempts = 0

    async def fake_sleep(_delay: float) -> None:
        return None

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise ValueError("No generations found in stream.")
        return AIMessage(content="ok")

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(), handler))

    assert isinstance(result, AIMessage)
    assert result.content == "ok"
    assert attempts == 3


def test_sync_empty_stream_exhausted_uses_configured_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    middleware = _build_middleware(retry_max_attempts=2, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    attempts = 0

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise ValueError("No generations found in stream.")

    monkeypatch.setattr("time.sleep", lambda _delay: None)

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert attempts == 2
    assert isinstance(result, AIMessage)
    assert result.additional_kwargs["deerflow_error_fallback"] is True
    assert result.additional_kwargs["error_reason"] == "transient"


# ---------- Process-wide concurrency limiter ----------


async def _run_concurrent(
    middleware: LLMErrorHandlingMiddleware,
    count: int,
    event: asyncio.Event,
) -> tuple[int, int]:
    """Fire ``count`` concurrent awrap_model_call tasks whose handlers park on
    ``event`` until the test releases them.

    Returns ``(max_in_flight, in_flight_at_steady_state)`` so callers can assert
    the concurrency cap. Handlers increment a shared counter on entry and
    decrement on exit, so the counter reflects only calls that got past the
    semaphore - parked-on-semaphore tasks do not count as in-flight.
    """
    in_flight = 0
    max_in_flight = 0

    async def handler(_request) -> AIMessage:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        if in_flight > max_in_flight:
            max_in_flight = in_flight
        try:
            await event.wait()
        finally:
            in_flight -= 1
        return AIMessage(content="ok")

    tasks = [asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(), handler)) for _ in range(count)]

    # Yield until the steady state is reached: the cap is hit (capped case), or
    # every task has been admitted (uncapped case).
    limit = middleware.max_concurrent_llm_calls
    target = count if limit <= 0 else min(count, limit)
    for _ in range(100):
        if max_in_flight >= target:
            break
        await asyncio.sleep(0)
    steady_in_flight = in_flight

    event.set()
    await asyncio.gather(*tasks)
    return max_in_flight, steady_in_flight


@pytest.mark.anyio
async def test_limiter_caps_concurrent_llm_calls() -> None:
    """With max_concurrent_llm_calls=2, five concurrent calls must never exceed
    two in-flight at once - the rest park on the process-global semaphore.
    """
    middleware = _build_middleware(max_concurrent_llm_calls=2)
    event = asyncio.Event()

    max_in_flight, steady_in_flight = await _run_concurrent(middleware, 5, event)

    assert max_in_flight == 2
    # At steady state exactly two handlers are parked on the event; the other
    # three are blocked on the semaphore and have not entered the handler.
    assert steady_in_flight == 2


@pytest.mark.anyio
async def test_limiter_disabled_by_default() -> None:
    """max_concurrent_llm_calls defaults to 0 (disabled): no cap, so all five
    concurrent calls run at once. Guards against the semaphore accidentally
    engaging for existing deployments that never opted in.
    """
    middleware = _build_middleware()  # default max_concurrent_llm_calls=0
    event = asyncio.Event()

    max_in_flight, _ = await _run_concurrent(middleware, 5, event)

    assert max_in_flight == 5


@pytest.mark.anyio
async def test_limiter_is_shared_across_instances() -> None:
    """The semaphore is process-global, not per-middleware-instance: two
    middlewares with the same limit share one cap, so four calls spread across
    them still never exceed two in-flight.
    """
    mw_a = _build_middleware(max_concurrent_llm_calls=2)
    mw_b = _build_middleware(max_concurrent_llm_calls=2)
    event = asyncio.Event()

    in_flight = 0
    max_in_flight = 0

    async def handler(_request) -> AIMessage:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        if in_flight > max_in_flight:
            max_in_flight = in_flight
        try:
            await event.wait()
        finally:
            in_flight -= 1
        return AIMessage(content="ok")

    tasks = [
        asyncio.create_task(mw_a.awrap_model_call(SimpleNamespace(), handler)),
        asyncio.create_task(mw_b.awrap_model_call(SimpleNamespace(), handler)),
        asyncio.create_task(mw_a.awrap_model_call(SimpleNamespace(), handler)),
        asyncio.create_task(mw_b.awrap_model_call(SimpleNamespace(), handler)),
    ]
    for _ in range(100):
        if max_in_flight >= 2:
            break
        await asyncio.sleep(0)

    assert max_in_flight == 2  # shared global cap, not 2+2 per instance
    event.set()
    await asyncio.gather(*tasks)


@pytest.mark.anyio
async def test_limiter_releases_slot_during_backoff_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The semaphore wraps a single attempt only, not the retry loop. A call in
    its backoff sleep must release its slot so another caller can proceed -
    otherwise backoff would waste concurrency slots and worsen the burst we are
    trying to smooth.

    ``fake_sleep`` parks call A in backoff on ``backoff_gate`` so the test has a
    deterministic window in which to observe call B being admitted to the freed
    slot. ``asyncio.Event.wait`` / ``asyncio.wait_for`` do not route through
    ``asyncio.sleep``, so the monkeypatch does not disturb test orchestration.
    """
    middleware = _build_middleware(
        max_concurrent_llm_calls=1,
        retry_max_attempts=2,
        retry_base_delay_ms=10000,
        retry_cap_delay_ms=10000,
    )
    a_entered_backoff = asyncio.Event()
    backoff_gate = asyncio.Event()
    b_admitted = asyncio.Event()
    attempts_a = 0

    async def fake_sleep(_delay: float) -> None:
        a_entered_backoff.set()
        # Park call A in backoff until the test releases it.
        await backoff_gate.wait()

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def handler_a(_request) -> AIMessage:
        nonlocal attempts_a
        attempts_a += 1
        # Always fails -> call A enters backoff after attempt 1, exhausts after 2.
        raise FakeError("server busy", status_code=503)

    async def handler_b(_request) -> AIMessage:
        b_admitted.set()
        return AIMessage(content="b-ok")

    task_a = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(), handler_a))
    # Wait until call A has failed attempt 1 and parked in its backoff sleep -
    # at which point its semaphore slot has been released.
    await asyncio.wait_for(a_entered_backoff.wait(), timeout=10)

    task_b = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(), handler_b))
    # Call B must be admitted to the single slot while A is still parked in
    # backoff (A has not retried yet).
    await asyncio.wait_for(b_admitted.wait(), timeout=10)
    assert attempts_a == 1

    # Release A: it retries once more, fails again, and exhausts its budget.
    backoff_gate.set()
    result_a = await task_a
    result_b = await task_b
    assert result_b.content == "b-ok"
    assert result_a.additional_kwargs.get("deerflow_error_fallback") is True


# ---------- Decorrelated jitter ----------


def test_retry_delay_decorrelated_jitter_within_bounds() -> None:
    """First retry seeds from base: high = max(base, base*3) = base*3, so the
    delay lands in [base, base*3].
    """
    middleware = _build_middleware(retry_base_delay_ms=100, retry_cap_delay_ms=10000)
    delay = middleware._build_retry_delay_ms(100, FakeError("server busy", status_code=503))
    assert 100 <= delay <= 300


def test_retry_delay_grows_from_previous_delay() -> None:
    """Decorrelated jitter grows off the previous delay, not a fixed schedule:
    prev=1000 -> high = max(100, 3000) = 3000 -> delay in [100, 3000].
    """
    middleware = _build_middleware(retry_base_delay_ms=100, retry_cap_delay_ms=10000)
    delay = middleware._build_retry_delay_ms(1000, FakeError("server busy", status_code=503))
    assert 100 <= delay <= 3000


def test_retry_delay_respects_cap() -> None:
    """The cap always bounds the jittered delay, even when prev*3 would exceed it."""
    middleware = _build_middleware(retry_base_delay_ms=100, retry_cap_delay_ms=200)
    delay = middleware._build_retry_delay_ms(1000, FakeError("server busy", status_code=503))
    assert delay <= 200


def test_retry_delay_base_equals_cap_is_deterministic() -> None:
    """When base == cap the jittered delay collapses to exactly cap regardless
    of the RNG draw - this is what keeps the fast/retry-budget tests stable.
    """
    middleware = _build_middleware(retry_base_delay_ms=25, retry_cap_delay_ms=25)
    for _ in range(20):
        delay = middleware._build_retry_delay_ms(25, FakeError("server busy", status_code=503))
        assert delay == 25


def test_retry_delay_honors_retry_after_without_jitter() -> None:
    """An explicit Retry-After is honored verbatim - the server said exactly
    when to come back, so jitter must not perturb it.
    """
    middleware = _build_middleware(retry_base_delay_ms=100, retry_cap_delay_ms=10000)
    exc = FakeError("rate limited", status_code=429, headers={"retry-after-ms": "5000"})
    delay = middleware._build_retry_delay_ms(100, exc)
    assert delay == 5000


@pytest.mark.parametrize("header_name", ["Retry-After", "retry-after", "Retry-After-Ms", "retry-after-ms"])
@pytest.mark.parametrize("header_value", ["1e999", "inf", "-inf", "nan", "1e15", "1e308", "99999999999999999999", "not-a-number"])
def test_unusable_retry_after_falls_back_to_jitter(header_name: str, header_value: str) -> None:
    """Unusable provider delays must fall back to bounded jitter."""
    middleware = _build_middleware(retry_base_delay_ms=100, retry_cap_delay_ms=10000)
    exc = FakeError("rate limited", status_code=429, headers={header_name: header_value})
    assert 100 <= middleware._build_retry_delay_ms(100, exc) <= 300


@pytest.mark.parametrize("header_name", ["Retry-After", "retry-after", "Retry-After-Ms", "retry-after-ms"])
@pytest.mark.parametrize("header_value", ["1e999", "inf", "-inf", "nan", "1e15", "1e308", "99999999999999999999", "not-a-number"])
def test_extract_unusable_retry_after_ms_returns_none(header_name: str, header_value: str) -> None:
    """Mirror the delay-level cases, including nan's existing safe fallback."""
    exc = FakeError("rate limited", status_code=429, headers={header_name: header_value})
    assert _extract_retry_after_ms(exc) is None


@pytest.mark.parametrize(
    ("header_name", "header_value", "expected_ms"),
    [
        ("Retry-After", "60", 60000),
        ("retry-after-ms", "60000", 60000),
        ("Retry-After", "2.5", 2500),
        ("retry-after-ms", "2.5", 2),
        ("Retry-After", "-2", 0),
        ("retry-after-ms", "-2", 0),
        ("Retry-After", "0", 0),
        ("retry-after-ms", "0", 0),
        ("Retry-After", "86400", 86400000),
        ("retry-after-ms", "86400000", 86400000),
        ("Retry-After", "86400.001", None),
        ("retry-after-ms", "86400001", None),
    ],
)
def test_retry_after_numeric_boundaries(header_name: str, header_value: str, expected_ms: int | None) -> None:
    exc = FakeError("rate limited", status_code=429, headers={header_name: header_value})
    assert _extract_retry_after_ms(exc) == expected_ms
    middleware = _build_middleware(retry_base_delay_ms=100, retry_cap_delay_ms=10000)
    delay = middleware._build_retry_delay_ms(100, exc)
    if expected_ms is None:
        assert 100 <= delay <= 300
    else:
        assert delay == expected_ms


@pytest.mark.parametrize(("delta_seconds", "expected_ms"), [(-60, 0), (60, 60000), (86400, 86400000), (86401, None)])
def test_retry_after_date_boundaries(monkeypatch: pytest.MonkeyPatch, delta_seconds: int, expected_ms: int | None) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(time, "time", lambda: now.timestamp())
    raw = format_datetime(now + timedelta(seconds=delta_seconds), usegmt=True)
    exc = FakeError("rate limited", status_code=429, headers={"Retry-After": raw})
    assert _extract_retry_after_ms(exc) == expected_ms


@pytest.mark.parametrize("raw", ["Thu, 01 Jan 2026 00:01:00 GMT", "Thursday, 01-Jan-26 00:01:00 GMT", "Thu Jan  1 00:01:00 2026"])
def test_retry_after_date_formats_use_utc(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    from deerflow.agents.middlewares import llm_error_handling_middleware as middleware

    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(middleware, "time", SimpleNamespace(time=lambda: now.timestamp()))
    exc = FakeError("rate limited", status_code=429, headers={"Retry-After": raw})
    assert _extract_retry_after_ms(exc) == 60000


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("header_name", ["Retry-After", "retry-after-ms"])
@pytest.mark.parametrize("header_value", ["1e999", "nan", "1e15", "99999999999999999999", "Fri, 31 Dec 9999 23:59:59 GMT"])
async def test_retry_loops_recover_from_unusable_hints(monkeypatch: pytest.MonkeyPatch, mode: str, header_name: str, header_value: str) -> None:
    middleware = _build_middleware(retry_max_attempts=2, retry_base_delay_ms=100, retry_cap_delay_ms=300)
    attempts = 0
    waits: list[float] = []

    def fake_sleep(delay: float) -> None:
        assert 0.1 <= delay <= 0.3
        waits.append(delay)

    async def fake_async_sleep(delay: float) -> None:
        fake_sleep(delay)

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FakeError("rate limited", status_code=429, headers={header_name: header_value})
        return AIMessage(content="recovered")

    async def async_handler(request) -> AIMessage:
        return handler(request)

    monkeypatch.setattr(time, "sleep", fake_sleep)
    monkeypatch.setattr(asyncio, "sleep", fake_async_sleep)
    if mode == "sync":
        result = middleware.wrap_model_call(SimpleNamespace(), handler)
    else:
        result = await middleware.awrap_model_call(SimpleNamespace(), async_handler)
    assert result.content == "recovered"
    assert attempts == 2
    assert len(waits) == 1


@pytest.mark.anyio
async def test_async_retry_loop_emits_jittered_delays_within_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: the async retry loop emits decorrelated-jitter delays, each
    within [base, cap], and prev_delay threads through so the second delay can
    grow off the first.
    """
    middleware = _build_middleware(
        retry_max_attempts=3,
        retry_base_delay_ms=100,
        retry_cap_delay_ms=10000,
    )
    waits: list[float] = []

    async def fake_sleep(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    attempts = 0

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise FakeError("server busy", status_code=503)
        return AIMessage(content="ok")

    result = await middleware.awrap_model_call(SimpleNamespace(), handler)

    assert result.content == "ok"
    assert attempts == 3
    assert len(waits) == 2
    for w in waits:
        assert 0.1 <= w <= 10.0


# ---------- Config wiring ----------


def test_max_concurrent_llm_calls_defaults_to_disabled() -> None:
    """With no llm_call config, the cap defaults to 0 (disabled) - existing
    deployments see no behavior change.
    """
    middleware = LLMErrorHandlingMiddleware(app_config=_make_app_config())
    assert middleware.max_concurrent_llm_calls == 0


def test_max_concurrent_llm_calls_wired_from_config() -> None:
    """llm_call.max_concurrent_calls flows through AppConfig into the middleware
    attribute that ``__init__`` applies to the process limiter via
    ``_apply_configured_cap`` (the single generation-aware cap owner).
    """
    app_config = AppConfig(
        sandbox=SandboxConfig(use="test"),
        llm_call=LlmCallConfig(max_concurrent_calls=8),
    )
    middleware = LLMErrorHandlingMiddleware(app_config=app_config)
    assert middleware.max_concurrent_llm_calls == 8


@pytest.mark.anyio
async def test_configured_cap_bounds_concurrency_end_to_end() -> None:
    """A cap set via config.yaml (not via setattr) actually bounds in-flight
    calls end-to-end: AppConfig -> middleware -> process-wide limiter.
    """
    app_config = AppConfig(
        sandbox=SandboxConfig(use="test"),
        llm_call=LlmCallConfig(max_concurrent_calls=2),
    )
    middleware = LLMErrorHandlingMiddleware(app_config=app_config)
    event = asyncio.Event()

    max_in_flight, steady_in_flight = await _run_concurrent(middleware, 5, event)

    assert max_in_flight == 2
    assert steady_in_flight == 2


# ---------- Burst-rate (limit_burst_rate) classification ----------


def test_classify_error_limit_burst_rate_by_code() -> None:
    """A 429 with error code ``limit_burst_rate`` classifies as burst_rate,
    not generic transient - so it gets the tight budget + longer backoff.
    """
    middleware = _build_middleware()
    exc = FakeError("Request rate increased too quickly", status_code=429, code="limit_burst_rate")
    assert middleware._classify_error(exc) == (True, "burst_rate")


def test_429_prose_does_not_invent_burst_code() -> None:
    """Use structured evidence and preserve a bounded, marked fallback."""
    middleware = _build_middleware()
    exc = FakeError("Request rate increased too quickly. To ensure system stability, please adjust your client logic.", status_code=429)
    assert middleware._classify_error(exc) == (True, "transient")


def test_classify_error_normal_429_stays_transient() -> None:
    """A non-burst 429 (generic 'too many requests') must NOT be classified as
    burst_rate - it keeps the full retry budget and normal backoff.
    """
    middleware = _build_middleware()
    exc = FakeError("Too many requests", status_code=429)
    assert middleware._classify_error(exc) == (True, "transient")


def test_classify_error_burst_takes_precedence_over_transient_status() -> None:
    """Burst-rate detection runs before the generic 429->transient mapping."""
    middleware = _build_middleware()
    exc = FakeError("limit_burst_rate triggered", status_code=429, code="limit_burst_rate")
    assert middleware._classify_error(exc) == (True, "burst_rate")


def test_max_attempts_for_burst_rate_is_tight() -> None:
    """burst_rate gets a 2-attempt budget (1 + 1 retry) even when the global
    cap is higher - retrying into the burst adds demand to the throttled slope.
    """
    middleware = _build_middleware(retry_max_attempts=3)
    exc = FakeError("rate increased too quickly", status_code=429, code="limit_burst_rate")
    assert middleware._max_attempts_for(exc, "burst_rate") == 2


def test_max_attempts_for_burst_rate_respects_user_cap() -> None:
    """If the operator lowered retry_max_attempts below the burst budget, the
    user cap wins - overrides only ever tighten, never loosen."""
    middleware = _build_middleware(retry_max_attempts=1)
    exc = FakeError("rate increased too quickly", status_code=429, code="limit_burst_rate")
    assert middleware._max_attempts_for(exc, "burst_rate") == 1


def test_burst_rate_delay_uses_longer_base() -> None:
    """burst_rate backoff uses burst_retry_base_delay_ms (not the normal base),
    so the single retry lands after the throttle window subsides."""
    middleware = _build_middleware(
        retry_base_delay_ms=10,
        retry_cap_delay_ms=200,
        burst_retry_base_delay_ms=100,
    )
    exc = FakeError("rate increased too quickly", status_code=429, code="limit_burst_rate")
    # prev = burst base (100) -> high = max(100, 300) = 300 -> delay in [100, 200] (capped)
    delay = middleware._build_retry_delay_ms(100, exc, reason="burst_rate")
    assert 100 <= delay <= 200


def test_normal_transient_delay_uses_normal_base_not_burst() -> None:
    """Non-burst transient errors keep using the normal base - the burst base
    only applies to reason='burst_rate'."""
    middleware = _build_middleware(
        retry_base_delay_ms=10,
        retry_cap_delay_ms=200,
        burst_retry_base_delay_ms=100,
    )
    exc = FakeError("server busy", status_code=503)
    # prev = 10 -> high = max(10, 30) = 30 -> delay in [10, 30]
    delay = middleware._build_retry_delay_ms(10, exc, reason="transient")
    assert 10 <= delay <= 30


def test_burst_rate_delay_prefers_retry_after() -> None:
    """An explicit Retry-After is honored verbatim for burst-rate errors - the
    server said exactly when to come back, so no jitter / longer base applies."""
    middleware = _build_middleware(
        retry_base_delay_ms=10,
        retry_cap_delay_ms=200,
        burst_retry_base_delay_ms=100,
    )
    exc = FakeError(
        "rate increased too quickly",
        status_code=429,
        code="limit_burst_rate",
        headers={"retry-after-ms": "5000"},
    )
    assert middleware._build_retry_delay_ms(100, exc, reason="burst_rate") == 5000


def test_burst_rate_exhausted_returns_distinct_message() -> None:
    """When the burst retry budget is exhausted, the user-facing message names
    the burst-rate throttle rather than the generic 'temporarily unavailable'."""
    middleware = _build_middleware()
    exc = FakeError("Request rate increased too quickly", status_code=429, code="limit_burst_rate")
    message = middleware._build_user_message(exc, reason="burst_rate")
    assert "burst-rate" in message
    assert "temporarily unavailable" not in message


@pytest.mark.anyio
async def test_async_burst_rate_uses_tight_budget_and_longer_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: a handler raising limit_burst_rate retries at most once
    (budget 2) with a delay drawn from the burst base, then surfaces a fallback.
    """
    middleware = _build_middleware(
        retry_max_attempts=3,
        retry_base_delay_ms=10,
        retry_cap_delay_ms=200,
        burst_retry_base_delay_ms=100,
    )
    waits: list[float] = []

    async def fake_sleep(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    attempts = 0

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise FakeError("Request rate increased too quickly", status_code=429, code="limit_burst_rate")

    result = await middleware.awrap_model_call(SimpleNamespace(), handler)

    assert attempts == 2  # tight budget: 1 first attempt + 1 retry
    assert len(waits) == 1
    # Longer burst base: delay in [burst_base, cap] = [0.1s, 0.2s]
    assert 0.1 <= waits[0] <= 0.2
    assert result.additional_kwargs.get("deerflow_error_fallback") is True
    assert result.additional_kwargs.get("error_reason") == "burst_rate"


def test_burst_rate_exhaustion_does_not_trip_circuit_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    """P2: burst-rate (limit_burst_rate) is a transient provider slope-throttle,
    not "provider down". Exhausting its retry budget must NOT count toward the
    circuit breaker - otherwise N consecutive burst failures flip the CB open
    and fast-fail ALL calls for the recovery window, the exact self-inflicted
    outage #4290 is trying to prevent. The burst reason is already distinctively
    classified by this PR, so it is the natural place to exclude it.
    """
    monkeypatch.setattr("time.sleep", lambda _d: None)
    middleware = _build_middleware(circuit_failure_threshold=3, retry_max_attempts=3)

    def handler(_request) -> AIMessage:
        raise FakeError("rate increased too quickly", status_code=429, code="limit_burst_rate")

    # Exceed the failure threshold with burst-rate failures: the CB must stay
    # closed (burst-rate is transient-by-design, not a provider outage).
    for _ in range(5):
        result = middleware.wrap_model_call(SimpleNamespace(), handler)
        assert result.additional_kwargs.get("error_reason") == "burst_rate"

    assert middleware._circuit_failure_count == 0
    assert middleware._circuit_state == "closed"
    assert middleware._check_circuit() is False  # still admitting calls

    # A subsequent successful call still goes through (CB never opened).
    def ok_handler(_request) -> AIMessage:
        return AIMessage(content="ok")

    result = middleware.wrap_model_call(SimpleNamespace(), ok_handler)
    assert result.content == "ok"


@pytest.mark.anyio
async def test_async_burst_rate_exhaustion_does_not_trip_circuit_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Async mirror: burst-rate exhaustion on the async path also stays out of
    the circuit breaker (the gate lives in both ``wrap_model_call`` and
    ``awrap_model_call``).
    """

    async def _noop_sleep(_d: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)
    middleware = _build_middleware(circuit_failure_threshold=3, retry_max_attempts=3)

    async def handler(_request) -> AIMessage:
        raise FakeError("rate increased too quickly", status_code=429, code="limit_burst_rate")

    for _ in range(5):
        result = await middleware.awrap_model_call(SimpleNamespace(), handler)
        assert result.additional_kwargs.get("error_reason") == "burst_rate"

    assert middleware._circuit_failure_count == 0
    assert middleware._circuit_state == "closed"
    assert middleware._check_circuit() is False


# ---------- Effective retry budget in retry events (review P2) ----------


def _capture_retry_events(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Capture the ``llm_retry`` stream events emitted by ``_emit_retry_event``.

    ``_emit_retry_event`` lazily imports ``get_stream_writer`` from
    ``langgraph.config`` on each call, so monkeypatching the module attribute is
    enough to intercept the payloads without standing up a LangGraph run context
    (the real writer raises ``RuntimeError`` outside one - which the middleware
    swallows - so the patched writer must simply return a callable).
    """
    captured: list[dict] = []

    def _writer(payload: dict) -> None:
        captured.append(payload)

    monkeypatch.setattr("langgraph.config.get_stream_writer", lambda: _writer)
    return captured


def test_burst_rate_retry_event_reports_effective_budget_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """P2: a burst-rate (limit_burst_rate) call is capped at 2 attempts, so the
    emitted ``llm_retry`` event and its user-facing message must report the
    *effective* budget (``max_attempts=2``, message ``1/2``), not the configured
    ceiling (``retry_max_attempts=3``) - otherwise the frontend promises a retry
    that never happens. Exactly two handler attempts occur (1 first + 1 retry).
    """
    monkeypatch.setattr("time.sleep", lambda _d: None)
    events = _capture_retry_events(monkeypatch)
    middleware = _build_middleware(retry_max_attempts=3)  # default global budget

    attempts = 0

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise FakeError("rate increased too quickly", status_code=429, code="limit_burst_rate")

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert attempts == 2  # 1 first attempt + 1 retry; budget is 2, not 3
    assert result.additional_kwargs.get("error_reason") == "burst_rate"
    assert len(events) == 1  # exactly one retry event (attempt 1 -> 2)
    assert events[0]["max_attempts"] == 2  # effective budget, not the ceiling 3
    assert events[0]["attempt"] == 1
    assert "1/2" in events[0]["message"]


@pytest.mark.anyio
async def test_burst_rate_retry_event_reports_effective_budget_async(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Async mirror of the sync P2 test: the async burst-rate path also reports
    the effective budget (``max_attempts=2``, message ``1/2``) and runs exactly
    two handler attempts.
    """

    async def _noop_sleep(_d: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)
    events = _capture_retry_events(monkeypatch)
    middleware = _build_middleware(retry_max_attempts=3)

    attempts = 0

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise FakeError("rate increased too quickly", status_code=429, code="limit_burst_rate")

    result = await middleware.awrap_model_call(SimpleNamespace(), handler)

    assert attempts == 2
    assert result.additional_kwargs.get("error_reason") == "burst_rate"
    assert len(events) == 1
    assert events[0]["max_attempts"] == 2
    assert events[0]["attempt"] == 1
    assert "1/2" in events[0]["message"]


# ---------- Retry params config wiring ----------


def test_retry_params_default_values() -> None:
    """With no llm_call config, retry params fall back to their documented
    defaults (matching the previous hard-coded class attributes)."""
    middleware = LLMErrorHandlingMiddleware(app_config=_make_app_config())
    assert middleware.retry_max_attempts == 3
    assert middleware.retry_base_delay_ms == 1000
    assert middleware.retry_cap_delay_ms == 8000
    assert middleware.burst_retry_base_delay_ms == 5000
    assert middleware.max_concurrent_llm_calls == 0


def test_retry_params_wired_from_config() -> None:
    """All retry/backoff knobs flow from config.yaml -> AppConfig -> middleware."""
    app_config = AppConfig(
        sandbox=SandboxConfig(use="test"),
        llm_call=LlmCallConfig(
            retry_max_attempts=7,
            retry_base_delay_ms=123,
            retry_cap_delay_ms=999,
            burst_retry_base_delay_ms=777,
            max_concurrent_calls=4,
        ),
    )
    middleware = LLMErrorHandlingMiddleware(app_config=app_config)
    assert middleware.retry_max_attempts == 7
    assert middleware.retry_base_delay_ms == 123
    assert middleware.retry_cap_delay_ms == 999
    assert middleware.burst_retry_base_delay_ms == 777
    assert middleware.max_concurrent_llm_calls == 4


def test_burst_retry_base_delay_is_configurable_end_to_end() -> None:
    """A burst base set via config actually drives the burst retry delay."""
    app_config = AppConfig(
        sandbox=SandboxConfig(use="test"),
        llm_call=LlmCallConfig(burst_retry_base_delay_ms=100, retry_cap_delay_ms=200),
    )
    middleware = LLMErrorHandlingMiddleware(app_config=app_config)
    exc = FakeError("rate increased too quickly", status_code=429, code="limit_burst_rate")
    delay = middleware._build_retry_delay_ms(100, exc, reason="burst_rate")
    assert 100 <= delay <= 200


# ---------- Process-wide limiter across call paths (review P1) ----------


def _run_on_isolated_loop(coro_factory: Any) -> concurrent.futures.Future:
    """Run ``coro_factory()`` on a freshly-created event loop in a worker thread.

    Mirrors how ``subagents/executor.py`` runs subagent calls on an isolated
    persistent loop separate from the lead agent's loop. Returns a
    ``concurrent.futures.Future`` holding the result/exception.
    """
    done: concurrent.futures.Future = concurrent.futures.Future()

    def runner() -> None:
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            done.set_result(loop.run_until_complete(coro_factory()))
        except Exception as exc:  # propagate to the awaiting test
            done.set_exception(exc)
        finally:
            loop.close()

    threading.Thread(target=runner, daemon=True).start()
    return done


@pytest.mark.anyio
async def test_limiter_is_process_wide_across_event_loops() -> None:
    """A lead-agent call (main loop) and a subagent call (isolated loop) share
    one process-wide cap - the limiter is NOT loop-bound (unlike
    asyncio.Semaphore). With cap=1, two concurrent calls on different loops must
    never both be in-flight. Regression for the per-loop cap the reviewer found.
    """
    middleware = _build_middleware(max_concurrent_llm_calls=1)
    gate = threading.Event()  # cross-loop-safe block
    in_flight = 0
    max_in_flight = 0
    lock = threading.Lock()

    async def handler(_request) -> AIMessage:
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.to_thread(gate.wait)
        finally:
            with lock:
                in_flight -= 1
        return AIMessage(content="ok")

    # Call A on the test (main) loop; call B on a separate event loop / thread.
    task_a = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(), handler))
    fut_b = _run_on_isolated_loop(lambda: middleware.awrap_model_call(SimpleNamespace(), handler))

    # Let both loops run; with cap=1 only one handler may be in-flight at a time
    # across BOTH loops.
    for _ in range(100):
        await asyncio.sleep(0)
        with lock:
            if max_in_flight >= 1:
                break
    with lock:
        assert max_in_flight == 1

    gate.set()
    result_a = await task_a
    assert result_a.content == "ok"
    result_b = await asyncio.wait_for(asyncio.wrap_future(fut_b), timeout=5)
    assert result_b.content == "ok"
    with lock:
        assert in_flight == 0  # both calls completed; no handler left in-flight


def test_limiter_caps_concurrent_sync_calls() -> None:
    """The sync graph path now acquires the limiter too (previously bypassed it
    entirely). With cap=1, two concurrent sync calls must never both be
    in-flight. Regression for the sync-wrapper bypass the reviewer found.
    """
    middleware = _build_middleware(max_concurrent_llm_calls=1)
    gate = threading.Event()
    in_flight = 0
    max_in_flight = 0
    lock = threading.Lock()

    def handler(_request) -> AIMessage:
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        gate.wait()
        with lock:
            in_flight -= 1
        return AIMessage(content="ok")

    results: list[AIMessage] = []

    def run_one() -> None:
        results.append(middleware.wrap_model_call(SimpleNamespace(), handler))

    t1 = threading.Thread(target=run_one)
    t2 = threading.Thread(target=run_one)
    t1.start()
    t2.start()
    # Wait until one handler is in-flight; the other blocks on the limiter.
    for _ in range(400):
        with lock:
            if max_in_flight >= 1:
                break
        time.sleep(0.005)
    with lock:
        assert max_in_flight == 1

    gate.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive() and not t2.is_alive()
    assert len(results) == 2


def test_cap_is_frozen_at_first_construction_and_unchanged_by_later_instances() -> None:
    """Startup-only cap: the first ``__init__`` resolves the cap and freezes it;
    later instances - whether they would raise it, lower it, or disable it - are
    no-ops (same limiter instance, cap unchanged, in-flight permits preserved).
    Replaces the prior generation-aware in-place update with a frozen-at-startup
    controller. There is no cap mutation at runtime, so the downscale race
    (review P1 Part A: a lowered cap handing excess permits to queued waiters,
    keeping ``in_flight`` pegged at the old cap) is structurally unreachable,
    and the construction-order / config-freshness race (Part B) has nothing to
    race on.
    """
    from deerflow.agents.middlewares.llm_error_handling_middleware import _get_process_limiter

    first_mw = _build_middleware(max_concurrent_llm_calls=1)
    limiter = _get_process_limiter()
    assert limiter is not None
    assert limiter.limit == 1

    # A holder takes the single permit so we can observe whether later instances
    # disturb in-flight state (they must not).
    gate = threading.Event()
    in_flight = 0
    max_in_flight = 0
    lock = threading.Lock()

    def handler(_request) -> AIMessage:
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        gate.wait()
        with lock:
            in_flight -= 1
        return AIMessage(content="ok")

    holder = threading.Thread(target=lambda: first_mw.wrap_model_call(SimpleNamespace(), handler))
    holder.start()
    try:
        for _ in range(400):
            with lock:
                if max_in_flight >= 1:
                    break
            time.sleep(0.005)
        with lock:
            assert max_in_flight == 1
        assert limiter.in_flight == 1  # holder holds the single permit

        # Later instances try to raise (3) and to disable (0): both ignored.
        _build_middleware(max_concurrent_llm_calls=3)
        assert _get_process_limiter() is limiter  # same instance, not recreated
        assert limiter.limit == 1  # frozen; raise attempt had no effect
        _build_middleware(max_concurrent_llm_calls=0)
        assert limiter.limit == 1  # frozen; disable attempt had no effect
        assert limiter.in_flight == 1  # holder's permit untouched
    finally:
        # Always release the holder so a failing assertion doesn't leak the thread.
        gate.set()
        holder.join(timeout=5)
    assert not holder.is_alive()
    assert limiter.in_flight == 0  # permit returned, not leaked


def test_first_constructed_cap_wins_over_later_config_snapshot() -> None:
    """Startup-only cap (review P1 Part B): the cap is frozen at the FIRST
    middleware construction, so a later instance holding an OLDER config
    snapshot (higher cap) cannot restore it - regardless of construction timing
    or config freshness. This is the startup-only replacement for the prior
    generation-aware guard: there is no "newer config wins" race because no
    instance can mutate the cap at all.

    Mirrors the reviewer's reverse-construction probe: the lower (newer) cap is
    constructed first, the higher (older/stale) cap second, and the older
    snapshot must NOT raise the live cap. Three overlapping calls through the
    older-cap instance are still bounded by the frozen cap of 1 - which also
    proves the Part A invariant (a sustained queue never admits callers above
    the frozen cap).
    """
    from deerflow.agents.middlewares.llm_error_handling_middleware import _get_process_limiter

    # "Newer" config (cap 1) constructed FIRST -> freezes the cap at 1.
    _build_middleware(max_concurrent_llm_calls=1)
    # "Older/stale" config (cap 3) constructed AFTER -> must not raise the cap.
    older_mw = _build_middleware(max_concurrent_llm_calls=3)
    limiter = _get_process_limiter()
    assert limiter is not None
    assert limiter.limit == 1  # frozen at first construction; older snapshot did not raise

    gate = threading.Event()
    in_flight = 0
    max_in_flight = 0
    lock = threading.Lock()

    def handler(_request) -> AIMessage:
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        gate.wait()
        with lock:
            in_flight -= 1
        return AIMessage(content="ok")

    # 3 overlapping calls through the OLDER-cap (cap 3) instance: the live cap is
    # frozen at 1, so only one may be in-flight - the older snapshot cannot
    # restore 3 AND callers cannot be admitted above the frozen cap.
    threads = [threading.Thread(target=lambda: older_mw.wrap_model_call(SimpleNamespace(), handler)) for _ in range(3)]
    for t in threads:
        t.start()
    try:
        for _ in range(400):
            with lock:
                if max_in_flight >= 1:
                    break
            time.sleep(0.005)
        # Give the queued calls a chance to (incorrectly) exceed the frozen cap.
        time.sleep(0.05)
        with lock:
            assert max_in_flight == 1  # never exceeded the frozen cap of 1
        assert limiter.limit == 1  # still 1; older snapshot did not restore 3
    finally:
        # Always release the holder threads so a failing assertion doesn't hang.
        gate.set()
        for t in threads:
            t.join(timeout=5)
    assert all(not t.is_alive() for t in threads)
    assert limiter.in_flight == 0


@pytest.mark.anyio
async def test_frozen_cap_binds_calls_across_isolated_loop() -> None:
    """Startup-only cap (cross-loop): the cap frozen at first construction binds
    async calls across the lead loop AND an isolated subagent loop - a later
    instance (higher cap) cannot raise it, so cross-loop in-flight calls never
    exceed the frozen cap. Replaces the prior generation-aware cross-loop test.
    """
    from deerflow.agents.middlewares.llm_error_handling_middleware import _get_process_limiter

    # First construction (cap 1) freezes the cap; a later cap=3 instance can't raise it.
    _build_middleware(max_concurrent_llm_calls=1)
    older_mw = _build_middleware(max_concurrent_llm_calls=3)
    limiter = _get_process_limiter()
    assert limiter is not None
    assert limiter.limit == 1  # frozen at 1; later cap=3 instance did not raise

    gate = threading.Event()
    counter_lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0

    async def handler(_request) -> AIMessage:
        nonlocal in_flight, max_in_flight
        with counter_lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.to_thread(gate.wait)
        finally:
            with counter_lock:
                in_flight -= 1
        return AIMessage(content="ok")

    # Lead-loop call + isolated-loop call, both on the cap-3 (older) instance:
    # the frozen cap is 1, so only one may be in-flight across BOTH loops.
    task_lead = asyncio.create_task(older_mw.awrap_model_call(SimpleNamespace(), handler))
    fut_iso = _run_on_isolated_loop(lambda: older_mw.awrap_model_call(SimpleNamespace(), handler))
    try:
        for _ in range(100):
            await asyncio.sleep(0)
            with counter_lock:
                if max_in_flight >= 1:
                    break
        await asyncio.sleep(0.05)  # let the second call queue on the limiter
        with counter_lock:
            assert max_in_flight == 1  # never exceeded the frozen cap across loops
        assert limiter.limit == 1  # still 1; later cap=3 instance did not raise
    finally:
        # Release the gate so parked handlers unblock and complete, then drain
        # both tasks. return_exceptions surfaces any late failure as a value
        # rather than masking the assertion above with a raise; gate.set()
        # guarantees both complete, so no timeout/empty-except is needed.
        gate.set()
        await asyncio.gather(task_lead, asyncio.wrap_future(fut_iso), return_exceptions=True)
    with counter_lock:
        assert in_flight == 0


@pytest.mark.anyio
async def test_limiter_cancellation_does_not_leak_capacity() -> None:
    """A caller cancelled while waiting on the limiter must not leak a permit:
    after it's cancelled and the in-flight call releases, a fresh call is still
    admitted to the same cap. Regression for the cancellation-capacity-leak
    concern the reviewer raised.
    """
    middleware = _build_middleware(max_concurrent_llm_calls=1)
    gate = threading.Event()
    a_started = asyncio.Event()

    async def handler_a(_request) -> AIMessage:
        a_started.set()
        await asyncio.to_thread(gate.wait)
        return AIMessage(content="a-ok")

    async def handler_b(_request) -> AIMessage:
        return AIMessage(content="b-ok")

    # A acquires the single permit and blocks.
    task_a = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(), handler_a))
    await asyncio.wait_for(a_started.wait(), timeout=10)

    # B queues on the limiter (no permit available).
    task_b = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(), handler_b))
    await asyncio.sleep(0.05)
    assert not task_b.done()  # B is waiting, not admitted

    # Cancel B while it waits on the limiter.
    task_b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(task_b)

    # Release A; its permit returns. B's cancellation must not have consumed it.
    gate.set()
    result_a = await task_a
    assert result_a.content == "a-ok"

    # A fresh call C must be admitted immediately - proving B's cancellation
    # didn't leak capacity (in_flight back to 0, not stuck at 1).
    task_c = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(), handler_b))
    result_c = await asyncio.wait_for(task_c, timeout=2)
    assert result_c.content == "b-ok"


@pytest.mark.anyio
async def test_limiter_cancellation_after_dequeue_hands_off_to_next_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #1 regression: cap=1, A holds the permit; B and C queue. A releases
    (reserving/granting B); B is cancelled in the post-dequeue / pre-reacquire
    handoff window; C must still complete WITHOUT another release - the reserved
    permit is handed off to C rather than stranded with capacity idle.

    ``test_limiter_cancellation_does_not_leak_capacity`` cancels B while it is
    still purely queued (before A releases); this test cancels B *after* it has
    been dequeued+granted but *before* it wakes, which is the window the prior
    limiter stranded the next waiter in.
    """
    from deerflow.agents.middlewares.llm_error_handling_middleware import _get_process_limiter

    middleware = _build_middleware(max_concurrent_llm_calls=1)
    a_started = asyncio.Event()
    gate = threading.Event()

    async def handler_a(_request) -> AIMessage:
        a_started.set()
        await asyncio.to_thread(gate.wait)
        return AIMessage(content="a-ok")

    async def handler_ok(_request) -> AIMessage:
        return AIMessage(content="ok")

    task_a = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(), handler_a))
    await asyncio.wait_for(a_started.wait(), timeout=10)

    # B and C queue on the limiter (no permit available).
    task_b = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(), handler_ok))
    task_c = asyncio.create_task(middleware.awrap_model_call(SimpleNamespace(), handler_ok))
    await asyncio.sleep(0.05)  # let B and C register as waiters
    assert not task_b.done() and not task_c.done()

    limiter = _get_process_limiter()
    assert limiter is not None

    # Patch the wake so the FIRST granted waiter (B) does NOT wake yet - this
    # is the post-dequeue / pre-reacquire handoff window. Later wakes (C, handed
    # off from B's cancellation) proceed via the real path. ``_wake_locked`` is
    # called under the limiter lock and must not block, so we only toggle which
    # branch runs; B's event is simply never set, leaving B parked until cancel.
    real_wake = type(limiter)._wake_locked
    state = {"first_done": False}

    def patched_wake(waiter: Any) -> bool:
        if not state["first_done"]:
            state["first_done"] = True
            return True  # pretend the loop is alive; do NOT set B's event
        return real_wake(limiter, waiter)

    monkeypatch.setattr(limiter, "_wake_locked", patched_wake)

    # Release A: reserves the permit for B (dequeues B, granted=True) but B does
    # not wake (patched). B sits in the handoff window.
    gate.set()
    result_a = await task_a
    assert result_a.content == "a-ok"
    await asyncio.sleep(0.02)  # let A's release grant B
    assert state["first_done"]  # B was dequeued+granted, never woken

    # Cancel B while it is granted-but-not-yet-awake. Its cancellation must hand
    # the reserved permit to C (the next waiter), waking C via the real path.
    task_b.cancel()
    # gather(return_exceptions=True) surfaces B's cancellation as a value so we
    # can assert on it directly, instead of a bare ``await task_b`` inside
    # pytest.raises (whose discarded result trips the "statement has no effect"
    # analyzer without adding any assertion strength here).
    b_outcomes = await asyncio.gather(task_b, return_exceptions=True)
    assert isinstance(b_outcomes[0], asyncio.CancelledError)

    # C completes WITHOUT another release - no stranded permit.
    result_c = await asyncio.wait_for(task_c, timeout=2)
    assert result_c.content == "ok"

    # No permit leaked: in_flight is back to 0 after C completes and releases.
    assert limiter.in_flight == 0


# ---------- Burst-rate first-retry jitter (review P1) ----------


def test_burst_first_retry_is_non_degenerate_with_default_config() -> None:
    """With shipped defaults (burst_base=5000, cap=8000, normal_base=1000), the
    first burst retry must be drawn from a NON-degenerate window [5000, 8000],
    not fixed at 5000ms. Regression for the deterministic-herd bug (prev was
    seeded from the 1000ms normal base, collapsing the window to a point).
    """
    middleware = _build_middleware()  # defaults
    exc = FakeError("rate increased too quickly", status_code=429, code="limit_burst_rate")
    # prev_delay_ms=None simulates the first retry (loops now init it to None).
    delays = {middleware._build_retry_delay_ms(None, exc, reason="burst_rate") for _ in range(20)}
    assert all(5000 <= d <= 8000 for d in delays)
    assert len(delays) > 1  # non-degenerate: more than one distinct value observed


def test_burst_first_retry_uses_jitter_not_fixed_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """Controlled RNG: forcing randint to an upper-window value yields that
    value (capped), proving the first burst retry is jittered rather than a
    constant 5000ms."""
    middleware = _build_middleware()  # defaults
    exc = FakeError("rate increased too quickly", status_code=429, code="limit_burst_rate")
    monkeypatch.setattr(
        "deerflow.agents.middlewares.llm_error_handling_middleware.random.randint",
        lambda lo, hi: 7000,
    )
    assert middleware._build_retry_delay_ms(None, exc, reason="burst_rate") == 7000


@pytest.mark.anyio
async def test_async_burst_first_retry_non_degenerate_default_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end on the real async wrapper with default burst config: the
    first (and only) burst retry lands at a jittered value, not fixed at 5s."""
    middleware = _build_middleware()  # defaults: burst_base=5000, cap=8000
    waits: list[float] = []

    async def fake_sleep(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        "deerflow.agents.middlewares.llm_error_handling_middleware.random.randint",
        lambda lo, hi: 7000,
    )

    async def handler(_request) -> AIMessage:
        raise FakeError("rate increased too quickly", status_code=429, code="limit_burst_rate")

    result = await middleware.awrap_model_call(SimpleNamespace(), handler)
    assert len(waits) == 1
    assert waits[0] == 7.0  # 7000ms, jittered - not the fixed 5.0s
    assert result.additional_kwargs.get("error_reason") == "burst_rate"


def test_concurrent_burst_failures_get_distinct_jittered_delays() -> None:
    """De-synchronization invariant: concurrent burst-rate failures get distinct
    retry delays, so a fleet that failed together does not realign on one tick.

    Uses a seeded real RNG (not a monkeypatch) so the window computation still
    runs - on the old code the window collapsed to ``randint(5000, 5000)`` and
    every delay was 5000ms (``len(set) == 1``); the jittered window yields many
    distinct values.
    """
    import random as _random

    middleware = _build_middleware()  # defaults
    exc = FakeError("rate increased too quickly", status_code=429, code="limit_burst_rate")
    saved_state = _random.getstate()
    _random.seed(42)
    try:
        delays = [middleware._build_retry_delay_ms(None, exc, reason="burst_rate") for _ in range(50)]
    finally:
        _random.setstate(saved_state)
    assert all(5000 <= d <= 8000 for d in delays)
    assert len(set(delays)) > 1  # de-synchronized, not a single 5000ms tick


class _FakeMonotonic:
    """A manually advanced monotonic clock for deterministic recovery timing."""

    def __init__(self, start: float = 1000.0) -> None:
        self._now = start

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


def _trip_circuit_open(middleware: LLMErrorHandlingMiddleware) -> None:
    """Drive the breaker to OPEN with a configurable recovery window."""
    middleware.circuit_failure_threshold = 1
    middleware.circuit_recovery_timeout_sec = 60
    middleware._record_failure()
    assert middleware._circuit_state == "open"
    assert middleware._check_circuit() is True  # fast-fail while open


def test_circuit_recovery_is_measured_on_the_injected_monotonic_clock() -> None:
    """The open->half_open transition tracks monotonic *elapsed* time.

    The breaker stores ``_circuit_open_until = clock() + recovery_timeout_sec``
    and fast-fails while ``clock() < _circuit_open_until``. Reading the recovery
    deadline from the injected monotonic clock means it recovers after exactly
    ``recovery_timeout_sec`` of elapsed time, independent of any wall-clock move.
    """
    clock = _FakeMonotonic()
    middleware = _build_middleware(retry_max_attempts=1)
    middleware._circuit_clock = clock
    _trip_circuit_open(middleware)

    # Just before the window elapses: still open.
    clock.advance(59.9)
    assert middleware._check_circuit() is True
    assert middleware._circuit_state == "open"

    # Once the monotonic window elapses: a single probe is admitted (half_open).
    clock.advance(0.1)
    assert middleware._check_circuit() is False
    assert middleware._circuit_state == "half_open"
    assert middleware._circuit_probe_in_flight is True


def test_circuit_recovery_survives_a_backward_wall_clock_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """A backward wall-clock step must not extend the fast-fail window.

    Regression for the breaker measuring recovery with wall-clock ``time.time()``:
    an NTP correction / VM resume / manual clock change that steps the wall clock
    backward while the circuit is open would hold ``now < _circuit_open_until``
    true far past ``recovery_timeout_sec``, shedding every LLM call until the wall
    clock caught back up. Monotonic timing is immune: the recovery window advances
    with real elapsed time regardless of what the wall clock does.
    """
    import deerflow.agents.middlewares.llm_error_handling_middleware as mod

    clock = _FakeMonotonic()
    middleware = _build_middleware(retry_max_attempts=1)
    middleware._circuit_clock = clock
    _trip_circuit_open(middleware)

    # Simulate a large backward wall-clock step (e.g. the host's clock is pulled
    # back by an hour) after the circuit opened. Monotonic elapsed time still
    # reaches the recovery window, so the breaker must probe on schedule.
    monkeypatch.setattr(mod.time, "time", lambda: 1_000_000.0 - 3600.0)
    clock.advance(60.0)

    assert middleware._check_circuit() is False
    assert middleware._circuit_state == "half_open"
    assert middleware._circuit_probe_in_flight is True


# ---------- Provider errors reported inside a 200 stream ----------
#
# A provider (or a gateway in front of one) that has already answered ``200``
# reports a later failure as an SSE ``error`` event. The openai SDK raises it as
# the base ``APIError``: ``body`` is the event's ``error`` object, ``code`` and
# ``type`` are copied from it, and there is no status code and no response.
# ``_in_stream_error`` builds exactly that object.

# What OmniRoute (an OpenAI-compatible gateway) sent after committing to ``200``
# with SSE keepalives: its combo's error, wrapping the target's own 504 frame.
_OMNIROUTE_COMBO_504 = (
    "openai-compatible-chat-conn:7b9b6797/glm-5.3: provider — data: "
    '{"error":{"message":"[504]: Request exceeded OmniRoute\'s local rate-limit execution expiration '
    "(legacy resilienceSettings.requestQueue.maxWaitMs=15000ms) for openai-compatible-chat-conn:7b9b6797/glm-5.3. "
    "Bottleneck applies this deadline only after dispatch; it does not bound queue wait and is not an "
    'upstream-generated timeout.","type":"server_error","code":"RATE_LIMIT_EXECUTION_TIMEOUT"}}'
)
_OMNIROUTE_TARGET_504 = (
    "[504]: Request exceeded OmniRoute's local rate-limit execution expiration "
    "(legacy resilienceSettings.requestQueue.maxWaitMs=15000ms) for openai-compatible-chat-conn:7b9b6797/glm-5.3. "
    "Bottleneck applies this deadline only after dispatch; it does not bound queue wait and is not an "
    "upstream-generated timeout."
)
_STREAM_REQUEST = httpx.Request("POST", "https://llm.invalid/v1/chat/completions")


def _in_stream_error(message: str, **error_fields: Any) -> openai.APIError:
    """Build the ``APIError`` the openai SDK raises for an SSE ``error`` event."""
    return openai.APIError(message, _STREAM_REQUEST, body={"message": message, **error_fields})


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(_in_stream_error(_OMNIROUTE_COMBO_504, type="server_error", code="gateway_timeout"), id="omniroute-combo"),
        pytest.param(_in_stream_error(_OMNIROUTE_TARGET_504, type="server_error", code="RATE_LIMIT_EXECUTION_TIMEOUT"), id="omniroute-target"),
    ],
)
def test_omniroute_in_stream_504_is_transient(exc: openai.APIError) -> None:
    assert _build_middleware()._classify_error(exc) == (True, "transient")


@pytest.mark.parametrize(
    "message",
    [
        pytest.param("[504]: upstream timed out", id="bracketed"),
        pytest.param("upstream answered HTTP 502", id="http"),
        pytest.param("upstream failed (HTTP 502)", id="http-in-parens"),
        pytest.param("HTTP/1.1 502 Bad Gateway", id="http-1.1"),
        pytest.param("HTTP/2 503 from upstream", id="http-2"),
        pytest.param("upstream status 503", id="status-space"),
        pytest.param("upstream status: 503", id="status-colon"),
        pytest.param("upstream status=503", id="status-equals"),
        pytest.param("upstream status code: 503", id="status-code"),
        pytest.param("upstream status_code=503", id="status_code"),
        pytest.param('upstream replied {"status": 503}', id="json-status"),
        pytest.param('upstream replied {"status":503}', id="json-status-without-space"),
        pytest.param('upstream replied {"statusCode": 503}', id="json-statusCode"),
        pytest.param("gateway [999] relayed HTTP 503", id="out-of-range-match-skipped"),
        pytest.param("error: [503] overloaded", id="bracketed-in-running-text"),
        pytest.param("openai-compatible-chat-conn:7b9b6797/glm-5.3: provider — [504]: upstream timed out (HTTP 504)", id="omniroute-combo-text"),
        pytest.param("upstream answered HTTP 200, then failed with [503]", id="status-200-skipped-for-later-match"),
    ],
)
def test_prose_status_is_diagnostic_only(message: str) -> None:
    assert _build_middleware()._classify_error(RuntimeError(message)) == (False, "generic")


@pytest.mark.parametrize(
    "error_fields",
    [
        pytest.param({"code": 503}, id="int-code"),
        pytest.param({"code": "503"}, id="str-code"),
        pytest.param({"code": " 503 "}, id="str-code-with-whitespace"),
        pytest.param({"code": 503, "status": "UNAVAILABLE"}, id="google-style"),
        pytest.param({"status": 502}, id="status"),
        pytest.param({"status_code": 502}, id="status_code"),
        pytest.param({"error": {"code": 503}}, id="nested-code"),
        pytest.param({"error": {"status": 502}}, id="nested-status"),
        pytest.param({"error": {"status_code": 502}}, id="nested-status_code"),
        pytest.param({"type": "server_error"}, id="server-error-type"),
        pytest.param({"type": "SERVER_ERROR"}, id="server-error-type-upper-case"),
        pytest.param({"error": {"type": "server_error"}}, id="nested-server-error-type"),
        pytest.param({"code": 200, "type": "server_error"}, id="code-200-skipped-for-server-error-type"),
        pytest.param({"code": 200, "status": 503}, id="code-200-skipped-for-status"),
        pytest.param({"code": 999, "status": 503}, id="code-999-skipped-for-status"),
    ],
)
def test_in_stream_error_takes_its_status_from_structured_fields(error_fields: dict[str, Any]) -> None:
    exc = _in_stream_error("Upstream request failed.", **error_fields)
    assert _build_middleware()._classify_error(exc) == (True, "transient")


def test_in_stream_non_error_status_does_not_hide_server_error_type() -> None:
    exc = _in_stream_error("stream aborted after HTTP 200", type="server_error")
    middleware = _build_middleware()
    assert middleware._classify_error(exc) == (True, "transient")
    assert middleware._max_attempts_for(exc, "transient") == 2


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(_in_stream_error("stream aborted after HTTP 200"), id="message-http-200"),
        pytest.param(_in_stream_error("Upstream request failed.", code=101), id="code-101"),
        pytest.param(_in_stream_error("upstream redirected: status 302"), id="message-status-302"),
    ],
)
def test_in_band_lookup_skips_non_error_statuses(exc: openai.APIError) -> None:
    assert _extract_in_band_status(exc) is None


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(RuntimeError("upstream rate-limit hit"), id="hyphenated-message"),
        pytest.param(_in_stream_error("Request exceeded the local execution expiration.", code="RATE_LIMIT_EXECUTION_TIMEOUT"), id="upper-snake-case-code"),
        pytest.param(RuntimeError("Codex API response.failed (rate_limit_exceeded): slow down"), id="codex-response-failed"),
        pytest.param(RuntimeError("rate-limit header malformed"), id="separator-busy-without-a-status"),
    ],
)
def test_unrecognized_codes_and_busy_prose_stay_generic(exc: Exception) -> None:
    assert _build_middleware()._classify_error(exc) == (False, "generic")


@pytest.mark.parametrize("code", ["rate_limit_exceeded", "rate_limit_error"])
def test_structured_openai_rate_limit_codes_are_retriable(code: str) -> None:
    exc = _in_stream_error("Upstream request failed.", code=code)

    assert _build_middleware()._classify_error(exc) == (True, "transient")


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(
            _in_stream_error("The response was filtered due to the prompt triggering content management policy.", type="invalid_request_error", code="content_filter"),
            id="content-filter",
        ),
        pytest.param(_in_stream_error("Upstream request failed.", code=400), id="code-400"),
        pytest.param(_in_stream_error("Upstream request failed.", code=400, type="server_error"), id="code-400-beats-server-error-type"),
        pytest.param(_in_stream_error("upstream failed [999]"), id="out-of-range-status"),
        pytest.param(_in_stream_error("Upstream request failed.", code=True), id="bool-code"),
        pytest.param(_in_stream_error("upstream failed: [5040]"), id="bracketed-four-digits"),
        pytest.param(_in_stream_error("upstream failed: [50]"), id="bracketed-two-digits"),
        pytest.param(_in_stream_error("upstream failed: HTTP502"), id="http-without-space"),
        pytest.param(_in_stream_error("upstream failed: https://host:5020"), id="url-port"),
        pytest.param(_in_stream_error("upstream failed: status ok"), id="status-word"),
        pytest.param(_in_stream_error("upstream failed: status 5030"), id="status-four-digits"),
        pytest.param(_in_stream_error("upstream failed: status\n503"), id="status-number-on-next-line"),
        pytest.param(_in_stream_error("upstream failed: status503"), id="status-without-separator"),
        pytest.param(_in_stream_error("upstream failed: statuscode503"), id="statuscode-without-separator"),
        pytest.param(_in_stream_error("upstream failed: status_code503"), id="status_code-without-separator"),
        # Prose, including Unicode digits, cannot supply an error status.
        pytest.param(_in_stream_error("upstream answered HTTP \u0665\u0660\u0663"), id="http-arabic-indic-digits"),
        pytest.param(_in_stream_error("upstream answered HTTP \uff15\uff10\uff13"), id="http-fullwidth-digits"),
        pytest.param(_in_stream_error("upstream failed: [\u0665\u0660\u0663]"), id="bracketed-arabic-indic-digits"),
        pytest.param(_in_stream_error("upstream status: \u0665\u0660\u0663"), id="status-arabic-indic-digits"),
        pytest.param(_in_stream_error("upstream failed: error 504"), id="number-without-keyword"),
        pytest.param(_in_stream_error("upstream said [503]", code=400), id="code-400-beats-message-503"),
        pytest.param(_in_stream_error("upstream returned HTTP 400 after [503]"), id="leftmost-message-status-decides"),
        pytest.param(_in_stream_error("invalid value at messages[502].content"), id="message-index"),
        pytest.param(_in_stream_error("invalid tool call at tools[0][503].function"), id="nested-index"),
        pytest.param(_in_stream_error("rate-limit header malformed", code=400), id="code-400-beats-separator-busy"),
        pytest.param(_in_stream_error("HTTP 400: rate-limit header malformed"), id="message-400-beats-separator-busy"),
        pytest.param(_in_stream_error("upstream failed", code="\u0665\u0660\u0663"), id="non-ascii-code"),
    ],
)
def test_in_stream_error_retry_requires_status_code_or_openai_apierror(exc: openai.APIError) -> None:
    middleware = _build_middleware()
    status = _extract_in_band_status(exc, include_type=False)
    has_status = status is not None
    has_error_code = isinstance(exc.code, str) and bool(exc.code.strip())

    if has_status or has_error_code:
        assert middleware._classify_error(exc) == (False, "generic")
    else:
        assert middleware._classify_error(exc) == (True, "transient")
        assert middleware._max_attempts_for(exc, "transient") == 2


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(openai.APIError("An error occurred during streaming", _STREAM_REQUEST, body="upstream exploded"), id="string-body"),
        pytest.param(openai.APIError("An error occurred during streaming", _STREAM_REQUEST, body=["upstream", "exploded"]), id="list-body"),
        pytest.param(openai.APIError("An error occurred during streaming", _STREAM_REQUEST, body=None), id="no-body"),
        pytest.param(_in_stream_error("Upstream request failed.", error="upstream timeout"), id="string-error-field"),
        pytest.param(_in_stream_error("Upstream request failed.", code={"value": 503}), id="dict-code"),
        pytest.param(_in_stream_error("Upstream request failed.", status=["503"]), id="list-status"),
    ],
)
def test_in_stream_error_without_usable_status_or_code_gets_one_retry(exc: openai.APIError) -> None:
    middleware = _build_middleware()

    assert middleware._classify_error(exc) == (True, "transient")
    assert middleware._max_attempts_for(exc, "transient") == 2


@pytest.mark.parametrize("exc_type", [openai.APIConnectionError, openai.APITimeoutError])
@pytest.mark.parametrize("max_attempts", [1, 3, 5])
def test_sync_openai_network_errors_exhaust_the_configured_budget(monkeypatch: pytest.MonkeyPatch, exc_type: type[openai.APIConnectionError], max_attempts: int) -> None:
    middleware = _build_middleware(retry_max_attempts=max_attempts)
    attempts = 0

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise exc_type(request=_STREAM_REQUEST)

    monkeypatch.setattr("time.sleep", lambda _delay: None)

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert attempts == max_attempts
    assert isinstance(result, AIMessage)
    assert result.additional_kwargs["deerflow_error_fallback"] is True
    assert result.additional_kwargs["error_type"] == exc_type.__name__
    assert result.additional_kwargs["error_reason"] == "transient"


@pytest.mark.parametrize("exc_type", [openai.APIConnectionError, openai.APITimeoutError])
@pytest.mark.parametrize("max_attempts", [3, 5])
def test_async_openai_network_errors_can_recover_on_the_last_configured_attempt(monkeypatch: pytest.MonkeyPatch, exc_type: type[openai.APIConnectionError], max_attempts: int) -> None:
    middleware = _build_middleware(retry_max_attempts=max_attempts)
    attempts = 0
    events: list[dict] = []

    async def fake_sleep(_delay: float) -> None:
        return None

    async def fake_emit_custom_event(payload, *, writer):
        writer(payload)

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        if attempts < max_attempts:
            raise exc_type(request=_STREAM_REQUEST)
        return AIMessage(content="recovered")

    monkeypatch.setattr("asyncio.sleep", fake_sleep)
    monkeypatch.setattr("langgraph.config.get_stream_writer", lambda: events.append)
    monkeypatch.setattr("deerflow.agents.middlewares.llm_error_handling_middleware.aemit_custom_event", fake_emit_custom_event)

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(), handler))

    assert isinstance(result, AIMessage)
    assert result.content == "recovered"
    assert attempts == max_attempts
    assert [(event["type"], event["reason"], event["max_attempts"]) for event in events] == [("llm_retry", "transient", max_attempts)] * (max_attempts - 1)


def test_in_stream_status_parsing_stays_fast_on_a_long_message() -> None:
    # Spaces before and after ``:``/``=`` must be separate runs in the status
    # regex; two adjacent ``[ \t]*`` would backtrack quadratically here.
    exc = RuntimeError("status" + " " * 50_000 + "x")
    started = time.perf_counter()
    assert _build_middleware()._classify_error(exc) == (False, "generic")
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        pytest.param(
            _in_stream_error("You exceeded your current quota, please check your plan and billing details.", type="server_error", code="insufficient_quota"),
            (False, "quota"),
            id="quota",
        ),
        pytest.param(_in_stream_error("Unauthorized", code=401), (False, "auth"), id="auth"),
        pytest.param(_in_stream_error("Upstream request failed.", code="limit_burst_rate"), (True, "burst_rate"), id="burst-rate"),
    ],
)
def test_in_stream_quota_auth_and_burst_rate_keep_precedence(exc: openai.APIError, expected: tuple[bool, str]) -> None:
    assert _build_middleware()._classify_error(exc) == expected


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(_in_stream_error("rate limit exceeded", code=400), id="in-band-400"),
        pytest.param(FakeError("rate limit exceeded", status_code=400), id="http-400"),
    ],
)
def test_busy_prose_cannot_override_explicit_4xx(exc: Exception) -> None:
    assert _build_middleware()._classify_error(exc) == (False, "generic")


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(FakeError("rate-limit exceeded", status_code=400), id="hyphenated-busy-text"),
        pytest.param(FakeError("upstream said [503]", status_code=400), id="bracketed-status"),
        pytest.param(FakeError("upstream said [503]", status_code=200), id="stream-status-200"),
    ],
)
def test_error_with_a_status_ignores_in_band_signals(exc: FakeError) -> None:
    assert _build_middleware()._classify_error(exc) == (False, "generic")


def test_async_in_stream_504_retries_with_the_full_budget_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    attempts = 0
    events: list[dict] = []

    async def fake_sleep(_delay: float) -> None:
        return None

    async def fake_emit_custom_event(payload, *, writer):
        writer(payload)

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise _in_stream_error(_OMNIROUTE_COMBO_504, type="server_error", code="gateway_timeout")
        return AIMessage(content="recovered")

    monkeypatch.setattr("asyncio.sleep", fake_sleep)
    monkeypatch.setattr("langgraph.config.get_stream_writer", lambda: events.append)
    monkeypatch.setattr("deerflow.agents.middlewares.llm_error_handling_middleware.aemit_custom_event", fake_emit_custom_event)

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(), handler))

    assert isinstance(result, AIMessage)
    assert result.content == "recovered"
    assert attempts == 3
    assert [(event["type"], event["reason"], event["max_attempts"]) for event in events] == [("llm_retry", "transient", 3)] * 2


def test_sync_in_stream_504_exhausts_the_full_budget_into_the_transient_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    attempts = 0

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise _in_stream_error(_OMNIROUTE_COMBO_504, type="server_error", code="gateway_timeout")

    monkeypatch.setattr("time.sleep", lambda _delay: None)

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert attempts == 3
    assert isinstance(result, AIMessage)
    assert "temporarily unavailable" in str(result.content)
    assert result.additional_kwargs["deerflow_error_fallback"] is True
    assert result.additional_kwargs["error_type"] == "APIError"
    assert result.additional_kwargs["error_reason"] == "transient"
    assert result.additional_kwargs["error_detail"] == _OMNIROUTE_COMBO_504


def test_exhausted_in_stream_5xx_failures_open_the_circuit_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.sleep", lambda _delay: None)
    middleware = _build_middleware(retry_max_attempts=2, retry_base_delay_ms=10, retry_cap_delay_ms=10, circuit_failure_threshold=2)
    calls = 0

    def handler(_request) -> AIMessage:
        nonlocal calls
        calls += 1
        raise _in_stream_error("Upstream request failed.", type="server_error")

    middleware.wrap_model_call(SimpleNamespace(), handler)
    assert middleware._circuit_failure_count == 1
    middleware.wrap_model_call(SimpleNamespace(), handler)
    assert middleware._circuit_state == "open"

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert calls == 4
    assert result.additional_kwargs["error_reason"] == "circuit_open"


@pytest.mark.anyio
async def test_in_stream_error_from_a_real_openai_stream_is_retried() -> None:
    """End to end: the first stream answers ``200`` and then carries the error event."""
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    requests: list[httpx.Request] = []

    def chunk(delta: dict[str, Any], finish_reason: str | None = None) -> dict[str, Any]:
        return {"id": "chatcmpl-retry", "object": "chat.completion.chunk", "created": 0, "model": "glm-5.3", "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            error = {"error": {"message": _OMNIROUTE_COMBO_504, "type": "server_error", "code": "gateway_timeout"}}
            body = f": keepalive\n\ndata: {json.dumps(error)}\n\n"
        else:
            body = "".join(f"data: {json.dumps(event)}\n\n" for event in (chunk({"role": "assistant", "content": "recovered"}), chunk({}, "stop"))) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = ChatOpenAI(model="glm-5.3", api_key="offline-test-key", base_url="https://llm.invalid/v1", streaming=True, max_retries=0, http_async_client=client)

        async def handler(_request) -> AIMessage:
            return await model.ainvoke([HumanMessage(content="hello")])

        result = await middleware.awrap_model_call(SimpleNamespace(), handler)

    assert len(requests) == 2
    assert isinstance(result, AIMessage)
    assert result.content == "recovered"
    assert "deerflow_error_fallback" not in result.additional_kwargs


@pytest.mark.anyio
async def test_in_stream_error_after_partial_output_is_retried_from_the_start() -> None:
    """An ``error`` event after content chunks retries the whole call.

    The result holds only the retried answer, but the tokens the first attempt
    already streamed reached the callbacks (which feed a live stream) and are
    not taken back. Mid-stream ``ReadError`` retries behave the same way; this
    pins that accepted outcome.
    """
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    requests: list[httpx.Request] = []
    streamed: list[str] = []

    class RecordTokens(AsyncCallbackHandler):
        async def on_llm_new_token(self, token: str, **kwargs: Any) -> None:
            streamed.append(token)

    def chunk(delta: dict[str, Any], finish_reason: str | None = None) -> dict[str, Any]:
        return {"id": "chatcmpl-retry", "object": "chat.completion.chunk", "created": 0, "model": "glm-5.3", "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            error = {"error": {"message": "[504]: upstream timed out", "type": "server_error", "code": "gateway_timeout"}}
            body = "".join(f"data: {json.dumps(event)}\n\n" for event in (chunk({"role": "assistant", "content": "partial answ"}), error))
        else:
            body = "".join(f"data: {json.dumps(event)}\n\n" for event in (chunk({"role": "assistant", "content": "recovered"}), chunk({}, "stop"))) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = ChatOpenAI(model="glm-5.3", api_key="offline-test-key", base_url="https://llm.invalid/v1", streaming=True, max_retries=0, http_async_client=client)

        async def handler(_request) -> AIMessage:
            return await model.ainvoke([HumanMessage(content="hello")], config={"callbacks": [RecordTokens()]})

        result = await middleware.awrap_model_call(SimpleNamespace(), handler)

    assert len(requests) == 2
    assert isinstance(result, AIMessage)
    assert result.content == "recovered"
    assert "deerflow_error_fallback" not in result.additional_kwargs
    assert "".join(streamed) == "partial answrecovered"


def _anthropic_sse(*events: dict[str, Any]) -> str:
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)


_ANTHROPIC_MESSAGE_START = {
    "type": "message_start",
    "message": {"id": "msg_1", "type": "message", "role": "assistant", "content": [], "model": "claude-test", "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}},
}


def _anthropic_stream_error(error_type: str) -> anthropic.APIStatusError:
    """Anthropic answers ``200`` and then sends ``event: error``; the SDK keeps ``status_code == 200``."""
    body = _anthropic_sse(_ANTHROPIC_MESSAGE_START, {"type": "error", "error": {"type": error_type, "message": "upstream failed"}})
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body))
    client = anthropic.Anthropic(api_key="offline-test-key", base_url="https://anthropic.invalid", http_client=httpx.Client(transport=transport), max_retries=0)
    with pytest.raises(anthropic.APIStatusError) as raised:
        for _event in client.messages.create(model="claude-test", max_tokens=8, messages=[{"role": "user", "content": "hello"}], stream=True):
            pass

    assert raised.value.status_code == 200
    return raised.value


@pytest.mark.parametrize(
    ("error_type", "expected"),
    [
        pytest.param("overloaded_error", (True, "transient"), id="overloaded"),
        pytest.param("api_error", (True, "transient"), id="api-error"),
        pytest.param("rate_limit_error", (True, "transient"), id="rate-limit"),
        pytest.param("authentication_error", (False, "auth"), id="authentication"),
        pytest.param("invalid_request_error", (False, "generic"), id="invalid-request-stays-generic"),
    ],
)
def test_anthropic_in_stream_error_is_classified_by_its_error_type(error_type: str, expected: tuple[bool, str]) -> None:
    assert _build_middleware()._classify_error(_anthropic_stream_error(error_type)) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error_type", "is_outage"),
    [
        pytest.param("overloaded_error", True, id="overload-is-an-outage"),
        pytest.param("rate_limit_error", False, id="rate-limit-is-not"),
    ],
)
async def test_exhausted_anthropic_in_stream_error_feeds_the_outage_streak(error_type: str, is_outage: bool) -> None:
    middleware = _build_middleware(retry_max_attempts=2, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    exc = _anthropic_stream_error(error_type)

    async def handler(_request) -> AIMessage:
        raise exc

    result = await middleware.awrap_model_call(SimpleNamespace(), handler)

    # The subagent batch outage streak reads these fields. 200 is the status
    # the stream opened with, not the status of the failure, so only the error
    # code tells a rate limit from an outage.
    assert result.additional_kwargs["error_reason"] == "transient"
    assert result.additional_kwargs["error_code"] == error_type
    assert "error_status_code" not in result.additional_kwargs
    assert _has_provider_unavailable_fallback(SimpleNamespace(ai_messages=[{"type": "ai", "additional_kwargs": result.additional_kwargs}])) is is_outage


@pytest.mark.anyio
async def test_anthropic_overloaded_stream_from_a_real_chat_model_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=1, retry_cap_delay_ms=1)
    requests: list[httpx.Request] = []
    recovered = (
        _ANTHROPIC_MESSAGE_START,
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "recovered"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 2}},
        {"type": "message_stop"},
    )

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        events = (_ANTHROPIC_MESSAGE_START, {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}) if len(requests) == 1 else recovered
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=_anthropic_sse(*events))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(anthropic_chat_models, "_get_default_async_httpx_client", lambda **_kwargs: client)
        model = ChatAnthropic(model="claude-test", api_key="offline-test-key", base_url="https://anthropic.invalid", streaming=True, max_retries=0)

        async def handler(_request) -> AIMessage:
            return await model.ainvoke([HumanMessage(content="hello")])

        result = await middleware.awrap_model_call(SimpleNamespace(), handler)

    assert len(requests) == 2
    assert isinstance(result, AIMessage)
    assert result.content == "recovered"
    assert "deerflow_error_fallback" not in result.additional_kwargs


def test_classify_error_context_length_400_is_context_overflow() -> None:
    middleware = _build_middleware()
    exc = FakeError(
        "Error code: 400 - This model's maximum context length is 32768 tokens. However, your messages resulted in 34812 tokens.",
        status_code=400,
        code="context_length_exceeded",
        body={"code": "context_length_exceeded"},
    )
    assert middleware._classify_error(exc) == (False, "context_overflow")


def test_classify_error_anthropic_request_too_large_is_context_overflow() -> None:
    # Anthropic nests the cause under the {"type": "error"} envelope; the nested
    # type is the code that the overflow list names.
    body = {"type": "error", "error": {"type": "request_too_large", "message": "Request exceeds the maximum allowed number of bytes."}}
    transport = httpx.MockTransport(lambda _request: httpx.Response(413, json=body))
    client = anthropic.Anthropic(api_key="offline-test-key", base_url="https://anthropic.invalid", http_client=httpx.Client(transport=transport), max_retries=0)
    with pytest.raises(anthropic.APIStatusError) as raised:
        client.messages.create(model="claude-test", max_tokens=8, messages=[{"role": "user", "content": "hello"}])

    assert _build_middleware()._classify_error(raised.value) == (False, "context_overflow")


def test_classify_error_unrelated_400_stays_generic() -> None:
    middleware = _build_middleware()
    exc = FakeError("invalid value for temperature", status_code=400)
    assert middleware._classify_error(exc) == (False, "generic")


def test_async_context_overflow_trims_the_request_once_and_retries() -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    middleware.primary_model_name = "primary"
    messages = [
        SystemMessage(content="sys"),
        *[HumanMessage(content="old-" + "x" * 400) for _ in range(6)],
        AIMessage(
            content="retained reply",
            response_metadata={"id": "resp_previous"},
            additional_kwargs={"deerflow_response_model": "primary"},
        ),
        HumanMessage(content="latest question"),
    ]
    seen: list[list[Any]] = []
    attempts = 0

    async def handler(request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        seen.append(list(request.messages))
        if attempts == 1:
            raise FakeError(
                "Error code: 400 - This model's maximum context length is 500 tokens. However, your messages resulted in 900 tokens.",
                status_code=400,
                code="context_length_exceeded",
            )
        return AIMessage(content="recovered")

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(messages=messages), handler))

    assert isinstance(result, AIMessage)
    assert result.content == "recovered"
    assert attempts == 2
    assert len(seen[1]) < len(seen[0])
    assert seen[1][0].content == "sys"
    assert seen[1][-2].content == "retained reply"
    assert seen[1][-1].content == "latest question"

    model = ChatOpenAI(model="gpt-4.1", api_key="test-key", use_responses_api=True, use_previous_response_id=True)
    assert model._get_request_payload(seen[0])["previous_response_id"] == "resp_previous"
    assert "previous_response_id" not in model._get_request_payload(seen[1])


def test_overflow_retry_counts_the_static_system_prompt() -> None:
    # The provider's limit covers the system prompt, so the retry has to reserve
    # its tokens before trimming history; otherwise the retried request stays
    # over the same limit.
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    messages = [HumanMessage(content="old-" + "x" * 300) for _ in range(8)]
    system_message = SystemMessage(content="sys " + "s" * 900)
    seen: list[list[Any]] = []
    attempts = 0

    async def handler(request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        seen.append(list(request.messages))
        if attempts == 1:
            raise FakeError(
                "Error code: 400 - This model's maximum context length is 600 tokens. However, your messages resulted in 900 tokens.",
                status_code=400,
                code="context_length_exceeded",
            )
        return AIMessage(content="recovered")

    request = SimpleNamespace(messages=messages, system_message=system_message)
    result = asyncio.run(middleware.awrap_model_call(request, handler))

    assert isinstance(result, AIMessage)
    assert result.content == "recovered"
    system_tokens = count_tokens_approximately([system_message])
    delivered = count_tokens_approximately(seen[1]) + system_tokens
    assert delivered <= 540


def test_overflow_trim_retry_runs_with_retry_max_attempts_one() -> None:
    # The trim sends a different, smaller payload, so it stays available even
    # when the operator disabled transient retries ("1 = no retry").
    middleware = _build_middleware(retry_max_attempts=1, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    messages = [HumanMessage(content="old-" + "x" * 400) for _ in range(6)]
    messages.append(HumanMessage(content="latest question"))
    attempts = 0

    async def handler(request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FakeError(
                "Error code: 400 - This model's maximum context length is 500 tokens. However, your messages resulted in 900 tokens.",
                status_code=400,
                code="context_length_exceeded",
            )
        return AIMessage(content="recovered")

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(messages=messages), handler))

    assert isinstance(result, AIMessage)
    assert result.content == "recovered"
    assert attempts == 2


def test_persistent_overflow_trims_once_then_returns_fallback() -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    messages = [HumanMessage(content="old-" + "x" * 400) for _ in range(6)]
    messages.append(HumanMessage(content="latest question"))
    attempts = 0

    async def handler(request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise FakeError(
            "Error code: 400 - This model's maximum context length is 500 tokens. However, your messages resulted in 900 tokens.",
            status_code=400,
            code="context_length_exceeded",
        )

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(messages=messages), handler))

    assert attempts == 2
    assert result.additional_kwargs["deerflow_error_fallback"] is True


def test_untrimmable_overflow_surfaces_without_a_retry() -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    messages = [HumanMessage(content="one giant turn " + "x" * 4000)]
    attempts = 0

    async def handler(request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise FakeError(
            "Error code: 400 - This model's maximum context length is 20 tokens. However, your messages resulted in 1000 tokens.",
            status_code=400,
            code="context_length_exceeded",
        )

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(messages=messages), handler))

    assert attempts == 1
    assert result.additional_kwargs["deerflow_error_fallback"] is True


def test_overflow_retry_reserves_the_declared_output_cap() -> None:
    # A model that declares a large output cap needs that room inside the
    # provider limit, not just the fixed 10% margin.
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    messages = [HumanMessage(content="old-" + "x" * 600) for _ in range(6)]
    messages.append(HumanMessage(content="latest question"))
    seen: list[list[Any]] = []
    attempts = 0

    async def handler(request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        seen.append(list(request.messages))
        if attempts == 1:
            raise FakeError(
                "Error code: 400 - This model's maximum context length is 1000 tokens. However, your messages resulted in 1200 tokens.",
                status_code=400,
                code="context_length_exceeded",
            )
        return AIMessage(content="recovered")

    request = SimpleNamespace(messages=messages, model_settings={"max_tokens": 400})
    result = asyncio.run(middleware.awrap_model_call(request, handler))

    assert result.content == "recovered"
    assert count_tokens_approximately(seen[1]) <= 600


@pytest.mark.parametrize(
    ("settings", "model", "expected"),
    [
        ({"max_tokens": True, "max_output_tokens": 300}, SimpleNamespace(), 300),
        ({"max_output_tokens": True}, SimpleNamespace(max_tokens=400), 400),
        ({}, SimpleNamespace(max_tokens=True, profile={"max_output_tokens": 500}), 500),
        ({}, SimpleNamespace(profile={"max_output_tokens": True}), None),
    ],
)
def test_declared_output_cap_skips_booleans(settings: dict[str, Any], model: SimpleNamespace, expected: int | None) -> None:
    request = SimpleNamespace(model_settings=settings, model=model)
    assert LLMErrorHandlingMiddleware._declared_output_cap(request) == expected


def _overflow_once(error: FakeError, seen: list[list[Any]]):
    attempts = 0

    async def handler(request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        seen.append(list(request.messages))
        if attempts == 1:
            raise error
        return AIMessage(content="recovered")

    return handler


def test_overflow_retry_reserves_the_model_max_tokens() -> None:
    # DeerFlow passes a model entry's max_tokens to the chat model constructor, so
    # the cap lives on the bound model, not in request.model_settings. Third-party
    # models carry no profile, so this is the only place the cap is declared.
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    messages = [HumanMessage(content="old-" + "x" * 600) for _ in range(6)]
    messages.append(HumanMessage(content="latest question"))
    seen: list[list[Any]] = []
    error = FakeError(
        "Error code: 400 - This model's maximum context length is 1000 tokens. Please reduce the length of the messages or completion.",
        status_code=400,
        code="context_length_exceeded",
    )

    request = SimpleNamespace(messages=messages, model=SimpleNamespace(max_tokens=400, profile=None))
    result = asyncio.run(middleware.awrap_model_call(request, _overflow_once(error, seen)))

    assert result.content == "recovered"
    assert count_tokens_approximately(seen[1]) <= 600


@pytest.mark.parametrize(
    "detail",
    [
        "This model's maximum context length is 2000 tokens. However, you requested 2700 tokens (2600 in the messages, 100 in the completion). Please reduce the length of the messages or completion.",
        # Newer vLLM wording (the error quoted in issue #3103).
        (
            "This model's maximum context length is 2000 tokens. However, you requested 100 output tokens and your prompt contains at least 2600 input tokens, "
            "for a total of at least 2700 tokens. Please reduce the length of the input prompt or the number of requested output tokens. (parameter=input_tokens, value=2600)"
        ),
    ],
)
def test_overflow_retry_scales_to_the_provider_token_count(detail: str) -> None:
    # Chinese is about one provider token per character but four characters per
    # estimated token, so the estimate of a rejected request can sit far under
    # the stated limit. The provider's own prompt count sets the scale; without
    # it the trim found nothing to remove and the thread stayed over the limit.
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    messages = [HumanMessage(content="固态电池量产进展" * 40) for _ in range(8)]
    messages.append(HumanMessage(content="最新的问题"))
    estimated = count_tokens_approximately(messages)
    seen: list[list[Any]] = []
    error = FakeError(f"Error code: 400 - {detail}", status_code=400, code="context_length_exceeded")
    assert estimated < 1800  # the estimate alone says the request fits

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(messages=messages), _overflow_once(error, seen)))

    assert result.content == "recovered"
    assert len(seen) == 2
    assert count_tokens_approximately(seen[1]) <= estimated * 1800 / 2600
    assert seen[1][-1].content == "最新的问题"


@pytest.mark.parametrize(
    "detail",
    [
        pytest.param("Please reduce the length of the messages.", id="limit-only"),
        pytest.param("However, your messages resulted in 1500 tokens.", id="prompt-without-cap"),
        pytest.param("However, you requested 100 output tokens and your prompt contains at least 1200 input tokens.", id="vllm-lower-bound"),
        pytest.param("However, your messages resulted in 1800 tokens.", id="scaled-target-equals-current"),
    ],
)
def test_overflow_retry_still_shrinks_when_the_estimate_contradicts_the_limit(detail: str) -> None:
    # An incomplete count can make the rejected prompt appear to fit even
    # after scaling. The retry must still send a smaller request.
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    messages = [HumanMessage(content="固态电池量产进展" * 40) for _ in range(8)]
    messages.append(HumanMessage(content="最新的问题"))
    estimated = count_tokens_approximately(messages)
    seen: list[list[Any]] = []
    error = FakeError(
        f"Error code: 400 - This model's maximum context length is 2000 tokens. {detail}",
        status_code=400,
        code="context_length_exceeded",
    )

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(messages=messages), _overflow_once(error, seen)))

    assert result.content == "recovered"
    assert len(seen) == 2
    assert count_tokens_approximately(seen[1]) <= estimated * 0.6
    assert seen[1][-1] == messages[-1]


# --- Model fallback chain ---------------------------------------------------


class _FallbackModel:
    def __init__(self, name: str) -> None:
        self.model_name = name


class _FallbackRequest:
    """Minimal ModelRequest stand-in that supports the one method used here."""

    def __init__(self, **values: Any) -> None:
        values.setdefault("tools", [])
        values.setdefault("response_format", None)
        self.__dict__.update(values)

    def override(self, **overrides: Any) -> _FallbackRequest:
        values = dict(self.__dict__)
        values.update(overrides)
        return _FallbackRequest(**values)


def _fallback_middleware(*names: str) -> LLMErrorHandlingMiddleware:
    from deerflow.models.fallbacks import ModelFallback

    middleware = _build_middleware(retry_max_attempts=1)
    middleware.primary_model_name = "primary"
    middleware.fallback_models = tuple(ModelFallback(name, _FallbackModel(name)) for name in names)
    return middleware


def test_async_transient_failure_switches_to_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _fallback_middleware("backup")
    seen: list[str] = []
    events: list[dict] = []

    async def handler(request: _FallbackRequest) -> AIMessage:
        name = request.model.model_name
        seen.append(name)
        if name == "primary":
            raise FakeError("provider unavailable", status_code=503)
        return AIMessage(content="ok")

    async def fake_emit(payload: dict, *, writer: Any) -> None:
        events.append(payload)

    monkeypatch.setattr("langgraph.config.get_stream_writer", lambda: lambda _payload: None)
    monkeypatch.setattr("deerflow.agents.middlewares.llm_error_handling_middleware.aemit_custom_event", fake_emit)

    result = asyncio.run(middleware.awrap_model_call(_FallbackRequest(model=_FallbackModel("primary")), handler))

    assert isinstance(result, AIMessage)
    assert result.content == "ok"
    assert seen == ["primary", "backup"]
    assert [event["type"] for event in events] == ["llm_model_fallback"]
    assert events[0]["from_model"] == "primary"
    assert events[0]["to_model"] == "backup"
    assert events[0]["reason"] == "transient"


def test_sync_open_circuit_uses_fallback_without_calling_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _fallback_middleware("backup")
    middleware._circuit_state = "open"
    middleware._circuit_open_until = middleware._circuit_clock() + 60
    seen: list[str] = []
    events: list[dict] = []

    def handler(request: _FallbackRequest) -> AIMessage:
        seen.append(request.model.model_name)
        return AIMessage(content="ok")

    def fake_emit(payload: dict, *, writer: Any) -> None:
        events.append(payload)

    monkeypatch.setattr("langgraph.config.get_stream_writer", lambda: lambda _payload: None)
    monkeypatch.setattr("deerflow.agents.middlewares.llm_error_handling_middleware.emit_custom_event", fake_emit)

    result = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary")), handler)

    assert result.content == "ok"
    assert seen == ["backup"]
    assert events == [
        {
            "type": "llm_model_fallback",
            "from_model": "primary",
            "to_model": "backup",
            "reason": "circuit_open",
            "message": "Model 'primary' is unavailable (circuit_open); continuing with fallback model 'backup'.",
        }
    ]


def test_open_circuit_without_fallback_keeps_the_existing_error() -> None:
    middleware = _build_middleware(retry_max_attempts=1)
    middleware._circuit_state = "open"
    middleware._circuit_open_until = middleware._circuit_clock() + 60

    result = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary")), lambda _request: AIMessage("unreachable"))

    assert result.additional_kwargs["error_type"] == "CircuitBreakerOpen"


def test_deterministic_failure_does_not_switch_models() -> None:
    middleware = _fallback_middleware("backup")
    seen: list[str] = []

    def handler(request: _FallbackRequest) -> AIMessage:
        seen.append(request.model.model_name)
        raise FakeError("bad request body", status_code=400)

    result = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary")), handler)

    assert seen == ["primary"]
    assert result.additional_kwargs["deerflow_error_fallback"] is True


def test_fallback_chain_advances_and_stays_sticky() -> None:
    middleware = _fallback_middleware("backup-a", "backup-b")
    seen: list[str] = []

    def first_handler(request: _FallbackRequest) -> AIMessage:
        name = request.model.model_name
        seen.append(name)
        if name in {"primary", "backup-a"}:
            raise FakeError("provider unavailable", status_code=503)
        return AIMessage(content="ok")

    first = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary")), first_handler)

    assert first.content == "ok"
    assert seen == ["primary", "backup-a", "backup-b"]

    # The run stays on the fallback even though the primary would work again;
    # the switch is per run, not per call.
    second_seen: list[str] = []

    def second_handler(request: _FallbackRequest) -> AIMessage:
        second_seen.append(request.model.model_name)
        return AIMessage(content="still ok")

    second = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary")), second_handler)

    assert second.content == "still ok"
    assert second_seen == ["backup-b"]


def test_fallback_state_is_scoped_to_the_run_context() -> None:
    middleware = _fallback_middleware("backup")

    def fail_primary(request: _FallbackRequest) -> AIMessage:
        if request.model.model_name == "primary":
            raise FakeError("provider unavailable", status_code=503)
        return AIMessage(content="ok")

    # One compiled graph may serve several runs; progress must follow the run
    # context, not the middleware instance.
    first = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=SimpleNamespace(context={})), fail_primary)
    assert first.content == "ok"

    seen: list[str] = []

    def observe(request: _FallbackRequest) -> AIMessage:
        seen.append(request.model.model_name)
        return AIMessage(content="fresh run")

    second = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=SimpleNamespace(context={})), observe)

    assert second.content == "fresh run"
    assert seen == ["primary"]


def test_breaker_guards_the_active_fallback() -> None:
    middleware = _fallback_middleware("backup")
    middleware.circuit_failure_threshold = 1
    middleware.circuit_recovery_timeout_sec = 60
    runtime = SimpleNamespace(context={})
    seen: list[str] = []

    def outage(request: _FallbackRequest) -> AIMessage:
        seen.append(request.model.model_name)
        raise FakeError("provider unavailable", status_code=503)

    first = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime), outage)

    assert seen == ["primary", "backup"]
    assert first.additional_kwargs["deerflow_error_fallback"] is True
    # Each model has its own breaker: the primary's failure opened its breaker,
    # then the fallback's own failure opened the fallback's breaker.
    assert middleware._circuit_breakers["primary"].state == "open"
    assert middleware._circuit_breakers["backup"].state == "open"

    def unreachable(request: _FallbackRequest) -> AIMessage:
        seen.append("called")
        return AIMessage(content="unreachable")

    second = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime), unreachable)

    assert second.additional_kwargs["error_type"] == "CircuitBreakerOpen"
    assert seen == ["primary", "backup"]


def test_circuit_breaker_state_is_keyed_by_active_model() -> None:
    middleware = _fallback_middleware("backup")
    middleware.circuit_failure_threshold = 1
    middleware.circuit_recovery_timeout_sec = 60
    now = 100.0
    middleware._circuit_clock = lambda: now
    runtime_a = SimpleNamespace(context={})
    runtime_b = SimpleNamespace(context={})

    def primary_down_backup_ok(request: _FallbackRequest) -> AIMessage:
        if request.model.model_name == "primary":
            raise FakeError("provider unavailable", status_code=503)
        return AIMessage(content="ok")

    # Run A fails over to the backup; the primary's breaker opens.
    first = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime_a), primary_down_backup_ok)
    assert first.content == "ok"

    # After the recovery window the primary is healthy again; run B probes and
    # closes the primary's breaker.
    now += 61.0
    seen_b: list[str] = []

    def primary_ok(request: _FallbackRequest) -> AIMessage:
        seen_b.append(request.model.model_name)
        return AIMessage(content="primary ok")

    second = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime_b), primary_ok)
    assert second.content == "primary ok"
    assert seen_b == ["primary"]

    # Run A is still sticky on the backup; the backup now trips its own breaker.
    def backup_down(request: _FallbackRequest) -> AIMessage:
        raise FakeError("provider unavailable", status_code=503)

    middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime_a), backup_down)
    assert middleware._circuit_breakers["backup"].state == "open"

    # The backup's open circuit must not make run B skip its healthy primary.
    seen_b.clear()
    third = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime_b), primary_ok)
    assert third.content == "primary ok"
    assert seen_b == ["primary"]


def test_fallback_switch_keeps_primary_breaker_history() -> None:
    middleware = _fallback_middleware("backup")
    middleware.circuit_failure_threshold = 2
    middleware.circuit_recovery_timeout_sec = 60

    def primary_or_backup(request: _FallbackRequest) -> AIMessage:
        if request.model.model_name == "primary":
            raise FakeError("provider unavailable", status_code=503)
        return AIMessage(content="ok")

    first = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=SimpleNamespace(context={})), primary_or_backup)
    assert first.content == "ok"
    assert middleware._circuit_breakers["primary"].failure_count == 1
    assert middleware._circuit_breakers["primary"].state == "closed"

    # A switch does not clear the primary's failure history: the next primary
    # failure reaches the threshold and opens its breaker.
    second = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=SimpleNamespace(context={})), primary_or_backup)
    assert second.content == "ok"
    assert middleware._circuit_breakers["primary"].failure_count == 2
    assert middleware._circuit_breakers["primary"].state == "open"


def test_open_circuit_skips_a_fallback_whose_breaker_is_open() -> None:
    from deerflow.agents.middlewares.llm_error_handling_middleware import _CircuitBreakerState

    middleware = _fallback_middleware("backup-a", "backup-b")
    middleware._circuit_breakers["backup-a"] = _CircuitBreakerState(state="open", open_until=middleware._circuit_clock() + 60)
    middleware._circuit_state = "open"
    middleware._circuit_open_until = middleware._circuit_clock() + 60
    seen: list[str] = []

    def handler(request: _FallbackRequest) -> AIMessage:
        seen.append(request.model.model_name)
        return AIMessage(content="ok")

    result = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary")), handler)

    assert result.content == "ok"
    assert seen == ["backup-b"]


def test_async_cancel_during_circuit_open_fallback_event_releases_half_open_probe() -> None:
    from deerflow.agents.middlewares.llm_error_handling_middleware import _CircuitBreakerState

    middleware = _fallback_middleware("backup")
    middleware.circuit_failure_threshold = 1
    middleware.circuit_recovery_timeout_sec = 60
    now = 100.0
    middleware._circuit_clock = lambda: now
    middleware._circuit_breakers["primary"] = _CircuitBreakerState(state="open", failure_count=1, open_until=now + 60)
    middleware._circuit_breakers["backup"] = _CircuitBreakerState(state="open", failure_count=1, open_until=now - 1)

    async def cancel_on_emit(*_args: Any, **_kwargs: Any) -> None:
        raise asyncio.CancelledError

    async def ok_handler(request: _FallbackRequest) -> AIMessage:
        return AIMessage(content=f"ok from {request.model.model_name}")

    middleware._aemit_fallback_event = cancel_on_emit  # type: ignore[method-assign]

    async def run() -> AIMessage:
        with pytest.raises(asyncio.CancelledError):
            await middleware.awrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=SimpleNamespace(context={})), ok_handler)
        assert middleware._circuit_breakers["backup"].state == "half_open"
        assert middleware._circuit_breakers["backup"].probe_in_flight is False

        async def noop_emit(*_args: Any, **_kwargs: Any) -> None:
            pass

        middleware._aemit_fallback_event = noop_emit  # type: ignore[method-assign]
        return await middleware.awrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=SimpleNamespace(context={})), ok_handler)

    result = asyncio.run(run())

    assert result.content == "ok from backup"
    assert middleware._circuit_breakers["backup"].state == "closed"


@pytest.mark.parametrize("use_async", [False, True])
def test_open_fallback_does_not_poison_active_model_on_later_calls(use_async: bool) -> None:
    from deerflow.agents.middlewares.llm_error_handling_middleware import _CircuitBreakerState

    middleware = _fallback_middleware("backup")
    middleware.circuit_failure_threshold = 3
    middleware.circuit_recovery_timeout_sec = 60
    middleware._circuit_breakers["backup"] = _CircuitBreakerState(
        state="open",
        failure_count=3,
        open_until=middleware._circuit_clock() + 60,
    )
    runtime = SimpleNamespace(context={})
    seen: list[str] = []

    def handler(request: _FallbackRequest) -> AIMessage:
        seen.append(request.model.model_name)
        if len(seen) == 1:
            raise FakeError("provider unavailable", status_code=503)
        return AIMessage(content="primary ok")

    async def ahandler(request: _FallbackRequest) -> AIMessage:
        return handler(request)

    if use_async:

        async def run() -> tuple[Any, Any]:
            first = await middleware.awrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime), ahandler)
            second = await middleware.awrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime), ahandler)
            return first, second

        first, second = asyncio.run(run())
    else:
        first = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime), handler)
        second = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime), handler)

    assert first.additional_kwargs["deerflow_error_fallback"] is True
    assert middleware._circuit_breakers["primary"].state == "closed"
    assert second.content == "primary ok"
    assert seen == ["primary", "primary"]


def test_open_fallback_can_still_be_probed_after_recovery_in_same_run() -> None:
    from deerflow.agents.middlewares.llm_error_handling_middleware import _CircuitBreakerState

    middleware = _fallback_middleware("backup")
    now = 100.0
    middleware._circuit_clock = lambda: now
    middleware._circuit_breakers["primary"] = _CircuitBreakerState(state="open", failure_count=1, open_until=now + 120)
    middleware._circuit_breakers["backup"] = _CircuitBreakerState(state="open", failure_count=1, open_until=now + 10)
    runtime = SimpleNamespace(context={})
    seen: list[str] = []

    def handler(request: _FallbackRequest) -> AIMessage:
        seen.append(request.model.model_name)
        return AIMessage(content="ok")

    with patch.object(middleware, "_prepare_fallback_request", wraps=middleware._prepare_fallback_request) as prepare:
        first = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime), handler)
        assert first.additional_kwargs["error_type"] == "CircuitBreakerOpen"
        prepare.assert_not_called()

        now = 115.0
        second = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime), handler)
        assert second.content == "ok"
        assert prepare.call_count == 1
        assert seen == ["backup"]
        assert middleware._circuit_breakers["backup"].state == "closed"


@pytest.mark.parametrize("use_async", [False, True])
def test_earlier_fallback_recovered_mid_call_is_selected_before_later_fallback(use_async: bool) -> None:
    from deerflow.agents.middlewares.llm_error_handling_middleware import _CircuitBreakerState

    middleware = _fallback_middleware("backup-a", "backup-b", "backup-c")
    now = 100.0
    middleware._circuit_clock = lambda: now
    middleware._circuit_breakers["primary"] = _CircuitBreakerState(state="open", failure_count=1, open_until=now + 120)
    middleware._circuit_breakers["backup-a"] = _CircuitBreakerState(state="open", failure_count=1, open_until=now + 10)
    runtime = SimpleNamespace(context={})
    seen: list[str] = []

    def handler(request: _FallbackRequest) -> AIMessage:
        nonlocal now
        name = request.model.model_name
        seen.append(name)
        if name == "backup-b":
            now = 115.0
            raise FakeError("provider unavailable", status_code=503)
        return AIMessage(content=f"ok from {name}")

    async def ahandler(request: _FallbackRequest) -> AIMessage:
        return handler(request)

    if use_async:

        async def run() -> tuple[Any, Any, list[str]]:
            first = await middleware.awrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime), ahandler)
            first_seen = list(seen)
            second = await middleware.awrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime), ahandler)
            return first, second, first_seen

        first, second, first_seen = asyncio.run(run())
    else:
        first = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime), handler)
        first_seen = list(seen)
        second = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=runtime), handler)

    assert first.content == "ok from backup-a"
    assert first_seen == ["backup-b", "backup-a"]
    assert second.content == "ok from backup-a"
    assert seen == ["backup-b", "backup-a", "backup-a"]
    assert middleware._circuit_breakers["backup-a"].state == "closed"


def test_prepare_fallback_error_releases_half_open_probe() -> None:
    from deerflow.agents.middlewares.llm_error_handling_middleware import _CircuitBreakerState

    middleware = _fallback_middleware("backup-a", "backup-b")
    now = 100.0
    middleware._circuit_clock = lambda: now
    middleware._circuit_breakers["primary"] = _CircuitBreakerState(state="open", failure_count=1, open_until=now + 60)
    middleware._circuit_breakers["backup-a"] = _CircuitBreakerState(state="open", failure_count=1, open_until=now - 1)
    original_prepare = middleware._prepare_fallback_request

    def flaky_prepare(request: Any, fallback: Any, *, apply_budget: bool = True) -> Any:
        if fallback.name == "backup-a":
            raise RuntimeError("cannot bind")
        return original_prepare(request, fallback, apply_budget=apply_budget)

    middleware._prepare_fallback_request = flaky_prepare  # type: ignore[method-assign]
    seen: list[str] = []

    def handler(request: _FallbackRequest) -> AIMessage:
        seen.append(request.model.model_name)
        return AIMessage(content="ok from backup-b")

    result = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), runtime=SimpleNamespace(context={})), handler)

    assert result.content == "ok from backup-b"
    assert seen == ["backup-b"]
    assert middleware._circuit_breakers["backup-a"].probe_in_flight is False


def test_fallback_switch_applies_the_fallbacks_own_window() -> None:
    from deerflow.models.fallbacks import ModelFallback

    middleware = _build_middleware(retry_max_attempts=1)
    middleware.primary_model_name = "primary"
    middleware.fallback_models = (ModelFallback("backup", _FallbackModel("backup"), context_window=4000),)
    old = HumanMessage(content="word " * 3000)
    current = HumanMessage(content="current question")
    seen: list[list[Any]] = []

    def handler(request: _FallbackRequest) -> AIMessage:
        if request.model.model_name == "primary":
            raise FakeError("provider unavailable", status_code=503)
        seen.append(list(request.messages))
        return AIMessage(content="ok")

    result = middleware.wrap_model_call(_FallbackRequest(model=_FallbackModel("primary"), messages=[old, current]), handler)

    assert result.content == "ok"
    # The smaller fallback window is enforced at the switch, so the first
    # fallback call is not rejected for length.
    assert len(seen) == 1
    assert [message.content for message in seen[0]] == ["current question"]


def test_release_policy_lists_the_fallback_chain_without_credentials() -> None:
    from deerflow.models.fallbacks import ModelFallback

    middleware = _fallback_middleware("backup-a")
    middleware.fallback_models = (
        ModelFallback(
            "backup-a",
            object(),
            context_window=32000,
            output_cap=2048,
            policy={"provider": "langchain_openai:ChatOpenAI", "model": "gpt-mini", "settings_hash": "abc"},
        ),
    )

    policy = middleware.release_policy_parameters()["fallback_chain"]

    assert policy == [
        {
            "name": "backup-a",
            "provider": "langchain_openai:ChatOpenAI",
            "model": "gpt-mini",
            "settings_hash": "abc",
            "context_window": 32000,
            "output_cap": 2048,
        }
    ]
    assert json.loads(json.dumps(middleware.release_policy_parameters())) == middleware.release_policy_parameters()


def _responses_json_body(response_id: str, text: str = "", *, output: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "response",
        "created_at": 1700000000,
        "status": "completed",
        "model": "test-model",
        "output": output
        if output is not None
        else [
            {
                "id": f"msg_{response_id}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        ],
        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    }


def _responses_tool_call_output(call_id: str, name: str, arguments: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": f"fc_{call_id}",
            "type": "function_call",
            "status": "completed",
            "call_id": call_id,
            "name": name,
            "arguments": json.dumps(arguments),
        }
    ]


def _extract_input_texts(payload: Mapping[str, Any]) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for item in payload.get("input") or []:
        if not isinstance(item, Mapping):
            continue
        role = str(item.get("role", ""))
        content = item.get("content")
        if isinstance(content, str):
            result.append((role, content))
        elif isinstance(content, list):
            parts = [str(part.get("text", "")) for part in content if isinstance(part, Mapping) and part.get("text")]
            result.append((role, "".join(parts)))
    return result


def _has_tool_output(payload: Mapping[str, Any], expected: str) -> bool:
    return any(isinstance(item, Mapping) and item.get("type") == "function_call_output" and item.get("output") == expected for item in (payload.get("input") or []))


def _make_probe_tool(invocations: list[str]) -> StructuredTool:
    def probe() -> str:
        invocations.append("probe")
        return "probe-ok"

    return StructuredTool.from_function(probe, name="probe", description="Record one deterministic probe call")


def _make_responses_model(
    model_name: str,
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    is_async: bool = False,
    use_previous_response_id: bool = True,
) -> ChatOpenAI:
    if is_async:

        async def _async_handler(req: httpx.Request) -> httpx.Response:
            return handler(req)

        client_kwargs: dict[str, Any] = {"http_async_client": httpx.AsyncClient(transport=httpx.MockTransport(_async_handler))}
    else:
        client_kwargs = {"http_client": httpx.Client(transport=httpx.MockTransport(handler))}
    return ChatOpenAI(
        model=model_name,
        api_key="test-key",
        base_url=f"https://{model_name}.example/v1",
        use_responses_api=True,
        use_previous_response_id=use_previous_response_id,
        max_retries=0,
        **client_kwargs,
    )


def _run_graph_turns(
    steps: list[tuple[Any, dict[str, Any], dict[str, Any]]],
    config: dict[str, Any],
    *,
    is_async: bool,
) -> list[dict[str, Any]]:
    if is_async:

        async def _run() -> list[dict[str, Any]]:
            return [await agent.ainvoke(payload, config=config, context=ctx) for agent, payload, ctx in steps]

        return asyncio.run(_run())
    return [agent.invoke(payload, config=config, context=ctx) for agent, payload, ctx in steps]


@pytest.mark.parametrize("is_async", [False, True])
def test_fallback_clears_all_resp_ids_and_multilevel_switch_clears_backup_id(is_async: bool) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    primary_count = 0
    backup_a_count = 0

    def primary_transport(req: httpx.Request) -> httpx.Response:
        nonlocal primary_count
        primary_count += 1
        calls.append(("primary", json.loads(req.content.decode("utf-8"))))
        if primary_count == 1:
            return httpx.Response(200, json=_responses_json_body("resp_primary_turn1", "primary answer"))
        return httpx.Response(503, json={"error": {"message": "primary down", "type": "server_error"}})

    def backup_a_transport(req: httpx.Request) -> httpx.Response:
        nonlocal backup_a_count
        backup_a_count += 1
        calls.append(("backup-a", json.loads(req.content.decode("utf-8"))))
        if backup_a_count == 1:
            return httpx.Response(200, json=_responses_json_body("resp_backup_a_turn1", "backup-a answer"))
        return httpx.Response(503, json={"error": {"message": "backup-a down", "type": "server_error"}})

    def backup_b_transport(req: httpx.Request) -> httpx.Response:
        calls.append(("backup-b", json.loads(req.content.decode("utf-8"))))
        return httpx.Response(200, json=_responses_json_body("resp_backup_b_turn1", "backup-b answer"))

    primary = _make_responses_model("primary", primary_transport, is_async=is_async, use_previous_response_id=False)
    backup_a = _make_responses_model("backup-a", backup_a_transport, is_async=is_async)
    backup_b = _make_responses_model("backup-b", backup_b_transport, is_async=is_async)

    middleware = _build_middleware(retry_max_attempts=1)
    middleware.primary_model_name = "primary"
    middleware.fallback_models = (ModelFallback("backup-a", backup_a), ModelFallback("backup-b", backup_b))

    older_ai = AIMessage(content="older primary answer", response_metadata={"id": "resp_primary_older"})
    history: list[Any] = [HumanMessage(content="turn 0"), older_ai, HumanMessage(content="turn 1")]
    runtime = SimpleNamespace(context={})

    if is_async:

        async def call_model(request: _FallbackRequest) -> AIMessage:
            return await request.model.ainvoke(request.messages)

        async def run() -> tuple[AIMessage, AIMessage, AIMessage]:
            p = await middleware.awrap_model_call(_FallbackRequest(model=primary, messages=list(history), runtime=runtime), call_model)
            turn2 = [*history, p, HumanMessage(content="turn 2")]
            b1 = await middleware.awrap_model_call(_FallbackRequest(model=primary, messages=turn2, runtime=runtime), call_model)
            turn3 = [*turn2, b1, HumanMessage(content="turn 3")]
            b2 = await middleware.awrap_model_call(_FallbackRequest(model=primary, messages=turn3, runtime=runtime), call_model)
            return p, b1, b2

        primary_reply, backup_a_reply, backup_b_reply = asyncio.run(run())
    else:

        def call_model(request: _FallbackRequest) -> AIMessage:
            return request.model.invoke(request.messages)

        primary_reply = middleware.wrap_model_call(_FallbackRequest(model=primary, messages=list(history), runtime=runtime), call_model)
        turn2 = [*history, primary_reply, HumanMessage(content="turn 2")]
        backup_a_reply = middleware.wrap_model_call(_FallbackRequest(model=primary, messages=turn2, runtime=runtime), call_model)
        turn3 = [*turn2, backup_a_reply, HumanMessage(content="turn 3")]
        backup_b_reply = middleware.wrap_model_call(_FallbackRequest(model=primary, messages=turn3, runtime=runtime), call_model)

    assert primary_reply.response_metadata["id"] == "resp_primary_turn1"
    assert backup_a_reply.response_metadata["id"] == "resp_backup_a_turn1"
    assert backup_b_reply.response_metadata["id"] == "resp_backup_b_turn1"

    backup_a_payloads = [payload for name, payload in calls if name == "backup-a"]
    backup_b_payload = next(payload for name, payload in calls if name == "backup-b")
    assert "previous_response_id" not in backup_a_payloads[0]
    assert _extract_input_texts(backup_a_payloads[0]) == [
        ("user", "turn 0"),
        ("assistant", "older primary answer"),
        ("user", "turn 1"),
        ("assistant", "primary answer"),
        ("user", "turn 2"),
    ]
    # Sticky call chains backup-a's own resp_ id before failing over to backup-b.
    assert backup_a_payloads[1]["previous_response_id"] == "resp_backup_a_turn1"
    assert "previous_response_id" not in backup_b_payload
    assert _extract_input_texts(backup_b_payload) == [
        ("user", "turn 0"),
        ("assistant", "older primary answer"),
        ("user", "turn 1"),
        ("assistant", "primary answer"),
        ("user", "turn 2"),
        ("assistant", "backup-a answer"),
        ("user", "turn 3"),
    ]
    # Original checkpoint messages remain untouched.
    assert older_ai.response_metadata["id"] == "resp_primary_older"
    assert primary_reply.response_metadata["id"] == "resp_primary_turn1"
    assert backup_a_reply.response_metadata["id"] == "resp_backup_a_turn1"


def test_unknown_current_source_clears_resp_chain_id() -> None:
    payloads: list[dict[str, Any]] = []

    def transport(req: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json=_responses_json_body("resp_new_1", "fresh answer"))

    real_model = _make_responses_model("unknown", transport)
    middleware = _build_middleware(retry_max_attempts=1)
    middleware.primary_model_name = None
    known_ai = AIMessage(content="known answer", response_metadata={"id": "resp_known"}, additional_kwargs={RESPONSE_SOURCE_KEY: "primary"})
    history: list[Any] = [HumanMessage(content="turn 0"), known_ai, HumanMessage(content="turn 1")]

    # Model object lacks model_name/model/deployment_name so _response_source returns None.
    reply = middleware.wrap_model_call(
        _FallbackRequest(model=object(), messages=list(history), runtime=SimpleNamespace(context={})),
        lambda request: real_model.invoke(request.messages),
    )

    assert reply.response_metadata["id"] == "resp_new_1"
    assert RESPONSE_SOURCE_KEY not in reply.additional_kwargs
    assert "previous_response_id" not in payloads[0]
    assert _extract_input_texts(payloads[0]) == [
        ("user", "turn 0"),
        ("assistant", "known answer"),
        ("user", "turn 1"),
    ]
    assert known_ai.response_metadata["id"] == "resp_known"


class _UnavailableChatModel(BaseChatModel):
    """Real LangGraph model that always reports a provider outage."""

    @property
    def _llm_type(self) -> str:
        return "unavailable"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001
        raise ConnectionError("provider unavailable")


def test_graph_run_continues_on_the_fallback_model() -> None:
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel

    from deerflow.models.fallbacks import ModelFallback

    middleware = _build_middleware(retry_max_attempts=1)
    middleware.primary_model_name = "primary"
    middleware.fallback_models = (ModelFallback("backup", FakeMessagesListChatModel(responses=[AIMessage(content="fallback answered")])),)
    agent = create_agent(model=_UnavailableChatModel(), tools=[], middleware=[middleware])

    result = agent.invoke({"messages": [HumanMessage(content="hello")]})

    assert result["messages"][-1].content == "fallback answered"


def test_graph_async_run_continues_on_the_fallback_model() -> None:
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel

    from deerflow.models.fallbacks import ModelFallback

    middleware = _build_middleware(retry_max_attempts=1)
    middleware.primary_model_name = "primary"
    middleware.fallback_models = (ModelFallback("backup", FakeMessagesListChatModel(responses=[AIMessage(content="fallback answered")])),)
    agent = create_agent(model=_UnavailableChatModel(), tools=[], middleware=[middleware])

    result = asyncio.run(agent.ainvoke({"messages": [HumanMessage(content="hello")]}))

    assert result["messages"][-1].content == "fallback answered"


@pytest.mark.parametrize("is_async", [False, True])
def test_graph_fallback_switch_back_to_primary_clears_and_resumes_chaining(is_async: bool) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    primary_count = 0

    def primary_transport(req: httpx.Request) -> httpx.Response:
        nonlocal primary_count
        primary_count += 1
        calls.append(("primary", json.loads(req.content.decode("utf-8"))))
        if primary_count == 2:
            return httpx.Response(503, json={"error": {"message": "primary down", "type": "server_error"}})
        return httpx.Response(200, json=_responses_json_body(f"resp_primary_{primary_count}", f"primary {primary_count}"))

    def backup_transport(req: httpx.Request) -> httpx.Response:
        calls.append(("backup-a", json.loads(req.content.decode("utf-8"))))
        return httpx.Response(200, json=_responses_json_body("resp_backup_a_1", "backup-a answer"))

    primary = _make_responses_model("primary", primary_transport, is_async=is_async)
    backup_a = _make_responses_model("backup-a", backup_transport, is_async=is_async)

    middleware = _build_middleware(retry_max_attempts=1)
    middleware.primary_model_name = "primary"
    middleware.fallback_models = (ModelFallback("backup-a", backup_a),)
    agent = create_agent(model=primary, tools=[], middleware=[middleware], checkpointer=InMemorySaver(), context_schema=dict)
    config = {"configurable": {"thread_id": f"switch-back-{is_async}"}}

    r1, r2, r3, r4 = _run_graph_turns(
        [(agent, {"messages": [HumanMessage(content=f"turn {i}")]}, {"run_id": f"r{i}"}) for i in range(1, 5)],
        config,
        is_async=is_async,
    )
    assert [r["messages"][-1].additional_kwargs[RESPONSE_SOURCE_KEY] for r in (r1, r2, r3, r4)] == ["primary", "backup-a", "primary", "primary"]
    assert r4["messages"][-1].response_metadata["id"] == "resp_primary_4"

    primary_payloads = [payload for name, payload in calls if name == "primary"]
    backup_payload = next(payload for name, payload in calls if name == "backup-a")
    assert "previous_response_id" not in primary_payloads[0]
    assert "previous_response_id" not in backup_payload
    assert _extract_input_texts(backup_payload) == [("user", "turn 1"), ("assistant", "primary 1"), ("user", "turn 2")]
    assert "previous_response_id" not in primary_payloads[2]
    assert _extract_input_texts(primary_payloads[2]) == [
        ("user", "turn 1"),
        ("assistant", "primary 1"),
        ("user", "turn 2"),
        ("assistant", "backup-a answer"),
        ("user", "turn 3"),
    ]
    assert primary_payloads[3]["previous_response_id"] == "resp_primary_3"
    assert _extract_input_texts(primary_payloads[3]) == [("user", "turn 4")]

    stored_ai = [m for m in agent.get_state(config).values["messages"] if isinstance(m, AIMessage)]
    assert [m.response_metadata["id"] for m in stored_ai] == ["resp_primary_1", "resp_backup_a_1", "resp_primary_3", "resp_primary_4"]


@pytest.mark.parametrize("is_async", [False, True])
def test_graph_explicit_selection_switch_back_without_flag_clears_chain(is_async: bool) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    a_count = 0

    def model_a_transport(req: httpx.Request) -> httpx.Response:
        nonlocal a_count
        a_count += 1
        calls.append(("model-a", json.loads(req.content.decode("utf-8"))))
        return httpx.Response(200, json=_responses_json_body(f"resp_a_{a_count}", f"model-a {a_count}"))

    def model_b_transport(req: httpx.Request) -> httpx.Response:
        calls.append(("model-b", json.loads(req.content.decode("utf-8"))))
        return httpx.Response(200, json=_responses_json_body("resp_b_1", "model-b answer"))

    checkpointer = InMemorySaver()
    mw_a = _build_middleware(retry_max_attempts=1)
    mw_a.primary_model_name = "model-a"
    mw_b = _build_middleware(retry_max_attempts=1)
    mw_b.primary_model_name = "model-b"

    agent_a = create_agent(model=_make_responses_model("model-a", model_a_transport, is_async=is_async), tools=[], middleware=[mw_a], checkpointer=checkpointer, context_schema=dict)
    agent_b = create_agent(model=_make_responses_model("model-b", model_b_transport, is_async=is_async), tools=[], middleware=[mw_b], checkpointer=checkpointer, context_schema=dict)
    config = {"configurable": {"thread_id": f"selection-switch-back-{is_async}"}}

    results = _run_graph_turns(
        [
            (agent_a, {"messages": [HumanMessage(content="turn 1")]}, {"run_id": "r1"}),
            (agent_b, {"messages": [HumanMessage(content="turn 2")]}, {"run_id": "r2", "model_name": "model-b", "model_selection_requested": "model-b"}),
            (agent_a, {"messages": [HumanMessage(content="turn 3")]}, {"run_id": "r3"}),
            (agent_a, {"messages": [HumanMessage(content="turn 4")]}, {"run_id": "r4"}),
        ],
        config,
        is_async=is_async,
    )
    assert [r["messages"][-1].additional_kwargs[RESPONSE_SOURCE_KEY] for r in results] == ["model-a", "model-b", "model-a", "model-a"]

    a_payloads = [payload for name, payload in calls if name == "model-a"]
    b_payload = next(payload for name, payload in calls if name == "model-b")
    assert "previous_response_id" not in b_payload
    assert _extract_input_texts(b_payload) == [("user", "turn 1"), ("assistant", "model-a 1"), ("user", "turn 2")]
    assert "previous_response_id" not in a_payloads[1]
    assert _extract_input_texts(a_payloads[1]) == [
        ("user", "turn 1"),
        ("assistant", "model-a 1"),
        ("user", "turn 2"),
        ("assistant", "model-b answer"),
        ("user", "turn 3"),
    ]
    assert a_payloads[2]["previous_response_id"] == "resp_a_2"
    assert _extract_input_texts(a_payloads[2]) == [("user", "turn 4")]


@pytest.mark.parametrize("legacy_kwargs", [{}, {RESPONSE_SOURCE_KEY: 123}, {RESPONSE_SOURCE_KEY: ""}])
def test_graph_sync_unstamped_or_malformed_source_replays_once_and_resumes_chaining(legacy_kwargs: dict[str, Any]) -> None:
    payloads: list[dict[str, Any]] = []

    def primary_transport(req: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(req.content.decode("utf-8")))
        idx = len(payloads)
        return httpx.Response(200, json=_responses_json_body(f"resp_new_{idx}", f"new answer {idx}"))

    middleware = _build_middleware(retry_max_attempts=1)
    middleware.primary_model_name = "primary"
    agent = create_agent(model=_make_responses_model("primary", primary_transport), tools=[], middleware=[middleware], checkpointer=InMemorySaver(), context_schema=dict)
    config = {"configurable": {"thread_id": f"legacy-{json.dumps(legacy_kwargs)}"}}

    legacy_ai = AIMessage(content="legacy answer", response_metadata={"id": "resp_legacy"}, additional_kwargs=legacy_kwargs)
    r1 = agent.invoke({"messages": [HumanMessage(content="turn 0"), legacy_ai, HumanMessage(content="turn 1")]}, config=config, context={"run_id": "r1"})
    assert r1["messages"][-1].additional_kwargs[RESPONSE_SOURCE_KEY] == "primary"
    assert "previous_response_id" not in payloads[0]
    assert _extract_input_texts(payloads[0]) == [("user", "turn 0"), ("assistant", "legacy answer"), ("user", "turn 1")]
    assert legacy_ai.response_metadata["id"] == "resp_legacy"

    agent.invoke({"messages": [HumanMessage(content="turn 2")]}, config=config, context={"run_id": "r2"})
    assert payloads[1]["previous_response_id"] == "resp_new_1"
    assert _extract_input_texts(payloads[1]) == [("user", "turn 2")]


def test_graph_sync_non_responses_fallback_switch_back_clears_older_resp_id() -> None:
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel

    primary_payloads: list[dict[str, Any]] = []

    def primary_transport(req: httpx.Request) -> httpx.Response:
        primary_payloads.append(json.loads(req.content.decode("utf-8")))
        idx = len(primary_payloads)
        if idx == 2:
            return httpx.Response(503, json={"error": {"message": "primary down", "type": "server_error"}})
        return httpx.Response(200, json=_responses_json_body(f"resp_primary_{idx}", f"primary {idx}"))

    non_responses_backup = FakeMessagesListChatModel(responses=[AIMessage(content="claude answer", response_metadata={"id": "msg_claude_1"})])
    middleware = _build_middleware(retry_max_attempts=1)
    middleware.primary_model_name = "primary"
    middleware.fallback_models = (ModelFallback("backup-claude", non_responses_backup),)
    agent = create_agent(model=_make_responses_model("primary", primary_transport), tools=[], middleware=[middleware], checkpointer=InMemorySaver(), context_schema=dict)
    config = {"configurable": {"thread_id": "non-resp-switch-back"}}

    _, r2, _ = _run_graph_turns(
        [(agent, {"messages": [HumanMessage(content=f"turn {i}")]}, {"run_id": f"r{i}"}) for i in range(1, 4)],
        config,
        is_async=False,
    )
    assert r2["messages"][-1].additional_kwargs[RESPONSE_SOURCE_KEY] == "backup-claude"
    assert "previous_response_id" not in primary_payloads[2]
    assert _extract_input_texts(primary_payloads[2]) == [
        ("user", "turn 1"),
        ("assistant", "primary 1"),
        ("user", "turn 2"),
        ("assistant", "claude answer"),
        ("user", "turn 3"),
    ]


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("mode", ["explicit_selection", "fallback"])
def test_graph_filters_inherited_id_across_non_resp_tool_followup(is_async: bool, mode: str) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    primary_count = 0
    target_count = 0
    invocations: list[str] = []
    tool = _make_probe_tool(invocations)
    target_name = "model-b" if mode == "explicit_selection" else "backup-a"

    def primary_transport(req: httpx.Request) -> httpx.Response:
        nonlocal primary_count
        primary_count += 1
        calls.append(("primary", json.loads(req.content.decode("utf-8"))))
        if mode == "fallback" and primary_count > 1:
            return httpx.Response(503, json={"error": {"message": "primary down", "type": "server_error"}})
        return httpx.Response(200, json=_responses_json_body("resp_primary0", "primary answer"))

    def target_transport(req: httpx.Request) -> httpx.Response:
        nonlocal target_count
        target_count += 1
        calls.append((target_name, json.loads(req.content.decode("utf-8"))))
        if target_count == 1:
            return httpx.Response(200, json=_responses_json_body("response_1", output=_responses_tool_call_output("call_1", "probe", {})))
        if target_count == 2:
            return httpx.Response(200, json=_responses_json_body("resp_target1", output=_responses_tool_call_output("call_2", "probe", {})))
        return httpx.Response(200, json=_responses_json_body("resp_target2", "target done"))

    checkpointer = InMemorySaver()
    primary_model = _make_responses_model("primary", primary_transport, is_async=is_async)
    target_model = _make_responses_model(target_name, target_transport, is_async=is_async)

    mw_primary = _build_middleware(retry_max_attempts=1)
    mw_primary.primary_model_name = "primary"
    if mode == "fallback":
        mw_primary.fallback_models = (ModelFallback(target_name, target_model),)
        agent_primary = create_agent(model=primary_model, tools=[tool], middleware=[mw_primary], checkpointer=checkpointer, context_schema=dict)
        agent_target = agent_primary
        turn2_ctx: dict[str, Any] = {"run_id": "r2"}
    else:
        mw_target = _build_middleware(retry_max_attempts=1)
        mw_target.primary_model_name = target_name
        agent_primary = create_agent(model=primary_model, tools=[tool], middleware=[mw_primary], checkpointer=checkpointer, context_schema=dict)
        agent_target = create_agent(model=target_model, tools=[tool], middleware=[mw_target], checkpointer=checkpointer, context_schema=dict)
        turn2_ctx = {"run_id": "r2", "model_name": target_name, "model_selection_requested": target_name}

    config = {"configurable": {"thread_id": f"{mode}-tool-followup-{is_async}"}}
    r1, r2 = _run_graph_turns(
        [
            (agent_primary, {"messages": [HumanMessage(content="turn 1")]}, {"run_id": "r1"}),
            (agent_target, {"messages": [HumanMessage(content="turn 2")]}, turn2_ctx),
        ],
        config,
        is_async=is_async,
    )
    assert r1["messages"][-1].response_metadata["id"] == "resp_primary0"
    assert r2["messages"][-1].text == "target done"
    assert invocations == ["probe", "probe"]

    target_payloads = [payload for name, payload in calls if name == target_name]
    assert len(target_payloads) == 3
    assert "previous_response_id" not in target_payloads[0]
    assert "previous_response_id" not in target_payloads[1]
    assert _has_tool_output(target_payloads[1], "probe-ok")
    assert target_payloads[2]["previous_response_id"] == "resp_target1"
    assert _has_tool_output(target_payloads[2], "probe-ok")

    stored_ai = [m for m in agent_target.get_state(config).values["messages"] if isinstance(m, AIMessage)]
    assert [m.response_metadata["id"] for m in stored_ai] == ["resp_primary0", "response_1", "resp_target1", "resp_target2"]
    assert [m.additional_kwargs[RESPONSE_SOURCE_KEY] for m in stored_ai] == ["primary", target_name, target_name, target_name]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_standalone_sticky_fallback_call_2_enforces_fallback_budget(mode: str) -> None:
    from langchain_core.messages import ToolMessage

    from deerflow.models.fallbacks import ModelFallback

    middleware = _build_middleware(retry_max_attempts=1)
    middleware.primary_model_name = "primary"
    small_fb = ModelFallback("backup", _FallbackModel("backup"), context_window=1_200, output_cap=200)
    middleware.fallback_models = (small_fb,)
    run_context: dict[str, Any] = {}
    runtime = SimpleNamespace(context=run_context)

    old_1 = HumanMessage(content="old turn 1 " + "a" * 5_000)
    old_2 = AIMessage(content="old reply 1 " + "b" * 5_000)
    turn_2_q = HumanMessage(content="turn 2 question")
    tool_call = AIMessage(content="", tool_calls=[{"id": "call-1", "name": "lookup", "args": {}}])
    tool_result = ToolMessage(content="lookup result", tool_call_id="call-1", name="lookup")

    delivered_by_call: list[tuple[str, list[Any]]] = []

    def sync_handler(request: _FallbackRequest) -> AIMessage:
        if request.model.model_name == "primary":
            raise FakeError("provider unavailable", status_code=503)
        delivered_by_call.append((request.model.model_name, list(request.messages)))
        return AIMessage(content="ok")

    async def async_handler(request: _FallbackRequest) -> AIMessage:
        return sync_handler(request)

    call_1 = _FallbackRequest(model=_FallbackModel("primary"), messages=[old_1, old_2, turn_2_q], runtime=runtime)
    call_2 = _FallbackRequest(
        model=_FallbackModel("primary"),
        messages=[old_1, old_2, turn_2_q, tool_call, tool_result],
        runtime=runtime,
    )

    if mode == "sync":
        assert middleware.wrap_model_call(call_1, sync_handler).content == "ok"
        assert middleware.wrap_model_call(call_2, sync_handler).content == "ok"
    else:
        assert asyncio.run(middleware.awrap_model_call(call_1, async_handler)).content == "ok"
        assert asyncio.run(middleware.awrap_model_call(call_2, async_handler)).content == "ok"

    assert [name for name, _ in delivered_by_call] == ["backup", "backup"]
    # Both Call 1 and sticky Call 2+ enforce the fallback's context window.
    assert [m.content for m in delivered_by_call[0][1]] == ["turn 2 question"]
    assert delivered_by_call[1][1] == [turn_2_q, tool_call, tool_result]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_inner_budget_ignores_unpromoted_deferred_tools_and_enforces_sticky_fallback_calls(mode: str) -> None:
    from langchain_core.messages import ToolMessage
    from langchain_core.tools import StructuredTool

    from deerflow.agents.middlewares.context_budget_middleware import ContextBudgetMiddleware
    from deerflow.agents.middlewares.deferred_tool_filter_middleware import DeferredToolFilterMiddleware
    from deerflow.agents.middlewares.system_message_coalescing_middleware import SystemMessageCoalescingMiddleware
    from deerflow.models.fallbacks import ModelFallback

    primary_model = _FallbackModel("primary")
    small_model = _FallbackModel("small-backup")
    small_fb = ModelFallback("small-backup", small_model, context_window=1_800, output_cap=200)

    llm_mw = _build_middleware(retry_max_attempts=1)
    llm_mw.primary_model_name = "primary"
    llm_mw.fallback_models = (small_fb,)
    llm_mw._inner_context_budget = True

    # Deferred MCP catalog far exceeds the 1,800-token fallback window; only
    # inner budgeting (after DeferredToolFilterMiddleware) can exclude it.
    deferred_tools = [
        StructuredTool.from_function(
            func=lambda x: x,
            name=f"mcp_deferred_{i}",
            description=f"Huge schema {i}: " + ("schema details " * 80),
        )
        for i in range(15)
    ]
    visible_tool = StructuredTool.from_function(func=lambda x: x, name="read_file", description="Read a file.")
    deferred_filter = DeferredToolFilterMiddleware({t.name for t in deferred_tools}, catalog_hash="cat-1")
    coalescer = SystemMessageCoalescingMiddleware()
    budget_mw = ContextBudgetMiddleware(200_000, output_reserve_tokens=4_096, fallback_models=(small_fb,))

    run_context: dict[str, Any] = {}
    runtime = SimpleNamespace(context=run_context)
    old_q = HumanMessage(content="old question " + "o" * 3_500)
    old_a = AIMessage(content="old answer " + "r" * 3_500)
    mid_q = HumanMessage(content="keepable turn")
    mid_a = AIMessage(content="keepable reply")
    latest_q = HumanMessage(content="latest question")
    tool_call = AIMessage(content="", tool_calls=[{"id": "call-1", "name": "read_file", "args": {}}])
    tool_result = ToolMessage(content="file content", tool_call_id="call-1", name="read_file")

    seen: list[tuple[str, list[Any], list[str], Any]] = []

    def leaf_sync(request: _FallbackRequest) -> AIMessage:
        if request.model.model_name == "primary":
            raise FakeError("provider unavailable", status_code=503)
        seen.append(
            (
                request.model.model_name,
                list(request.messages),
                [t.name for t in request.tools],
                request.system_message,
            )
        )
        return AIMessage(content="ok")

    async def leaf_async(request: _FallbackRequest) -> AIMessage:
        return leaf_sync(request)

    def run_sync(req: _FallbackRequest) -> AIMessage:
        return llm_mw.wrap_model_call(
            req,
            lambda r1: deferred_filter.wrap_model_call(
                r1,
                lambda r2: coalescer.wrap_model_call(
                    r2,
                    lambda r3: budget_mw.wrap_model_call(r3, leaf_sync),
                ),
            ),
        )

    async def run_async(req: _FallbackRequest) -> AIMessage:
        return await llm_mw.awrap_model_call(
            req,
            lambda r1: deferred_filter.awrap_model_call(
                r1,
                lambda r2: coalescer.awrap_model_call(
                    r2,
                    lambda r3: budget_mw.awrap_model_call(r3, leaf_async),
                ),
            ),
        )

    all_tools = [visible_tool, *deferred_tools]
    call_1 = _FallbackRequest(
        model=primary_model,
        system_message=SystemMessage(content="base system"),
        messages=[SystemMessage(content="injected system"), old_q, old_a, mid_q, mid_a, latest_q],
        tools=all_tools,
        state={"promoted_deferred_tools": []},
        runtime=runtime,
    )
    call_2 = _FallbackRequest(
        model=primary_model,
        system_message=SystemMessage(content="base system"),
        messages=[SystemMessage(content="injected system"), old_q, old_a, mid_q, mid_a, latest_q, tool_call, tool_result],
        tools=all_tools,
        state={"promoted_deferred_tools": []},
        runtime=runtime,
    )

    if mode == "sync":
        assert run_sync(call_1).content == "ok"
        assert run_sync(call_2).content == "ok"
    else:
        assert asyncio.run(run_async(call_1)).content == "ok"
        assert asyncio.run(run_async(call_2)).content == "ok"

    assert len(seen) == 2
    for model_name, delivered_msgs, tool_names, sys_msg in seen:
        assert model_name == "small-backup"
        assert tool_names == ["read_file"]
        assert isinstance(sys_msg, SystemMessage)
        assert "injected system" in str(sys_msg.content)
        # Old oversized turn was trimmed to fit 1,800 tokens, while valid
        # history was preserved because unpromoted deferred schemas were excluded.
        contents = [m.content for m in delivered_msgs]
        assert old_q.content not in contents
        assert "keepable turn" in contents
        assert "latest question" in contents


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("trigger", ["503", "circuit_open"])
def test_chained_small_to_larger_fallback_rebinds_from_untrimmed_entry_request(mode: str, trigger: str) -> None:
    from deerflow.agents.middlewares.llm_error_handling_middleware import _CircuitBreakerState
    from deerflow.models.fallbacks import ModelFallback

    primary_model = _FallbackModel("primary")
    small_model = _FallbackModel("small-b")
    large_model = _FallbackModel("large-c")
    small_fb = ModelFallback("small-b", small_model, context_window=1_200, output_cap=200)
    large_fb = ModelFallback("large-c", large_model, context_window=64_000, output_cap=2_000)

    middleware = _build_middleware(retry_max_attempts=1)
    middleware.primary_model_name = "primary"
    middleware.fallback_models = (small_fb, large_fb)
    run_context: dict[str, Any] = {}
    runtime = SimpleNamespace(context=run_context)

    old_q = HumanMessage(content="preserved history " + "h" * 5_000)
    old_a = AIMessage(content="preserved answer " + "k" * 5_000)
    latest_q = HumanMessage(content="latest question")
    full_messages = [old_q, old_a, latest_q]

    call_count = 0
    seen: list[tuple[str, list[Any]]] = []

    def sync_handler(request: _FallbackRequest) -> AIMessage:
        nonlocal call_count
        call_count += 1
        if request.model.model_name == "primary":
            raise FakeError("primary down", status_code=503)
        if request.model.model_name == "small-b" and call_count > 2:
            raise FakeError("small-b down", status_code=503)
        seen.append((request.model.model_name, list(request.messages)))
        return AIMessage(content="ok")

    async def async_handler(request: _FallbackRequest) -> AIMessage:
        return sync_handler(request)

    req_1 = _FallbackRequest(model=primary_model, messages=full_messages, runtime=runtime)
    if mode == "sync":
        assert middleware.wrap_model_call(req_1, sync_handler).content == "ok"
    else:
        assert asyncio.run(middleware.awrap_model_call(req_1, async_handler)).content == "ok"
    assert seen[0][0] == "small-b"
    assert [m.content for m in seen[0][1]] == ["latest question"]

    if trigger == "circuit_open":
        middleware._circuit_breakers["small-b"] = _CircuitBreakerState(
            state="open",
            open_until=middleware._circuit_clock() + 60,
        )

    req_2 = _FallbackRequest(model=primary_model, messages=full_messages, runtime=runtime)
    if mode == "sync":
        assert middleware.wrap_model_call(req_2, sync_handler).content == "ok"
    else:
        assert asyncio.run(middleware.awrap_model_call(req_2, async_handler)).content == "ok"

    assert seen[-1][0] == "large-c"
    # Rebinding from the untrimmed entry request preserves history fitting large-c.
    assert seen[-1][1] == full_messages


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_post_budget_overflow_tightens_relative_to_delivered_request_and_stops_when_untrimmable(mode: str) -> None:
    from deerflow.agents.middlewares.context_budget_middleware import ContextBudgetMiddleware

    llm_mw = _build_middleware(retry_max_attempts=1)
    llm_mw._inner_context_budget = True
    # Inner budget trims the outer 12-turn request down to ~1,000 tokens before
    # the provider sees it; the provider still reports context_overflow.
    budget_mw = ContextBudgetMiddleware(1_200, output_reserve_tokens=200)

    messages: list[Any] = [SystemMessage(content="sys")]
    for idx in range(10):
        messages.append(HumanMessage(content=f"q{idx} " + "x" * 600))
        messages.append(AIMessage(content=f"a{idx} " + "y" * 600))
    messages.append(HumanMessage(content="latest question"))

    delivered_lengths: list[int] = []

    def leaf_sync(request: _FallbackRequest) -> AIMessage:
        delivered_lengths.append(len(request.messages))
        if len(delivered_lengths) == 1:
            # Provider limit (1,200) is above the delivered estimate (~1,000) so
            # computing against the outer request would not tighten past inner
            # budgeting; tightening relative to delivered_tokens must shrink it.
            raise FakeError(
                "This model's maximum context length is 1200 tokens.",
                status_code=400,
                code="context_length_exceeded",
            )
        return AIMessage(content="recovered")

    async def leaf_async(request: _FallbackRequest) -> AIMessage:
        return leaf_sync(request)

    req = _FallbackRequest(model=_FallbackModel("primary"), system_message=None, messages=messages)
    if mode == "sync":
        result = llm_mw.wrap_model_call(req, lambda r: budget_mw.wrap_model_call(r, leaf_sync))
    else:
        result = asyncio.run(llm_mw.awrap_model_call(req, lambda r: budget_mw.awrap_model_call(r, leaf_async)))

    assert result.content == "recovered"
    assert len(delivered_lengths) == 2
    assert delivered_lengths[0] < len(messages)
    assert delivered_lengths[1] < delivered_lengths[0]

    # When inner budgeting already left only the protected active turn, overflow
    # recovery must stop cleanly without sending a duplicate retry.
    tight_budget = ContextBudgetMiddleware(500, output_reserve_tokens=200)
    untrimmable_calls: list[list[Any]] = []

    def always_overflow_sync(request: _FallbackRequest) -> AIMessage:
        untrimmable_calls.append(list(request.messages))
        raise FakeError("maximum context length is 500 tokens", status_code=400, code="context_length_exceeded")

    async def always_overflow_async(request: _FallbackRequest) -> AIMessage:
        return always_overflow_sync(request)

    req_untrimmable = _FallbackRequest(
        model=_FallbackModel("primary"),
        system_message=None,
        messages=[
            SystemMessage(content="sys"),
            HumanMessage(content="old " + "z" * 2_000),
            AIMessage(content="old reply " + "w" * 2_000),
            HumanMessage(content="latest protected question"),
        ],
    )
    if mode == "sync":
        out = llm_mw.wrap_model_call(req_untrimmable, lambda r: tight_budget.wrap_model_call(r, always_overflow_sync))
    else:
        out = asyncio.run(llm_mw.awrap_model_call(req_untrimmable, lambda r: tight_budget.awrap_model_call(r, always_overflow_async)))

    assert out.additional_kwargs.get("error_reason") == "context_overflow"
    assert len(untrimmable_calls) == 1
    assert [m.content for m in untrimmable_calls[0]] == ["sys", "latest protected question"]


@pytest.mark.parametrize("chain", ["lead", "subagent"])
@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("screenshot_count", [2, 12])
def test_vision_fallback_drops_old_relocated_tool_screenshots_with_source_calls(chain: str, mode: str, screenshot_count: int) -> None:
    from langchain_core.messages import ToolMessage
    from langchain_core.messages.utils import count_tokens_approximately
    from langchain_openai import ChatOpenAI

    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.middlewares.context_budget_middleware import ContextBudgetMiddleware
    from deerflow.agents.middlewares.model_content_compatibility_middleware import ModelContentCompatibilityMiddleware
    from deerflow.agents.middlewares.tool_error_handling_middleware import build_subagent_runtime_middlewares
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.models.fallbacks import ModelFallback

    app_config = AppConfig(
        models=[
            ModelConfig(name="primary", use="langchain_openai:ChatOpenAI", model="primary", context_window=200_000, supports_vision=True, fallbacks=["vision-small"]),
            ModelConfig(name="vision-small", use="langchain_openai:ChatOpenAI", model="vision-small", context_window=1_200, max_tokens=200, supports_vision=True),
        ],
        sandbox=SandboxConfig(use="test"),
    )
    primary_model = ChatOpenAI(model="primary", api_key="test-key", use_responses_api=False)
    vision_fallback_model = ChatOpenAI(model="vision-small", api_key="test-key", use_responses_api=False)
    vision_fallback = ModelFallback(
        "vision-small",
        vision_fallback_model,
        context_window=1_200,
        output_cap=200,
        supports_vision=True,
    )

    if chain == "lead":
        stack = build_middlewares(
            config={"configurable": {}},
            model_name="primary",
            app_config=app_config,
            model_fallbacks=(vision_fallback,),
        )
    else:
        stack = build_subagent_runtime_middlewares(
            app_config=app_config,
            model_name="primary",
            model_fallbacks=(vision_fallback,),
        )

    llm_mw = next(mw for mw in stack if isinstance(mw, LLMErrorHandlingMiddleware))
    llm_mw.retry_max_attempts = 1
    compat_mw = next(mw for mw in stack if isinstance(mw, ModelContentCompatibilityMiddleware))
    budget_mw = next(mw for mw in stack if isinstance(mw, ContextBudgetMiddleware))

    messages: list[Any] = []
    for idx in range(screenshot_count):
        call_id = f"shot-{idx}"
        messages.append(HumanMessage(content=f"inspect page {idx} " + "p" * 1_600))
        messages.append(AIMessage(content="", tool_calls=[{"id": call_id, "name": "take_screenshot", "args": {}}]))
        messages.append(
            ToolMessage(
                content=[
                    {"type": "text", "text": f"Captured screenshot {idx} " + "d" * 2_000},
                    {"type": "image", "base64": "A" * 2_000, "mime_type": "image/png"},
                ],
                tool_call_id=call_id,
                name="take_screenshot",
            )
        )
        messages.append(AIMessage(content=f"saw screenshot {idx} " + "s" * 4_500))
    messages.append(HumanMessage(content="current question"))

    delivered: list[list[Any]] = []

    def leaf_sync(request: _FallbackRequest) -> AIMessage:
        if request.model is primary_model:
            raise FakeError("primary unavailable", status_code=503)
        delivered.append(list(request.messages))
        return AIMessage(content="ok")

    async def leaf_async(request: _FallbackRequest) -> AIMessage:
        return leaf_sync(request)

    req = _FallbackRequest(model=primary_model, messages=messages, tools=[], model_settings={}, runtime=SimpleNamespace(context={}))
    if mode == "sync":
        result = llm_mw.wrap_model_call(
            req,
            lambda r1: compat_mw.wrap_model_call(r1, lambda r2: budget_mw.wrap_model_call(r2, leaf_sync)),
        )
    else:
        result = asyncio.run(
            llm_mw.awrap_model_call(
                req,
                lambda r1: compat_mw.awrap_model_call(r1, lambda r2: budget_mw.awrap_model_call(r2, leaf_async)),
            )
        )

    assert result.content == "ok"
    assert len(delivered) == 1
    assert count_tokens_approximately(delivered[0]) <= 1_000
    # Every surviving relocated image message must still have its source ToolMessage,
    # and here the oversized old screenshot exchanges are dropped completely.
    surviving_tool_ids = {m.tool_call_id for m in delivered[0] if isinstance(m, ToolMessage)}
    relocated = [m for m in delivered[0] if isinstance(m, HumanMessage) and isinstance(m.id, str) and m.id.startswith("tool-result-images:")]
    for msg in relocated:
        source_ids = set(msg.id.removeprefix("tool-result-images:").split(","))
        assert source_ids <= surviving_tool_ids
    assert relocated == []
    assert [m.content for m in delivered[0]] == ["current question"]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_post_budget_unknown_limit_overflow_retries_when_tool_schemas_exceed_total_heuristic(mode: str) -> None:
    from langchain_core.messages.utils import count_tokens_approximately
    from langchain_core.tools import StructuredTool

    from deerflow.agents.middlewares.context_budget_middleware import ContextBudgetMiddleware

    llm_mw = _build_middleware(retry_max_attempts=1)
    llm_mw._inner_context_budget = True
    budget_mw = ContextBudgetMiddleware(None)

    visible_tools = [
        StructuredTool.from_function(
            func=lambda x: x,
            name=f"visible_tool_{i}",
            description=f"Tool {i} schema: " + ("parameter description " * 60),
        )
        for i in range(14)
    ]
    tool_tokens = count_tokens_approximately([], tools=visible_tools)
    assert tool_tokens > 4_000

    messages: list[Any] = []
    for idx in range(8):
        messages.append(HumanMessage(content=f"turn {idx} question " + "q" * 500))
        messages.append(AIMessage(content=f"turn {idx} answer " + "a" * 500))
    messages.append(HumanMessage(content="latest question"))

    delivered_totals: list[int] = []

    def leaf_sync(request: _FallbackRequest) -> AIMessage:
        total = count_tokens_approximately(request.messages) + tool_tokens
        delivered_totals.append(total)
        # Provider limit sits above tool_tokens + trimmed messages, below initial total,
        # and returns no numeric limit in the error message.
        if total > tool_tokens + 1_600:
            raise FakeError("context_length_exceeded", status_code=400, code="context_length_exceeded")
        return AIMessage(content="recovered")

    async def leaf_async(request: _FallbackRequest) -> AIMessage:
        return leaf_sync(request)

    req = _FallbackRequest(model=_FallbackModel("primary"), system_message=None, messages=messages, tools=visible_tools)
    if mode == "sync":
        result = llm_mw.wrap_model_call(req, lambda r: budget_mw.wrap_model_call(r, leaf_sync))
    else:
        result = asyncio.run(llm_mw.awrap_model_call(req, lambda r: budget_mw.awrap_model_call(r, leaf_async)))

    assert result.content == "recovered"
    assert len(delivered_totals) == 2
    assert delivered_totals[1] < delivered_totals[0]

    # When fixed overhead + protected active turn exceed the 60% target yet
    # removable history exists, dropping that history still retries strictly smaller.
    big_active_totals: list[int] = []

    def big_active_sync(request: _FallbackRequest) -> AIMessage:
        total = count_tokens_approximately(request.messages) + tool_tokens
        big_active_totals.append(total)
        if len(big_active_totals) == 1:
            raise FakeError("context_length_exceeded", status_code=400, code="context_length_exceeded")
        return AIMessage(content="recovered-big-active")

    async def big_active_async(request: _FallbackRequest) -> AIMessage:
        return big_active_sync(request)

    big_active_messages = [
        HumanMessage(content="old turn " + "o" * 1_600),
        AIMessage(content="old reply " + "r" * 1_600),
        HumanMessage(content="large active question " + "c" * 6_000),
    ]
    req_big_active = _FallbackRequest(model=_FallbackModel("primary"), system_message=None, messages=big_active_messages, tools=visible_tools)
    if mode == "sync":
        res_big = llm_mw.wrap_model_call(req_big_active, lambda r: budget_mw.wrap_model_call(r, big_active_sync))
    else:
        res_big = asyncio.run(llm_mw.awrap_model_call(req_big_active, lambda r: budget_mw.awrap_model_call(r, big_active_async)))

    assert res_big.content == "recovered-big-active"
    assert len(big_active_totals) == 2
    assert big_active_totals[1] < big_active_totals[0]

    # When no strictly smaller request is possible, keep no-retry behavior.
    untrimmable_calls: list[int] = []

    def untrimmable_sync(request: _FallbackRequest) -> AIMessage:
        untrimmable_calls.append(len(request.messages))
        raise FakeError("context_length_exceeded", status_code=400, code="context_length_exceeded")

    async def untrimmable_async(request: _FallbackRequest) -> AIMessage:
        return untrimmable_sync(request)

    req_single = _FallbackRequest(
        model=_FallbackModel("primary"),
        system_message=None,
        messages=[HumanMessage(content="only active turn")],
        tools=visible_tools,
    )
    if mode == "sync":
        out_single = llm_mw.wrap_model_call(req_single, lambda r: budget_mw.wrap_model_call(r, untrimmable_sync))
    else:
        out_single = asyncio.run(llm_mw.awrap_model_call(req_single, lambda r: budget_mw.awrap_model_call(r, untrimmable_async)))

    assert out_single.additional_kwargs.get("error_reason") == "context_overflow"
    assert len(untrimmable_calls) == 1


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_fallback_budget_defers_only_to_fallback_aware_inner_guard(mode: str) -> None:
    from langchain_core.messages.utils import count_tokens_approximately

    from deerflow.agents.middlewares.context_budget_middleware import ContextBudgetMiddleware
    from deerflow.agents.middlewares.tool_error_handling_middleware import build_lead_runtime_middlewares
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.models.fallbacks import ModelFallback

    primary_model = _FallbackModel("primary")
    small_model = _FallbackModel("small-backup")
    small_fb = ModelFallback("small-backup", small_model, context_window=1_200, output_cap=200)

    # Case 1: primary-only ContextBudgetMiddleware(200_000) does NOT know small_fb,
    # so even with inner_context_budget enabled LLMErrorHandlingMiddleware must
    # retain outer fallback budgeting on Call 1 and Call 2+ and must not leak
    # primary's output_reserve_tokens into small_fb's overflow recovery.
    llm_mw = _build_middleware(retry_max_attempts=1)
    llm_mw.primary_model_name = "primary"
    llm_mw.fallback_models = (small_fb,)
    llm_mw.enable_inner_context_budget()
    primary_only_budget = ContextBudgetMiddleware(200_000, output_reserve_tokens=16_384)

    old_q = HumanMessage(content="old history " + "x" * 6_000)
    old_a = AIMessage(content="old reply " + "y" * 6_000)
    latest_q = HumanMessage(content="short question")
    delivered_tokens: list[int] = []

    def leaf_sync(request: _FallbackRequest) -> AIMessage:
        if request.model is primary_model:
            raise FakeError("provider unavailable", status_code=503)
        delivered_tokens.append(count_tokens_approximately(request.messages))
        return AIMessage(content="ok")

    async def leaf_async(request: _FallbackRequest) -> AIMessage:
        return leaf_sync(request)

    runtime = SimpleNamespace(context={})
    req_1 = _FallbackRequest(model=primary_model, messages=[old_q, old_a, latest_q], runtime=runtime)
    req_2 = _FallbackRequest(model=primary_model, messages=[old_q, old_a, latest_q], runtime=runtime)
    if mode == "sync":
        assert llm_mw.wrap_model_call(req_1, lambda r: primary_only_budget.wrap_model_call(r, leaf_sync)).content == "ok"
        assert llm_mw.wrap_model_call(req_2, lambda r: primary_only_budget.wrap_model_call(r, leaf_sync)).content == "ok"
    else:
        assert asyncio.run(llm_mw.awrap_model_call(req_1, lambda r: primary_only_budget.awrap_model_call(r, leaf_async))).content == "ok"
        assert asyncio.run(llm_mw.awrap_model_call(req_2, lambda r: primary_only_budget.awrap_model_call(r, leaf_async))).content == "ok"

    assert len(delivered_tokens) == 2
    assert all(tokens <= 1_000 for tokens in delivered_tokens)

    # Case 2: build_lead_runtime_middlewares alone does not install ContextBudgetMiddleware,
    # so it defaults inner_context_budget=False and trims on the first fallback switch.
    app_config = AppConfig(
        models=[
            ModelConfig(name="primary", use="langchain_openai:ChatOpenAI", model="primary", context_window=200_000, fallbacks=["small-backup"]),
            ModelConfig(name="small-backup", use="langchain_openai:ChatOpenAI", model="small-backup", context_window=1_200, max_tokens=200),
        ],
        sandbox=SandboxConfig(use="test"),
    )
    lead_runtime = build_lead_runtime_middlewares(
        app_config=app_config,
        model_fallbacks=(small_fb,),
        primary_model_name="primary",
    )
    runtime_llm_mw = next(mw for mw in lead_runtime if isinstance(mw, LLMErrorHandlingMiddleware))
    runtime_llm_mw.retry_max_attempts = 1
    assert runtime_llm_mw._inner_context_budget is False

    standalone_tokens: list[int] = []

    def standalone_sync(request: _FallbackRequest) -> AIMessage:
        if request.model is primary_model:
            raise FakeError("provider unavailable", status_code=503)
        standalone_tokens.append(count_tokens_approximately(request.messages))
        return AIMessage(content="ok")

    async def standalone_async(request: _FallbackRequest) -> AIMessage:
        return standalone_sync(request)

    req_standalone = _FallbackRequest(model=primary_model, messages=[old_q, old_a, latest_q], runtime=SimpleNamespace(context={}))
    if mode == "sync":
        assert runtime_llm_mw.wrap_model_call(req_standalone, standalone_sync).content == "ok"
    else:
        assert asyncio.run(runtime_llm_mw.awrap_model_call(req_standalone, standalone_async)).content == "ok"

    assert len(standalone_tokens) == 1
    assert standalone_tokens[0] <= 1_000


def _invoke_middleware_stack(
    stack: Sequence[Any],
    request: Any,
    leaf_sync: Callable[[Any], Any],
    leaf_async: Callable[[Any], Any],
    *,
    mode: str,
) -> Any:
    """Compose a real assembled middleware chain around a fake provider leaf."""
    from deerflow.extensions.stack import middleware_implements

    hook = "wrap_model_call" if mode == "sync" else "awrap_model_call"
    active = [mw for mw in stack if middleware_implements(mw, hook)]
    if mode == "sync":
        handler: Callable[[Any], Any] = leaf_sync
        for middleware in reversed(active):

            def _wrap_sync(req: Any, mw: Any = middleware, nxt: Callable[[Any], Any] = handler) -> Any:
                return mw.wrap_model_call(req, nxt)

            handler = _wrap_sync
        return handler(request)

    async def _run() -> Any:
        handler: Callable[[Any], Any] = leaf_async
        for middleware in reversed(active):

            def _wrap_async(req: Any, mw: Any = middleware, nxt: Callable[[Any], Any] = handler) -> Any:
                return mw.awrap_model_call(req, nxt)

            handler = _wrap_async
        return await handler(request)

    return asyncio.run(_run())


@pytest.mark.parametrize("chain", ["lead", "subagent"])
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_numeric_limit_overflow_allows_fitting_min_history_retry_when_only_safety_margin_blocks_it(chain: str, mode: str) -> None:
    from langchain_core.messages.utils import count_tokens_approximately
    from langchain_core.tools import StructuredTool

    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.middlewares.model_response import last_ai_message
    from deerflow.agents.middlewares.tool_error_handling_middleware import build_subagent_runtime_middlewares
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig

    app_config = AppConfig(
        models=[ModelConfig(name="primary", use="langchain_openai:ChatOpenAI", model="primary", context_window=None, max_tokens=256)],
        sandbox=SandboxConfig(use="test"),
    )
    if chain == "lead":
        stack = build_middlewares(config={"configurable": {}}, model_name="primary", app_config=app_config)
    else:
        stack = build_subagent_runtime_middlewares(app_config=app_config, model_name="primary")

    llm_mw = next(mw for mw in stack if isinstance(mw, LLMErrorHandlingMiddleware))
    llm_mw.retry_max_attempts = 1

    # ~7,300 tool tokens + ~266 system tokens puts fixed overhead (~7,569) above
    # the 90% safety target (7,372) of an 8,192-token limit, yet dropping old
    # history leaves ~7,589 input tokens + 256 output <= 8,192.
    visible_tools = [StructuredTool.from_function(func=lambda x: x, name=f"visible_tool_{i}", description="d" * 1_900) for i in range(14)]
    system_message = SystemMessage(content="s" * 700)
    messages: list[Any] = []
    for idx in range(8):
        messages.append(HumanMessage(content=f"turn {idx} question " + "q" * 600))
        messages.append(AIMessage(content=f"turn {idx} answer " + "a" * 600))
    messages.append(HumanMessage(content="latest question"))

    delivered_totals: list[int] = []
    provider_limit = 8_192
    output_reserve = 256

    def leaf_sync(request: _FallbackRequest) -> ModelResponse:
        sys_tokens = count_tokens_approximately([request.system_message]) if isinstance(request.system_message, SystemMessage) else 0
        tool_tokens = count_tokens_approximately([], tools=list(request.tools or []))
        total = count_tokens_approximately(request.messages) + sys_tokens + tool_tokens
        delivered_totals.append(total)
        # Confirm test geometry matches the safety-margin-only regime.
        assert sys_tokens + tool_tokens > int(provider_limit * 0.9)
        assert sys_tokens + tool_tokens + count_tokens_approximately([messages[-1]]) + output_reserve <= provider_limit
        if total + output_reserve > provider_limit:
            raise FakeError(
                f"This model's maximum context length is {provider_limit} tokens. However, you requested {total + output_reserve} tokens ({total} in the messages, {output_reserve} in the completion).",
                status_code=400,
                code="context_length_exceeded",
            )
        return ModelResponse(result=[AIMessage(content="recovered")])

    async def leaf_async(request: _FallbackRequest) -> ModelResponse:
        return leaf_sync(request)

    model = SimpleNamespace(model_name="primary", max_tokens=output_reserve)
    req = _FallbackRequest(
        model=model,
        system_message=system_message,
        messages=messages,
        tools=visible_tools,
        model_settings={},
        state={"messages": messages},
        runtime=SimpleNamespace(context={}),
    )
    result = _invoke_middleware_stack(stack, req, leaf_sync, leaf_async, mode=mode)
    final_ai = last_ai_message(result)

    assert final_ai is not None
    assert final_ai.content == "recovered"
    assert len(delivered_totals) == 2
    assert delivered_totals[1] < delivered_totals[0]
    assert delivered_totals[1] + output_reserve <= provider_limit

    # When token-count scaling shows the minimum-history payload still cannot fit
    # the provider limit, do not send a doomed retry.
    doomed_calls: list[int] = []

    def dense_leaf_sync(request: _FallbackRequest) -> ModelResponse:
        sys_tokens = count_tokens_approximately([request.system_message]) if isinstance(request.system_message, SystemMessage) else 0
        tool_tokens = count_tokens_approximately([], tools=list(request.tools or []))
        total = count_tokens_approximately(request.messages) + sys_tokens + tool_tokens
        doomed_calls.append(total)
        # Provider counts 1.5x more tokens than estimator -> scaled ceiling < fixed overhead.
        reported_prompt = int(total * 1.5)
        raise FakeError(
            f"This model's maximum context length is {provider_limit} tokens. However, you requested {reported_prompt + output_reserve} tokens ({reported_prompt} in the messages, {output_reserve} in the completion).",
            status_code=400,
            code="context_length_exceeded",
        )

    async def dense_leaf_async(request: _FallbackRequest) -> ModelResponse:
        return dense_leaf_sync(request)

    doomed_req = _FallbackRequest(
        model=model,
        system_message=system_message,
        messages=messages,
        tools=visible_tools,
        model_settings={},
        state={"messages": messages},
        runtime=SimpleNamespace(context={}),
    )
    doomed_result = _invoke_middleware_stack(stack, doomed_req, dense_leaf_sync, dense_leaf_async, mode=mode)
    doomed_ai = last_ai_message(doomed_result)

    assert doomed_ai is not None
    assert doomed_ai.additional_kwargs.get("error_reason") == "context_overflow"
    assert len(doomed_calls) == 1

    # When only the inner ContextBudgetMiddleware knows the configured output reserve
    # (the error text omits completion tokens and the model object has no max_tokens),
    # a reserve that leaves no room for fixed overhead + active turn blocks a doomed retry.
    tight_reserve_config = AppConfig(
        models=[ModelConfig(name="primary", use="langchain_openai:ChatOpenAI", model="primary", context_window=None, max_tokens=700)],
        sandbox=SandboxConfig(use="test"),
    )
    tight_stack = build_middlewares(config={"configurable": {}}, model_name="primary", app_config=tight_reserve_config) if chain == "lead" else build_subagent_runtime_middlewares(app_config=tight_reserve_config, model_name="primary")
    next(mw for mw in tight_stack if isinstance(mw, LLMErrorHandlingMiddleware)).retry_max_attempts = 1
    reserve_blocked_calls: list[int] = []

    def reserve_blocked_sync(request: _FallbackRequest) -> ModelResponse:
        reserve_blocked_calls.append(len(request.messages))
        raise FakeError(
            f"This model's maximum context length is {provider_limit} tokens.",
            status_code=400,
            code="context_length_exceeded",
        )

    async def reserve_blocked_async(request: _FallbackRequest) -> ModelResponse:
        return reserve_blocked_sync(request)

    reserve_req = _FallbackRequest(
        model=_FallbackModel("primary"),
        system_message=system_message,
        messages=messages,
        tools=visible_tools,
        model_settings={},
        state={"messages": messages},
        runtime=SimpleNamespace(context={}),
    )
    reserve_result = _invoke_middleware_stack(tight_stack, reserve_req, reserve_blocked_sync, reserve_blocked_async, mode=mode)
    reserve_ai = last_ai_message(reserve_result)

    assert reserve_ai is not None
    assert reserve_ai.additional_kwargs.get("error_reason") == "context_overflow"
    assert len(reserve_blocked_calls) == 1


@pytest.mark.parametrize("chain", ["lead", "subagent"])
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_unknown_limit_overflow_keeps_original_60_percent_total_target_when_attainable(chain: str, mode: str) -> None:
    from langchain_core.messages.utils import count_tokens_approximately

    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.middlewares.model_response import last_ai_message
    from deerflow.agents.middlewares.tool_error_handling_middleware import build_subagent_runtime_middlewares
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig

    app_config = AppConfig(
        models=[ModelConfig(name="primary", use="langchain_openai:ChatOpenAI", model="primary", context_window=None)],
        sandbox=SandboxConfig(use="test"),
    )
    if chain == "lead":
        stack = build_middlewares(config={"configurable": {}}, model_name="primary", app_config=app_config)
    else:
        stack = build_subagent_runtime_middlewares(app_config=app_config, model_name="primary")

    llm_mw = next(mw for mw in stack if isinstance(mw, LLMErrorHandlingMiddleware))
    llm_mw.retry_max_attempts = 1

    # ~4,007-token system prompt + 10 old exchanges (~8,247 tokens total) against
    # a simulated 6,000-token window with no numeric limit in the error message.
    # 60% of total (~4,948) fits the protected active turn and succeeds (~4,871 <= 6,000),
    # whereas scaling only conversation and adding fixed overhead back (~6,342) fails.
    system_message = SystemMessage(content="s" * 16_010)
    messages: list[Any] = []
    for idx in range(10):
        messages.append(HumanMessage(content=f"question {idx} " + "x" * 820))
        messages.append(AIMessage(content=f"answer {idx} " + "y" * 820))
    messages.append(HumanMessage(content="latest question"))

    delivered_totals: list[int] = []

    def leaf_sync(request: _FallbackRequest) -> ModelResponse:
        sys_tokens = count_tokens_approximately([request.system_message]) if isinstance(request.system_message, SystemMessage) else 0
        total = count_tokens_approximately(request.messages) + sys_tokens
        delivered_totals.append(total)
        if total > 6_000:
            raise FakeError("context_length_exceeded", status_code=400, code="context_length_exceeded")
        return ModelResponse(result=[AIMessage(content="recovered")])

    async def leaf_async(request: _FallbackRequest) -> ModelResponse:
        return leaf_sync(request)

    req = _FallbackRequest(
        model=_FallbackModel("primary"),
        system_message=system_message,
        messages=messages,
        tools=[],
        model_settings={},
        state={"messages": messages},
        runtime=SimpleNamespace(context={}),
    )
    result = _invoke_middleware_stack(stack, req, leaf_sync, leaf_async, mode=mode)
    final_ai = last_ai_message(result)

    assert final_ai is not None
    assert final_ai.content == "recovered"
    assert len(delivered_totals) == 2
    assert delivered_totals[0] > 8_000
    assert delivered_totals[1] <= int(delivered_totals[0] * 0.6)
    assert delivered_totals[1] <= 6_000


@pytest.mark.parametrize("chain", ["lead", "subagent"])
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_overflow_retry_recovers_with_usage_metadata_active_turn_and_passthrough_custom_tools(chain: str, mode: str) -> None:
    from langchain_core.messages import ToolMessage
    from langchain_core.messages.utils import count_tokens_approximately

    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.middlewares.model_response import last_ai_message
    from deerflow.agents.middlewares.tool_error_handling_middleware import build_subagent_runtime_middlewares
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig

    app_config = AppConfig(
        models=[ModelConfig(name="primary", use="langchain_openai:ChatOpenAI", model="primary", context_window=None, max_tokens=1_500)],
        sandbox=SandboxConfig(use="test"),
    )
    stack = build_middlewares(config={"configurable": {}}, model_name="primary", app_config=app_config) if chain == "lead" else build_subagent_runtime_middlewares(app_config=app_config, model_name="primary")
    next(mw for mw in stack if isinstance(mw, LLMErrorHandlingMiddleware)).retry_max_attempts = 1

    # Active turn carries provider usage_metadata on its AIMessage followed by a
    # large ToolMessage. Dropping old history shrinks the prefix before that AI
    # message; overflow recovery must stay monotonic instead of jumping the
    # usage_metadata scale factor to 1.25x and refusing to retry.
    messages: list[Any] = [
        HumanMessage(content="old question " + "o" * 2_000),
        AIMessage(content="old answer " + "r" * 2_000),
        HumanMessage(content="active question " + "q" * 4_000),
        AIMessage(
            content="active plan " + "p" * 4_000,
            tool_calls=[{"id": "call-1", "name": "read_file", "args": {}}],
            response_metadata={"model_provider": "openai"},
            usage_metadata={"input_tokens": 2_000, "output_tokens": 1_000, "total_tokens": 3_000},
        ),
        ToolMessage(content="tool output " + "t" * 32_000, tool_call_id="call-1", name="read_file"),
    ]
    delivered_counts: list[tuple[int, int]] = []

    def leaf_sync(request: _FallbackRequest) -> ModelResponse:
        sys_tokens = count_tokens_approximately([request.system_message]) if isinstance(request.system_message, SystemMessage) else 0
        total = count_tokens_approximately(request.messages) + sys_tokens
        delivered_counts.append((len(request.messages), total))
        if total + 1_500 > 12_000:
            raise FakeError(
                f"This model's maximum context length is 12000 tokens. However, you requested {total + 1_500} tokens ({total} in the messages, 1500 in the completion).",
                status_code=400,
                code="context_length_exceeded",
            )
        return ModelResponse(result=[AIMessage(content="recovered-usage")])

    async def leaf_async(request: _FallbackRequest) -> ModelResponse:
        return leaf_sync(request)

    req = _FallbackRequest(
        model=SimpleNamespace(model_name="primary", max_tokens=1_500),
        system_message=None,
        messages=messages,
        tools=[],
        model_settings={},
        state={"messages": messages},
        runtime=SimpleNamespace(context={}),
    )
    res = _invoke_middleware_stack(stack, req, leaf_sync, leaf_async, mode=mode)
    final_ai = last_ai_message(res)
    assert final_ai is not None
    assert final_ai.content == "recovered-usage"
    assert len(delivered_counts) == 2
    assert delivered_counts[1][0] < delivered_counts[0][0]
    assert delivered_counts[1][1] + 1_500 <= 12_000

    # With context_window=None, ContextBudgetMiddleware remains a passthrough
    # even under LLMErrorHandlingMiddleware and does not crash on non-JSON-serializable
    # provider tool dicts.
    passthrough_calls: list[int] = []

    def passthrough_sync(request: _FallbackRequest) -> ModelResponse:
        passthrough_calls.append(len(request.messages))
        return ModelResponse(result=[AIMessage(content="passthrough-ok")])

    async def passthrough_async(request: _FallbackRequest) -> ModelResponse:
        return passthrough_sync(request)

    passthrough_req = _FallbackRequest(
        model=SimpleNamespace(model_name="primary", max_tokens=1_500),
        system_message=None,
        messages=[HumanMessage(content="hi")],
        tools=[{"type": "custom_provider_tool", "opaque": object()}],
        model_settings={},
        state={"messages": [HumanMessage(content="hi")]},
        runtime=SimpleNamespace(context={}),
    )
    passthrough_res = _invoke_middleware_stack(stack, passthrough_req, passthrough_sync, passthrough_async, mode=mode)
    passthrough_ai = last_ai_message(passthrough_res)
    assert passthrough_ai is not None
    assert passthrough_ai.content == "passthrough-ok"
    assert passthrough_calls == [1]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_primary_only_inner_budget_does_not_leak_primary_output_reserve_onto_fallback_overflow(mode: str) -> None:
    from deerflow.agents.middlewares.context_budget_middleware import ContextBudgetMiddleware
    from deerflow.models.fallbacks import ModelFallback

    primary_model = _FallbackModel("primary")
    small_model = _FallbackModel("small-backup")
    small_fb = ModelFallback("small-backup", small_model, context_window=12_000, output_cap=None)

    llm_mw = _build_middleware(retry_max_attempts=1)
    llm_mw.primary_model_name = "primary"
    llm_mw.fallback_models = (small_fb,)
    # Primary declares a huge output reserve (16,384) larger than small_fb's 8,192 provider limit.
    primary_only_budget = ContextBudgetMiddleware(200_000, output_reserve_tokens=16_384)

    messages = [
        HumanMessage(content="old question " + "x" * 16_000),
        AIMessage(content="old answer " + "y" * 16_000),
        HumanMessage(content="short question"),
    ]
    seen_fallback_lengths: list[int] = []

    def leaf_sync(request: _FallbackRequest) -> AIMessage:
        if request.model is primary_model:
            raise FakeError("primary unavailable", status_code=503)
        seen_fallback_lengths.append(len(request.messages))
        if len(seen_fallback_lengths) == 1:
            raise FakeError("This model's maximum context length is 8192 tokens.", status_code=400, code="context_length_exceeded")
        return AIMessage(content="fallback-recovered")

    async def leaf_async(request: _FallbackRequest) -> AIMessage:
        return leaf_sync(request)

    req = _FallbackRequest(model=primary_model, messages=messages, runtime=SimpleNamespace(context={}))
    if mode == "sync":
        out = llm_mw.wrap_model_call(req, lambda r: primary_only_budget.wrap_model_call(r, leaf_sync))
    else:
        out = asyncio.run(llm_mw.awrap_model_call(req, lambda r: primary_only_budget.awrap_model_call(r, leaf_async)))

    assert out.content == "fallback-recovered"
    assert len(seen_fallback_lengths) == 2
    assert seen_fallback_lengths[1] < seen_fallback_lengths[0]
