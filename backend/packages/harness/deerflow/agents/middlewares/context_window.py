"""Shared request-view helpers for keeping a model call inside its context window.

Both the error-recovery path (``LLMErrorHandlingMiddleware``) and the proactive
request guard (``ContextBudgetMiddleware``) need the same two primitives: group
history into units that stay consistent when dropped, and rewrite the outbound
request copy without touching stored state.

Nothing here mutates the messages it receives; callers pass request copies.
"""

from __future__ import annotations

import re
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

from deerflow.agents.middlewares.tool_call_args import without_response_chain_id

# Tool results younger than this stay readable; older ones are digested before
# whole turns are dropped, because a synopsis keeps more signal than removing
# the call/result pair outright.
TOOL_OUTPUT_SYNOPSIS_CHARS = 400

_MAX_CONTEXT_LENGTH_RE = re.compile(r"maximum context length(?: is| of)?[: ]+(\d+)", re.IGNORECASE)
_CONTEXT_WINDOW_OF_RE = re.compile(r"context window of[: ]+(\d+)", re.IGNORECASE)
_REQUESTED_SPLIT_RE = re.compile(r"\((\d+) in the messages, (\d+) in the completion\)", re.IGNORECASE)
_REQUESTED_OUTPUT_RE = re.compile(r"requested (\d+) output tokens and your prompt contains at least (\d+) input tokens", re.IGNORECASE)
_MESSAGES_RESULTED_RE = re.compile(r"your messages resulted in (\d+) tokens", re.IGNORECASE)
_OVERFLOW_KEEP_RATIO = 0.6


def parse_provider_limit(exc: BaseException, detail: str) -> int | None:
    """Extract the provider's stated context limit from a rejection, if present."""
    text = f"{detail} {exc}"
    for pattern in (_MAX_CONTEXT_LENGTH_RE, _CONTEXT_WINDOW_OF_RE):
        match = pattern.search(text)
        if match is not None:
            return int(match.group(1))
    return None


def parse_provider_usage(exc: BaseException, detail: str) -> tuple[int | None, int | None]:
    """Return the prompt and completion token counts a rejection reports, if any.

    vLLM, DeepSeek and OpenAI-compatible servers say "you requested N tokens
    (P in the messages, C in the completion)"; newer vLLM says "you requested C
    output tokens and your prompt contains at least P input tokens"; OpenAI's
    older wording is "your messages resulted in P tokens". These are the
    provider's own token counts.
    """
    text = f"{detail} {exc}"
    match = _REQUESTED_SPLIT_RE.search(text)
    if match is not None:
        return int(match.group(1)), int(match.group(2))
    match = _REQUESTED_OUTPUT_RE.search(text)
    if match is not None:
        return int(match.group(2)), int(match.group(1))
    match = _MESSAGES_RESULTED_RE.search(text)
    if match is not None:
        return int(match.group(1)), None
    return None, None


def overflow_target_tokens(exc: BaseException, detail: str, current_tokens: int, *, output_reserve_tokens: int | None = None) -> int:
    """Estimate the input budget to trim toward after a provider overflow.

    The result is in the units of ``current_tokens`` (the approximate count of
    the rejected request), not in provider tokens.

    The provider usually states its own limit ("maximum context length is N");
    aim for 90% of it so the retry leaves room for framing tokens it adds. The
    limit covers prompt and completion together, so the completion the request
    asks for (the model's output cap, or the size the provider reports) is
    reserved when it is larger than that margin. The provider's tokens are not
    the estimator's: Chinese text is about one provider token per character but
    four characters per estimated token. Scale the budget by the reported
    prompt count when available. If the resulting budget would still fit the
    rejected request, use the same 60% target as for an unknown limit.
    """
    limit = parse_provider_limit(exc, detail)
    if limit is None:
        return max(1, int(current_tokens * _OVERFLOW_KEEP_RATIO))
    reported_prompt, reported_completion = parse_provider_usage(exc, detail)
    reserves = [value for value in (output_reserve_tokens, reported_completion) if isinstance(value, int) and value > 0]
    allowed = int(limit * 0.9)
    if reserves:
        allowed = min(allowed, limit - max(reserves))
    if reported_prompt is not None and reported_prompt > 0 and current_tokens > 0:
        allowed = current_tokens * allowed // reported_prompt
    # A provider may report only a lower bound on the prompt size.
    if allowed >= current_tokens:
        return max(1, int(current_tokens * _OVERFLOW_KEEP_RATIO))
    return max(1, allowed)


def system_prompt_tokens(request: Any) -> int:
    """Approximate the static system prompt carried beside the request messages."""
    system_message = getattr(request, "system_message", None)
    return count_tokens_approximately([system_message]) if isinstance(system_message, SystemMessage) else 0


