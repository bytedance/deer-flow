"""Shared request-view helpers for keeping a model call inside its context window.

Both the error-recovery path (``LLMErrorHandlingMiddleware``) and the proactive
request guard (``ContextBudgetMiddleware``) need the same two primitives: group
history into units that stay consistent when dropped, and rewrite the outbound
request copy without touching stored state.

Nothing here mutates the messages it receives; callers pass request copies.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from deerflow_extension_api import ContentKind, read_provenance
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

from deerflow.agents.middlewares.durable_context_middleware import durable_context_messages_to_rescue, is_durable_context_data
from deerflow.agents.middlewares.dynamic_context_middleware import is_dynamic_context_reminder
from deerflow.agents.middlewares.message_utils import is_genuine_user_message
from deerflow.agents.middlewares.tool_call_args import without_response_chain_id
from deerflow.utils.messages import FINAL_TURN_MESSAGE_NAME, ORIGINAL_USER_CONTENT_KEY, SUBAGENT_LIMIT_MESSAGE_NAME, UNTRUSTED_INPUT_KEY

CONTEXT_TRIM_POLICY = "preserve_injected_context_v1"

# Tool results younger than this stay readable; older ones are digested before
# whole turns are dropped, because a synopsis keeps more signal than removing
# the call/result pair outright.
TOOL_OUTPUT_SYNOPSIS_CHARS = 400

_MAX_CONTEXT_LENGTH_RE = re.compile(r"maximum context length(?: is| of)?[: ]+(\d+)", re.IGNORECASE)
_CONTEXT_WINDOW_OF_RE = re.compile(r"context window of[: ]+(\d+)", re.IGNORECASE)
_MODEL_TOKEN_LIMIT_RE = re.compile(r"model token limit: (\d+)", re.IGNORECASE)
_AVAILABLE_CONTEXT_SIZE_RE = re.compile(r"available context size \((\d+) tokens\)", re.IGNORECASE)
_REQUESTED_SPLIT_RE = re.compile(r"\((\d+) in the messages, (\d+) in the completion\)", re.IGNORECASE)
_REQUESTED_OUTPUT_RE = re.compile(r"requested (\d+) output tokens and your prompt contains at least (\d+) input tokens", re.IGNORECASE)
_MESSAGES_RESULTED_RE = re.compile(r"your messages resulted in (\d+) tokens", re.IGNORECASE)
_REQUESTED_TOTAL_RE = re.compile(r"model token limit: \d+ \(requested: (\d+)\)", re.IGNORECASE)
_REQUEST_EXCEEDS_RE = re.compile(r"request \((\d+) tokens\) exceeds the available context size", re.IGNORECASE)
_OVERFLOW_KEEP_RATIO = 0.6
_TOOL_RESULT_IMAGES_ID_PREFIX = "tool-result-images:"


def parse_provider_limit(exc: BaseException, detail: str) -> int | None:
    """Extract the provider's stated context limit from a rejection, if present."""
    text = f"{detail} {exc}"
    for pattern in (_MAX_CONTEXT_LENGTH_RE, _CONTEXT_WINDOW_OF_RE, _MODEL_TOKEN_LIMIT_RE, _AVAILABLE_CONTEXT_SIZE_RE):
        match = pattern.search(text)
        if match is not None:
            return int(match.group(1))
    return None


def _parse_provider_usage_with_bound(exc: BaseException, detail: str) -> tuple[int | None, int | None, bool]:
    text = f"{detail} {exc}"
    match = _REQUESTED_SPLIT_RE.search(text)
    if match is not None:
        return int(match.group(1)), int(match.group(2)), False
    match = _REQUESTED_OUTPUT_RE.search(text)
    if match is not None:
        return int(match.group(2)), int(match.group(1)), True
    for pattern in (_MESSAGES_RESULTED_RE, _REQUESTED_TOTAL_RE, _REQUEST_EXCEEDS_RE):
        match = pattern.search(text)
        if match is not None:
            return int(match.group(1)), None, False
    return None, None, False


