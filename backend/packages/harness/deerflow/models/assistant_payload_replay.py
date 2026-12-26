"""Helpers for replaying provider-specific assistant message fields.

Several provider adapters need to preserve fields that LangChain stores on the
original ``AIMessage`` but drops when serializing request payloads. This module
keeps the assistant-message matching logic shared while letting each provider
decide which fields to restore.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage
from langchain_openai.chat_models.base import _format_message_content

AssistantPayloadRestorer = Callable[[dict[str, Any], AIMessage], None]


def restore_assistant_payloads(
    payload_messages: Sequence[dict[str, Any]],
    original_messages: Sequence[BaseMessage],
    restore: AssistantPayloadRestorer,
    *,
    flatten_text_blocks: bool = False,
) -> None:
    """Restore provider-specific fields onto serialized assistant payloads."""
    ai_messages = [m for m in original_messages if isinstance(m, AIMessage)]
    assistant_payloads = [m for m in payload_messages if m.get("role") == "assistant"]
    used_ai_indexes: set[int] = set()

    for ordinal, payload_msg in enumerate(assistant_payloads):
        ai_msg = _match_ai_message(
            payload_msg,
            ai_messages,
            used_ai_indexes,
            ordinal,
            flatten_text_blocks=flatten_text_blocks,
        )
        if ai_msg is not None:
            restore(payload_msg, ai_msg)


def restore_additional_kwargs_field(payload_msg: dict[str, Any], orig_msg: AIMessage, field_name: str) -> None:
    """Copy a provider-specific ``additional_kwargs`` field onto a payload message."""
    value = orig_msg.additional_kwargs.get(field_name)
    if value is not None:
        payload_msg[field_name] = value


def restore_reasoning_content(payload_msg: dict[str, Any], orig_msg: AIMessage) -> None:
    """Copy provider reasoning content onto a serialized assistant payload."""
    restore_additional_kwargs_field(payload_msg, orig_msg, "reasoning_content")


def _match_ai_message(
    payload_msg: dict[str, Any],
    ai_messages: Sequence[AIMessage],
    used_ai_indexes: set[int],
    fallback_ordinal: int,
    *,
    flatten_text_blocks: bool,
) -> AIMessage | None:
    payload_key = _assistant_signature(payload_msg)
    if payload_key is not None:
        matches = [index for index, ai_msg in enumerate(ai_messages) if index not in used_ai_indexes and _ai_signature(ai_msg, flatten_text_blocks=flatten_text_blocks) == payload_key]
        if len(matches) == 1:
            used_ai_indexes.add(matches[0])
            return ai_messages[matches[0]]

    fallback_index = _next_unused_index_at_or_after(len(ai_messages), used_ai_indexes, fallback_ordinal)
    if fallback_index is not None:
        used_ai_indexes.add(fallback_index)
        return ai_messages[fallback_index]

    return None


def _next_unused_index_at_or_after(count: int, used_ai_indexes: set[int], start: int) -> int | None:
    """Return the next unused AI index at or after ``start``.

    Scanning forward from the payload's ordinal preserves the positional bias of
    the previous behaviour while still recovering when serialization drops or
    reorders messages so the exact ordinal index is already taken. It does not
    wrap to earlier indexes because those messages may be represented by payload
    entries that were already dropped.
    """
    if count == 0 or start >= count:
        return None
    for index in range(start, count):
        if index not in used_ai_indexes:
            return index
    return None


def _sequence_or_empty(value: Any) -> Sequence[Any]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return value
    return ()


def _assistant_signature(payload_msg: dict[str, Any]) -> tuple[str, str] | None:
    return _signature(
        payload_msg.get("content"),
        _tool_call_ids(_sequence_or_empty(payload_msg.get("tool_calls"))),
    )


def _ai_tool_calls(message: AIMessage) -> Sequence[Any]:
    # Mirror langchain_openai._convert_message_to_dict precedence and order.
    if message.tool_calls or message.invalid_tool_calls:
        return [*_sequence_or_empty(message.tool_calls), *_sequence_or_empty(message.invalid_tool_calls)]
    return _sequence_or_empty((message.additional_kwargs or {}).get("tool_calls"))


def _ai_signature(message: AIMessage, *, flatten_text_blocks: bool) -> tuple[str, str] | None:
    tool_call_ids = _tool_call_ids(_ai_tool_calls(message))
    # Mirror langchain_openai._convert_message_to_dict so stripped blocks (e.g.
    # thinking, tool_use) produce the same signature as the serialized payload.
    formatted = _format_message_content(message.content, api="chat/completions", role=message.type)
    if tool_call_ids and not formatted:
        formatted = None
    if flatten_text_blocks and isinstance(formatted, list):
        # Mirror ChatDeepSeek._get_request_payload text-block flattening.
        text_parts = [block.get("text", "") for block in formatted if isinstance(block, dict) and block.get("type") == "text"]
        formatted = "".join(str(part) for part in text_parts) if text_parts else ""
    return _signature(formatted, tool_call_ids)


def _signature(content: Any, tool_call_ids: tuple[str, ...]) -> tuple[str, str] | None:
    if content in (None, "") and not tool_call_ids:
        return None
    # OpenAI serialization converts any falsy content (e.g. "", []) to None when tool_calls are present.
    normalized_content = "" if (tool_call_ids and not content) else content
    return (_stable_repr(normalized_content), "|".join(tool_call_ids))


def _stable_repr(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    except TypeError:
        return repr(value)


def _tool_call_ids(tool_calls: Sequence[Any]) -> tuple[str, ...]:
    ids: list[str] = []
    for tool_call in tool_calls:
        if isinstance(tool_call, dict):
            call_id = tool_call.get("id")
            if isinstance(call_id, str) and call_id:
                ids.append(call_id)
    return tuple(ids)
