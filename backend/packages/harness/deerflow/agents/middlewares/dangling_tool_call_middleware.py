"""Middleware to fix dangling tool calls and orphan tool results in message history.

A dangling tool call occurs when an AIMessage contains tool_calls but there are
no corresponding ToolMessages in the history (e.g., due to user interruption or
request cancellation). An orphan ToolMessage occurs when a tool result exists
without a matching AIMessage tool_call (e.g., after summarization/branching
dropped the upstream AIMessage). Both cause strict-provider rejections.

This middleware intercepts the model call to:
- Sanitize malformed tool-call names and arguments before provider serialization
- Insert synthetic ToolMessages with an error indicator for each dangling AIMessage
  tool_call, ensuring correct message ordering
- Drop orphan ToolMessages whose originating tool_call is no longer present in the
  request, preventing strict OpenAI-compatible backends from returning HTTP 400

Note: Uses wrap_model_call instead of before_model to ensure patches are inserted
at the correct positions (immediately after each dangling AIMessage), not appended
to the end of the message list as before_model + add_messages reducer would do.

The pairing rules live in ``tool_call_pairing`` because the summarizer renders
the same repair into its source text; this middleware is the request-side caller.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse

from deerflow.agents.middlewares.tool_call_pairing import pair_tool_call_history

logger = logging.getLogger(__name__)


class DanglingToolCallMiddleware(AgentMiddleware[AgentState]):
    """Inserts placeholder ToolMessages for dangling tool calls and drops orphan
    ToolMessages (tool results whose originating AIMessage tool_call is gone).

    Scans the message history for:
    - AIMessages whose tool_calls lack corresponding ToolMessages, and injects
      synthetic error responses immediately after the offending AIMessage
    - ToolMessages with no matching AIMessage tool_call (orphans), and drops
      them so strict OpenAI-compatible backends do not reject the request
    """

    def _build_patched_messages(self, messages: list) -> list | None:
        """Return the request-shaped message list, or None when it is already safe."""
        patched, patch_count, drop_count = pair_tool_call_history(messages)
        if patched == messages and not drop_count:
            return None
        if drop_count or patch_count:
            logger.warning(
                "DanglingToolCallMiddleware: %d orphan(s) dropped, %d placeholder(s) injected",
                drop_count,
                patch_count,
            )
        return patched

    @override
    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        patched = self._build_patched_messages(request.messages)
        if patched is not None:
            request = request.override(messages=patched)
        return handler(request)

    @override
    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        patched = self._build_patched_messages(request.messages)
        if patched is not None:
            request = request.override(messages=patched)
        return await handler(request)
