"""Shared model response content and termination classification."""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware.types import ExtendedModelResponse
from langchain_core.messages import AIMessage

# Gemini can report a malformed call without returning any call or text.
EMPTY_RESPONSE_RETRY_FINISH_REASONS = (None, "", "stop", "end_turn", "malformed_function_call")


def last_ai_message(response: Any) -> AIMessage | None:
    """Return the last assistant message from a middleware model result."""
    if isinstance(response, ExtendedModelResponse):
        response = response.model_response
    if isinstance(response, AIMessage):
        return response
    result = getattr(response, "result", None)
    if isinstance(result, (list, tuple)):
        return next((message for message in reversed(result) if isinstance(message, AIMessage)), None)
    return None


def has_tool_call_intent(message: AIMessage) -> bool:
    """Return whether parsed or provider-raw tool-call intent is present."""
    if message.tool_calls or getattr(message, "invalid_tool_calls", None):
        return True
    additional_kwargs = message.additional_kwargs or {}
    return bool(additional_kwargs.get("tool_calls") or additional_kwargs.get("function_call"))


def has_visible_content(message: AIMessage) -> bool:
    """Return whether a message contains non-whitespace user-visible text."""
    content = message.content
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list):
        return False

    for block in content:
        if isinstance(block, str) and block.strip():
            return True
        # Probe by equality, not set membership: `type: []` / `type: {}` are
        # legal JSON from a provider, and hashing an unhashable value would
        # raise TypeError out of the middleware chain instead of skipping.
        if not isinstance(block, dict) or block.get("type") not in ("text", "output_text"):
            continue
        text = block.get("text")
        if isinstance(text, str) and text.strip():
            return True
    return False


NON_STOP_EMPTY_FALLBACK_TEMPLATE = "The model provider stopped this response ({reason}) and returned no content. Please rephrase your request or try a different model."


def append_visible_text(message: AIMessage, text: str) -> Any:
    """Append a visible text block without dropping existing content blocks."""
    if isinstance(message.content, list):
        return [*message.content, {"type": "text", "text": text}]
    if isinstance(message.content, str) and message.content.strip():
        return f"{message.content}\n\n{text}"
    return text


def build_unhandled_termination_fallback(message: AIMessage, reason: str) -> AIMessage:
    """Build a visible error-fallback AIMessage for an unhandled empty non-stop reply."""
    text = NON_STOP_EMPTY_FALLBACK_TEMPLATE.format(reason=reason)
    additional_kwargs = dict(message.additional_kwargs or {})
    additional_kwargs.update(
        {
            "deerflow_error_fallback": True,
            "error_type": "FilteredModelResponse" if reason == "content_filter" else "TerminatedModelResponse",
            "error_reason": reason,
            "error_detail": f"Model response stopped with {reason} and no visible content",
        }
    )
    return message.model_copy(
        update={
            "content": append_visible_text(message, text),
            "additional_kwargs": additional_kwargs,
        }
    )


def is_empty_stop_response(response: Any) -> bool:
    """Return whether a model call completed without any content.

    ``LLMErrorHandlingMiddleware`` turns such a response into
    ``EmptyModelResponseError`` and retries the call by running the inner
    model wrappers again. A wrapper that took queued hints out for this call
    puts them back on this response, as it does when the call raises.
    """
    message = last_ai_message(response)
    if message is None:
        return True
    if has_visible_content(message) or has_tool_call_intent(message):
        return False
    return finish_reason(message) in EMPTY_RESPONSE_RETRY_FINISH_REASONS


def finish_reason(message: AIMessage) -> str | None:
    """Read and normalize common provider termination-reason fields.

    Covers OpenAI/Gemini ``finish_reason``, Anthropic ``stop_reason``, native
    Ollama ``done_reason``, and OpenAI Responses ``status == 'incomplete'``
    ``incomplete_details.reason`` (e.g. ``max_output_tokens`` or
    ``content_filter``) so length- and safety-capped replies without visible
    text are handed to the downstream termination middlewares rather than
    retried as empty ``stop`` responses.
    """
    for metadata in (message.response_metadata, message.additional_kwargs):
        if not isinstance(metadata, dict):
            continue
        for field in ("finish_reason", "stop_reason"):
            value = metadata.get(field)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
        done_reason = metadata.get("done_reason")
        if isinstance(done_reason, str) and done_reason.strip().lower() in ("stop", "length"):
            return done_reason.strip().lower()
        if metadata.get("status") == "incomplete":
            details = metadata.get("incomplete_details")
            reason = details.get("reason") if isinstance(details, dict) else None
            if reason in ("max_output_tokens", "content_filter"):
                return reason
    return None
