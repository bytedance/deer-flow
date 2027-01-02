"""Translate message snapshots without invoking provider content translators."""

from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import MISSING, fields
from typing import Any

from langchain_core import messages as lc

from . import messages as native

_BLOCK_TYPES = {
    "text": native.TextBlock,
    "input_text": native.TextBlock,
    "output_text": native.TextBlock,
    "image": native.ImageBlock,
    "image_url": native.ImageBlock,
    "input_image": native.ImageBlock,
    "file": native.FileBlock,
    "input_file": native.FileBlock,
    "document": native.FileBlock,
    "audio": native.AudioBlock,
    "input_audio": native.AudioBlock,
    "thinking": native.ThinkingBlock,
    "redacted_thinking": native.RedactedThinkingBlock,
    "reasoning": native.ReasoningBlock,
    "thought": native.ReasoningBlock,
    "refusal": native.RefusalBlock,
}


def _read_record[T: native._Record](cls: type[T], raw: native.Metadata, **aliases: Any) -> T:
    """Separate native fields from extensions, keeping absent and null distinct."""
    extras = dict(raw)
    values: dict[str, Any] = {}
    omitted = set()
    for item in fields(cls):
        key = item.name
        if key in {"extras", "_omitted"}:
            continue
        if key in raw:
            # An optional null stays in extras so export retains the explicit key.
            if item.default is not None or raw[key] is not None:
                values[key] = extras.pop(key)
        elif aliases.get(key) is not None:
            values[key] = aliases[key]
            omitted.add(key)
        elif item.default is not None:
            omitted.add(key)
            if item.default is MISSING:
                values[key] = None
    return cls(**values, extras=extras, _omitted=frozenset(omitted))


def _write_record(record: native._Record) -> dict[str, Any]:
    result = dict(record.extras)
    for item in fields(record):
        key = item.name
        if key in {"extras", "_omitted"} or key in record._omitted:
            continue
        value = getattr(record, key)
        if value is not None or item.default is not None:
            result[key] = value
    return result


def _read_block(block: str | dict) -> native.ContentBlock:
    if isinstance(block, str):
        return block
    kind = block.get("type")
    cls = _BLOCK_TYPES.get(kind) if isinstance(kind, str) else None
    if cls is None:
        return native.RawContentBlock(block)
    # A vendor may reuse a known type with an incompatible payload.
    if any(item.default is MISSING and item.default_factory is MISSING and not isinstance(block.get(item.name), str) for item in fields(cls)):
        return native.RawContentBlock(block)
    # Expose common fields without flattening the original provider envelope.
    if issubclass(cls, native._MediaBlock):
        source = block.get("source") or block.get("image_url") or block.get("input_audio") or block.get("file")
        nested = source if isinstance(source, Mapping) else {}
        return _read_record(
            cls,
            block,
            url=source if isinstance(source, str) else nested.get("url", block.get("file_url")),
            base64=nested.get("data") if nested.get("type") == "base64" or kind == "input_audio" else nested.get("file_data", block.get("file_data")),
            mime_type=nested.get("media_type", nested.get("mime_type")),
            filename=nested.get("filename", block.get("title")),
        )
    if cls is native.ReasoningBlock or block.get("thought") is True:
        return _read_record(native.ReasoningBlock, block, reasoning=block.get("text"))
    return _read_record(cls, block)


def _write_block(block: native.ContentBlock) -> str | dict:
    if isinstance(block, str):
        return block
    if isinstance(block, native.RawContentBlock):
        return dict(block.data)
    return _write_record(block)


