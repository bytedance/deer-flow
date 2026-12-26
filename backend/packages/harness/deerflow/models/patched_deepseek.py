"""Patched ChatDeepSeek that preserves reasoning_content in multi-turn conversations.

This module provides a patched version of ChatDeepSeek that properly handles
reasoning_content when sending messages back to the API. The original implementation
stores reasoning_content in additional_kwargs but doesn't include it when making
subsequent API calls, which causes errors with APIs that require reasoning_content
on all assistant messages when thinking mode is enabled.
"""

import json
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

import openai
from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_deepseek import ChatDeepSeek

from deerflow.config.managed_model_providers import MOONSHOT_K31_MODELS
from deerflow.models.assistant_payload_replay import restore_assistant_payloads, restore_reasoning_content
from deerflow.models.openai_response import OpenAIEmptyChoicesMixin, OpenAIStreamTruncationMixin


def _is_moonshot_k31_request(api_base: str | None, payload: dict[str, Any]) -> bool:
    """Match the official endpoint and model that the SDK will actually send."""
    extra_body = payload.get("extra_body")
    model = extra_body.get("model", payload.get("model")) if isinstance(extra_body, Mapping) else payload.get("model")
    if not isinstance(model, str) or model not in MOONSHOT_K31_MODELS:
        return False
    try:
        endpoint = urlsplit(api_base or "")
        return endpoint.scheme == "https" and endpoint.hostname == "api.moonshot.cn" and endpoint.port in (None, 443) and endpoint.path.rstrip("/") == "/v1"
    except ValueError:
        return False


def _normalize_moonshot_k31_payload(payload: dict[str, Any]) -> None:
    """Let K3.1 supply its fixed sampling values; it accepts no thinking switch."""
    omitted = {"thinking", "temperature", "top_p", "n", "presence_penalty", "frequency_penalty"}
    for key in omitted:
        payload.pop(key, None)
    extra_body = payload.get("extra_body")
    if isinstance(extra_body, Mapping):
        # The SDK merges extra_body last. Copy it to preserve caller-owned values.
        payload["extra_body"] = {key: value for key, value in extra_body.items() if key not in omitted}