def parse_provider_usage(exc: BaseException, detail: str) -> tuple[int | None, int | None]:
    """Return the prompt and completion token counts a rejection reports, if any.

    vLLM, DeepSeek and OpenAI-compatible servers say "you requested N tokens
    (P in the messages, C in the completion)"; newer vLLM says "you requested C
    output tokens and your prompt contains at least P input tokens"; OpenAI's
    older wording is "your messages resulted in P tokens". Kimi says "model
    token limit: N (requested: P)" and llama.cpp "request (P tokens) exceeds the
    available context size (N tokens)". These are the provider's own token
    counts.
    """
    prompt, completion, _ = _parse_provider_usage_with_bound(exc, detail)
    return prompt, completion


@dataclass(frozen=True, slots=True)
class OverflowTargetPlan:
    """Overflow retry targets in the units of ``current_tokens``."""

    primary_target: int
    used_heuristic: bool
    hard_input_limit: int | None


def count_tool_tokens(tools: list[Any]) -> int:
    """Estimate tool-schema tokens, falling back to 0 for non-JSON-serializable entries."""
    if not tools:
        return 0
    try:
        return count_tokens_approximately([], tools=tools)
    except (TypeError, ValueError):
        return 0


def overflow_token_counter(counter: Callable[..., int] | None) -> Callable[..., int]:
    """Return a monotonic counter for overflow retries.

    LangChain's ``use_usage_metadata_scaling=True`` rescales the whole surviving
    list against the last ``AIMessage``'s prior ``total_tokens``; dropping old
    history shrinks that message's prefix and can jump the scale factor up to
    1.25x, making the trimmed list count higher than the rejected list. Because
    ``plan_overflow_target`` already calibrates against the provider's reported
    prompt tokens, overflow recovery uses unscaled ``count_tokens_approximately``
    when the guard uses the built-in scaled counter while preserving any custom
    injected counter.
    """
    if counter is None or _is_builtin_scaled_counter(counter):
        return count_tokens_approximately
    return counter


def plan_overflow_target(
    exc: BaseException,
    detail: str,
    current_tokens: int,
    *,
    output_reserve_tokens: int | None = None,
) -> OverflowTargetPlan:
    """Compute the primary and hard-ceiling overflow retry targets.

    When the provider states a concrete limit that tightens below
    ``current_tokens``, ``primary_target`` tracks the 90%-margin target (after
    reserving completion tokens and scaling by any reported prompt count),
    ``used_heuristic`` is ``False``, and ``hard_input_limit`` records the
    corresponding unmargined input ceiling in ``current_tokens`` units so a
    minimum-history retry blocked only by the safety margin can still proceed
    when it demonstrably fits. When the limit is absent or does not tighten
    below ``current_tokens``, ``primary_target`` keeps the original 60% of
    ``current_tokens`` and ``used_heuristic`` is ``True``.
    """
    heuristic_target = max(1, int(current_tokens * _OVERFLOW_KEEP_RATIO))
    limit = parse_provider_limit(exc, detail)
    if limit is None:
        return OverflowTargetPlan(
            primary_target=heuristic_target,
            used_heuristic=True,
            hard_input_limit=None,
        )
    reported_prompt, reported_completion, prompt_is_lower_bound = _parse_provider_usage_with_bound(exc, detail)
    reserves = [value for value in (output_reserve_tokens, reported_completion) if isinstance(value, int) and not isinstance(value, bool) and value > 0]
    max_reserve = max(reserves) if reserves else 0
    allowed = int(limit * 0.9)
    if reserves:
        allowed = min(allowed, limit - max_reserve)
    if reported_prompt is not None and reported_prompt > 0 and current_tokens > 0:
        scaled_allowed = current_tokens * allowed // reported_prompt
        # A lower-bound prompt report ("at least P tokens") can tighten the
        # target when P > current_tokens, but never justifies scaling it up.
        allowed = min(allowed, scaled_allowed) if prompt_is_lower_bound else scaled_allowed
    # A provider may report only a lower bound on the prompt size.
    if allowed >= current_tokens:
        return OverflowTargetPlan(
            primary_target=heuristic_target,
            used_heuristic=True,
            hard_input_limit=None,
        )

    hard_provider = (limit - max_reserve) if reserves else (limit - 1)
    if hard_provider <= 0:
        hard_input_limit = 0
    elif reported_prompt is not None and reported_prompt > 0 and current_tokens > 0:
        scaled_hard = current_tokens * hard_provider // reported_prompt
        hard_input_limit = min(hard_provider, scaled_hard) if prompt_is_lower_bound else scaled_hard
    else:
        hard_input_limit = hard_provider
    return OverflowTargetPlan(
        primary_target=max(1, allowed),
        used_heuristic=False,
        hard_input_limit=hard_input_limit,
    )


