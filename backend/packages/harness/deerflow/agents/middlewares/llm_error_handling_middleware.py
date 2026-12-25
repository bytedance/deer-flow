"""LLM error handling middleware with retry/backoff and user-facing fallbacks."""

from __future__ import annotations

import asyncio
import logging
import random
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, override

import httpx
import openai
from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import (
    ExtendedModelResponse,
    ModelCallResult,
    ModelRequest,
    ModelResponse,
)
from langchain_core.messages import AIMessage, SystemMessage
from langgraph.errors import GraphBubbleUp

from deerflow.agents.middlewares.context_window import (
    CONTEXT_TRIM_POLICY,
    count_tool_tokens,
    overflow_token_counter,
    replace_request_messages,
    trim_messages_for_overflow,
)
from deerflow.agents.middlewares.model_response import append_visible_text, is_empty_stop_response, last_ai_message
from deerflow.agents.middlewares.tool_call_args import without_response_chain_id
from deerflow.config.app_config import AppConfig
from deerflow.models.request_admission import AdmissionError, RequestAdmission
from deerflow.models.response_errors import EmptyModelResponseError
from deerflow.utils.custom_events import aemit_custom_event, emit_custom_event
from deerflow.utils.retry_after import bounded_retry_after_ms, parse_retry_after_date_ms

logger = logging.getLogger(__name__)

_EMPTY_RESPONSE_RETRY_CONTEXT_KEY = "__empty_response_retry_consumed"
_EMPTY_RESPONSE_RETRY_CONSUMED = object()
_NON_CIRCUIT_FAILURE_REASONS = {"burst_rate", "empty_response"}
# Fallback progress is stored in the run context for the same reason the
# empty-response budget is: one compiled graph (and its middleware instances) is
# reused for several runs when the compiled-graph cache key matches, so which
# model "this run" is on cannot live on the instance.
_FALLBACK_STATE_CONTEXT_KEY = "__deerflow_model_fallback_state"
_CIRCUIT_DEFAULT_KEY = ""
#: Server-owned ``AIMessage.additional_kwargs`` key naming the configured model
#: that produced a response so cross-turn switches can verify ``resp_`` chains.
#: Stripped from untrusted caller input at the Gateway boundary.
RESPONSE_SOURCE_KEY = "deerflow_response_model"


@dataclass(slots=True)
class _CircuitAdmission:
    generation: int = -1
    key: str | None = None


@dataclass(slots=True)
class _CircuitBreakerState:
    """Circuit breaker state for one model identity."""

    failure_count: int = 0
    open_until: float = 0.0
    state: str = "closed"
    generation: int = 0
    probe_in_flight: bool = False
    probe_token: object | None = None


@dataclass(slots=True)
class _ModelFallbackState:
    """Run-scoped fallback progress: the active entry and the tried names."""

    active: Any | None = None
    tried: set[str] = field(default_factory=set)
    inner_budget_observed: bool = False
    inner_budget_known_models: tuple[Any, ...] = ()


def _read_response_source(message: AIMessage) -> str | None:
    additional_kwargs = getattr(message, "additional_kwargs", None)
    if not isinstance(additional_kwargs, Mapping):
        return None
    value = additional_kwargs.get(RESPONSE_SOURCE_KEY)
    return value if isinstance(value, str) and value else None


def _is_resp_chain_message(message: AIMessage) -> bool:
    response_metadata = getattr(message, "response_metadata", None)
    if not isinstance(response_metadata, Mapping):
        return False
    response_id = response_metadata.get("id")
    return isinstance(response_id, str) and response_id.startswith("resp_")


def _needs_response_chain_clear(messages: Any, current_source: str | None) -> bool:
    """Return True when outbound history carries a foreign or unverified ``resp_`` chain."""
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
        return False
    saw_resp = False
    latest_resp_source: str | None = None
    saw_source = False
    latest_source: str | None = None
    for message in reversed(messages):
        if not isinstance(message, AIMessage):
            continue
        if not saw_resp and _is_resp_chain_message(message):
            saw_resp = True
            latest_resp_source = _read_response_source(message)
        if not saw_source:
            source = _read_response_source(message)
            if source is not None:
                saw_source = True
                latest_source = source
        if saw_resp and saw_source:
            break
    if not saw_resp:
        return False
    if current_source is None:
        return True
    return latest_resp_source != current_source or latest_source != current_source


def _stamp_ai_message_source(message: AIMessage, source: str) -> AIMessage:
    additional_kwargs = message.additional_kwargs if isinstance(message.additional_kwargs, Mapping) else {}
    if additional_kwargs.get("deerflow_error_fallback") or additional_kwargs.get(RESPONSE_SOURCE_KEY) == source:
        return message
    return message.model_copy(update={"additional_kwargs": {**additional_kwargs, RESPONSE_SOURCE_KEY: source}})


def _stamp_response_source(response: ModelCallResult, source: str | None) -> ModelCallResult:
    """Record which configured model produced the last AIMessage in ``response``."""
    if not source:
        return response
    if isinstance(response, ExtendedModelResponse):
        updated = _stamp_response_source(response.model_response, source)
        return response if updated is response.model_response else replace(response, model_response=updated)
    if isinstance(response, AIMessage):
        return _stamp_ai_message_source(response, source)
    result = getattr(response, "result", None)
    if isinstance(result, (list, tuple)):
        for index in range(len(result) - 1, -1, -1):
            message = result[index]
            if isinstance(message, AIMessage):
                stamped = _stamp_ai_message_source(message, source)
                if stamped is message:
                    return response
                updated_result = list(result)
                updated_result[index] = stamped
                return replace(response, result=updated_result)
    return response


def _strip_response_chain_ids(request: ModelRequest) -> ModelRequest:
    """Clear OpenAI ``resp_`` chain IDs on the outbound request copy only."""
    messages = getattr(request, "messages", None)
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
        return request
    stripped = [without_response_chain_id(message) for message in messages]
    if not any(after is not before for after, before in zip(stripped, messages, strict=True)):
        return request
    return replace_request_messages(request, stripped) or request


def _raise_for_empty_response(response: ModelCallResult) -> None:
    """在响应写入图状态前把零内容 stop 转换为可重试错误。"""
    if is_empty_stop_response(response):
        raise EmptyModelResponseError(response_message=last_ai_message(response))


def _consume_empty_response_retry(request: ModelRequest) -> bool:
    """Consume the one empty-response retry budget stored in run context."""
    runtime = getattr(request, "runtime", None)
    context = getattr(runtime, "context", None)
    if not isinstance(context, dict):
        # Direct middleware calls without runtime context retain one retry per call.
        return True
    if context.get(_EMPTY_RESPONSE_RETRY_CONTEXT_KEY) is _EMPTY_RESPONSE_RETRY_CONSUMED:
        return False
    context[_EMPTY_RESPONSE_RETRY_CONTEXT_KEY] = _EMPTY_RESPONSE_RETRY_CONSUMED
    return True


_RETRIABLE_STATUS_CODES = {408, 409, 425, 429, 500, 502, 503, 504, 529}

# Context-window overflow reaches the middleware as a 400 on most providers (413
# on a few gateways). It is not a transient failure: retrying the same payload
# cannot succeed, and the generic 400 path gives up without shrinking anything.
# These markers separate an overflow from other 400s (bad parameters, malformed
# tool schemas), which must keep the generic path.
_CONTEXT_OVERFLOW_CODES = frozenset(
    {
        "context_length_exceeded",
        "context_overflow",
        "prompt_too_long",
        "input_too_long",
        "request_too_large",
        "string_above_max_length",
    }
)
_CONTEXT_OVERFLOW_PHRASES = (
    "maximum context length",
    "context window of",
    "context length exceeded",
    "prompt is too long",
    "input length exceeds",
    "too many tokens",
    "reduce the length of the messages",
)


def _is_context_overflow(exc: BaseException, *, status: int | None, code: Any) -> bool:
    """Return True when the provider rejected the request for exceeding its window."""
    if isinstance(code, str) and code.strip().casefold() in _CONTEXT_OVERFLOW_CODES:
        return True
    text = f"{_extract_error_detail(exc)} {exc}".casefold()
    if not any(phrase in text for phrase in _CONTEXT_OVERFLOW_PHRASES):
        return False
    # Prose alone is diagnostic data in this middleware (see the in-stream error
    # rule below); the status has to identify a rejected request, and the phrase
    # separates an overflow from unrelated 400s about parameters or schemas.
    return status in {400, 413, 422}


