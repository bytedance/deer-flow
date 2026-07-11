from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from langgraph.errors import GraphBubbleUp

from deerflow.agents.middlewares.llm_error_handling_middleware import (
    LLMErrorHandlingMiddleware,
)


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


def _build_middleware(**attrs: int) -> LLMErrorHandlingMiddleware:
    middleware = LLMErrorHandlingMiddleware()
    for key, value in attrs.items():
        setattr(middleware, key, value)
    return middleware


def test_async_model_call_retries_busy_provider_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=25, retry_cap_delay_ms=25)
    attempts = 0
    waits: list[float] = []
    events: list[dict] = []

    async def fake_sleep(delay: float) -> None:
        waits.append(delay)

    def fake_writer():
        return events.append

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise FakeError("当前服务集群负载较高，请稍后重试，感谢您的耐心等待。 (2064)")
        return AIMessage(content="ok")

    monkeypatch.setattr("asyncio.sleep", fake_sleep)
    monkeypatch.setattr(
        "langgraph.config.get_stream_writer",
        fake_writer,
    )

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(), handler))

    assert isinstance(result, AIMessage)
    assert result.content == "ok"
    assert attempts == 3
    assert waits == [0.025, 0.025]
    assert [event["type"] for event in events] == ["llm_retry", "llm_retry"]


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


def test_sync_model_call_uses_retry_after_header(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=2, retry_base_delay_ms=10, retry_cap_delay_ms=10)
    waits: list[float] = []
    attempts = 0

    def fake_sleep(delay: float) -> None:
        waits.append(delay)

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

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert isinstance(result, AIMessage)
    assert result.content == "ok"
    assert waits == [2.0]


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


# --- context-window / content-policy classification (SDK-adopted) --------------
# The class-name branches require *named* exception classes — FakeError alone will
# not exercise ``exc.__class__.__name__``.


class InternalServerError(Exception):
    """Mimics litellm.InternalServerError by class name only (no litellm import)."""


class ContextWindowExceededError(Exception):
    pass


class LLMContextWindowExceedError(Exception):
    pass


class ContentPolicyViolationError(Exception):
    pass


def test_classify_context_window_wrapped_as_internal_server_error() -> None:
    # The bug: a context-window error wrapped as a 500 was retried 3x pointlessly.
    middleware = _build_middleware()
    exc = InternalServerError("litellm.InternalServerError: prompt is too long: 250000 tokens > 200000")
    assert middleware._classify_error(exc) == (False, "context_window")


@pytest.mark.parametrize("exc_cls", [ContextWindowExceededError, LLMContextWindowExceedError])
def test_classify_context_window_by_exception_name(exc_cls) -> None:
    middleware = _build_middleware()
    exc = exc_cls("no matching text, typed exception")
    assert middleware._classify_error(exc) == (False, "context_window")


def test_plain_internal_server_error_still_transient() -> None:
    # No regression: a generic 500 with no context-window text stays retriable.
    middleware = _build_middleware()
    exc = InternalServerError("upstream connect error or disconnect/reset before headers, 502")
    assert middleware._classify_error(exc) == (True, "transient")


def test_classify_content_policy_by_text_and_by_name() -> None:
    middleware = _build_middleware()
    assert middleware._classify_error(Exception("Output blocked by content filtering policy")) == (
        False,
        "content_policy",
    )
    assert middleware._classify_error(ContentPolicyViolationError("nope")) == (False, "content_policy")


def test_quota_precedence_over_context_window_text() -> None:
    # quota is checked before context_window; a quota error mentioning "context"
    # must still classify as quota.
    middleware = _build_middleware()
    exc = FakeError("insufficient_quota: exceeded context window budget", code="insufficient_quota")
    assert middleware._classify_error(exc) == (False, "quota")


def test_sync_context_window_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=25)
    attempts = 0
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", lambda d: slept.append(d))

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise ContextWindowExceededError("prompt is too long")

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert attempts == 1  # NOT retried
    assert slept == []  # no backoff sleep
    assert isinstance(result, AIMessage)
    assert "context window" in str(result.content).lower()


def test_sync_content_policy_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=25)
    attempts = 0
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", lambda d: slept.append(d))

    def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise ContentPolicyViolationError("output blocked by content filtering policy")

    result = middleware.wrap_model_call(SimpleNamespace(), handler)

    assert attempts == 1  # NOT retried — deterministic rejection
    assert slept == []
    assert isinstance(result, AIMessage)
    assert "content-safety" in str(result.content).lower()


def test_async_context_window_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    middleware = _build_middleware(retry_max_attempts=3, retry_base_delay_ms=25)
    attempts = 0
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    async def handler(_request) -> AIMessage:
        nonlocal attempts
        attempts += 1
        raise InternalServerError("input length and `max_tokens` exceed context limit")

    result = asyncio.run(middleware.awrap_model_call(SimpleNamespace(), handler))

    assert attempts == 1  # NOT retried on the async path either
    assert slept == []
    assert isinstance(result, AIMessage)
    assert "context window" in str(result.content).lower()
