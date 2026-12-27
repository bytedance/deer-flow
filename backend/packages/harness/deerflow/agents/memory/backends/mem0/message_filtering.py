"""Message filtering for the mem0 write path -- self-contained mirror of
DeerMem's ``filter_messages_for_memory`` rules (the portability rule forbids
importing across backend folders, so the logic is duplicated, not shared).

Keeps: visible user inputs, well-formed human clarification answers, and final
assistant responses. Drops: framework-internal ``hide_from_ui`` messages,
tool-call AI messages, tool outputs, empty/upload-only turns.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import copy
from typing import Any

_UPLOAD_OPENING_RE = re.compile(r"<current_uploads>", re.IGNORECASE)
_UPLOAD_CLOSING_RE = re.compile(r"</current_uploads>\n*", re.IGNORECASE)
_CLIENT_TOOL_CALL_BLOCKS = ("tool_use", "function_call", "custom_tool_call", "tool_call", "tool_call_chunk", "invalid_tool_call")


def _remove_tag_blocks(text: str, opening: re.Pattern[str], closing: re.Pattern[str]) -> str:
    r"""Remove each block from ``opening`` to the first ``closing`` after it.

    The result is what ``re.sub(opening + r"[\s\S]*?" + closing, "", text)``
    returns, in linear time. That lazy pattern scans to the end of the text from
    every opening that is never closed, so many unclosed openings take quadratic
    time. When one opening has no closing after it, no later opening has one
    either, so the scan stops there.
    """
    parts: list[str] = []
    kept_from = 0
    while (start := opening.search(text, kept_from)) is not None:
        end = closing.search(text, start.end())
        if end is None:
            break
        parts.append(text[kept_from : start.start()])
        kept_from = end.end()
    parts.append(text[kept_from:])
    return "".join(parts)


def extract_message_text(message: Any) -> str:
    """Extract plain text from message content (str or content-block list)."""
    content = getattr(message, "content", "")
    if content is None:
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return " ".join(parts)
    return str(content)


def _non_empty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _is_human_clarification_response(additional_kwargs: Any) -> bool:
    """Structural check for a user-authored clarification answer carried in a
    hidden message (mirrors DeerMem's host-agnostic fallback)."""
    if not isinstance(additional_kwargs, Mapping):
        return False
    raw = additional_kwargs.get("human_input_response")
    if not isinstance(raw, Mapping):
        return False
    if raw.get("version") != 1 or raw.get("kind") != "human_input_response":
        return False
    if _non_empty_str(raw.get("source")) is None or _non_empty_str(raw.get("request_id")) is None or _non_empty_str(raw.get("value")) is None:
        return False
    response_kind = raw.get("response_kind")
    if response_kind == "text":
        return True
    if response_kind == "option":
        return _non_empty_str(raw.get("option_id")) is not None
    return False


def filter_messages_for_memory(messages: list[Any]) -> list[Any]:
    """Keep only user inputs and final assistant responses."""
    filtered: list[Any] = []
    skip_next_ai = False
    for msg in messages:
        msg_type = getattr(msg, "type", None)
        if msg_type == "human":
            additional_kwargs = getattr(msg, "additional_kwargs", {}) or {}
            if additional_kwargs.get("hide_from_ui") and not _is_human_clarification_response(additional_kwargs):
                continue
            text = extract_message_text(msg)
            if "<current_uploads>" in text.lower():
                stripped = _remove_tag_blocks(text, _UPLOAD_OPENING_RE, _UPLOAD_CLOSING_RE).strip()
                if not stripped:
                    # Upload-only turn: the following AI ack carries no user content.
                    skip_next_ai = True
                    continue
                clean_msg = copy(msg)
                clean_msg.content = stripped
                filtered.append(clean_msg)
                skip_next_ai = False
            else:
                filtered.append(msg)
                skip_next_ai = False
        elif msg_type == "ai":
            # Invalid/provider-raw calls are still tool turns, not final replies.
            additional_kwargs = getattr(msg, "additional_kwargs", {}) or {}
            if getattr(msg, "tool_calls", None) or getattr(msg, "invalid_tool_calls", None) or additional_kwargs.get("tool_calls") or additional_kwargs.get("function_call"):
                continue
            # Restored messages can carry a client call only in content. Server-side tools can accompany a final reply.
            content = getattr(msg, "content", None)
            if isinstance(content, list) and any(isinstance(block, Mapping) and block.get("type") in _CLIENT_TOOL_CALL_BLOCKS for block in content):
                continue
            if skip_next_ai:
                skip_next_ai = False
                continue
            filtered.append(msg)
    return filtered