def _thinking_enabled(*sources: Any) -> bool:
    """Return whether the request explicitly enables DeepSeek thinking mode."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        thinking = source.get("thinking")
        if isinstance(thinking, dict) and thinking.get("type") == "enabled":
            return True
        extra_body = source.get("extra_body")
        if isinstance(extra_body, dict):
            nested = extra_body.get("thinking")
            if isinstance(nested, dict) and nested.get("type") == "enabled":
                return True
    return False


def _is_json_serializable(value: Any) -> bool:
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return False
    return True


def _sanitize_structured_tool_calls(tool_calls: Any) -> tuple[list[dict[str, Any]], bool]:
    if not isinstance(tool_calls, Sequence) or isinstance(tool_calls, (str, bytes)):
        return [], tool_calls is not None
    sanitized: list[dict[str, Any]] = []
    changed = not isinstance(tool_calls, list)
    for tool_call in tool_calls:
        if not isinstance(tool_call, Mapping):
            changed = True
            continue
        tc_id = tool_call.get("id")
        tc_name = tool_call.get("name")
        if not isinstance(tc_id, str) or not tc_id.strip():
            changed = True
            continue
        if not isinstance(tc_name, str) or not tc_name.strip():
            changed = True
            continue
        if "args" not in tool_call or not _is_json_serializable(tool_call["args"]):
            changed = True
            continue
        sanitized.append(dict(tool_call) if not isinstance(tool_call, dict) else tool_call)
    return sanitized, changed


def _sanitize_invalid_tool_calls(invalid_tool_calls: Any) -> tuple[list[dict[str, Any]], bool]:
    if not isinstance(invalid_tool_calls, Sequence) or isinstance(invalid_tool_calls, (str, bytes)):
        return [], invalid_tool_calls is not None
    sanitized: list[dict[str, Any]] = []
    changed = not isinstance(invalid_tool_calls, list)
    for tool_call in invalid_tool_calls:
        if not isinstance(tool_call, Mapping):
            changed = True
            continue
        tc_id = tool_call.get("id")
        tc_name = tool_call.get("name")
        if not isinstance(tc_id, str) or not tc_id.strip():
            changed = True
            continue
        if not isinstance(tc_name, str) or not tc_name.strip():
            changed = True
            continue
        if "args" not in tool_call:
            changed = True
            continue
        tc_args = tool_call["args"]
        if tc_args is None:
            sanitized.append({**tool_call, "args": "{}"})
            changed = True
            continue
        if not isinstance(tc_args, str):
            changed = True
            continue
        sanitized.append(dict(tool_call) if not isinstance(tool_call, dict) else tool_call)
    return sanitized, changed


def _sanitize_raw_tool_calls(raw_tool_calls: Any) -> tuple[list[dict[str, Any]], bool]:
    if not isinstance(raw_tool_calls, Sequence) or isinstance(raw_tool_calls, (str, bytes)):
        return [], True
    sanitized: list[dict[str, Any]] = []
    changed = not isinstance(raw_tool_calls, list)
    for tool_call in raw_tool_calls:
        if not isinstance(tool_call, Mapping):
            changed = True
            continue
        tc_id = tool_call.get("id")
        if not isinstance(tc_id, str) or not tc_id.strip():
            changed = True
            continue
        if tool_call.get("type", "function") != "function":
            changed = True
            continue
        function = tool_call.get("function")
        if not isinstance(function, Mapping):
            changed = True
            continue
        fn_name = function.get("name")
        fn_args = function.get("arguments")
        if not isinstance(fn_name, str) or not fn_name.strip() or not isinstance(fn_args, str):
            changed = True
            continue
        if "type" not in tool_call or not isinstance(tool_call, dict) or not isinstance(function, dict):
            sanitized.append({**tool_call, "type": "function", "function": dict(function)})
            changed = True
            continue
        sanitized.append(tool_call)
    return sanitized, changed


def _sanitize_deepseek_message_for_request(message: BaseMessage) -> BaseMessage:
    """Drop unserializable tool-call entries per item so valid siblings stay paired."""
    if not isinstance(message, AIMessage):
        return message

    update: dict[str, Any] = {}

    if message.tool_calls:
        sanitized_calls, calls_changed = _sanitize_structured_tool_calls(message.tool_calls)
        if calls_changed:
            update["tool_calls"] = sanitized_calls
    elif message.tool_calls is not None and not isinstance(message.tool_calls, list):
        update["tool_calls"] = []

    if message.invalid_tool_calls:
        sanitized_invalid, invalid_changed = _sanitize_invalid_tool_calls(message.invalid_tool_calls)
        if invalid_changed:
            update["invalid_tool_calls"] = sanitized_invalid
    elif message.invalid_tool_calls is not None and not isinstance(message.invalid_tool_calls, list):
        update["invalid_tool_calls"] = []

    additional_kwargs = message.additional_kwargs or {}
    if isinstance(additional_kwargs, Mapping) and "tool_calls" in additional_kwargs:
        sanitized_raw, raw_changed = _sanitize_raw_tool_calls(additional_kwargs["tool_calls"])
        if not sanitized_raw:
            updated_kwargs = dict(additional_kwargs)
            updated_kwargs.pop("tool_calls", None)
            update["additional_kwargs"] = updated_kwargs
        elif raw_changed:
            update["additional_kwargs"] = {**additional_kwargs, "tool_calls": sanitized_raw}

    if not update:
        return message
    return message.model_copy(update=update)


def _has_assistant_tool_calls(message: AIMessage) -> bool:
    """Return whether a sanitized AIMessage carries surviving tool calls."""
    if message.tool_calls or message.invalid_tool_calls:
        return True
    raw_tool_calls = (message.additional_kwargs or {}).get("tool_calls")
    return isinstance(raw_tool_calls, list) and bool(raw_tool_calls)


def _is_plain_error_fallback_assistant(message: BaseMessage) -> bool:
    """Return whether a message is a text-only error fallback AIMessage.

    Fallback messages that still carry surviving tool calls must stay in the
    request so synthetic ToolMessages injected by DanglingToolCallMiddleware
    remain paired.
    """
    if not isinstance(message, AIMessage):
        return False
    if not (message.additional_kwargs or {}).get("deerflow_error_fallback"):
        return False
    return not _has_assistant_tool_calls(message)


def _extract_mapping_tool_call_ids(container: Any) -> set[str]:
    if not isinstance(container, Sequence) or isinstance(container, (str, bytes)):
        return set()
    ids: set[str] = set()
    for item in container:
        if not isinstance(item, Mapping):
            continue
        call_id = item.get("id")
        if isinstance(call_id, str) and call_id.strip():
            ids.add(call_id)
    return ids


def _all_assistant_tool_call_ids(message: AIMessage) -> set[str]:
    additional_kwargs = message.additional_kwargs or {}
    raw_tool_calls = additional_kwargs.get("tool_calls") if isinstance(additional_kwargs, Mapping) else None
    return _extract_mapping_tool_call_ids(message.tool_calls) | _extract_mapping_tool_call_ids(message.invalid_tool_calls) | _extract_mapping_tool_call_ids(raw_tool_calls)


def _serialized_assistant_tool_call_ids(message: AIMessage) -> set[str]:
    if message.tool_calls or message.invalid_tool_calls:
        return _extract_mapping_tool_call_ids(message.tool_calls) | _extract_mapping_tool_call_ids(message.invalid_tool_calls)
    additional_kwargs = message.additional_kwargs or {}
    raw_tool_calls = additional_kwargs.get("tool_calls") if isinstance(additional_kwargs, Mapping) else None
    return _extract_mapping_tool_call_ids(raw_tool_calls)


def _prepare_deepseek_request_messages(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """Sanitize assistant tool calls and drop trailing ToolMessages for removed calls.

    When callers invoke PatchedChatDeepSeek directly without DanglingToolCallMiddleware,
    stripping a malformed call or removing a fallback AIMessage would otherwise leave
    matching ToolMessages from the same turn orphaned on the wire.
    """
    prepared: list[BaseMessage] = []
    dropped_tool_call_ids: set[str] = set()

    for message in messages:
        if isinstance(message, ToolMessage):
            if message.tool_call_id in dropped_tool_call_ids:
                continue
            prepared.append(message)
            continue

        dropped_tool_call_ids = set()
        if not isinstance(message, AIMessage):
            prepared.append(message)
            continue

        original_ids = _all_assistant_tool_call_ids(message)
        sanitized = _sanitize_deepseek_message_for_request(message)
        if _is_plain_error_fallback_assistant(sanitized):
            dropped_tool_call_ids = original_ids
            continue

        dropped_tool_call_ids = original_ids - _serialized_assistant_tool_call_ids(sanitized)
        prepared.append(sanitized)

    return prepared


def _restore_deepseek_assistant_payload(
    payload_msg: dict[str, Any],
    orig_msg: AIMessage,
    *,
    thinking_enabled: bool,
) -> None:
    """Restore assistant history and required thinking-mode placeholders."""
    restore_reasoning_content(payload_msg, orig_msg)
    has_tool_calls = bool(payload_msg.get("tool_calls"))
    if has_tool_calls and payload_msg.get("content") is None:
        # DeepSeek requires an empty string, rather than null, for tool-call history.
        payload_msg["content"] = ""
    if thinking_enabled and has_tool_calls and "reasoning_content" not in payload_msg:
        # Thinking-mode tool turns require this field even when no reasoning was emitted.
        payload_msg["reasoning_content"] = ""


def _native_cache_read(usage: Any) -> int | None:
    """Read DeepSeek's native cache count only when no standard count was sent."""
    if isinstance(usage, openai.BaseModel):
        usage = usage.model_dump()
    if not isinstance(usage, Mapping):
        return None
    details = usage.get("prompt_tokens_details")
    if isinstance(details, Mapping) and details.get("cached_tokens") is not None:
        return None
    cached = usage.get("prompt_cache_hit_tokens")
    prompt = usage.get("prompt_tokens")
    if type(cached) is int and type(prompt) is int and 0 <= cached <= prompt:
        return cached
    return None


