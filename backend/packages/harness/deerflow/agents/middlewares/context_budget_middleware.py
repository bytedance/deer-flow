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
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any, override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse
from langchain_core.messages import SystemMessage
from langchain_core.messages.utils import count_tokens_approximately

from deerflow.agents.middlewares.context_window import CONTEXT_TRIM_POLICY, replace_request_messages, trim_messages_to_budget

logger = logging.getLogger(__name__)

# Share of the window kept free for the completion and provider framing when the
# model entry does not declare an output cap. Provider rejects in the field are
# reported in total tokens, so the guard budgets against the same total.
_DEFAULT_OUTPUT_RESERVE_RATIO = 0.1
_MIN_OUTPUT_RESERVE_TOKENS = 1024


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
        token_counter: Callable[..., int] = count_tokens_approximately,
    ) -> None:
        super().__init__()
        self._max_input_tokens = max_input_tokens if isinstance(max_input_tokens, int) and max_input_tokens > 0 else None
        self._output_reserve_tokens = output_reserve_tokens if isinstance(output_reserve_tokens, int) and output_reserve_tokens > 0 else None

        if token_counter is count_tokens_approximately:
            self._token_counter = partial(token_counter, use_usage_metadata_scaling=True)
        else:
            self._token_counter = token_counter

    def _count_tools(self, tools: list[Any]) -> int:
        if not tools:
            return 0
        # Tool-schema tokens are estimated by langchain-core only: it accepts
        # the tools= keyword and knows the schema layout. The injected
        # token_counter governs message counting (and usage_metadata scaling)
        # and may be a plain callable that takes no keywords, so do not route
        # tool counting through it.
        return count_tokens_approximately([], tools=tools)

    @classmethod
    def from_model_config(cls, model_config: Any) -> ContextBudgetMiddleware:
        window = getattr(model_config, "context_window", None)
        output_cap = getattr(model_config, "max_tokens", None)
        return cls(window if isinstance(window, int) else None, output_reserve_tokens=output_cap if isinstance(output_cap, int) else None)

    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "context_trim_policy": CONTEXT_TRIM_POLICY,
            "max_input_tokens": self._max_input_tokens,
            "output_reserve_tokens": self._output_reserve_tokens,
            "default_output_reserve_ratio": _DEFAULT_OUTPUT_RESERVE_RATIO,
            "min_output_reserve_tokens": _MIN_OUTPUT_RESERVE_TOKENS,
            "token_counter": _callable_identity(self._token_counter),
        }

    def _budget_for(self, request: ModelRequest) -> int | None:
        window = self._max_input_tokens
        if window is None:
            profile = getattr(getattr(request, "model", None), "profile", None)
            declared = profile.get("max_input_tokens") if isinstance(profile, dict) else None
            if isinstance(declared, int) and declared > 0:
                window = declared
        if window is None:
            return None
        reserve = self._output_reserve_tokens or max(_MIN_OUTPUT_RESERVE_TOKENS, int(window * _DEFAULT_OUTPUT_RESERVE_RATIO))
        return max(1, window - reserve)

    def _bounded_request(self, request: ModelRequest) -> ModelRequest:
        messages = getattr(request, "messages", None)
        if not isinstance(messages, list) or not messages:
            return request
        budget = self._budget_for(request)
        if budget is None:
            return request
        system_message = getattr(request, "system_message", None)
        tools = list(request.tools or [])
        system_tokens = self._token_counter([system_message]) if isinstance(system_message, SystemMessage) else 0
        tool_tokens = self._count_tools(tools)
        total = self._token_counter(messages) + system_tokens + tool_tokens
        if total <= budget:
            return request
        message_budget = budget - system_tokens - tool_tokens
        if message_budget <= 0:
            logger.warning(
                "Request exceeds the model context window and the system prompt and tools alone fill the budget: tokens=%d budget=%d system=%d tools=%d",
                total,
                budget,
                system_tokens,
                tool_tokens,
            )
            return request
        trimmed = trim_messages_to_budget(messages, target_tokens=message_budget, token_counter=self._token_counter)
        if trimmed is None:
            logger.warning(
                "Request exceeds the model context window and cannot be trimmed without dropping the active turn: tokens=%d budget=%d",
                total,
                budget,
            )
            return request
        logger.warning(
            "Request trimmed to fit the model context window: tokens=%d budget=%d messages=%d->%d",
            total,
            budget,
            len(messages),
            len(trimmed),
        )
        return replace_request_messages(request, trimmed) or request

    def bound_request(self, request: ModelRequest) -> ModelRequest:
        """Apply this guard's budget to one request copy.

        Public so a model switch can reuse the same trimming with the model it
        is switching to: the middleware instance that wraps this call is
        anchored to the primary's window, which may be larger than a fallback's.
        """
        return self._bounded_request(request)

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