def tool_schema_tokens(tools: Any) -> int:
    """Approximate the bound tool schemas a provider counts against the window.

    Tool definitions travel with every model call and providers count them with
    the prompt, but they are not messages, so trimming history cannot shrink
    them. Each tool is counted on its own, so a schema that cannot be
    serialized is skipped without dropping the rest of the catalog from the
    estimate; a budget estimate must never fail the model call it protects.
    Returns 0 when there are no tools or none can be counted.
    """
    if not isinstance(tools, list) or not tools:
        return 0
    total = 0
    for tool in tools:
        try:
            total += count_tokens_approximately([], tools=[tool])
        except Exception:
            continue
    return total


def message_units(messages: list[Any]) -> list[list[Any]]:
    """Group an assistant tool-call message with the tool results answering it.

    Dropping one half of the pair leaves a request the provider (or the model
    adapter) rejects on malformed history, so the pair moves as one unit.
    """
    units: list[list[Any]] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        unit = [message]
        index += 1
        if isinstance(message, AIMessage) and getattr(message, "tool_calls", None):
            while index < len(messages) and isinstance(messages[index], ToolMessage):
                unit.append(messages[index])
                index += 1
        units.append(unit)
    return units


def _synopsis_for(tool_message: ToolMessage) -> ToolMessage:
    content = tool_message.content
    if not isinstance(content, str) or len(content) <= TOOL_OUTPUT_SYNOPSIS_CHARS:
        return tool_message
    elided = len(content) - TOOL_OUTPUT_SYNOPSIS_CHARS
    return tool_message.model_copy(update={"content": f"{content[:TOOL_OUTPUT_SYNOPSIS_CHARS]}\n[... elided {elided} characters]"})


def _digest_oldest_tool_outputs(messages: list[Any], *, protected_start: int, target_tokens: int) -> list[Any] | None:
    """Replace oversized tool outputs outside the active request, oldest first."""
    changed = False
    patched = list(messages)
    total = count_tokens_approximately(patched)
    for index in range(protected_start):
        if total <= target_tokens:
            break
        message = patched[index]
        if not isinstance(message, ToolMessage):
            continue
        digest = _synopsis_for(message)
        if digest is message:
            continue
        total -= count_tokens_approximately([message]) - count_tokens_approximately([digest])
        patched[index] = digest
        changed = True
    return patched if changed else None


def trim_messages_to_budget(messages: list[Any], *, target_tokens: int, digest_tool_outputs: bool = True) -> list[Any] | None:
    """Shrink the request view toward ``target_tokens`` and return the new list.

    The leading system messages and the trailing request (from the last user
    message to the end) always stay. Older tool outputs are digested first, then
    the oldest remaining units are dropped. Returns None when the request cannot
    be reduced (the protected messages exceed the budget, or nothing is
    droppable), so callers surface or retry instead of sending a request they
    know will fail.
    """
    if not isinstance(messages, list) or len(messages) < 2:
        return None
    head_end = 0
    while head_end < len(messages) and isinstance(messages[head_end], SystemMessage):
        head_end += 1
    tail_start = 0
    for index in range(len(messages) - 1, -1, -1):
        if isinstance(messages[index], HumanMessage):
            tail_start = index
            break
    if tail_start <= head_end:
        return None
    head = list(messages[:head_end])
    protected = list(messages[tail_start:])
    protected_tokens = count_tokens_approximately(head) + count_tokens_approximately(protected)
    if protected_tokens > target_tokens:
        return None

    history = list(messages[head_end:tail_start])
    if digest_tool_outputs:
        digested = _digest_oldest_tool_outputs(head + history + protected, protected_start=len(head) + len(history), target_tokens=target_tokens)
        if digested is not None:
            head = digested[: len(head)]
            history = digested[len(head) : len(head) + len(history)]
            protected = digested[len(head) + len(history) :]

    units = message_units(history)
    unit_tokens = [count_tokens_approximately(unit) for unit in units]
    total = count_tokens_approximately(head) + count_tokens_approximately(protected) + sum(unit_tokens)
    drop = 0
    while drop < len(units) and total > target_tokens:
        total -= unit_tokens[drop]
        drop += 1
    trimmed = head + [message for unit in units[drop:] for message in unit] + protected
    if len(trimmed) >= len(messages) and not any(isinstance(a, ToolMessage) and a.content != b.content for a, b in zip(trimmed, messages)):
        return None
    # A Responses API continuation would restore the untrimmed history on the server.
    return [without_response_chain_id(message) for message in trimmed]


def replace_request_messages(request: Any, messages: list[Any]) -> Any | None:
    """Return a request copy carrying ``messages``.

    Production requests are ``ModelRequest`` instances with ``override``; tests
    and simple callers may pass a plain object, which is copied field by field.
    """
    override = getattr(request, "override", None)
    if callable(override):
        return override(messages=messages)
    data = getattr(request, "__dict__", None)
    if isinstance(data, dict):
        from types import SimpleNamespace

        return SimpleNamespace(**{**data, "messages": messages})
    return None