def from_langchain_message(message: lc.BaseMessage) -> native.Message:
    """Snapshot raw fields, including extras that typed model dumps can filter."""
    data = dict(message)
    kind = data.pop("type")
    content = data.pop("content")
    common = {
        "content": content if isinstance(content, str) else tuple(_read_block(block) for block in content),
        "id": data.pop("id"),
        "name": data.pop("name"),
        "additional_kwargs": data.pop("additional_kwargs"),
        "response_metadata": data.pop("response_metadata"),
        "is_chunk": isinstance(message, lc.BaseMessageChunk),
    }
    if isinstance(message, lc.AIMessage):
        usage = data.pop("usage_metadata")
        if isinstance(message, lc.AIMessageChunk):
            common["tool_call_chunks"] = tuple(data.pop("tool_call_chunks"))
            common["chunk_position"] = data.pop("chunk_position")
        return native.AssistantMessage(
            **common,
            tool_calls=tuple(_read_record(native.ToolCall, call) for call in data.pop("tool_calls")),
            invalid_tool_calls=tuple(_read_record(native.InvalidToolCall, call) for call in data.pop("invalid_tool_calls")),
            usage_metadata=_read_record(native.UsageMetadata, usage) if usage is not None else None,
            extras=data,
        )
    if isinstance(message, lc.ToolMessage):
        return native.ToolMessage(**common, tool_call_id=data.pop("tool_call_id"), status=data.pop("status"), artifact=data.pop("artifact"), extras=data)
    if isinstance(message, lc.HumanMessage):
        return native.HumanMessage(**common, extras=data)
    if isinstance(message, lc.SystemMessage):
        return native.SystemMessage(**common, extras=data)
    if isinstance(message, lc.RemoveMessage):
        return native.RemoveMessage(**common, extras=data)
    if isinstance(message, lc.ChatMessage):
        return native.CustomMessage(**common, role=data.pop("role"), extras=data)
    if isinstance(message, lc.FunctionMessage):
        return native.FunctionMessage(**common, extras=data)
    role = data.pop("role") if isinstance(data.get("role"), str) else None
    return native.CustomMessage(**common, role=role, type=kind, extras=data)


def to_langchain_message(message: native.Message) -> lc.BaseMessage:
    """Rehydrate trusted snapshots without re-parsing or merging tool calls."""
    data = {
        "content": message.content if isinstance(message.content, str) else [_write_block(block) for block in message.content],
        "id": message.id,
        "name": message.name,
        "additional_kwargs": message.additional_kwargs,
        "response_metadata": message.response_metadata,
    }
    cls: type[lc.BaseMessage]
    if isinstance(message, native.AssistantMessage):
        cls = lc.AIMessageChunk if message.is_chunk else lc.AIMessage
        data.update(
            tool_calls=[_write_record(call) for call in message.tool_calls],
            invalid_tool_calls=[_write_record(call) for call in message.invalid_tool_calls],
            usage_metadata=_write_record(message.usage_metadata) if message.usage_metadata is not None else None,
        )
        if message.is_chunk:
            data.update(tool_call_chunks=list(message.tool_call_chunks), chunk_position=message.chunk_position)
    elif isinstance(message, native.ToolMessage):
        cls = lc.ToolMessageChunk if message.is_chunk else lc.ToolMessage
        data.update(tool_call_id=message.tool_call_id, status=message.status, artifact=message.artifact)
    elif isinstance(message, native.HumanMessage):
        cls = lc.HumanMessageChunk if message.is_chunk else lc.HumanMessage
    elif isinstance(message, native.SystemMessage):
        cls = lc.SystemMessageChunk if message.is_chunk else lc.SystemMessage
    elif isinstance(message, native.RemoveMessage):
        cls = lc.RemoveMessage
    elif isinstance(message, native.FunctionMessage):
        cls = lc.FunctionMessageChunk if message.is_chunk else lc.FunctionMessage
    elif message.type is None:
        cls = lc.ChatMessageChunk if message.is_chunk else lc.ChatMessage
        data["role"] = message.role
    else:
        cls = lc.BaseMessageChunk if message.is_chunk else lc.BaseMessage
        data["type"] = message.type
        if message.role is not None:
            data["role"] = message.role

    # The normal constructors infer calls from additional_kwargs, discard extra
    # tool fields and recompute parsed calls from chunks. All three are independent
    # in saved history, especially after middleware has edited a message.
    restored = cls.model_construct(**deepcopy(data))
    if message.extras:
        return restored.model_copy(update=deepcopy(dict(message.extras)))
    return restored


def from_langchain_messages(messages: Iterable[lc.BaseMessage]) -> list[native.Message]:
    return [from_langchain_message(message) for message in messages]


def to_langchain_messages(messages: Iterable[native.Message]) -> list[lc.BaseMessage]:
    return [to_langchain_message(message) for message in messages]