class GuardedChatDeepSeek(OpenAIEmptyChoicesMixin, OpenAIStreamTruncationMixin, ChatDeepSeek):
    """DeepSeek response guards and native prompt-cache usage normalization.

    Carries the same guards as ``GuardedChatOpenAI``, including the marker for a
    stream cut mid tool call, because ``ChatDeepSeek`` is a separate
    ``BaseChatOpenAI`` subclass, not a ``ChatOpenAI`` one.
    """

    def _create_chat_result(self, response: dict | openai.BaseModel, generation_info: dict | None = None) -> ChatResult:
        result = super()._create_chat_result(response, generation_info)
        raw_usage = response.get("usage") if isinstance(response, dict) else getattr(response, "usage", None)
        cached = _native_cache_read(raw_usage)
        if cached is not None:
            for generation in result.generations:
                if usage := generation.message.usage_metadata:
                    usage.setdefault("input_token_details", {})["cache_read"] = cached
        return result

    def _convert_chunk_to_generation_chunk(self, chunk: dict, default_chunk_class: type, base_generation_info: dict | None) -> ChatGenerationChunk | None:
        result = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        cached = _native_cache_read(chunk.get("usage"))
        if result is not None and cached is not None and (usage := result.message.usage_metadata):
            usage.setdefault("input_token_details", {})["cache_read"] = cached
        return result


