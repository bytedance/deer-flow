"""OpenAI-compatible adapters that preserve structured response failures."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Mapping
from typing import Any, Self

from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_openai import ChatOpenAI
from pydantic import ModelWrapValidatorHandler, model_validator

from deerflow.models.openai_connections import per_loop_client_for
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


def _openai_tool_schema(tool: Any) -> Any:
    """Keep the edit-mode constraint local on endpoints that reject root oneOf (#9434)."""
    if not isinstance(tool, dict) or tool.get("type") != "function":
        return tool
    # Chat Completions nests the declaration, Responses sends it inline.
    function = tool.get("function", tool)
    if not isinstance(function, dict) or function.get("name") != "str_replace":
        return tool
    params = function.get("parameters")
    if not isinstance(params, dict) or params.get("type") != "object" or "oneOf" not in params:
        return tool
    properties = params.get("properties")
    if not isinstance(properties, dict) or not {"path", "old_str", "new_str", "edits"} <= properties.keys():
        return tool

    # The caller may reuse the schema for approval or another provider. The
    # sandbox still validates the single-edit and batch forms at execution.
    declaration = {**function, "parameters": {key: value for key, value in params.items() if key != "oneOf"}}
    return declaration if function is tool else {**tool, "function": declaration}


def _with_explicit_strict(tool: Any) -> Any:
    """State ``strict: false`` on a Responses function tool whose caller chose nothing.

    Responses reads a missing ``strict`` as "strict if the schema allows it", Chat
    Completions reads it as false. In strict mode a model can write blanks into the
    arguments without end, and the stream timeout does not see that.
    """
    if not isinstance(tool, dict) or tool.get("type") != "function" or "strict" in tool:
        return tool
    return {**tool, "strict": False}


class GuardedChatOpenAI(OpenAIEmptyChoicesMixin, OpenAIStreamTruncationMixin, ChatOpenAI):
    """ChatOpenAI with connections per event loop, and typed handling for empty choices and truncated tool-call streams."""

    @model_validator(mode="wrap")
    @classmethod
    def _separate_connections_per_loop(cls, values: Any, build: ModelWrapValidatorHandler[Self]) -> Self:
        settings = values if isinstance(values, Mapping) else getattr(values, "__dict__", {})
        # LangChain also accepts settings inside ``model_kwargs``.
        extra = settings.get("model_kwargs")
        settings = {**(extra if isinstance(extra, Mapping) else {}), **settings}
        model = build(values)
        # LangChain has now filled in both clients. One that is still the given one is the caller's choice.
        chosen = any(settings.get(name) is not None and settings[name] is getattr(model, name) for name in ("async_client", "root_async_client"))
        if not chosen and (client := per_loop_client_for(model)) is not None:
            model.root_async_client = model.root_async_client.with_options(http_client=client)
            model.async_client = model.root_async_client.chat.completions
        return model

    def _get_request_payload(self, input_: LanguageModelInput, *, stop: list[str] | None = None, **kwargs: Any) -> dict:
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        if tools := payload.get("tools"):
            tools = [_openai_tool_schema(tool) for tool in tools]
            # Only a Responses payload has ``input``.
            payload["tools"] = [_with_explicit_strict(tool) for tool in tools] if "input" in payload else tools
        return payload
