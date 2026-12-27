"""Canonical projection of checkpoint messages into user-visible conversation turns.

This is the single message-level visibility boundary for checkpoint consumers.
Run-event readers apply their own row/run filtering before reusing this module;
protocol answers and questions remain visible even though their transport is a
hidden HumanMessage or a ToolMessage artifact.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from deerflow_extension_api.provenance import MESSAGE_CONTENT_KIND_KEY, MESSAGE_PRODUCER_KIND_KEY

from deerflow.agents.human_input import extract_unanswered_human_input_request, read_human_input_response
from deerflow.utils.llm_text import strip_think_blocks
from deerflow.utils.messages import SUBAGENT_RESULT_MESSAGE_NAME, SUMMARY_MESSAGE_NAME


@dataclass(frozen=True, slots=True)
class VisibleMessage:
    """One safe, text-only conversation turn."""

    role: Literal["user", "assistant"]
    text: str
    request_id: str | None = None
    kind: Literal["message", "human_input_question", "human_input_response"] = "message"


def _value(message: Any, key: str) -> Any:
    return message.get(key) if isinstance(message, Mapping) else getattr(message, key, None)


def _message_type(message: Any) -> str | None:
    value = _value(message, "type") or _value(message, "role")
    if not isinstance(value, str):
        return None
    return {"user": "human", "assistant": "ai"}.get(value, value)


def _additional_kwargs(message: Any) -> Mapping[str, Any]:
    value = _value(message, "additional_kwargs")
    return value if isinstance(value, Mapping) else {}


def _has_provenance(kwargs: Mapping[str, Any]) -> bool:
    return isinstance(kwargs.get(MESSAGE_CONTENT_KIND_KEY), str) and isinstance(kwargs.get(MESSAGE_PRODUCER_KIND_KEY), str)


def _text_content(content: Any, message_type: str, *, include_provider_text: bool = False) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_types = ["text"]
        if include_provider_text:
            text_types.append("input_text" if message_type == "human" else "output_text")
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping) and block.get("type") in text_types and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return ""


def project_visible_message(message: Any, *, include_provider_text: bool = False) -> VisibleMessage | None:
    """Project one checkpoint/event message, or return ``None`` when hidden.

    Only protocol-owned human-input fields cross the ToolMessage/hidden-message
    boundary. Tool content, interrupt payloads, attachments and reasoning blocks
    are never used as substitutes for missing protocol text.
    """

    message_type = _message_type(message)
    name = _value(message, "name")
    if message_type not in {"human", "ai", "tool"} or isinstance(name, str) and name in {SUMMARY_MESSAGE_NAME, SUBAGENT_RESULT_MESSAGE_NAME}:
        return None
    kwargs = _additional_kwargs(message)
    if _has_provenance(kwargs):
        return None

    if message_type == "human":
        response = read_human_input_response(kwargs)
        if response is not None:
            return VisibleMessage("user", response["value"], response["request_id"], "human_input_response")
    elif message_type == "tool":
        request = extract_unanswered_human_input_request([message], include_details=False)
        if request is not None:
            question = " ".join(request["question"].split())
            if question:
                return VisibleMessage("assistant", question, request["request_id"], "human_input_question")
        return None

    if kwargs.get("hide_from_ui"):
        return None
    content = kwargs.get("original_user_content") if message_type == "human" and isinstance(kwargs.get("original_user_content"), str) else _value(message, "content")
    text = _text_content(content, message_type, include_provider_text=include_provider_text)
    if message_type == "ai":
        text = strip_think_blocks(text)
    if not text.strip():
        return None
    return VisibleMessage("user" if message_type == "human" else "assistant", text)


def project_visible_conversation(messages: Sequence[Any] | None) -> list[VisibleMessage]:
    """Project messages in checkpoint order without changing the source objects."""

    return [visible for message in messages or () if (visible := project_visible_message(message)) is not None]


__all__ = ["VisibleMessage", "project_visible_conversation", "project_visible_message"]
