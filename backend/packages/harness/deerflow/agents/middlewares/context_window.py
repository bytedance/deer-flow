"""Shared request-view helpers for keeping a model call inside its context window.

Both the error-recovery path (``LLMErrorHandlingMiddleware``) and the proactive
request guard (``ContextBudgetMiddleware``) need the same two primitives: group
history into units that stay consistent when dropped, and rewrite the outbound
request copy without touching stored state.

Nothing here mutates the messages it receives; callers pass request copies.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from functools import partial
from typing import Any

from deerflow_extension_api import ContentKind, read_provenance
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

from deerflow.agents.middlewares.durable_context_middleware import durable_context_messages_to_rescue, is_durable_context_data
from deerflow.agents.middlewares.dynamic_context_middleware import is_dynamic_context_reminder
from deerflow.agents.middlewares.message_utils import is_genuine_user_message
from deerflow.agents.middlewares.tool_call_args import without_response_chain_id
from deerflow.utils.messages import ORIGINAL_USER_CONTENT_KEY, UNTRUSTED_INPUT_KEY

CONTEXT_TRIM_POLICY = "preserve_injected_context_v1"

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
_TOOL_RESULT_IMAGES_ID_PREFIX = "tool-result-images:"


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


def _heuristic_overflow_target(current_tokens: int, fixed_overhead_tokens: int) -> int:
    """Reduce the variable portion of a rejected request while keeping fixed overhead."""
    fixed = max(0, fixed_overhead_tokens)
    variable = current_tokens - fixed
    if variable > 0:
        reduced = max(1, int(variable * _OVERFLOW_KEEP_RATIO))
        if reduced >= variable:
            reduced = variable - 1
        if reduced > 0:
            return fixed + reduced
    return max(1, int(current_tokens * _OVERFLOW_KEEP_RATIO))


def overflow_target_with_mode(
    exc: BaseException,
    detail: str,
    current_tokens: int,
    *,
    output_reserve_tokens: int | None = None,
    fixed_overhead_tokens: int = 0,
) -> tuple[int, bool]:
    """Return ``(target_tokens, used_heuristic)`` for an overflow retry.

    When the provider states a concrete limit that is below ``current_tokens``,
    ``used_heuristic`` is ``False`` and the target tracks that limit. When the
    limit is absent or does not tighten below ``current_tokens``, the heuristic
    shrinks only the reducible portion above ``fixed_overhead_tokens`` and
    marks ``used_heuristic`` as ``True``.
    """
    limit = parse_provider_limit(exc, detail)
    if limit is None:
        return _heuristic_overflow_target(current_tokens, fixed_overhead_tokens), True
    reported_prompt, reported_completion = parse_provider_usage(exc, detail)
    reserves = [value for value in (output_reserve_tokens, reported_completion) if isinstance(value, int) and value > 0]
    allowed = int(limit * 0.9)
    if reserves:
        allowed = min(allowed, limit - max(reserves))
    if reported_prompt is not None and reported_prompt > 0 and current_tokens > 0:
        allowed = current_tokens * allowed // reported_prompt
    # A provider may report only a lower bound on the prompt size.
    if allowed >= current_tokens:
        return _heuristic_overflow_target(current_tokens, fixed_overhead_tokens), True
    return max(1, allowed), False


def overflow_target_tokens(
    exc: BaseException,
    detail: str,
    current_tokens: int,
    *,
    output_reserve_tokens: int | None = None,
    fixed_overhead_tokens: int = 0,
) -> int:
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
    rejected request, use the same 60% target as for an unknown limit, applied
    to the reducible portion above ``fixed_overhead_tokens``.
    """
    target, _ = overflow_target_with_mode(
        exc,
        detail,
        current_tokens,
        output_reserve_tokens=output_reserve_tokens,
        fixed_overhead_tokens=fixed_overhead_tokens,
    )
    return target