class PatchedChatDeepSeek(GuardedChatDeepSeek):
    """ChatDeepSeek with proper reasoning_content preservation.

    When using thinking/reasoning enabled models, the API expects reasoning_content
    to be present on ALL assistant messages in multi-turn conversations. This patched
    version ensures reasoning_content from additional_kwargs is included in the
    request payload.
    """

    @classmethod
    def is_lc_serializable(cls) -> bool:
        return True

    @property
    def lc_secrets(self) -> dict[str, str]:
        return {"api_key": "DEEPSEEK_API_KEY", "openai_api_key": "DEEPSEEK_API_KEY"}

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict:
        """Get request payload with reasoning_content preserved.

        Overrides the parent method to inject reasoning_content from
        additional_kwargs into assistant messages in the payload.
        """
        original_messages = self._convert_input(input_).to_messages()
        request_messages = _prepare_deepseek_request_messages(original_messages)

        # Call parent to get the base payload
        payload = super()._get_request_payload(request_messages, stop=stop, **kwargs)

        moonshot_k31 = _is_moonshot_k31_request(self.api_base, payload)
        if moonshot_k31:
            _normalize_moonshot_k31_payload(payload)

        request_thinking_enabled = moonshot_k31 or _thinking_enabled(
            payload,
            kwargs,
            {"extra_body": getattr(self, "extra_body", None)},
        )
        restore_assistant_payloads(
            payload.get("messages", []),
            request_messages,
            lambda payload_msg, orig_msg: _restore_deepseek_assistant_payload(
                payload_msg,
                orig_msg,
                thinking_enabled=request_thinking_enabled,
            ),
            flatten_text_blocks=True,
        )

        return payload

    def _create_chat_result(
        self,
        response: dict | openai.BaseModel,
        generation_info: dict | None = None,
    ) -> ChatResult:
        """Preserve Moonshot's ``cache_write_tokens`` in the usage metadata.

        The locked ``langchain-openai==1.2.1`` conversion reads
        ``prompt_tokens_details.cached_tokens`` (mapped to ``cache_read``) but
        not ``cache_write_tokens``, so providers such as Kimi K3.1 lose their
        cache-creation count before it reaches the usage journal (#7426).
        Restore it as ``input_token_details["cache_creation"]`` from the raw
        SDK response.
        """
        result = super()._create_chat_result(response, generation_info)

        if not isinstance(response, openai.BaseModel):
            return result
        prompt_details = getattr(getattr(response, "usage", None), "prompt_tokens_details", None)
        cache_write_tokens = getattr(prompt_details, "cache_write_tokens", None)
        if cache_write_tokens is None:
            return result
        for generation in result.generations:
            usage = getattr(generation.message, "usage_metadata", None)
            if not usage:
                continue
            input_details = usage.setdefault("input_token_details", {})
            input_details["cache_creation"] = cache_write_tokens
        return result

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict,
        default_chunk_class: type,
        base_generation_info: dict | None,
    ) -> ChatGenerationChunk | None:
        """Streaming mirror of ``_create_chat_result``'s cache_write restore.

        Streamed runs (the web UI's ``messages-tuple`` mode) build usage
        metadata in ``_convert_chunk_to_generation_chunk`` ->
        ``_create_usage_metadata``, which ignores ``cache_write_tokens``
        (#7426). Restore it the same way for the final usage chunk.
        """
        generation_chunk = super()._convert_chunk_to_generation_chunk(
            chunk,
            default_chunk_class,
            base_generation_info,
        )
        if generation_chunk is None:
            return None
        prompt_details = ((chunk or {}).get("usage") or {}).get("prompt_tokens_details") or {}
        cache_write_tokens = prompt_details.get("cache_write_tokens")
        if cache_write_tokens is None:
            return generation_chunk
        usage = getattr(generation_chunk.message, "usage_metadata", None)
        if not usage:
            return generation_chunk
        input_details = usage.setdefault("input_token_details", {})
        input_details["cache_creation"] = cache_write_tokens
        return generation_chunk