def _is_output_cap(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


# Per-exception retry budget overrides.
#
# Some transient errors are retriable in principle but expensive to retry at
# the default budget. StreamChunkTimeoutError in particular fires after the
# upstream provider has already stalled for `stream_chunk_timeout` seconds
# (typically 120-240s); a full 3-attempt loop can therefore stack 6-12 minutes
# of dead air before surfacing the failure to the user. We keep exactly one
# retry (cheap reconnect that catches genuine transient TCP blips) and then
# fail fast — the same buffered payload is overwhelmingly likely to fail
# again at the upstream provider for the same reason.
#
# Keys are exception class *names* (not classes) so we don't introduce
# import-time coupling on optional dependencies like langchain-openai. The
# value is the absolute max attempt count, NOT additional retries — so a
# value of 2 means "1 first attempt + 1 retry" (the CR-requested
# "keep one retry" behavior).
_RETRY_BUDGET_OVERRIDES: dict[str, int] = {
    "EmptyModelResponseError": 2,
    "StreamChunkTimeoutError": 2,
    "ReadTimeout": 2,
}

# Per-reason retry budget overrides, applied in addition to the per-exception
# overrides above; the tightest bound wins (so neither loosens the other) and
# the user-configured ``retry_max_attempts`` still caps everything.
#
# A burst-rate (``limit_burst_rate``) 429 gets a tight budget on purpose:
# retrying into the burst adds demand to the very request-rate slope being
# throttled, so we keep at most one retry (with a longer backoff) and then shed
# load rather than hammering the provider. Keys are ``_classify_error`` reasons.
_REASON_RETRY_BUDGETS: dict[str, int] = {
    "burst_rate": 2,
}

# Lower-cased message of the ``ValueError`` langchain_core raises when a
# streamed response (HTTP 200) yields no generation chunk at all.
_EMPTY_STREAM_MARKER = "no generations found in stream."

# Structured provider error types that name a server-side failure when no HTTP
# error status exists, e.g. an ``error`` event inside an HTTP-200 stream.
# OpenAI sends ``server_error``; Anthropic documents ``api_error`` (500) and
# ``overloaded_error`` (529) for its stream ``error`` events.
_IN_BAND_ERROR_TYPE_STATUS = {"server_error": 500, "api_error": 500, "overloaded_error": 529}

# Process-global LLM call concurrency cap. ONE limiter is shared across every
# ``LLMErrorHandlingMiddleware`` instance and every call path: the lead agent
# (main event loop), subagents (the isolated persistent loop in
# subagents/executor.py), ``asyncio.run`` tests, and the sync graph path. That
# matters because a provider burst-rate (``limit_burst_rate``) limit fires on
# the *slope* of the request rate, so the cap must bound aggregate in-flight
# calls process-wide - a per-loop cap (which is what asyncio.Semaphore would
# give) is defeated the moment subagent fan-out runs on a second loop.
#
# Correctness invariants the design below preserves:
#   * Lossless waiter handoff: a permit handed to a waiter is *reserved* for
#     that waiter at dequeue time (``granted=True``). If the waiter is
#     cancelled before it wakes, the reserved permit is re-handed to the next
#     waiter (or freed) - so a cancellation in the post-dequeue/pre-reacquire
#     window never strands the next waiter with capacity idle.
#   * Startup-only cap: the cap is resolved ONCE, at the first middleware
#     construction (``_apply_configured_cap``), and frozen thereafter. Later
#     ``__init__`` calls never touch the cap - whether they hold a newer or an
#     older ``AppConfig`` snapshot. This removes the pseudo-generation path
#     entirely: with no cap mutation at runtime there is no downscale that
#     could hand excess permits to queued waiters (keeping ``in_flight`` pegged
#     at the old cap), and no construction-order race where a stale config
#     constructed after a fresher one could restore a higher cap. Per-attempt
#     callers only acquire/release. Changing the cap requires a gateway
#     restart (see ``LlmCallConfig.max_concurrent_calls``).


class _AsyncWaiter:
    """A parked async caller awaiting a transferred permit.

    ``granted`` is flipped to ``True`` (under the limiter lock) at the exact
    moment a permit is reserved for this waiter - by ``release`` handing off a
    returning permit, or by another cancelling waiter handing off its reserved
    permit. The reservation is atomic with the dequeue, so the invariant
    ``granted is True  <=>  not in _async_waiters`` always holds: once granted,
    the permit is already counted in ``_in_flight`` and the waiter need only
    wake and return. A cancelled waiter therefore knows from ``granted``
    whether it owes a handoff (granted) or is merely unregistering (not yet
    granted).
    """

    __slots__ = ("loop", "event", "granted")

    def __init__(self, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
        self.loop = loop
        self.event = event
        self.granted = False


class _ProcessWideLimiter:
    """In-flight call limiter shared across event loops and sync/async wrappers.

    ``asyncio.Semaphore`` binds to the first event loop that uses it and raises
    if acquired from another, so it cannot cap lead-agent and subagent calls
    together (they run on different loops), nor the sync graph path. This
    limiter is built on ``threading`` primitives (not loop-bound): every call
    path shares one in-flight counter and one cap.

    The cap is **immutable**: it is set once at construction (by
    ``_apply_configured_cap`` on the first middleware ``__init__``) and never
    mutated afterwards. Because the cap never changes at runtime there is no
    downscale race (a lowered cap could otherwise keep admitting queued
    waiters until ``in_flight`` drains) and no config-freshness race (a stale
    snapshot constructed later could otherwise restore a higher cap). Per-
    attempt callers (``acquire_sync``/``acquire_async``/``release``) never
    touch the cap. Permits are released in a ``finally`` and an async waiter
    that is cancelled after its permit was reserved hands the reservation to
    the next waiter, so capacity never leaks and a cancellation never strands
    a later waiter.
    """

    def __init__(self, limit: int) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._in_flight = 0
        self._limit = max(0, limit)
        # FIFO of async callers waiting on capacity. Each waiter lives on its
        # caller's loop; release/handoff wakes one across loops via
        # call_soon_threadsafe so the wakeup runs on the right loop.
        self._async_waiters: deque[_AsyncWaiter] = deque()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def in_flight(self) -> int:
        return self._in_flight

    def acquire_sync(self) -> None:
        """Block the calling thread until a permit is available, then take one."""
        with self._cond:
            while not self._try_acquire_locked():
                self._cond.wait()

    def release(self) -> None:
        """Return one permit, handing it to a waiter if one is queued.

        If an async waiter is queued, the returning permit *transfers* to it
        (ownership moves; ``_in_flight`` is unchanged) and its event is set so
        it wakes already owning a permit. Otherwise the permit returns to the
        free pool (``_in_flight -= 1``) and one sync waiter is notified to grab
        it on its next ``_try_acquire_locked`` re-check.
        """
        with self._cond:
            if self._async_waiters:
                waiter = self._async_waiters.popleft()
                waiter.granted = True
                if not self._wake_locked(waiter):
                    # Owner loop closed: the transferred permit is stranded;
                    # hand it to the next waiter or free it.
                    self._handoff_granted_permit_locked()
                return
            if self._in_flight > 0:
                self._in_flight -= 1
            self._cond.notify()

    async def acquire_async(self) -> None:
        """Acquire a permit without blocking the event loop.

        Free capacity -> take one immediately. Otherwise park on an
        ``asyncio.Event``; ``release`` / a cap-raise transfers a permit to us
        (``granted=True``) and sets the event. On cancellation, if a permit was
        already reserved for us, hand it to the next waiter (or free it) so the
        reservation is never lost; if we were still queued (not yet granted),
        just unregister - no permit was reserved for us, so there is nothing to
        release.
        """
        loop = asyncio.get_running_loop()
        while True:
            waiter = _AsyncWaiter(loop=loop, event=asyncio.Event())
            with self._cond:
                if self._try_acquire_locked():
                    return
                if logger.isEnabledFor(logging.DEBUG):
                    logger.debug(
                        "LLM call parking on process-wide limiter (in_flight=%d, limit=%d, queued=%d)",
                        self._in_flight,
                        self._limit,
                        len(self._async_waiters) + 1,
                    )
                self._async_waiters.append(waiter)
            try:
                await waiter.event.wait()
            except asyncio.CancelledError:
                with self._cond:
                    if waiter.granted:
                        # A permit was reserved for us but we're cancelling
                        # before waking. Pass the reservation to the next
                        # waiter (or free it) so it is not stranded.
                        self._handoff_granted_permit_locked()
                    else:
                        # Still queued, never granted (granted is set only when
                        # dequeued, under the lock): just unregister.
                        self._async_waiters.remove(waiter)
                raise
            return  # woken => granted => we own a permit (already in _in_flight)

    def _try_acquire_locked(self) -> bool:
        if self._in_flight < self._limit:
            self._in_flight += 1
            return True
        return False

    def _handoff_granted_permit_locked(self) -> None:
        """Transfer an already-reserved permit to the next queued waiter, or free it.

        Used when a waiter that had a permit reserved cancels before waking, or
        when a reservation target's loop is dead. The permit is already counted
        in ``_in_flight``; transferring keeps it counted (ownership moves to the
        next waiter), freeing returns it to the pool. Either way ``_in_flight``
        stays correct and the reservation is never lost.
        """
        while self._async_waiters:
            waiter = self._async_waiters.popleft()
            waiter.granted = True
            if self._wake_locked(waiter):
                return  # ownership transferred; _in_flight unchanged
            # dead loop; try the next waiter
        # No async waiter to take it: free the permit and wake a sync waiter.
        if self._in_flight > 0:
            self._in_flight -= 1
        self._cond.notify()

    def _wake_locked(self, waiter: _AsyncWaiter) -> bool:
        """Schedule ``event.set`` on the waiter's loop. False if the loop is dead."""
        try:
            waiter.loop.call_soon_threadsafe(waiter.event.set)
            return True
        except RuntimeError:
            return False  # owner loop closed: the wakeup cannot land


_LIMITER_LOCK = threading.Lock()
_PROCESS_LIMITER: _ProcessWideLimiter | None = None

# Whether the process-wide cap has been resolved yet. The cap is startup-only:
# the first ``LLMErrorHandlingMiddleware`` ``__init__`` resolves it (creating a
# limiter for a positive cap, or leaving it ``None`` for a disabled cap) and
# every subsequent ``__init__`` is a no-op - regardless of whether its
# ``AppConfig`` snapshot is newer or older than the first. This is the single
# owner of the cap; per-attempt callers only acquire/release.
_CAP_RESOLVED: bool = False


def _get_process_limiter() -> _ProcessWideLimiter | None:
    """Return the process-wide LLM-call limiter, or ``None`` when the cap is
    disabled (or before the first middleware construction resolves it).

    Per-attempt callers use this to acquire/release only - it never changes the
    cap. ``limiter is None`` is the sole gate for "cap disabled": a per-call
    short-circuit on the instance's configured value would let a later
    (reloaded) instance with ``max_concurrent_calls=0`` silently drop the cap
    mid-process, which is exactly the hot-reload churn the startup-only design
    removes.
    """
    return _PROCESS_LIMITER


def _apply_configured_cap(limit: int) -> None:
    """Resolve the process-wide cap from the first middleware ``__init__``.

    Startup-only: the very first call wins and freezes the cap. A positive
    ``limit`` creates the limiter at that cap; ``limit <= 0`` resolves the cap
    as disabled (limiter stays ``None``, callers short-circuit on
    ``limiter is None``). Every later call - whether it carries a newer or an
    older ``AppConfig`` snapshot, and whether it would raise or lower the cap -
    is ignored, so the cap can never be mutated at runtime. Changing it requires
    a gateway restart.
    """
    global _PROCESS_LIMITER, _CAP_RESOLVED
    if _CAP_RESOLVED:
        return  # cap already frozen at first construction; this instance is a no-op
    with _LIMITER_LOCK:
        if _CAP_RESOLVED:
            return
        _CAP_RESOLVED = True
        if limit > 0:
            _PROCESS_LIMITER = _ProcessWideLimiter(limit)


class LLMErrorHandlingMiddleware(AgentMiddleware[AgentState]):
    """Retry transient LLM errors and surface graceful assistant messages."""

    retry_max_attempts: int = 3
    retry_base_delay_ms: int = 1000
    retry_cap_delay_ms: int = 8000
    # Longer backoff base used only for burst-rate (limit_burst_rate) 429s, so
    # the single burst retry lands after the throttle window subsides.
    burst_retry_base_delay_ms: int = 5000
    # Process-wide cap on concurrently in-flight LLM calls. 0 disables the cap
    # (default) so existing deployments see no behavior change; set to a
    # positive int to bound aggregate concurrency and smooth provider
    # burst-rate (limit_burst_rate) spikes. See _get_process_limiter.
    max_concurrent_llm_calls: int = 0

    def __init__(
        self,
        *,
        app_config: AppConfig,
        primary_model_name: str | None = None,
        fallback_models: Sequence[Any] = (),
        inner_context_budget: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)

        # Assembly-resolved fallback chain (see ``deerflow.models.fallbacks``).
        # Each entry carries the configured name and an already-built model, so
        # the error path never constructs providers while a request is failing.
        self.primary_model_name = primary_model_name
        self.fallback_models = tuple(fallback_models)
        # When an inner ContextBudgetMiddleware is mounted on the same stack
        # (after DeferredToolFilterMiddleware and SystemMessageCoalescingMiddleware),
        # defer fallback context budgeting to that inner boundary so unpromoted
        # deferred tool schemas are stripped and system blocks coalesced first.
        self._inner_context_budget = inner_context_budget
        # Fallback progress is run-scoped (see ``_fallback_state``); this
        # instance-level state only backs direct calls that carry no runtime
        # context, where there is exactly one caller.
        self._direct_call_fallback_state = _ModelFallbackState()

        self.circuit_failure_threshold = app_config.circuit_breaker.failure_threshold
        self.circuit_recovery_timeout_sec = app_config.circuit_breaker.recovery_timeout_sec

        # Retry / backoff / concurrency knobs are all configured via the
        # ``llm_call`` section of config.yaml; they override the class defaults
        # above so operators can tune them without code changes.
        llm_call = app_config.llm_call
        self.retry_max_attempts = llm_call.retry_max_attempts
        self.retry_base_delay_ms = llm_call.retry_base_delay_ms
        self.retry_cap_delay_ms = llm_call.retry_cap_delay_ms
        self.burst_retry_base_delay_ms = llm_call.burst_retry_base_delay_ms
        self.max_concurrent_llm_calls = llm_call.max_concurrent_calls

        # Resolve the process-wide cap (startup-only: the first ``__init__`` in
        # the process wins and freezes it; later instances - newer or older
        # config - are no-ops). Per-attempt callers only acquire/release, so the
        # cap can never be mutated at runtime and there is no downscale or
        # config-freshness race to admit waiters above the live cap.
        _apply_configured_cap(self.max_concurrent_llm_calls)

        # Circuit breaker state, keyed by the active model identity so runs
        # sharing this middleware (e.g. a cached DeerFlowClient graph) do not
        # let one run's backup failures open or reset another run's primary.
        self._circuit_lock = threading.Lock()
        self._circuit_breakers: dict[str, _CircuitBreakerState] = {}
        # Recovery timing uses a monotonic clock, not wall time: ``open_until``
        # is a *duration* deadline (now + recovery_timeout_sec), and a wall-clock
        # backward step (NTP correction, VM resume, manual change) while the circuit
        # is open would hold the fast-fail window open far past the configured
        # timeout — shedding every LLM call until the clock caught up — while a
        # forward jump would end it early. ``time.monotonic`` never moves backward
        # and matches the rest of the harness's timeout/deadline convention. The
        # reference is instance-held so tests can inject a deterministic clock.
        # ``0.0`` is below any monotonic reading, so the initial closed state never
        # reads as a pending open window.
        self._circuit_clock = time.monotonic

    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "context_trim_policy": CONTEXT_TRIM_POLICY,
            "empty_response_retry_limit": 1,
            "empty_response_retry_scope": "run",
            "error_classification": "structured_evidence_v1",
            "overflow_retry_budget": "provider_scaled_v1",
            "fallback_chain": [self._fallback_policy_entry(fallback) for fallback in self.fallback_models],
        }

    @staticmethod
    def _fallback_policy_entry(fallback: Any) -> dict[str, object]:
        """Ordered, JSON-safe fallback identity for the assembly fingerprint.

        The chain changes runtime behaviour, so a renamed-only no-op must still
        show up when a backup's provider, model or settings change. Entries carry
        a settings hash, never a credential value.
        """
        entry: dict[str, object] = {"name": getattr(fallback, "name", None)}
        policy = getattr(fallback, "policy", None)
        if isinstance(policy, Mapping):
            entry.update(policy)
        entry["context_window"] = getattr(fallback, "context_window", None)
        entry["output_cap"] = getattr(fallback, "output_cap", None)
        return entry

    def _max_attempts_for(self, exc: BaseException, reason: str = "transient") -> int:
        """Return the effective max attempt count for this exception.

        The user-configured ``retry_max_attempts`` is the ceiling; per-exception
        (``_RETRY_BUDGET_OVERRIDES``, keyed by class name) and per-reason
        (``_REASON_RETRY_BUDGETS``, keyed by ``_classify_error`` reason)
        overrides can only *tighten* it. The tightest bound wins, so a burst-rate
        429 never gets more attempts than its dedicated budget even if the
        operator raised the global cap.
        """
        candidates = [self.retry_max_attempts]
        class_override = _RETRY_BUDGET_OVERRIDES.get(type(exc).__name__)
        if class_override is not None:
            candidates.append(class_override)
        # Connection/timeout types already establish a transient transport failure.
        if isinstance(exc, openai.APIError) and not isinstance(exc, openai.APIConnectionError) and not _has_status_or_error_code(exc):
            candidates.append(2)
        reason_override = _REASON_RETRY_BUDGETS.get(reason)
        if reason_override is not None:
            candidates.append(reason_override)
        return min(candidates)

    def _legacy_circuit_key(self) -> str:
        return self.primary_model_name if isinstance(self.primary_model_name, str) and self.primary_model_name else _CIRCUIT_DEFAULT_KEY

    def _circuit_key(self, state: _ModelFallbackState) -> str:
        """Return the breaker key for the model this request will reach."""
        name = getattr(state.active, "name", None)
        if isinstance(name, str) and name:
            return name
        return self._legacy_circuit_key()

    def _breaker_locked(self, key: str | None) -> _CircuitBreakerState:
        resolved = key if key is not None else self._legacy_circuit_key()
        breaker = self._circuit_breakers.get(resolved)
        if breaker is None:
            breaker = _CircuitBreakerState()
            self._circuit_breakers[resolved] = breaker
        return breaker

    def _legacy_breaker(self) -> _CircuitBreakerState:
        with self._circuit_lock:
            return self._breaker_locked(None)

    @property
    def _circuit_state(self) -> str:
        return self._legacy_breaker().state

    @_circuit_state.setter
    def _circuit_state(self, value: str) -> None:
        self._legacy_breaker().state = value

    @property
    def _circuit_failure_count(self) -> int:
        return self._legacy_breaker().failure_count

    @_circuit_failure_count.setter
    def _circuit_failure_count(self, value: int) -> None:
        self._legacy_breaker().failure_count = value

    @property
    def _circuit_open_until(self) -> float:
        return self._legacy_breaker().open_until

    @_circuit_open_until.setter
    def _circuit_open_until(self, value: float) -> None:
        self._legacy_breaker().open_until = value

    @property
    def _circuit_probe_in_flight(self) -> bool:
        return self._legacy_breaker().probe_in_flight

    @_circuit_probe_in_flight.setter
    def _circuit_probe_in_flight(self, value: bool) -> None:
        self._legacy_breaker().probe_in_flight = value

    def _check_circuit(self, key: str | None = None, *, probe_token: object | None = None) -> bool:
        """Returns True if circuit is OPEN (fast fail), False otherwise."""
        with self._circuit_lock:
            breaker = self._breaker_locked(key)
            now = self._circuit_clock()

            if breaker.state == "open":
                if now < breaker.open_until:
                    return True
                breaker.generation += 1
                breaker.state = "half_open"
                breaker.probe_in_flight = False
                breaker.probe_token = None

            if breaker.state == "half_open":
                if breaker.probe_in_flight:
                    return True
                breaker.probe_in_flight = True
                breaker.probe_token = probe_token
                if isinstance(probe_token, _CircuitAdmission):
                    probe_token.generation = breaker.generation
                    probe_token.key = key if key is not None else self._legacy_circuit_key()
                return False

            if isinstance(probe_token, _CircuitAdmission):
                probe_token.generation = breaker.generation
                probe_token.key = key if key is not None else self._legacy_circuit_key()
            return False

    def _owns_current_circuit_generation(self, key: str | None, admission: _CircuitAdmission | None) -> bool:
        breaker = self._breaker_locked(key)
        if admission is None:
            return True
        resolved = key if key is not None else self._legacy_circuit_key()
        if admission.key is not None and admission.key != resolved:
            return False
        if admission.generation != breaker.generation:
            return False
        if breaker.state == "half_open":
            return breaker.probe_token is admission
        return breaker.state == "closed"

    def _record_success(self, key: str | None = None, *, admission: _CircuitAdmission | None = None) -> None:
        with self._circuit_lock:
            if not self._owns_current_circuit_generation(key, admission):
                return
            breaker = self._breaker_locked(key)
            if breaker.state != "closed" or breaker.failure_count > 0:
                logger.info("Circuit breaker reset (Closed). LLM service recovered.")
            if breaker.state == "half_open":
                breaker.generation += 1
            breaker.failure_count = 0
            breaker.open_until = 0.0
            breaker.state = "closed"
            breaker.probe_in_flight = False
            breaker.probe_token = None

    def _record_failure(self, key: str | None = None, *, admission: _CircuitAdmission | None = None) -> None:
        with self._circuit_lock:
            if not self._owns_current_circuit_generation(key, admission):
                return
            breaker = self._breaker_locked(key)
            if breaker.state == "half_open":
                breaker.open_until = self._circuit_clock() + self.circuit_recovery_timeout_sec
                breaker.generation += 1
                breaker.state = "open"
                breaker.probe_in_flight = False
                breaker.probe_token = None
                logger.error(
                    "Circuit breaker probe failed (Open). Will probe again after %ds.",
                    self.circuit_recovery_timeout_sec,
                )
                return

            breaker.failure_count += 1
            if breaker.failure_count >= self.circuit_failure_threshold:
                breaker.open_until = self._circuit_clock() + self.circuit_recovery_timeout_sec
                if breaker.state != "open":
                    breaker.generation += 1
                    breaker.state = "open"
                    breaker.probe_in_flight = False
                    breaker.probe_token = None
                    logger.error(
                        "Circuit breaker tripped (Open). Threshold reached (%d). Will probe after %ds.",
                        self.circuit_failure_threshold,
                        self.circuit_recovery_timeout_sec,
                    )

    def _release_half_open_probe(self, key: str | None = None, *, admission: _CircuitAdmission | None = None) -> None:
        """Release the in-flight half-open probe without recording a failure.

        Used when something other than a classified success/failure consumes the probe (a
        GraphBubbleUp control-flow signal, or a non-retriable error), so the circuit can admit
        the next probe instead of fast-failing forever. The admission identity prevents an
        older call from releasing a different call's probe.
        """
        with self._circuit_lock:
            if not self._owns_current_circuit_generation(key, admission):
                return
            breaker = self._breaker_locked(key)
            if breaker.state == "half_open":
                breaker.generation += 1
                breaker.probe_in_flight = False
                breaker.probe_token = None

    def _classify_error(self, exc: BaseException) -> tuple[bool, str]:
        if isinstance(exc, AdmissionError):
            return False, "admission"
        if isinstance(exc, EmptyModelResponseError):
            return True, "empty_response"
        status = _extract_status_code(exc)
        if status is None:
            status = _extract_in_band_status(exc, include_type=False)
        code = _extract_error_code(exc)
        code = code.strip().casefold() if isinstance(code, str) else None
        if _is_context_overflow(exc, status=status, code=code):
            return False, "context_overflow"
        if status in {401, 403}:
            return False, "auth"
        # Exact provider codes refine a rate-limit response, never override a
        # contradictory HTTP status. Prose is retained as diagnostic data only.
        if status in {None, 429}:
            if code in {"insufficient_quota", "quota_exceeded", "billing_hard_limit_reached"}:
                return False, "quota"
            if code == "limit_burst_rate":
                return True, "burst_rate"
            if code in {"rate_limit_exceeded", "rate_limit_error"}:
                return True, "transient"
        if status is None:
            status = _extract_in_band_status(exc)
        if status is not None:
            return (True, "transient") if status in _RETRIABLE_STATUS_CODES or 500 <= status <= 599 else (False, "generic")
        if code in {"invalid_api_key", "authentication_error", "permission_denied"}:
            return False, "auth"
        if isinstance(exc, (TimeoutError, ConnectionError, httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, openai.APIConnectionError)):
            return True, "transient"
        # This exact LangChain adapter sentinel is a protocol failure, unlike
        # arbitrary IndexError or text mentioning an empty response.
        if isinstance(exc, ValueError) and str(exc).strip().casefold() == _EMPTY_STREAM_MARKER:
            return True, "transient"
        # OpenAI can report a failure inside an HTTP-200 stream without a
        # status or structured error code. Exception type is the only evidence
        # available in that case, so allow one reconnect and then surface it.
        if isinstance(exc, openai.APIError) and not _has_status_or_error_code(exc):
            return True, "transient"
        return False, "generic"

    def _bounded_model_call_sync(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        """Run one sync model attempt under the process-global concurrency cap.

        The limiter wraps a *single* attempt only (not the retry loop), so
        backoff sleeps release the slot for other callers. ``limiter is None``
        (cap disabled at startup) is a direct passthrough; a non-``None``
        limiter is always consulted - the cap is frozen at the first
        ``__init__``, so a later instance whose ``max_concurrent_llm_calls`` is
        0 cannot silently drop it. Permits release on any exit (return or
        raise) via ``finally`` so a raised handler never leaks a slot.
        """
        limiter = _get_process_limiter()
        if limiter is None:
            return handler(request)
        limiter.acquire_sync()
        try:
            return handler(request)
        finally:
            limiter.release()

    async def _bounded_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """Run one async model attempt under the process-global concurrency cap.

        The limiter wraps a *single* attempt only (not the retry loop), so
        backoff sleeps release the slot for other callers - we bound in-flight
        requests, not waiting ones. ``limiter is None`` (cap disabled at
        startup) is a direct passthrough; a non-``None`` limiter is always
        consulted (cap frozen at first ``__init__``). Permits release on any
        exit (return, raise, or cancellation) via ``finally``;
        ``acquire_async`` separately cleans up if cancelled while waiting, so
        capacity never leaks.
        """
        limiter = _get_process_limiter()
        if limiter is None:
            return await handler(request)
        await limiter.acquire_async()
        try:
            return await handler(request)
        finally:
            limiter.release()

    def _build_retry_delay_ms(self, prev_delay_ms: int | None, exc: BaseException, reason: str = "transient") -> int:
        """Compute the next retry delay (ms) using decorrelated jitter.

        A finite ``Retry-After`` up to 24 hours is honored as-is (no
        jitter) - the server told us exactly when to come back, and for a
        burst-rate 429 this is strongly preferred over any computed delay.
        Otherwise AWS-style "decorrelated jitter" is applied:
        ``delay = random(base, min(cap, max(base, seed * 3)))`` where ``seed``
        is the previous delay, or the reason-specific base on the first retry
        (``prev_delay_ms is None``). The window is clamped to the cap *before*
        drawing (not after) so the distribution stays uniform up to the cap
        rather than piling up at it. ``reason="burst_rate"`` swaps in
        ``burst_retry_base_delay_ms`` (longer than the normal base) so the
        single burst retry lands after the throttle window subsides.

        Seeding the first retry from the *reason-specific* base (not always the
        normal base) is what keeps the first-and-only burst retry
        non-degenerate: with the normal base (1000ms) the burst window would
        collapse to ``randint(5000, max(5000, 1000*3)) = randint(5000, 5000)``
        and every concurrent burst failure would realign on the same 5s tick.
        Seeding from 5000ms gives ``randint(5000, min(8000, 15000)) =
        randint(5000, 8000)`` with defaults, so a fleet that failed together
        spreads out across the whole window.

        Deterministic exponential backoff (``base * 2^(attempt-1)``) makes
        every concurrent retryer realign on the same backoff ticks; when a
        whole fleet fails at once (e.g. a provider burst-rate limit at the
        morning peak) that synchronized retry storm re-triggers the very limit
        we are backing off from. Decorrelated jitter spreads those retries
        across a random window so they don't re-peak in lockstep.
        """
        retry_after = _extract_retry_after_ms(exc)
        if retry_after is not None:
            return retry_after
        base = self.burst_retry_base_delay_ms if reason == "burst_rate" else self.retry_base_delay_ms
        cap = self.retry_cap_delay_ms
        seed = base if prev_delay_ms is None else prev_delay_ms
        # Clamp the window to the cap *before* drawing so the jitter spreads
        # uniformly across [base, min(cap, seed*3)] instead of concentrating at
        # the cap: with defaults seed*3 (=15000) >> cap (=8000), drawing
        # randint(base, seed*3) then min(delay, cap) would put ~70% of draws at
        # exactly cap, re-clustering a fleet that the jitter is meant to spread.
        high = min(cap, max(base, seed * 3))
        if high < base:
            return cap  # base exceeds cap (misconfiguration): the cap wins
        return random.randint(base, high)

    def _build_retry_message(
        self,
        attempt: int,
        wait_ms: int,
        reason: str,
        *,
        max_attempts: int,
    ) -> str:
        seconds = max(1, round(wait_ms / 1000))
        reason_text = {
            "busy": "provider is busy",
            "burst_rate": "provider is throttling request burst rate",
            "empty_response": "provider returned an empty response",
        }.get(reason, "provider request failed temporarily")
        # ``max_attempts`` is the *effective* budget for this call (from
        # ``_max_attempts_for``), not the configured ceiling: a burst-rate call
        # is capped at 2 attempts, so its message must read ``1/2`` not ``1/3``
        # even when ``retry_max_attempts`` is the default 3 - otherwise the UI
        # promises a retry that will never happen.
        return f"LLM request retry {attempt}/{max_attempts}: {reason_text}. Retrying in {seconds}s."

    def _build_circuit_breaker_message(self) -> str:
        return "The configured LLM provider is currently unavailable due to continuous failures. Circuit breaker is engaged to protect the system. Please wait a moment before trying again."

    def _build_error_fallback_message(
        self,
        content: str,
        *,
        error_type: str,
        reason: str,
        detail: str,
        error_status_code: int | None = None,
        error_code: str | None = None,
        response_message: AIMessage | None = None,
    ) -> AIMessage:
        additional_kwargs = dict(response_message.additional_kwargs or {}) if response_message is not None else {}
        additional_kwargs.update(
            {
                "deerflow_error_fallback": True,
                "error_type": error_type,
                "error_reason": reason,
                "error_detail": detail,
            }
        )
        if isinstance(error_status_code, int) and not isinstance(error_status_code, bool):
            additional_kwargs["error_status_code"] = error_status_code
        if isinstance(error_code, str) and error_code:
            additional_kwargs["error_code"] = error_code[:128]
        if response_message is not None:
            return response_message.model_copy(
                update={
                    "content": append_visible_text(response_message, content),
                    "additional_kwargs": additional_kwargs,
                }
            )
        return AIMessage(content=content, additional_kwargs=additional_kwargs)

    def _build_user_message(self, exc: BaseException, reason: str) -> str:
        detail = _extract_error_detail(exc)
        if reason == "quota":
            return "The configured LLM provider rejected the request because the account is out of quota, billing is unavailable, or usage is restricted. Please fix the provider account and try again."
        if reason == "auth":
            return "The configured LLM provider rejected the request because authentication or access is invalid. Please check the provider credentials and try again."
        if reason == "burst_rate":
            return "The configured LLM provider is temporarily throttling requests because the request rate increased too quickly (burst-rate limit). Please wait a moment and try again."
        if reason == "empty_response":
            return "The configured LLM provider returned an empty response after one automatic retry. Please continue the conversation or use a different model."
        if reason in {"busy", "transient"}:
            if isinstance(exc, (TimeoutError, httpx.ReadError, httpx.RemoteProtocolError)):
                return "The model's streaming response was interrupted before it could finish. The cause is unknown from this error. Please try again; if it persists, inspect the provider and connection diagnostics."
            return "The configured LLM provider is temporarily unavailable after multiple retries. Please wait a moment and continue the conversation."
        return f"LLM request failed: {detail}"

    def _build_user_fallback_message(self, exc: BaseException, reason: str) -> AIMessage:
        error_status_code = _extract_status_code(exc)
        if error_status_code is None:
            error_status_code = _extract_in_band_status(exc, include_type=False)
        error_code = _extract_error_code(exc)
        return self._build_error_fallback_message(
            self._build_user_message(exc, reason),
            error_type=type(exc).__name__,
            reason=reason,
            detail=_extract_error_detail(exc),
            error_status_code=error_status_code,
            error_code=error_code if isinstance(error_code, str) else None,
            response_message=exc.response_message if isinstance(exc, EmptyModelResponseError) else None,
        )

    def _build_retry_event(
        self,
        attempt: int,
        wait_ms: int,
        reason: str,
        *,
        max_attempts: int,
    ) -> dict[str, Any]:
        return {
            "type": "llm_retry",
            "attempt": attempt,
            # Effective budget for this call (burst-rate == 2), not the
            # configured ceiling - the frontend renders this and the
            # ``message`` below, so both must describe the loop that runs.
            "max_attempts": max_attempts,
            "wait_ms": wait_ms,
            "reason": reason,
            "message": self._build_retry_message(attempt, wait_ms, reason, max_attempts=max_attempts),
        }

    def _emit_retry_event(
        self,
        attempt: int,
        wait_ms: int,
        reason: str,
        *,
        max_attempts: int,
    ) -> None:
        try:
            from langgraph.config import get_stream_writer

            writer = get_stream_writer()
            emit_custom_event(
                self._build_retry_event(attempt, wait_ms, reason, max_attempts=max_attempts),
                writer=writer,
            )
        except GraphBubbleUp:
            raise
        except Exception:
            logger.debug("Failed to emit llm_retry event", exc_info=True)

    async def _aemit_retry_event(
        self,
        attempt: int,
        wait_ms: int,
        reason: str,
        *,
        max_attempts: int,
    ) -> None:
        try:
            from langgraph.config import get_stream_writer

            writer = get_stream_writer()
            await aemit_custom_event(
                self._build_retry_event(attempt, wait_ms, reason, max_attempts=max_attempts),
                writer=writer,
            )
        except GraphBubbleUp:
            raise
        except Exception:
            logger.debug("Failed to emit async llm_retry event", exc_info=True)

    # --- Model fallback -----------------------------------------------------

    @staticmethod
    def _model_label(model: Any) -> str | None:
        for attr in ("model_name", "model", "deployment_name"):
            value = getattr(model, attr, None)
            if isinstance(value, str) and value:
                return value
        return None

    @staticmethod
    def _can_fallback(reason: str) -> bool:
        """Only provider-availability failures may switch models.

        Context overflow, auth, quota and generic (often request-shape) errors
        are deterministic for the payload or the deployment, not proof that the
        provider is down; retrying another model would hide the real problem.
        """
        return reason in {"transient", "burst_rate", "empty_response"}

    def _fallback_state(self, request: ModelRequest) -> _ModelFallbackState:
        """Return this run's fallback progress, creating it in the run context.

        ``request.runtime.context`` is a per-invocation dict, so the sticky
        switch lasts exactly one run even when the compiled graph and this
        middleware instance are reused for the next one. A direct call without
        runtime context falls back to the instance state for the same stickiness
        within that call sequence.
        """
        runtime = getattr(request, "runtime", None)
        context = getattr(runtime, "context", None)
        if not isinstance(context, dict):
            return self._direct_call_fallback_state
        state = context.get(_FALLBACK_STATE_CONTEXT_KEY)
        if not isinstance(state, _ModelFallbackState):
            state = _ModelFallbackState()
            context[_FALLBACK_STATE_CONTEXT_KEY] = state
        return state

    def enable_inner_context_budget(self) -> None:
        """Mark that the enclosing stack mounted a fallback-aware inner ContextBudgetMiddleware."""
        self._inner_context_budget = True

    @staticmethod
    def _record_inner_budget_probe(state: _ModelFallbackState, probe: Any) -> None:
        if probe is not None and probe.seen:
            state.inner_budget_observed = True
            state.inner_budget_known_models = tuple(getattr(probe, "known_fallback_models", ()))

    def _defers_fallback_budget(self, state: _ModelFallbackState, fallback: Any) -> bool:
        if state.inner_budget_observed:
            model = getattr(fallback, "model", None)
            if model is None:
                return False
            return any(known is model for known in state.inner_budget_known_models)
        return self._inner_context_budget

    def _bind_active_fallback(self, request: ModelRequest, state: _ModelFallbackState) -> ModelRequest:
        """Rebind the request to the run's active fallback, when it has one."""
        if state.active is None:
            return request
        return self._prepare_fallback_request(
            request,
            state.active,
            apply_budget=not self._defers_fallback_budget(state, state.active),
            clear_response_chain=False,
        )

    def _response_source(self, request: ModelRequest, state: _ModelFallbackState) -> str | None:
        """Identify the configured model that serves this request."""
        if state.active is not None:
            name = getattr(state.active, "name", None)
            if isinstance(name, str) and name:
                return name
            return self._model_label(getattr(state.active, "model", None) or getattr(request, "model", None))
        if isinstance(self.primary_model_name, str) and self.primary_model_name:
            return self.primary_model_name
        return self._model_label(getattr(request, "model", None))

    def _clear_mismatched_response_chain(self, request: ModelRequest, state: _ModelFallbackState) -> ModelRequest:
        """Clear ``resp_`` IDs when the latest response belongs to another or unknown model."""
        if not _needs_response_chain_clear(getattr(request, "messages", None), self._response_source(request, state)):
            return request
        return _strip_response_chain_ids(request)

    def _prepare_fallback_request(
        self,
        request: ModelRequest,
        fallback: Any,
        *,
        apply_budget: bool = True,
        clear_response_chain: bool = True,
    ) -> ModelRequest:
        """Rebind to ``fallback``, optionally clear prior response chain IDs, and optionally apply its context budget."""
        rebound = request.override(model=fallback.model)
        if clear_response_chain:
            rebound = _strip_response_chain_ids(rebound)
        if not apply_budget:
            return rebound
        window = getattr(fallback, "context_window", None)
        if isinstance(window, int) and window > 0:
            # Standalone callers without an inner ContextBudgetMiddleware still
            # enforce the active fallback's own window on Call 1 and Call 2+.
            from deerflow.agents.middlewares.context_budget_middleware import ContextBudgetMiddleware

            output_cap = getattr(fallback, "output_cap", None)
            budget = ContextBudgetMiddleware(
                window,
                output_reserve_tokens=output_cap if isinstance(output_cap, int) and output_cap > 0 else None,
            )
            rebound = budget.bound_request(rebound)
        return rebound

    def _activate_next_fallback(self, request: ModelRequest, state: _ModelFallbackState, *, reason: str) -> tuple[ModelRequest, str] | None:
        """Move the request to the next untried fallback model, or return None."""
        for fallback in self.fallback_models:
            name = getattr(fallback, "name", None)
            if not isinstance(name, str) or name in state.tried:
                continue
            apply_budget = not self._defers_fallback_budget(state, fallback)
            try:
                rebound = self._prepare_fallback_request(request, fallback, apply_budget=apply_budget)
            except Exception:
                logger.warning("Could not bind fallback model '%s' to the request; skipping it.", name, exc_info=True)
                state.tried.add(name)
                continue
            state.tried.add(name)
            state.active = fallback
            logger.warning(
                "LLM provider unavailable (%s) after retries; switching to fallback model '%s'.",
                reason,
                name,
            )
            return rebound, name
        return None

    def _build_fallback_event(self, request: ModelRequest, to_model: str, reason: str, *, from_model: str | None = None) -> dict[str, Any]:
        from_model = from_model or self.primary_model_name or self._model_label(getattr(request, "model", None))
        return {
            "type": "llm_model_fallback",
            "from_model": from_model,
            "to_model": to_model,
            "reason": reason,
            "message": f"Model '{from_model}' is unavailable ({reason}); continuing with fallback model '{to_model}'.",
        }

    def _emit_fallback_event(self, request: ModelRequest, to_model: str, reason: str, *, from_model: str | None = None) -> None:
        try:
            from langgraph.config import get_stream_writer

            writer = get_stream_writer()
            emit_custom_event(self._build_fallback_event(request, to_model, reason, from_model=from_model), writer=writer)
        except GraphBubbleUp:
            raise
        except Exception:
            logger.debug("Failed to emit llm_model_fallback event", exc_info=True)

    async def _aemit_fallback_event(self, request: ModelRequest, to_model: str, reason: str, *, from_model: str | None = None) -> None:
        try:
            from langgraph.config import get_stream_writer

            writer = get_stream_writer()
            await aemit_custom_event(self._build_fallback_event(request, to_model, reason, from_model=from_model), writer=writer)
        except GraphBubbleUp:
            raise
        except Exception:
            logger.debug("Failed to emit async llm_model_fallback event", exc_info=True)

    @staticmethod
    def _declared_output_cap(request: Any, *, active_fallback: Any = None) -> int | None:
        """Return the request's per-call output cap, when the caller declares one."""
        settings = getattr(request, "model_settings", None)
        if isinstance(settings, dict):
            for key in ("max_tokens", "max_output_tokens"):
                value = settings.get(key)
                if _is_output_cap(value):
                    return value
        model = getattr(request, "model", None)
        if active_fallback is not None and getattr(active_fallback, "model", None) is model:
            fallback_cap = getattr(active_fallback, "output_cap", None)
            if _is_output_cap(fallback_cap):
                return fallback_cap
        # The model entry's max_tokens from config.yaml is a constructor field of
        # the chat model (ChatOpenAI/ChatAnthropic ``max_tokens``, Gemini
        # ``max_output_tokens``, Ollama ``num_predict``), not a request setting.
        for attr in ("max_tokens", "max_completion_tokens", "max_output_tokens", "num_predict"):
            value = getattr(model, attr, None)
            if _is_output_cap(value):
                return value
        profile = getattr(model, "profile", None)
        if isinstance(profile, dict):
            value = profile.get("max_output_tokens")
            if _is_output_cap(value):
                return value
        return None

    def _trim_overflow_request(self, request: Any, exc: BaseException, *, active_fallback: Any = None) -> Any | None:
        """Return a request with the oldest history dropped, or None when trimming cannot help."""
        from langchain_core.messages.utils import count_tokens_approximately

        messages = getattr(request, "messages", None)
        if not isinstance(messages, list):
            return None
        # The provider counts the static system prompt too, so it comes out of the
        # budget before the history is trimmed; otherwise a large prompt leaves the
        # retry over the same limit it was supposed to clear.
        system_message = getattr(request, "system_message", None)
        system_tokens = count_tokens_approximately([system_message]) if isinstance(system_message, SystemMessage) else 0
        current = count_tokens_approximately(list(messages)) + system_tokens
        result = trim_messages_for_overflow(
            messages,
            exc=exc,
            detail=_extract_error_detail(exc),
            current_tokens=current,
            fixed_overhead_tokens=system_tokens,
            output_reserve_tokens=self._declared_output_cap(request, active_fallback=active_fallback),
        )
        if result is None:
            return None
        trimmed, _ = result
        return replace_request_messages(request, trimmed)

    def _tighten_inner_overflow_budget(self, probe: Any, exc: BaseException, *, active_fallback: Any = None) -> int | None:
        """Compute a strictly tighter inner budget from the delivered post-budget request.

        Returns ``None`` when the delivered request cannot be shrunk further
        (for example, when only the protected active turn remains), preventing
        a duplicate failing retry.
        """
        delivered = getattr(probe, "delivered_request", None)
        messages = getattr(delivered, "messages", None)
        if not isinstance(messages, list) or not messages:
            return None
        token_counter = overflow_token_counter(getattr(probe, "token_counter", None))
        system_message = getattr(delivered, "system_message", None)
        system_tokens = token_counter([system_message]) if isinstance(system_message, SystemMessage) else 0
        tool_tokens = count_tool_tokens(list(getattr(delivered, "tools", None) or []))
        overhead = system_tokens + tool_tokens
        delivered_tokens = token_counter(messages) + overhead
        if delivered_tokens <= 0:
            return None
        output_reserve = self._declared_output_cap(delivered, active_fallback=active_fallback)
        if output_reserve is None:
            active_model = getattr(active_fallback, "model", None) if active_fallback is not None else None
            known_models = getattr(probe, "known_fallback_models", ())
            if active_model is None or any(known is active_model for known in known_models):
                probe_reserve = getattr(probe, "output_reserve_tokens", None)
                output_reserve = probe_reserve if _is_output_cap(probe_reserve) else None
        result = trim_messages_for_overflow(
            messages,
            exc=exc,
            detail=_extract_error_detail(exc),
            current_tokens=delivered_tokens,
            fixed_overhead_tokens=overhead,
            output_reserve_tokens=output_reserve,
            token_counter=token_counter,
        )
        if result is None:
            return None
        _, target_total = result
        return target_total

    @override
    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        from deerflow.agents.middlewares.context_budget_middleware import track_inner_budget_probe

        entry_request = request
        state = self._fallback_state(entry_request)
        request = self._bind_active_fallback(entry_request, state)
        request = self._clear_mismatched_response_chain(request, state)
        circuit_key = self._circuit_key(state)
        admission = _CircuitAdmission()
        # Each model has its own breaker, so an open circuit means *this* model
        # is unavailable: advance the chain instead of fast-failing the run.
        if self._check_circuit(circuit_key, probe_token=admission):
            failed_model = getattr(state.active, "name", None) or self.primary_model_name
            while True:
                switched = self._activate_next_fallback(entry_request, state, reason="circuit_open")
                if switched is None:
                    return self._build_error_fallback_message(
                        self._build_circuit_breaker_message(),
                        error_type="CircuitBreakerOpen",
                        reason="circuit_open",
                        detail="LLM circuit breaker is open",
                    )
                request, fallback_name = switched
                circuit_key = self._circuit_key(state)
                admission = _CircuitAdmission()
                if self._check_circuit(circuit_key, probe_token=admission):
                    # This fallback's own breaker is open too; keep advancing.
                    continue
                try:
                    self._emit_fallback_event(request, fallback_name, "circuit_open", from_model=failed_model)
                except GraphBubbleUp:
                    self._release_half_open_probe(circuit_key, admission=admission)
                    raise
                break

        attempt = 1
        prev_delay_ms: int | None = None
        overflow_trimmed = False
        overflow_budget_override: int | None = None
        while True:
            budget_probe = None
            try:
                with track_inner_budget_probe(override_budget=overflow_budget_override) as budget_probe:
                    response = self._bounded_model_call_sync(request, handler)
                self._record_inner_budget_probe(state, budget_probe)
                _raise_for_empty_response(response)
                self._record_success(circuit_key, admission=admission)
                return _stamp_response_source(response, self._response_source(request, state))
            except GraphBubbleUp:
                # Preserve LangGraph control-flow signals (interrupt/pause/resume).
                self._release_half_open_probe(circuit_key, admission=admission)
                raise
            except Exception as exc:
                self._record_inner_budget_probe(state, budget_probe)
                _share_rate_limit_cooldown(request, exc)
                retriable, reason = self._classify_error(exc)
                max_attempts = self._max_attempts_for(exc, reason)
                # The trim sends a smaller, different payload, so it is not a blind
                # resend: keep it available even when retry_max_attempts is 1 ("no
                # retry"). overflow_trimmed bounds it to a single attempt.
                if reason == "context_overflow" and not overflow_trimmed:
                    if budget_probe is not None and budget_probe.seen:
                        tightened_budget = self._tighten_inner_overflow_budget(budget_probe, exc, active_fallback=state.active)
                        if tightened_budget is not None:
                            overflow_trimmed = True
                            overflow_budget_override = tightened_budget
                            attempt += 1
                            logger.warning(
                                "Context window exceeded after inner budgeting; tightened budget to %d tokens and retrying once: %s",
                                tightened_budget,
                                _extract_error_detail(exc),
                            )
                            continue
                    else:
                        trimmed_request = self._trim_overflow_request(request, exc, active_fallback=state.active)
                        if trimmed_request is not None:
                            overflow_trimmed = True
                            request = trimmed_request
                            attempt += 1
                            logger.warning(
                                "Context window exceeded; trimmed the outbound request and retrying once: %s",
                                _extract_error_detail(exc),
                            )
                            continue
                should_retry = retriable and attempt < max_attempts
                if should_retry and reason == "empty_response":
                    should_retry = _consume_empty_response_retry(request)
                if should_retry:
                    wait_ms = self._build_retry_delay_ms(prev_delay_ms, exc, reason)
                    prev_delay_ms = wait_ms
                    logger.warning(
                        "Transient LLM error on attempt %d/%d; retrying in %dms: %s",
                        attempt,
                        max_attempts,
                        wait_ms,
                        _extract_error_detail(exc),
                    )
                    try:
                        self._emit_retry_event(attempt, wait_ms, reason, max_attempts=max_attempts)
                    except GraphBubbleUp:
                        self._release_half_open_probe(circuit_key, admission=admission)
                        raise
                    time.sleep(wait_ms / 1000)
                    attempt += 1
                    continue
                logger.warning(
                    "LLM call failed after %d attempt(s): %s",
                    attempt,
                    _extract_error_detail(exc),
                    exc_info=exc,
                )
                if retriable and reason not in _NON_CIRCUIT_FAILURE_REASONS:
                    self._record_failure(circuit_key, admission=admission)
                else:
                    # These outcomes do not show that the provider is broadly unavailable.
                    self._release_half_open_probe(circuit_key, admission=admission)
                if self._can_fallback(reason):
                    failed_model = getattr(state.active, "name", None) or self.primary_model_name
                    activated = False
                    while True:
                        switched = self._activate_next_fallback(entry_request, state, reason=reason)
                        if switched is None:
                            break
                        request, fallback_name = switched
                        circuit_key = self._circuit_key(state)
                        admission = _CircuitAdmission()
                        if self._check_circuit(circuit_key, probe_token=admission):
                            # This fallback's own breaker is open too; keep advancing.
                            continue
                        try:
                            self._emit_fallback_event(request, fallback_name, reason, from_model=failed_model)
                        except GraphBubbleUp:
                            self._release_half_open_probe(circuit_key, admission=admission)
                            raise
                        activated = True
                        break
                    if activated:
                        attempt = 1
                        prev_delay_ms = None
                        overflow_trimmed = False
                        overflow_budget_override = None
                        continue
                return self._build_user_fallback_message(exc, reason)

    @override
    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        from deerflow.agents.middlewares.context_budget_middleware import track_inner_budget_probe

        entry_request = request
        state = self._fallback_state(entry_request)
        request = self._bind_active_fallback(entry_request, state)
        request = self._clear_mismatched_response_chain(request, state)
        circuit_key = self._circuit_key(state)
        admission = _CircuitAdmission()
        # See the sync path: each model has its own breaker, so an open circuit
        # advances the chain rather than fast-failing the run.
        if self._check_circuit(circuit_key, probe_token=admission):
            failed_model = getattr(state.active, "name", None) or self.primary_model_name
            while True:
                switched = self._activate_next_fallback(entry_request, state, reason="circuit_open")
                if switched is None:
                    return self._build_error_fallback_message(
                        self._build_circuit_breaker_message(),
                        error_type="CircuitBreakerOpen",
                        reason="circuit_open",
                        detail="LLM circuit breaker is open",
                    )
                request, fallback_name = switched
                circuit_key = self._circuit_key(state)
                admission = _CircuitAdmission()
                if self._check_circuit(circuit_key, probe_token=admission):
                    # This fallback's own breaker is open too; keep advancing.
                    continue
                try:
                    await self._aemit_fallback_event(request, fallback_name, "circuit_open", from_model=failed_model)
                except GraphBubbleUp:
                    self._release_half_open_probe(circuit_key, admission=admission)
                    raise
                break

        attempt = 1
        prev_delay_ms: int | None = None
        overflow_trimmed = False
        overflow_budget_override: int | None = None
        try:
            while True:
                budget_probe = None
                try:
                    with track_inner_budget_probe(override_budget=overflow_budget_override) as budget_probe:
                        response = await self._bounded_model_call(request, handler)
                    self._record_inner_budget_probe(state, budget_probe)
                    _raise_for_empty_response(response)
                    self._record_success(circuit_key, admission=admission)
                    return _stamp_response_source(response, self._response_source(request, state))
                except GraphBubbleUp:
                    # Preserve LangGraph control-flow signals (interrupt/pause/resume).
                    self._release_half_open_probe(circuit_key, admission=admission)
                    raise
                except Exception as exc:
                    self._record_inner_budget_probe(state, budget_probe)
                    _share_rate_limit_cooldown(request, exc)
                    retriable, reason = self._classify_error(exc)
                    max_attempts = self._max_attempts_for(exc, reason)
                    # Same rationale as the sync path: one trim, then a bounded retry.
                    if reason == "context_overflow" and not overflow_trimmed:
                        if budget_probe is not None and budget_probe.seen:
                            tightened_budget = self._tighten_inner_overflow_budget(budget_probe, exc, active_fallback=state.active)
                            if tightened_budget is not None:
                                overflow_trimmed = True
                                overflow_budget_override = tightened_budget
                                attempt += 1
                                logger.warning(
                                    "Context window exceeded after inner budgeting; tightened budget to %d tokens and retrying once: %s",
                                    tightened_budget,
                                    _extract_error_detail(exc),
                                )
                                continue
                        else:
                            trimmed_request = self._trim_overflow_request(request, exc, active_fallback=state.active)
                            if trimmed_request is not None:
                                overflow_trimmed = True
                                request = trimmed_request
                                attempt += 1
                                logger.warning(
                                    "Context window exceeded; trimmed the outbound request and retrying once: %s",
                                    _extract_error_detail(exc),
                                )
                                continue
                    should_retry = retriable and attempt < max_attempts
                    if should_retry and reason == "empty_response":
                        should_retry = _consume_empty_response_retry(request)
                    if should_retry:
                        wait_ms = self._build_retry_delay_ms(prev_delay_ms, exc, reason)
                        prev_delay_ms = wait_ms
                        logger.warning(
                            "Transient LLM error on attempt %d/%d; retrying in %dms: %s",
                            attempt,
                            max_attempts,
                            wait_ms,
                            _extract_error_detail(exc),
                        )
                        try:
                            await self._aemit_retry_event(attempt, wait_ms, reason, max_attempts=max_attempts)
                        except GraphBubbleUp:
                            self._release_half_open_probe(circuit_key, admission=admission)
                            raise
                        await asyncio.sleep(wait_ms / 1000)
                        attempt += 1
                        continue
                    logger.warning(
                        "LLM call failed after %d attempt(s): %s",
                        attempt,
                        _extract_error_detail(exc),
                        exc_info=exc,
                    )
                    if retriable and reason not in _NON_CIRCUIT_FAILURE_REASONS:
                        self._record_failure(circuit_key, admission=admission)
                    else:
                        # These outcomes do not show that the provider is broadly unavailable.
                        self._release_half_open_probe(circuit_key, admission=admission)
                    if self._can_fallback(reason):
                        failed_model = getattr(state.active, "name", None) or self.primary_model_name
                        activated = False
                        while True:
                            switched = self._activate_next_fallback(entry_request, state, reason=reason)
                            if switched is None:
                                break
                            request, fallback_name = switched
                            circuit_key = self._circuit_key(state)
                            admission = _CircuitAdmission()
                            if self._check_circuit(circuit_key, probe_token=admission):
                                # This fallback's own breaker is open too; keep advancing.
                                continue
                            try:
                                await self._aemit_fallback_event(request, fallback_name, reason, from_model=failed_model)
                            except GraphBubbleUp:
                                self._release_half_open_probe(circuit_key, admission=admission)
                                raise
                            activated = True
                            break
                        if activated:
                            attempt = 1
                            prev_delay_ms = None
                            overflow_trimmed = False
                            overflow_budget_override = None
                            continue
                    return self._build_user_fallback_message(exc, reason)
        except asyncio.CancelledError:
            # Cancellation can arrive during admission, the provider call, retry
            # event delivery, or backoff. It is not a provider failure.
            self._release_half_open_probe(circuit_key, admission=admission)
            raise


def _extract_error_code(exc: BaseException) -> Any:
    for attr in ("code", "error_code"):
        value = getattr(exc, attr, None)
        if value not in (None, ""):
            return value

    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        # Anthropic wraps every error, over HTTP and inside a stream, as
        # {"type": "error", "error": {"type": ...}}. The outer type names no
        # cause, so the nested type is the code.
        envelope = body.get("type") == "error" and isinstance(error, dict)
        for key in ("code",) if envelope else ("code", "type"):
            value = body.get(key)
            if value not in (None, ""):
                return value
        if isinstance(error, dict):
            for key in ("code", "type"):
                value = error.get(key)
                if value not in (None, ""):
                    return value
    return None


def _extract_status_code(exc: BaseException) -> int | None:
    """Return the HTTP error status, skipping a non-error one.

    A stream that fails after the provider answered ``200`` (Anthropic raises
    ``APIStatusError`` with ``status_code == 200``) carries the status of the
    stream opening, not of the failure; the in-band fields describe the failure.
    """
    response = getattr(exc, "response", None)
    for value in (getattr(exc, "status_code", None), getattr(exc, "status", None), getattr(response, "status_code", None)):
        if isinstance(value, int) and not isinstance(value, bool) and 400 <= value <= 599:
            return value
    return None


def _extract_in_band_status(exc: BaseException, *, include_type: bool = True) -> int | None:
    """Read only explicit numeric fields or a provider's server-side error type."""
    body = getattr(exc, "body", None)
    body = body if isinstance(body, dict) else {}
    error = body.get("error")
    error = error if isinstance(error, dict) else {}
    for value in (
        getattr(exc, "code", None),
        body.get("code"),
        error.get("code"),
        body.get("status"),
        body.get("status_code"),
        error.get("status"),
        error.get("status_code"),
    ):
        status = _as_http_status(value)
        if status is not None:
            return status
    if include_type:
        for value in (getattr(exc, "type", None), body.get("type"), error.get("type")):
            status = _IN_BAND_ERROR_TYPE_STATUS.get(value.strip().lower()) if isinstance(value, str) else None
            if status is not None:
                return status
    return None


def _has_status_or_error_code(exc: BaseException) -> bool:
    """Return whether an exception carries a usable status or explicit code."""
    status = _extract_status_code(exc)
    if status is None:
        status = _extract_in_band_status(exc, include_type=False)
    if status is not None:
        return True

    for attr in ("code", "error_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, str) and value.strip():
            return True

    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        return False
    candidates = [body]
    error = body.get("error")
    if isinstance(error, dict):
        candidates.append(error)
    for candidate in candidates:
        for key in ("code", "error_code"):
            value = candidate.get(key)
            if isinstance(value, str) and value.strip():
                return True
    return False


def _as_http_status(value: Any) -> int | None:
    """Return ``value`` as an HTTP status if it is an int or a three-digit string in 400-599."""
    if isinstance(value, str):
        text = value.strip()
        value = int(text) if len(text) == 3 and text.isascii() and text.isdigit() else None
    if isinstance(value, int) and not isinstance(value, bool) and 400 <= value <= 599:
        return value
    return None


def _share_rate_limit_cooldown(request: ModelRequest, exc: BaseException) -> None:
    """Publish a 429 hint even when this call has exhausted its retry budget."""
    if _extract_status_code(exc) != 429:
        return
    try:
        limiter = getattr(request.model, "rate_limiter", None)
        if isinstance(limiter, RequestAdmission):
            wait_ms = _extract_retry_after_ms(exc)
            if wait_ms is not None:
                limiter.defer_for(wait_ms / 1000)
    except Exception:
        # Bookkeeping must not replace the provider's original error outcome.
        logger.debug("Could not share provider cooldown with model admission")


def _extract_retry_after_ms(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None

    raw = None
    header_name = ""
    for key in ("retry-after-ms", "Retry-After-Ms", "retry-after", "Retry-After"):
        header_name = key
        if hasattr(headers, "get"):
            raw = headers.get(key)
        if raw:
            break
    if not raw:
        return None

    try:
        multiplier = 1 if "ms" in header_name.lower() else 1000
        return bounded_retry_after_ms(float(raw) * multiplier)
    except (TypeError, ValueError, OverflowError):
        return parse_retry_after_date_ms(str(raw), now=time.time())


def _extract_error_detail(exc: BaseException) -> str:
    detail = str(exc).strip()
    if detail:
        return detail
    message = getattr(exc, "message", None)
    if isinstance(message, str) and message.strip():
        return message.strip()
    return exc.__class__.__name__
