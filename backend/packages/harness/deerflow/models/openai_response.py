"""OpenAI-compatible adapters that preserve structured response failures."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_openai import ChatOpenAI

from deerflow.models.response_errors import STREAM_TRUNCATED_METADATA_KEY, EmptyModelResponseError


class OpenAIEmptyChoicesMixin:
    """Raise a typed error before LangChain indexes an empty choices list."""

    def _create_chat_result(self, response: Any, generation_info: dict | None = None) -> ChatResult:
        choices = response.get("choices") if isinstance(response, dict) else getattr(response, "choices", None)
        if isinstance(choices, (list, tuple)) and not choices:
            raise EmptyModelResponseError("Model returned an HTTP-success response with an empty choices list")
        return super()._create_chat_result(response, generation_info=generation_info)


class _StreamEndTracker:
    """Track whether a streamed reply carried tool calls and whether it finished."""

    def __init__(self) -> None:
        self.saw_tool_call = False
        self.saw_finish_reason = False

    def observe(self, chunk: ChatGenerationChunk) -> None:
        message = chunk.message
        if getattr(message, "tool_call_chunks", None):
            self.saw_tool_call = True
        for metadata in (chunk.generation_info, getattr(message, "response_metadata", None)):
            if not isinstance(metadata, dict):
                continue
            # Chat Completions ends a reply with ``finish_reason``; the Responses
            # API ends it with a terminal event (``response.completed`` /
            # ``response.incomplete``) that LangChain surfaces as ``status``.
            if metadata.get("finish_reason") or metadata.get("status"):
                self.saw_finish_reason = True

    def marker(self) -> ChatGenerationChunk | None:
        if not self.saw_tool_call or self.saw_finish_reason:
            return None
        return ChatGenerationChunk(message=AIMessageChunk(content="", response_metadata={STREAM_TRUNCATED_METADATA_KEY: True}))


class OpenAIStreamTruncationMixin:
    """Mark a streamed reply that ended mid tool call.

    OpenAI-compatible streams close a reply with a chunk that carries
    ``finish_reason`` (Chat Completions) or with a terminal ``response.*`` event
    (Responses API). If the body ends without either (dropped connection, proxy
    timeout, provider crash), the SDK ends iteration silently and LangChain
    completes the partial tool-call JSON while merging the chunks, so the
    truncated call looks complete once it reaches graph state. The marker is
    added here, where the stream is consumed, and
    ``ModelLengthFinishReasonMiddleware`` then drops the tool calls instead of
    running them with partial arguments. See bytedance/deer-flow#8900.
    """

    def _stream(self, *args: Any, **kwargs: Any) -> Iterator[ChatGenerationChunk]:
        tracker = _StreamEndTracker()
        for chunk in super()._stream(*args, **kwargs):
            tracker.observe(chunk)
            yield chunk
        if (marker := tracker.marker()) is not None:
            yield marker

    async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
        tracker = _StreamEndTracker()
        async for chunk in super()._astream(*args, **kwargs):
            tracker.observe(chunk)
            yield chunk
        if (marker := tracker.marker()) is not None:
            yield marker


class GuardedChatOpenAI(OpenAIEmptyChoicesMixin, OpenAIStreamTruncationMixin, ChatOpenAI):
    """ChatOpenAI with typed handling for empty choices and truncated tool-call streams."""