def overflow_target_tokens(
    exc: BaseException,
    detail: str,
    current_tokens: int,
    *,
    output_reserve_tokens: int | None = None,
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
    rejected request, use the same 60% target as for an unknown limit.
    """
    return plan_overflow_target(
        exc,
        detail,
        current_tokens,
        output_reserve_tokens=output_reserve_tokens,
    ).primary_target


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


def _trim_steps(units: list[list[Any]], pinned: set[int], digest_tool_outputs: bool) -> Iterator[tuple[list[Any], list[Any]]]:
    """Edit request-local units in order, yielding the messages removed and added."""
    if digest_tool_outputs:
        for unit in units:
            for index, message in enumerate(unit):
                if not isinstance(message, ToolMessage):
                    continue
                digest = _synopsis_for(message)
                if digest is not message:
                    unit[index] = digest
                    yield [message], [digest]

    for index, unit in enumerate(units):
        if len(unit) == 1 and id(unit[0]) in pinned:
            continue
        units[index] = []
        yield unit, []


def _usage_bounds(messages: list[Any], protected_count: int, target: int, counter: Callable[..., int]) -> tuple[AIMessage | None, range]:
    """Find raw counts that cannot fit once LangChain starts scaling up."""
    for offset, message in enumerate(reversed(messages), 1):
        if not isinstance(message, AIMessage) or not message.usage_metadata:
            continue
        usage = message.usage_metadata.get("total_tokens")
        if not isinstance(usage, int):
            continue
        suffix = messages[-offset:]
        if any(isinstance(m, ToolMessage) for m in suffix[:-protected_count]):
            return message, range(0)

        # With a fixed tail B, a raw count R can fit either via the scale cap
        # or via usage * R / (R - B) <= target. The former allows short inputs,
        # the latter long ones. Skip only the gap, even if a synopsis grows.
        scaled = counter(suffix)
        if scaled <= 1:
            return message, range(0)
        # The observed scale on the suffix is a lower bound on the cap.
        short_max = target * count_tokens_approximately(suffix) // (scaled - 1)
        tail = count_tokens_approximately(suffix[1:])
        long_min = (target * tail - 1) // (target - usage) + 1 if usage < target else target + 1
        return message, range(short_max + 1, long_min)

    return None, range(0)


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
    return min(user_request_indices(messages, start))


def user_request_indices(messages: Sequence[object], user_index: int) -> Iterator[int]:
    """Yield the question and its attached references, newest first.

    Trimming protects the turn from its earliest reference. Compaction needs
    just the input messages, even across an intervening date or memory reminder.
    """
    yield user_index
    for index in reversed(range(user_index)):
        message = messages[index]
        if isinstance(message, (AIMessage, ToolMessage)):
            break
        if not isinstance(message, HumanMessage):
            continue
        kwargs = message.additional_kwargs
        if kwargs.get("hide_from_ui") and (kwargs.get("conversation_quote_context") is True or kwargs.get("sidecar_context") is True):
            yield index
        elif _is_caller_input(message):
            break


def _ends_with_notice(messages: Any, *names: str) -> bool:
    if not isinstance(messages, list) or not messages:
        return False
    last = messages[-1]
    return isinstance(last, HumanMessage) and last.name in names and not _is_caller_input(last)


def ends_with_final_turn_notice(messages: Any) -> bool:
    """Return True when the request ends with the subagent's final-turn notice."""
    return _ends_with_notice(messages, FINAL_TURN_MESSAGE_NAME)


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
    # These notices ask about the work before them, so they never start a turn.
    ends_with_notice = _ends_with_notice(messages, FINAL_TURN_MESSAGE_NAME, SUBAGENT_LIMIT_MESSAGE_NAME)
    tail_start = _active_turn_start(messages[:-1] if ends_with_notice else messages)
    if tail_start <= head_end:
        return None
    head = list(messages[:head_end])
    protected = list(messages[tail_start:])
    history = list(messages[head_end:tail_start])
    pinned = _pinned_context_ids(history, protected)
    return head, history, protected, pinned


def _is_builtin_scaled_counter(counter: Callable[..., int]) -> bool:
    # A partial subclass can override __call__ and count in different units.
    return type(counter) is partial and counter.func is count_tokens_approximately and not counter.args and counter.keywords == {"use_usage_metadata_scaling": True}


def _trim_partition_to_budget(
    messages: list[Any],
    partition: tuple[list[Any], list[Any], list[Any], set[int]],
    *,
    target_tokens: int,
    digest_tool_outputs: bool = True,
    token_counter: Callable[..., int] = count_tokens_approximately,
) -> list[Any] | None:
    head, history, protected, pinned = partition
    total = token_counter(messages)
    if total <= target_tokens:
        return None

    units = message_units(history)

    def _surviving() -> list:
        return head + [message for unit in units for message in unit] + protected

    additive = token_counter is count_tokens_approximately
    raw = total if additive else None
    last_report = None
    raw_budget = target_tokens
    impossible = range(0)
    for removed, added in _trim_steps(units, pinned, digest_tool_outputs):
        if raw is not None:
            # LangChain rounds each message separately before applying any scaling.
            saved = count_tokens_approximately(removed) - (count_tokens_approximately(added) if added else 0)
            raw -= saved
            # A synopsis just over the cutoff can grow when the elision marker
            # is added. Growing the prefix can lower the scale, as can losing the report.
            if saved < 0 or removed[0] is last_report:
                raw_budget = target_tokens
            if removed[0] is last_report:
                impossible = range(0)
            if raw > raw_budget or raw in impossible:
                continue
            if additive:
                break
        # Check the first edit directly. Custom counters always see the whole list.
        remaining = _surviving()
        total = token_counter(remaining)
        if total <= target_tokens:
            break
        if raw is None and _is_builtin_scaled_counter(token_counter):
            # Trimming cannot introduce usage data.
            additive = not any(isinstance(m, AIMessage) and m.usage_metadata for m in reversed(remaining))
            raw = total if additive else count_tokens_approximately(remaining)
        if raw is not None and total > raw:
            # Calibration may only kick in after several digests.
            if last_report is None:
                last_report, impossible = _usage_bounds(remaining, len(protected), target_tokens, token_counter)
            # For T = ceil(raw * scale), (T - 1) / raw is a lower bound on
            # scale. While the same usage report survives, shrinking its prefix
            # cannot decrease the scale. Recheck every possible fit above.
            raw_budget = target_tokens * raw // (total - 1)
    else:
        return None

    # A Responses API continuation would restore the untrimmed history on the server.
    return [without_response_chain_id(message) for message in _surviving()]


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
    know will fail. A final-turn notice that does not fit next to the protected
    messages is left out, because it is worth less than the results it asks for.
    """
    trimmed = _trim_history_to_budget(messages, target_tokens=target_tokens, digest_tool_outputs=digest_tool_outputs, token_counter=token_counter)
    if trimmed is not None or not ends_with_final_turn_notice(messages):
        return trimmed
    without_notice = messages[:-1]
    if token_counter(without_notice) <= target_tokens:
        return without_notice
    return _trim_history_to_budget(without_notice, target_tokens=target_tokens, digest_tool_outputs=digest_tool_outputs, token_counter=token_counter)


def _trim_history_to_budget(
    messages: list[Any],
    *,
    target_tokens: int,
    digest_tool_outputs: bool,
    token_counter: Callable[..., int],
) -> list[Any] | None:
    partition = _partition_messages(messages)
    if partition is None:
        return None
    # Only the built-ins have a known lower bound. Usage scaling can raise
    # the cost of a shorter prefix, so count the protected messages unscaled.
    if token_counter is count_tokens_approximately or _is_builtin_scaled_counter(token_counter):
        head, history, protected, pinned = partition
        undroppable = head + [message for message in history if id(message) in pinned] + protected
        if count_tokens_approximately(undroppable) > target_tokens:
            return None
    return _trim_partition_to_budget(
        messages,
        partition,
        target_tokens=target_tokens,
        digest_tool_outputs=digest_tool_outputs,
        token_counter=token_counter,
    )


def trim_messages_for_overflow(
    messages: list[Any],
    *,
    exc: BaseException,
    detail: str,
    current_tokens: int,
    fixed_overhead_tokens: int = 0,
    output_reserve_tokens: int | None = None,
    token_counter: Callable[..., int] = count_tokens_approximately,
) -> tuple[list[Any], int] | None:
    """Trim ``messages`` for one bounded overflow retry and return ``(trimmed, total_budget)``.

    1. Try the primary target first (the provider's 90%-margin target for a
       tightening numeric limit, or the original 60% of total when using the
       heuristic).
    2. Under the heuristic, when fixed overhead or protected content makes 60%
       of the total unattainable, scale only the reducible conversation tokens
       above ``fixed_overhead_tokens``.
    3. If neither target fits, drop removable history down to the undroppable
       floor when that strictly shrinks the request and — for a numeric
       provider limit — demonstrably fits ``hard_input_limit`` after accounting
       for output reserve and token-count scaling.
    4. If no history can be dropped, leave out a final-turn notice.
    """
    trim = partial(
        _trim_history_for_overflow,
        exc=exc,
        detail=detail,
        current_tokens=current_tokens,
        fixed_overhead_tokens=fixed_overhead_tokens,
        output_reserve_tokens=output_reserve_tokens,
        token_counter=token_counter,
    )
    result = trim(messages)
    if result is not None or not ends_with_final_turn_notice(messages):
        return result
    without_notice = messages[:-1]
    total = token_counter(without_notice) + max(0, fixed_overhead_tokens)
    plan = plan_overflow_target(exc, detail, current_tokens, output_reserve_tokens=output_reserve_tokens)
    if total < current_tokens and (plan.used_heuristic or total <= (plan.hard_input_limit or 0)):
        return without_notice, total
    return trim(without_notice)


def _trim_history_for_overflow(
    messages: list[Any],
    *,
    exc: BaseException,
    detail: str,
    current_tokens: int,
    fixed_overhead_tokens: int,
    output_reserve_tokens: int | None,
    token_counter: Callable[..., int],
) -> tuple[list[Any], int] | None:
    if not isinstance(messages, list) or current_tokens <= 0:
        return None
    overhead = max(0, fixed_overhead_tokens)
    current_message_tokens = current_tokens - overhead
    if current_message_tokens <= 0:
        return None

    partition = _partition_messages(messages)
    if partition is None:
        return None
    head, history, protected, pinned = partition
    undroppable = head + [message for message in history if id(message) in pinned] + protected
    min_messages = token_counter(undroppable)
    if min_messages >= current_message_tokens:
        return None

    plan = plan_overflow_target(
        exc,
        detail,
        current_tokens,
        output_reserve_tokens=output_reserve_tokens,
    )
    if not plan.used_heuristic and (plan.hard_input_limit is None or plan.hard_input_limit <= 0):
        return None

    def _try_total_target(target_total: int) -> tuple[list[Any], int] | None:
        effective_total = min(target_total, current_tokens - 1)
        if not plan.used_heuristic and (plan.hard_input_limit is None or effective_total > plan.hard_input_limit):
            return None
        target_messages = effective_total - overhead
        if target_messages <= 0 or target_messages < min_messages:
            return None
        trimmed = _trim_partition_to_budget(
            messages,
            partition,
            target_tokens=target_messages,
            token_counter=token_counter,
        )
        if trimmed is None:
            return None
        if token_counter(trimmed) + overhead >= current_tokens:
            return None
        return trimmed, effective_total

    primary = _try_total_target(plan.primary_target)
    if primary is not None:
        return primary

    if plan.used_heuristic:
        reduced_messages = max(1, int(current_message_tokens * _OVERFLOW_KEEP_RATIO))
        if reduced_messages >= current_message_tokens:
            reduced_messages = current_message_tokens - 1
        if reduced_messages > 0:
            reduced = _try_total_target(overhead + reduced_messages)
            if reduced is not None:
                return reduced

    if min_messages <= 0:
        return None
    min_total = overhead + min_messages
    if not plan.used_heuristic and (plan.hard_input_limit is None or min_total > plan.hard_input_limit):
        return None
    return _try_total_target(min_total)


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
