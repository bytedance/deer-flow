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
from typing import Any, override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse
from langchain_core.messages.utils import count_tokens_approximately

from deerflow.agents.middlewares.context_window import replace_request_messages, system_prompt_tokens, tool_schema_tokens, trim_messages_to_budget

logger = logging.getLogger(__name__)

# Share of the window kept free for the completion and provider framing when the
# model entry does not declare an output cap. Provider rejects in the field are
# reported in total tokens, so the guard budgets against the same total.
_DEFAULT_OUTPUT_RESERVE_RATIO = 0.1
_MIN_OUTPUT_RESERVE_TOKENS = 1024


class ContextBudgetMiddleware(AgentMiddleware[AgentState]):
    """Trim the request copy when it would exceed the model's context window."""

    def __init__(self, max_input_tokens: int | None = None, *, output_reserve_tokens: int | None = None) -> None:
        super().__init__()
        self._max_input_tokens = max_input_tokens if isinstance(max_input_tokens, int) and max_input_tokens > 0 else None
        self._output_reserve_tokens = output_reserve_tokens if isinstance(output_reserve_tokens, int) and output_reserve_tokens > 0 else None
        # Serializing every schema costs milliseconds with large MCP catalogs and
        # the bound tool list rarely changes between calls, so the last count is
        # kept with the exact tool objects it was taken from.
        self._tool_tokens_cache: tuple[tuple[Any, ...], int] | None = None
        # When the system prompt and tool schemas alone exceed the budget, every
        # model call takes the same pass-through branch. Only the last overhead
        # reported is kept, as (fixed tokens, budget), so the warning fires once
        # per overhead rather than once per call.
        self._reported_fixed_overflow: tuple[int, int] | None = None

    @classmethod
    def from_model_config(cls, model_config: Any) -> ContextBudgetMiddleware:
        window = getattr(model_config, "context_window", None)
        output_cap = getattr(model_config, "max_tokens", None)
        return cls(window if isinstance(window, int) else None, output_reserve_tokens=output_cap if isinstance(output_cap, int) else None)

    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "max_input_tokens": self._max_input_tokens,
            "output_reserve_tokens": self._output_reserve_tokens,
            "default_output_reserve_ratio": _DEFAULT_OUTPUT_RESERVE_RATIO,
            "min_output_reserve_tokens": _MIN_OUTPUT_RESERVE_TOKENS,
            "fixed_request_tokens": "system_prompt+tool_schemas",
        }

    def _tool_tokens(self, request: ModelRequest) -> int:
        tools = getattr(request, "tools", None)
        if not isinstance(tools, list) or not tools:
            return 0
        # Keyed by identity: a bound tool's name, description and schema do not
        # change in place (customizations copy the tool), so the same objects
        # serialize to the same count.
        key = tuple(tools)
        cached = self._tool_tokens_cache
        if cached is not None and len(cached[0]) == len(key) and all(a is b for a, b in zip(cached[0], key)):
            return cached[1]
        tokens = tool_schema_tokens(tools)
        self._tool_tokens_cache = (key, tokens)
        return tokens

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
        # The provider counts the system prompt and the bound tool schemas with
        # the messages; neither shrinks when history is trimmed. This guard runs
        # inside the deferred-tool filter, so it sees the tools actually bound.
        system_tokens = system_prompt_tokens(request) + self._tool_tokens(request)
        total = count_tokens_approximately(list(messages)) + system_tokens
        if total <= budget:
            return request
        message_budget = budget - system_tokens
        if message_budget <= 0:
            # Whether this branch is taken depends only on the fixed overhead
            # and the budget, not on history, so one report per pair suffices.
            signature = (system_tokens, budget)
            log = logger.debug if signature == self._reported_fixed_overflow else logger.warning
            self._reported_fixed_overflow = signature
            log(
                "Request exceeds the model context window and the system prompt and tool schemas alone fill the budget: tokens=%d budget=%d fixed=%d",
                total,
                budget,
                system_tokens,
            )
            return request
        trimmed = trim_messages_to_budget(messages, target_tokens=message_budget)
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

    @override
    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        return handler(self._bounded_request(request))

    @override
    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        return await handler(self._bounded_request(request))
