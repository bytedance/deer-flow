"""Transcript fixtures for the summarization recall benchmark.

Real or synthetic transcripts are supplied by path. ``load_transcript`` reads
one, converts it to LangChain messages and optionally caps it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage, convert_to_messages, messages_from_dict
from langchain_core.messages.utils import count_tokens_approximately


def to_langchain_messages(raw_messages: list[Any]) -> list[BaseMessage]:
    """Convert stored messages to LangChain messages, strictly.

    Accepts OpenAI-style chat dicts, LangChain dicts (flat, ``messages_to_dict``
    or constructor envelope) and LangChain messages, mixed.
    """
    out: list[BaseMessage] = []
    for i, raw in enumerate(raw_messages):
        try:
            if isinstance(raw, BaseMessage):
                msg = raw
            elif isinstance(raw, dict) and isinstance(raw.get("data"), dict) and "role" not in raw:
                # messages_to_dict / checkpoint shape: {"type": "ai", "data": {...}}
                msg = messages_from_dict([raw])[0]
            elif isinstance(raw, dict):
                # OpenAI chat dicts, flat LangChain dicts and the constructor envelope.
                # Empty OpenAI tool-call arguments ("") are not valid JSON; use "{}".
                calls = []
                for call in raw.get("tool_calls") or []:
                    fn = call.get("function") if isinstance(call, dict) else None
                    if isinstance(fn, dict) and isinstance(fn.get("arguments"), str) and not fn["arguments"].strip():
                        call = {**call, "function": {**fn, "arguments": "{}"}}
                    calls.append(call)
                if calls:
                    raw = {**raw, "tool_calls": calls}
                msg = convert_to_messages([raw])[0]
            else:
                raise TypeError(f"expected a dict or LangChain message, got {type(raw).__name__}")
        except (ValueError, TypeError, KeyError, NotImplementedError) as exc:
            raise ValueError(f"message {i}: {exc}") from exc

        # The benchmark replays agent transcripts; function/remove/chat messages do not belong.
        if not isinstance(msg, (SystemMessage, HumanMessage, AIMessage, ToolMessage)):
            raise ValueError(f"message {i}: unsupported message type {type(msg).__name__}")
        if isinstance(msg, ToolMessage) and not msg.tool_call_id:
            raise ValueError(f"message {i}: tool message needs tool_call_id")
        if isinstance(msg, AIMessage):
            if msg.invalid_tool_calls:
                raise ValueError(f"message {i}: invalid tool calls {msg.invalid_tool_calls!r}")
            for call in msg.tool_calls:
                if not call.get("id") or not call.get("name"):
                    raise ValueError(f"message {i}: tool call needs an id and a name: {call!r}")
        if msg.id is None:
            msg = msg.model_copy(update={"id": f"msg-{i}"})
        out.append(msg)

    # Every tool call has exactly one later result, and every result a call.
    pending: dict[str, int] = {}  # tool call id -> index of the AI message that made it
    seen: set[str] = set()
    for i, msg in enumerate(out):
        if isinstance(msg, AIMessage):
            for call in msg.tool_calls:
                if call["id"] in seen:
                    raise ValueError(f"message {i}: duplicate tool call id {call['id']}")
                seen.add(call["id"])
                pending[call["id"]] = i
        elif isinstance(msg, ToolMessage):
            if pending.pop(msg.tool_call_id, None) is None:
                raise ValueError(f"message {i}: tool result {msg.tool_call_id} has no preceding tool call")
    if pending:
        cid, idx = next(iter(pending.items()))
        raise ValueError(f"message {idx}: tool call {cid} has no tool result")
    return out


def load_transcript(path: str | Path, cap_tokens: int | None = None) -> list[BaseMessage]:
    """Load a transcript JSON ({"messages": [...]} or a list) as LangChain messages."""

    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    msgs = to_langchain_messages(data["messages"] if isinstance(data, dict) else data)
    if cap_tokens is None:
        return msgs
    prefix: list[BaseMessage] = []
    running = 0
    for m in msgs:
        t = count_tokens_approximately([m])
        if running + t > cap_tokens and len(prefix) > 10:
            break
        prefix.append(m)
        running += t
    answered = {m.tool_call_id for m in prefix if isinstance(m, ToolMessage)}
    for i, m in enumerate(prefix):
        if isinstance(m, AIMessage) and any(c["id"] not in answered for c in m.tool_calls):
            return prefix[:i]
    return prefix