def _has_dict_entries(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and any(isinstance(item, dict) for item in value)


def _has_tool_calls(message: Any) -> bool:
    """Return True when an AIMessage carries any tool-call payload.

    Checks structured ``tool_calls``, ``invalid_tool_calls``, and the raw
    provider payload in ``additional_kwargs["tool_calls"]`` on the message
    itself so ``message_units`` keeps it grouped with following tool results.
    """
    if not isinstance(message, AIMessage):
        return False
    if _has_dict_entries(getattr(message, "tool_calls", None)) or _has_dict_entries(getattr(message, "invalid_tool_calls", None)):
        return True
    additional_kwargs = getattr(message, "additional_kwargs", None)
    return isinstance(additional_kwargs, Mapping) and _has_dict_entries(additional_kwargs.get("tool_calls"))


def _is_tool_result_images_message(message: object) -> bool:
    """Return True for a hidden user message carrying relocated tool screenshots."""
    if not isinstance(message, HumanMessage) or _is_caller_input(message):
        return False
    provenance = read_provenance(message)
    if provenance is not None:
        return provenance.content_kind == ContentKind.IMAGE_PAYLOAD and provenance.producer_kind == "tool_result"
    message_id = getattr(message, "id", None)
    return isinstance(message_id, str) and message_id.startswith(_TOOL_RESULT_IMAGES_ID_PREFIX) and bool(message.additional_kwargs.get("hide_from_ui"))


def message_units(messages: list[Any]) -> list[list[Any]]:
    """Group an assistant tool-call message with the tool results answering it.

    Dropping one half of the pair leaves a request the provider (or the model
    adapter) rejects on malformed history, so the pair moves as one unit. Any
    relocated ``tool-result-images:`` user message emitted right after a run of
    tool results stays in the same unit so dropping an old exchange removes its
    images too.
    """
    units: list[list[Any]] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        unit = [message]
        index += 1
        if _has_tool_calls(message):
            saw_tool_result = False
            while index < len(messages) and isinstance(messages[index], ToolMessage):
                unit.append(messages[index])
                saw_tool_result = True
                index += 1
            if saw_tool_result and index < len(messages) and _is_tool_result_images_message(messages[index]):
                unit.append(messages[index])
                index += 1
        elif isinstance(message, ToolMessage) and index < len(messages) and _is_tool_result_images_message(messages[index]):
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


def _digest_oldest_tool_outputs(
    messages: list[Any],
    *,
    protected_start: int,
    target_tokens: int,
    token_counter: Callable[..., int] = count_tokens_approximately,
) -> list[Any] | None:
    """Replace oversized tool outputs outside the active request, oldest first."""
    changed = False
    patched = list(messages)
    total = token_counter(patched)
    for index in range(protected_start):
        if total <= target_tokens:
            break
        message = patched[index]
        if not isinstance(message, ToolMessage):
            continue
        digest = _synopsis_for(message)
        if digest is message:
            continue
        patched[index] = digest
        changed = True
        # Recount the whole surviving list: a usage_metadata-scaled counter is
        # not additive over slices, so a per-message delta would drift from the
        # whole-list total the guard compared against.
        total = token_counter(patched)
    return patched if changed else None


_SYNTHETIC_HINT_MESSAGE_NAMES = frozenset({"progress_hint", "loop_warning", "budget_warning"})


def _is_caller_input(message: object) -> bool:
    # The Gateway marks hidden caller input (including Save Agent) separately
    # from the middleware messages that share its presentation flag. Outer
    # request-only middlewares also append transient hint HumanMessages at the
    # tail without hide_from_ui; those do not start a new user turn unless the
    # outer input guardrail already framed caller-supplied content on them.
    if not isinstance(message, HumanMessage):
        return False
    if message.additional_kwargs.get(UNTRUSTED_INPUT_KEY) is True or isinstance(message.additional_kwargs.get(ORIGINAL_USER_CONTENT_KEY), str):
        return True
    if message.name in _SYNTHETIC_HINT_MESSAGE_NAMES:
        return False
    return is_genuine_user_message(message)


def _active_turn_start(messages: list[Any]) -> int:
    start = next((i for i in reversed(range(len(messages))) if _is_caller_input(messages[i])), None)
    if start is None:
        start = next(
            (i for i in reversed(range(len(messages))) if isinstance(messages[i], HumanMessage) and messages[i].name not in _SYNTHETIC_HINT_MESSAGE_NAMES and not _is_tool_result_images_message(messages[i])),
            None,
        )
    if start is None:
        return next((i for i in reversed(range(len(messages))) if isinstance(messages[i], HumanMessage)), 0)

    # The UI sends quotes and sidecar context before the question. The server
    # can insert a date or memory reminder between them.
    for index in reversed(range(start)):
        message = messages[index]
        if isinstance(message, (AIMessage, ToolMessage)):
            break
        if not isinstance(message, HumanMessage):
            continue
        kwargs = message.additional_kwargs
        if kwargs.get("hide_from_ui") and (kwargs.get("conversation_quote_context") is True or kwargs.get("sidecar_context") is True):
            start = index
        elif _is_caller_input(message):
            break
    return start


def _pinned_context_ids(history: list[Any], protected: list[Any]) -> set[int]:
    """Keep injected context and the same reconstructable durable tail as compaction."""
    pinned = {id(message) for message in durable_context_messages_to_rescue(history, later=protected)}
    for message in history:
        if not isinstance(message, HumanMessage) or _is_caller_input(message) or is_durable_context_data(message) or _is_tool_result_images_message(message):
            continue
        if read_provenance(message) is not None or is_dynamic_context_reminder(message) or message.name == "summary" or message.additional_kwargs.get("deerflow_tool_receipt_context") is True:
            pinned.add(id(message))
    return pinned


def _partition_messages(messages: list[Any]) -> tuple[list[Any], list[Any], list[Any], set[int]] | None:
    if not isinstance(messages, list) or len(messages) < 2:
        return None
    head_end = 0
    while head_end < len(messages) and isinstance(messages[head_end], SystemMessage):
        head_end += 1
    tail_start = _active_turn_start(messages)
    if tail_start <= head_end:
        return None
    head = list(messages[:head_end])
    protected = list(messages[tail_start:])
    history = list(messages[head_end:tail_start])
    pinned = _pinned_context_ids(history, protected)
    return head, history, protected, pinned


def undroppable_message_tokens(
    messages: list[Any],
    *,
    token_counter: Callable[..., int] = count_tokens_approximately,
) -> int | None:
    """Return the token count of the undroppable messages, or None when nothing is droppable."""
    partition = _partition_messages(messages)
    if partition is None:
        return None
    head, history, protected, pinned = partition
    undroppable = head + [message for message in history if id(message) in pinned] + protected
    return token_counter(undroppable)


def _is_builtin_scaled_counter(counter: Callable[..., int]) -> bool:
    # A partial subclass can override __call__ and count in different units.
    return type(counter) is partial and counter.func is count_tokens_approximately and not counter.args and counter.keywords == {"use_usage_metadata_scaling": True}


def trim_messages_to_budget(
    messages: list[Any],
    *,
    target_tokens: int,
    digest_tool_outputs: bool = True,
    token_counter: Callable[..., int] = count_tokens_approximately,
) -> list[Any] | None:
    """Shrink the request view toward ``target_tokens`` and return the new list.

    The leading system messages, the injected context blocks (memory, language,
    durable context) and the current request with any attached quotes or
    sidecar context always stay. Older tool outputs are digested first, then
    the oldest remaining units are dropped. Returns None when the request cannot
    be reduced (the protected messages exceed the budget, or nothing is
    droppable), so callers surface or retry instead of sending a request they
    know will fail.
    """
    partition = _partition_messages(messages)
    if partition is None:
        return None
    head, history, protected, pinned = partition
    # Count the whole undroppable sequence as one list so a usage_metadata-scaled
    # counter applies the same factor here as in the guard's whole-list check.
    undroppable = head + [message for message in history if id(message) in pinned] + protected
    if token_counter(undroppable) > target_tokens:
        return None

    if digest_tool_outputs:
        digested = _digest_oldest_tool_outputs(
            head + history + protected,
            protected_start=len(head) + len(history),
            target_tokens=target_tokens,
            token_counter=token_counter,
        )
        if digested is not None:
            head = digested[: len(head)]
            history = digested[len(head) : len(head) + len(history)]
            protected = digested[len(head) + len(history) :]

    units = message_units(history)

    def _surviving(dropped: set[int]) -> list:
        return head + [message for index, unit in enumerate(units) if index not in dropped for message in unit] + protected

    total = token_counter(head + history + protected)
    raw = None
    last_report = None
    raw_budget = target_tokens
    dropped: set[int] = set()
    for index, unit in enumerate(units):
        if total <= target_tokens:
            break
        if len(unit) == 1 and id(unit[0]) in pinned:
            continue
        dropped.add(index)
        # LangChain rounds each message separately before applying any scaling.
        if token_counter is count_tokens_approximately:
            total -= count_tokens_approximately(unit)
            continue
        if raw is not None:
            raw -= count_tokens_approximately(unit)
            if unit[0] is last_report:
                raw_budget = target_tokens
            if raw > raw_budget:
                continue
        # Always check the first drop directly. A one-unit trim needs no extra
        # pass, and custom counters always get the complete surviving history.
        remaining = _surviving(dropped)
        total = token_counter(remaining)
        if total <= target_tokens:
            break
        if len(dropped) == 1 and _is_builtin_scaled_counter(token_counter):
            # LangChain's usage scaling only increases the raw estimate.
            raw = count_tokens_approximately(remaining)
            for message in reversed(remaining):
                if isinstance(message, AIMessage) and message.usage_metadata and isinstance(message.usage_metadata.get("total_tokens"), int):
                    last_report = message
                    break
        if raw is not None and total > raw:
            # For T = ceil(raw * scale), (T - 1) / raw is a lower bound on
            # scale. While the same usage report survives, dropping earlier
            # units only shrinks its prefix, so the scale cannot decrease.
            # Skip only definite misses and recheck every possible fit above.
            raw_budget = target_tokens * raw // (total - 1)
    trimmed = _surviving(dropped)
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
