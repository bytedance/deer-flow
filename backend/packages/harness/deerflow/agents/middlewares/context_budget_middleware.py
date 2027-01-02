"""Keep the outbound model request inside the model's declared context window.

Compaction (``DeerFlowSummarizationMiddleware``) is the primary way history
shrinks, but it is an LLM call: it can be skipped, fail, or sit in the
chunk-limit cooldown. Nothing else bounds the assembled request today, so a
thread that outgrew the window keeps failing with a provider 400. This guard is
the backstop for those turns.

It runs at the model-call boundary and edits the request copy only. The stored
thread state, checkpoints and memory are untouched; when the request already
fits, the guard does nothing. It requires a declared window (``context_window``
on the model entry, attached to the model profile as ``max_input_tokens``);
without one there is no budget to enforce, and the overflow recovery in
``LLMErrorHandlingMiddleware`` still covers the provider rejection.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Any, override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse
from langchain_core.messages import SystemMessage
from langchain_core.messages.utils import count_tokens_approximately

from deerflow.agents.middlewares.context_window import (
    CONTEXT_TRIM_POLICY,
    count_tool_tokens,
    overflow_token_counter,
    replace_request_messages,
    trim_messages_to_budget,
)

logger = logging.getLogger(__name__)

# Share of the window kept free for the completion and provider framing when the
# model entry does not declare an output cap. Provider rejects in the field are
# reported in total tokens, so the guard budgets against the same total.
_DEFAULT_OUTPUT_RESERVE_RATIO = 0.1
_MIN_OUTPUT_RESERVE_TOKENS = 1024


def effective_input_budget(window: int, output_reserve: int | None) -> int:
    """Leave the same completion headroom for pinned context and request trimming."""
    reserve = output_reserve or max(_MIN_OUTPUT_RESERVE_TOKENS, int(window * _DEFAULT_OUTPUT_RESERVE_RATIO))
    return max(1, window - reserve)


@dataclass(slots=True)
class InnerBudgetProbe:
    """Per-attempt coordination between outer error handling and inner budgeting.

    ``LLMErrorHandlingMiddleware`` sets an active probe across one inner
    ``handler(request)`` invocation so that:

    1. When an inner ``ContextBudgetMiddleware`` runs, the outer middleware
       observes the post-filter, post-coalesce, post-budget request actually
       delivered to the provider.
    2. On a single bounded ``context_overflow`` retry, the outer middleware can
       tighten the inner budget relative to that delivered request instead of
       recomputing against the untrimmed outer request.
    """

    override_budget: int | None = None
    seen: bool = False
    delivered_request: Any = None
    effective_budget: int | None = None
    output_reserve_tokens: int | None = None
    token_counter: Callable[..., int] | None = None
    known_fallback_models: tuple[Any, ...] = ()
    trim_log_level: int = logging.WARNING


_ACTIVE_BUDGET_PROBE: ContextVar[InnerBudgetProbe | None] = ContextVar(
    "deerflow_active_context_budget_probe",
    default=None,
)


@contextmanager
def track_inner_budget_probe(override_budget: int | None = None, *, trim_log_level: int = logging.WARNING) -> Iterator[InnerBudgetProbe]:
    """Bind a fresh per-attempt probe for one outer-to-inner model call."""
    probe = InnerBudgetProbe(override_budget=override_budget, trim_log_level=trim_log_level)
    token = _ACTIVE_BUDGET_PROBE.set(probe)
    try:
        yield probe
    finally:
        _ACTIVE_BUDGET_PROBE.reset(token)


def delivered_model_request(request: Any) -> Any:
    """Return the request the inner budget guard sent for *request* in this attempt.

    Lets a middleware outside the guard see what was trimmed. Falls back to
    *request* when no guard ran.
    """
    probe = _ACTIVE_BUDGET_PROBE.get()
    return probe.delivered_request if probe is not None and probe.seen else request


def _positive_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _callable_identity(counter: Callable[..., int]) -> str:
    if isinstance(counter, partial):
        func_identity = _callable_identity(counter.func)
        return f"{func_identity}(args={counter.args}, kwargs={counter.keywords})"

    module = getattr(counter, "__module__", "")
    qualname = getattr(counter, "__qualname__", None) or getattr(counter, "__name__", None) or type(counter).__name__

    return f"{module}.{qualname}" if module else str(qualname)


class ContextBudgetMiddleware(AgentMiddleware[AgentState]):
    """Trim the request copy when it would exceed the model's context window."""

    def __init__(
        self,
        max_input_tokens: int | None = None,
        *,
        output_reserve_tokens: int | None = None,
        fallback_models: Sequence[Any] = (),
        token_counter: Callable[..., int] = count_tokens_approximately,
    ) -> None:
        super().__init__()
        self._max_input_tokens = _positive_int(max_input_tokens)
        self._output_reserve_tokens = _positive_int(output_reserve_tokens)
        self._fallback_models = tuple(fallback_models)
        self._fallback_budgets = tuple(
            (
                getattr(fallback, "model", None),
                _positive_int(getattr(fallback, "context_window", None)),
                _positive_int(getattr(fallback, "output_cap", None)),
            )
            for fallback in self._fallback_models
        )
        self._known_fallback_models = tuple(fallback_model for fallback_model, _, _ in self._fallback_budgets if fallback_model is not None)

        if token_counter is count_tokens_approximately:
            self._token_counter = partial(token_counter, use_usage_metadata_scaling=True)
        else:
            self._token_counter = token_counter

    def _count_tools(self, tools: list[Any]) -> int:
        # Tool-schema tokens are estimated by langchain-core only: it accepts
        # the tools= keyword and knows the schema layout. The injected
        # token_counter governs message counting (and usage_metadata scaling)
        # and may be a plain callable that takes no keywords, so do not route
        # tool counting through it.
        return count_tool_tokens(tools)

    @classmethod
    def from_model_config(cls, model_config: Any, *, output_cap: int | None = None, fallback_models: Sequence[Any] = ()) -> ContextBudgetMiddleware:
        """Build the guard for a run of *model_config*.

        ``output_cap`` is the ``configured_output_cap`` of the run's chat model. Without
        one, the ``max_tokens`` of the model entry is reserved.
        """
        window = getattr(model_config, "context_window", None)
        output_cap = output_cap or getattr(model_config, "max_tokens", None)
        return cls(
            window if isinstance(window, int) else None,
            output_reserve_tokens=output_cap if isinstance(output_cap, int) else None,
            fallback_models=fallback_models,
        )

    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "context_trim_policy": CONTEXT_TRIM_POLICY,
            "context_budget_search": "first_fit_v1",
            "max_input_tokens": self._max_input_tokens,
            "output_reserve_tokens": self._output_reserve_tokens,
            "fallback_budgets": [
                {
                    "name": getattr(fallback, "name", None),
                    "context_window": getattr(fallback, "context_window", None),
                    "output_cap": getattr(fallback, "output_cap", None),
                }
                for fallback in self._fallback_models
            ],
            "default_output_reserve_ratio": _DEFAULT_OUTPUT_RESERVE_RATIO,
            "min_output_reserve_tokens": _MIN_OUTPUT_RESERVE_TOKENS,
            "token_counter": _callable_identity(self._token_counter),
        }

    def _resolve_window_and_reserve(self, model: Any) -> tuple[int | None, int | None]:
        if model is not None:
            for fallback_model, fallback_window, fallback_output_cap in self._fallback_budgets:
                if fallback_model is model:
                    window = fallback_window
                    if window is None:
                        profile = getattr(model, "profile", None)
                        declared = profile.get("max_input_tokens") if isinstance(profile, dict) else None
                        window = _positive_int(declared)
                    return window, fallback_output_cap
        window = self._max_input_tokens
        if window is None:
            profile = getattr(model, "profile", None)
            declared = profile.get("max_input_tokens") if isinstance(profile, dict) else None
            window = _positive_int(declared)
        return window, self._output_reserve_tokens

    def _resolve_budget_and_reserve(self, model: Any) -> tuple[int | None, int | None]:
        window, output_reserve = self._resolve_window_and_reserve(model)
        if window is None:
            return None, output_reserve
        return effective_input_budget(window, output_reserve), output_reserve

    def input_budget(self, model: Any) -> int | None:
        """Return how many input tokens a request to *model* may have before it is trimmed.

        ``None`` means that the window is unknown and nothing is trimmed.
        """
        return self._resolve_budget_and_reserve(model)[0]

    def _bounded_request(self, request: ModelRequest, *, trim_log_level: int = logging.WARNING) -> ModelRequest:
        probe = _ACTIVE_BUDGET_PROBE.get()
        if probe is not None:
            trim_log_level = probe.trim_log_level
        messages = getattr(request, "messages", None)
        if not isinstance(messages, list) or not messages:
            if probe is not None:
                probe.seen = True
                probe.delivered_request = request
                probe.token_counter = self._token_counter
                probe.known_fallback_models = self._known_fallback_models
            return request

        normal_budget, output_reserve = self._resolve_budget_and_reserve(getattr(request, "model", None))
        override_budget = _positive_int(probe.override_budget) if probe is not None else None
        budget = override_budget if override_budget is not None else normal_budget

        def _record_probe(delivered: ModelRequest) -> ModelRequest:
            if probe is not None:
                probe.seen = True
                probe.delivered_request = delivered
                probe.effective_budget = budget
                probe.output_reserve_tokens = output_reserve
                probe.token_counter = self._token_counter
                probe.known_fallback_models = self._known_fallback_models
            return delivered

        if budget is None:
            return _record_probe(request)

        counter = overflow_token_counter(self._token_counter) if override_budget is not None else self._token_counter
        system_message = getattr(request, "system_message", None)
        tools = list(getattr(request, "tools", None) or [])
        system_tokens = counter([system_message]) if isinstance(system_message, SystemMessage) else 0
        tool_tokens = self._count_tools(tools)
        total = counter(messages) + system_tokens + tool_tokens

        if total <= budget:
            return _record_probe(request)

        message_budget = budget - system_tokens - tool_tokens
        if message_budget <= 0:
            logger.warning(
                "Request exceeds the model context window and the system prompt and tools alone fill the budget: tokens=%d budget=%d system=%d tools=%d",
                total,
                budget,
                system_tokens,
                tool_tokens,
            )
            return _record_probe(request)

        trimmed = trim_messages_to_budget(messages, target_tokens=message_budget, token_counter=counter)
        if trimmed is None:
            logger.warning(
                "Request exceeds the model context window and cannot be trimmed without dropping the active turn: tokens=%d budget=%d",
                total,
                budget,
            )
            return _record_probe(request)

        logger.log(
            trim_log_level,
            "Request trimmed to fit the model context window: tokens=%d budget=%d messages=%d->%d",
            total,
            budget,
            len(messages),
            len(trimmed),
        )
        bounded = replace_request_messages(request, trimmed) or request
        return _record_probe(bounded)

    def bound_request(self, request: ModelRequest, *, trim_log_level: int = logging.WARNING) -> ModelRequest:
        """Apply this guard's budget to one request copy.

        Public so a model switch can reuse the same trimming with the model it
        is switching to: the middleware instance that wraps this call is
        anchored to the primary's window, which may be larger than a fallback's.
        Callers can lower the log level for expected trims; untrimmable requests
        still log a warning.
        """
        return self._bounded_request(request, trim_log_level=trim_log_level)

    @override
    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        return handler(self.bound_request(request))

    @override
    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        return await handler(self.bound_request(request))
