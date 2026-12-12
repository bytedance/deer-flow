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

from deerflow.agents.middlewares.durable_context_middleware import durable_context_messages_to_rescue, is_durable_context_data
from deerflow.agents.middlewares.message_utils import is_genuine_user_message

# Tool results younger than this stay readable; older ones are digested before
# whole turns are dropped, because a synopsis keeps more signal than removing
# the call/result pair outright.
TOOL_OUTPUT_SYNOPSIS_CHARS = 400

_MAX_CONTEXT_LENGTH_RE = re.compile(r"maximum context length(?: is| of)?[: ]+(\d+)", re.IGNORECASE)
_CONTEXT_WINDOW_OF_RE = re.compile(r"context window of[: ]+(\d+)", re.IGNORECASE)
_OVERFLOW_KEEP_RATIO = 0.6


def parse_provider_limit(exc: BaseException, detail: str) -> int | None:
    """Extract the provider's stated context limit from a rejection, if present."""
    text = f"{detail} {exc}"
    for pattern in (_MAX_CONTEXT_LENGTH_RE, _CONTEXT_WINDOW_OF_RE):
        match = pattern.search(text)
        if match is not None:
            return int(match.group(1))
    return None


def overflow_target_tokens(exc: BaseException, detail: str, current_tokens: int, *, output_reserve_tokens: int | None = None) -> int:
    """Estimate the input budget to trim toward after a provider overflow.

    The provider usually states its own limit ("maximum context length is N");
    use 90% of it so the retry leaves room for framing tokens it adds. A model
    that declares an output cap larger than that margin gets the cap reserved
    instead, because the limit covers prompt and completion together. Without a
    number, keep 60% of the rejected request.
    """
    limit = parse_provider_limit(exc, detail)
    if limit is not None:
        margin = int(limit * 0.9)
        if isinstance(output_reserve_tokens, int) and output_reserve_tokens > 0:
            margin = min(margin, limit - output_reserve_tokens)
        return max(1, margin)
    return max(1, int(current_tokens * _OVERFLOW_KEEP_RATIO))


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


def _pinned_context_ids(history: list[Any], protected: list[Any]) -> set[int]:
    """Return ids of the injected context messages inside *history* that must stay.

    The middleware chain places hidden context in the request as HumanMessages:
    the user's memory, language preference, client and project context, and the
    durable-context blocks (summary, delegation ledger, active skills, artifact
    handles). They sit at the front of the request or between turns for prefix
    caching, not because they are old, so dropping "the oldest unit" must not
    remove them. Durable blocks follow the compaction rule: only the
    reconstructable tail (last refresh and the updates after it) is kept;
    superseded blocks may go with the history.
    """
    rescued = {id(message) for message in durable_context_messages_to_rescue(history, later=protected)}
    return rescued | {id(message) for message in history if isinstance(message, HumanMessage) and not is_genuine_user_message(message) and not is_durable_context_data(message)}


def trim_messages_to_budget(messages: list[Any], *, target_tokens: int, digest_tool_outputs: bool = True) -> list[Any] | None:
    """Shrink the request view toward ``target_tokens`` and return the new list.

    The leading system messages, the injected context blocks (memory, language,
    durable context) and the trailing request (from the latest genuine user
    message to the end) always stay. Older tool outputs are digested first, then
    the oldest remaining units are dropped. Returns None when the request cannot
    be reduced (the kept part alone already fills the budget, or nothing is
    droppable), so callers surface or retry instead of sending a request they
    know will fail.
    """
    if not isinstance(messages, list) or len(messages) < 2:
        return None
    head_end = 0
    while head_end < len(messages) and isinstance(messages[head_end], SystemMessage):
        head_end += 1
    # The active turn starts at the latest message the user wrote. Hidden
    # HumanMessages (a durable-context update appended after a tool batch, the
    # memory block) are not a turn boundary; fall back to any HumanMessage only
    # when the request carries no genuine user message at all.
    tail_start = next((index for index in range(len(messages) - 1, -1, -1) if is_genuine_user_message(messages[index])), None)
    if tail_start is None:
        tail_start = next((index for index in range(len(messages) - 1, -1, -1) if isinstance(messages[index], HumanMessage)), 0)
    if tail_start <= head_end:
        return None
    head = list(messages[:head_end])
    protected = list(messages[tail_start:])
    history = list(messages[head_end:tail_start])
    pinned = _pinned_context_ids(history, protected)
    protected_tokens = count_tokens_approximately(head) + count_tokens_approximately(protected) + count_tokens_approximately([message for message in history if id(message) in pinned])
    if protected_tokens >= target_tokens:
        return None

    if digest_tool_outputs:
        digested = _digest_oldest_tool_outputs(head + history + protected, protected_start=len(head) + len(history), target_tokens=target_tokens)
        if digested is not None:
            head = digested[: len(head)]
            history = digested[len(head) : len(head) + len(history)]
            protected = digested[len(head) + len(history) :]

    units = message_units(history)
    unit_tokens = [count_tokens_approximately(unit) for unit in units]
    total = count_tokens_approximately(head) + count_tokens_approximately(protected) + sum(unit_tokens)
    dropped: set[int] = set()
    for index, unit in enumerate(units):
        if total <= target_tokens:
            break
        if len(unit) == 1 and id(unit[0]) in pinned:
            continue
        total -= unit_tokens[index]
        dropped.add(index)
    trimmed = head + [message for index, unit in enumerate(units) if index not in dropped for message in unit] + protected
    if len(trimmed) >= len(messages) and not any(isinstance(a, ToolMessage) and a.content != b.content for a, b in zip(trimmed, messages)):
        return None
    return trimmed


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
