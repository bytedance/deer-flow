"""Middleware to enforce subagent tool-call limits."""

import logging
from collections.abc import Awaitable, Callable
from typing import Any, override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.runtime import Runtime

from deerflow.agents.middlewares.tool_call_args import without_response_chain_id
from deerflow.agents.middlewares.tool_call_metadata import clone_ai_message_with_tool_calls
from deerflow.config.subagents_config import (
    DEFAULT_MAX_TOTAL_SUBAGENTS_PER_RUN,
    MAX_CONCURRENT_SUBAGENT_CALLS,
    MAX_TOTAL_SUBAGENTS_PER_RUN,
    MIN_CONCURRENT_SUBAGENT_CALLS,
    MIN_TOTAL_SUBAGENTS_PER_RUN,
    clamp_subagent_concurrency,
    clamp_total_subagents_per_run,
)
from deerflow.subagents.executor import MAX_CONCURRENT_SUBAGENTS
from deerflow.utils.messages import SUBAGENT_LIMIT_MESSAGE_NAME

logger = logging.getLogger(__name__)

# Valid range for max_concurrent_subagents
MIN_SUBAGENT_LIMIT = MIN_CONCURRENT_SUBAGENT_CALLS
MAX_SUBAGENT_LIMIT = MAX_CONCURRENT_SUBAGENT_CALLS
DEFAULT_MAX_TOTAL_SUBAGENTS = DEFAULT_MAX_TOTAL_SUBAGENTS_PER_RUN
MIN_SUBAGENT_TOTAL_LIMIT = MIN_TOTAL_SUBAGENTS_PER_RUN
MAX_SUBAGENT_TOTAL_LIMIT = MAX_TOTAL_SUBAGENTS_PER_RUN

_TOTAL_LIMIT_STOP_MSG = (
    "[SUBAGENT LIMIT REACHED] The subagent delegation limit for this run has been reached. "
    "Continue using the subagent results already collected, execute remaining simple work "
    "directly, or summarize the remaining work instead of launching more subagents."
)


# ``runtime.context`` key holding ``(run_id, state)`` for the run's one wrap-up
# call. It is kept out of the history, where compaction could remove it, and does
# not refer to message ids, which a provider can reuse for the wrap-up reply. The
# run id is there because callers can reuse a context dict for their next run.
_WRAP_UP_CONTEXT_KEY = "subagent_limit_wrap_up"
_WRAP_UP_PENDING = "pending"  # a response lost all its calls
_WRAP_UP_GRANTED = "granted"  # the jump back to the model was used
_WRAP_UP_ANSWERED = "answered"  # the model replied; the run gets no other one
_WRAP_UP_PROMPT = (
    "[SUBAGENT LIMIT REACHED] Your last `task` calls were not run: this run has no subagent delegations left. "
    "Do not call `task` again. Finish any simple remaining work yourself, then give the user the final answer "
    "from the results already collected, and say what was not covered."
)


def _clamp_subagent_limit(value: int) -> int:
    """Clamp subagent limit to the hard safety range [1, 64]."""
    return clamp_subagent_concurrency(value)


def _clamp_total_subagent_limit(value: int) -> int:
    """Clamp total subagent limit to a bounded positive range."""
    return clamp_total_subagents_per_run(value)


def _append_text(content: Any, text: str) -> Any:
    if content is None:
        return text
    if isinstance(content, str):
        if content:
            return f"{content}\n\n{text}"
        return text
    if isinstance(content, list):
        return [*content, {"type": "text", "text": f"\n\n{text}"}]
    return f"{content}\n\n{text}"


def _delegation_id(entry: object) -> tuple[str, str | None] | None:
    """One delegation: its call id plus the AIMessage that issued it.

    Providers can reuse a call id in a later response of the same run, so the
    call id alone would count several delegations as one. Same fields as
    ``thread_state.delegation_key``, without the run id this count filters on.
    """
    if not isinstance(entry, dict):
        return None
    entry_id = entry.get("id")
    if not entry_id:
        return None
    dispatch_id = entry.get("dispatch_message_id")
    return str(entry_id), str(dispatch_id) if dispatch_id else None


def _delegation_run_id(entry: object) -> str | None:
    if not isinstance(entry, dict):
        return None
    run_id = entry.get("run_id")
    return str(run_id) if run_id else None


def _runtime_run_id(runtime: Runtime | None) -> str | None:
    context = getattr(runtime, "context", None)
    if not isinstance(context, dict):
        return None
    run_id = context.get("run_id")
    return str(run_id) if run_id else None


def _count_prior_delegations(delegations: object, *, run_id: str | None) -> int:
    if not isinstance(delegations, list):
        return 0
    ids = set()
    for entry in delegations:
        if run_id is not None and _delegation_run_id(entry) != run_id:
            continue
        delegation_id = _delegation_id(entry)
        if delegation_id is not None:
            ids.add(delegation_id)
    return len(ids)


def _wrap_up_state(runtime: Runtime | None) -> str | None:
    context = getattr(runtime, "context", None)
    if not isinstance(context, dict) or _WRAP_UP_CONTEXT_KEY not in context:
        return None
    run_id, state = context[_WRAP_UP_CONTEXT_KEY]
    return state if run_id == _runtime_run_id(runtime) else None


def _set_wrap_up_state(runtime: Runtime, state: str) -> None:
    runtime.context[_WRAP_UP_CONTEXT_KEY] = (_runtime_run_id(runtime), state)


class SubagentLimitMiddleware(AgentMiddleware[AgentState]):
    """Truncates excess 'task' tool calls from a single model response/run.

    When an LLM generates more than max_concurrent parallel task tool calls
    in one response, this middleware keeps only the first max_concurrent and
    discards the rest. It also enforces a total per-run cap using entries in
    the durable delegation ledger tagged with the current run_id, so repeated
    planning checkpoints in one run cannot keep launching more legal-sized
    batches indefinitely. This is more reliable than prompt-based limits.

    A response left without any tool call would end the run with only the limit
    notice as its answer. The first one in a run is recorded in
    ``runtime.context``, so that SubagentLimitWrapUpMiddleware calls the model
    once more to answer from the results it already has.

    Args:
        max_concurrent: Maximum number of concurrent subagent calls allowed.
            Defaults to MAX_CONCURRENT_SUBAGENTS (3). Callers pass the value
            already clamped to the configured process execution capacity.
        max_total: Maximum number of subagent calls allowed across the run.
            Defaults to 6. Clamped to [1, 50].
    """

    def __init__(self, max_concurrent: int = MAX_CONCURRENT_SUBAGENTS, max_total: int = DEFAULT_MAX_TOTAL_SUBAGENTS):
        super().__init__()
        self.max_concurrent = _clamp_subagent_limit(max_concurrent)
        self.max_total = _clamp_total_subagent_limit(max_total)

    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "max_concurrent": self.max_concurrent,
            "max_total": self.max_total,
        }

    def _truncate_task_calls(self, state: AgentState, runtime: Runtime | None = None) -> dict | None:
        messages = state.get("messages", [])
        if not messages:
            return None

        last_msg = messages[-1]
        if getattr(last_msg, "type", None) != "ai":
            return None

        tool_calls = getattr(last_msg, "tool_calls", None)
        if not tool_calls:
            return None

        # Count task tool calls
        task_indices = [i for i, tc in enumerate(tool_calls) if tc.get("name") == "task"]
        if not task_indices:
            return None

        run_id = _runtime_run_id(runtime)
        if run_id is None:
            logger.warning("Subagent limit middleware received no run_id; counting all thread delegations as prior usage. Pass run_id in runtime context to enforce the total cap per run.")
        prior_delegation_count = _count_prior_delegations(state.get("delegations"), run_id=run_id)
        remaining_total = max(0, self.max_total - prior_delegation_count)
        allowed_task_calls = min(self.max_concurrent, remaining_total)

        if len(task_indices) <= allowed_task_calls:
            return None

        # Build set of indices to drop (excess task calls beyond the limit)
        indices_to_drop = set(task_indices[allowed_task_calls:])
        truncated_tool_calls = [tc for i, tc in enumerate(tool_calls) if i not in indices_to_drop]
        dropped_count = len(indices_to_drop)
        logger.warning(
            "Truncated %s excess task tool call(s) from model response (concurrent limit: %s; total limit: %s; prior delegations: %s)",
            dropped_count,
            self.max_concurrent,
            self.max_total,
            prior_delegation_count,
        )

        # Stamp stop_reason when the total per-run cap is exhausted so the
        # worker surfaces this capped completion alongside loop_capped /
        # token_capped / safety_capped (#4176).
        if remaining_total == 0 and isinstance(getattr(runtime, "context", None), dict):
            runtime.context["stop_reason"] = "subagent_limit_capped"

        # Replace the AIMessage with truncated tool_calls (same id triggers replacement)
        content = _append_text(last_msg.content, _TOTAL_LIMIT_STOP_MSG) if remaining_total == 0 else None
        updated_msg = clone_ai_message_with_tool_calls(last_msg, truncated_tool_calls, content=content)
        if not truncated_tool_calls and isinstance(getattr(runtime, "context", None), dict) and _wrap_up_state(runtime) is None:
            _set_wrap_up_state(runtime, _WRAP_UP_PENDING)
        return {"messages": [updated_msg]}

    def _prepare_wrap_up(self, request: ModelRequest) -> ModelRequest:
        """Tell the model why it is called again. Request-only, never persisted.

        The state changes only once a reply arrives, so a retried request is
        prepared the same way.
        """
        if _wrap_up_state(request.runtime) not in (_WRAP_UP_PENDING, _WRAP_UP_GRANTED):
            return request
        # The provider's stored response still has the calls dropped here, and
        # nothing will answer them. Send the edited history instead.
        messages = [without_response_chain_id(message) for message in request.messages]
        # Input that arrived in the meantime is what the model should act on.
        if isinstance(request.state["messages"][-1], AIMessage):
            messages.append(HumanMessage(content=_WRAP_UP_PROMPT, name=SUBAGENT_LIMIT_MESSAGE_NAME, additional_kwargs={"hide_from_ui": True}))
        return request.override(messages=messages)

    def _handle_response(self, state: AgentState, runtime: Runtime) -> dict | None:
        if _wrap_up_state(runtime) is not None:
            _set_wrap_up_state(runtime, _WRAP_UP_ANSWERED)
        return self._truncate_task_calls(state, runtime)

    @override
    def before_agent(self, state: AgentState, runtime: Runtime) -> None:
        # Without a run id, each invocation is its own run. With one, a Goal
        # continuation is a new invocation of the same run and keeps the state.
        if _runtime_run_id(runtime) is None and isinstance(getattr(runtime, "context", None), dict):
            runtime.context.pop(_WRAP_UP_CONTEXT_KEY, None)

    @override
    async def abefore_agent(self, state: AgentState, runtime: Runtime) -> None:
        self.before_agent(state, runtime)

    @override
    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]) -> ModelCallResult:
        return handler(self._prepare_wrap_up(request))

    @override
    async def awrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]) -> ModelCallResult:
        return await handler(self._prepare_wrap_up(request))

    @override
    def after_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        return self._handle_response(state, runtime)

    @override
    async def aafter_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        return self._handle_response(state, runtime)


class SubagentLimitWrapUpMiddleware(AgentMiddleware[AgentState]):
    """Continue a run whose last response lost all its calls to the total limit.

    The jump happens in ``after_agent`` because one in ``after_model`` would skip
    the outer accounting hooks, such as the subagent token usage backfill.
    ``after_agent`` runs in reverse order, so register this after the middlewares
    that drop their per-run state there.
    """

    @hook_config(can_jump_to=["model"])
    @override
    def after_agent(self, state: AgentState, runtime: Runtime) -> dict | None:
        if _wrap_up_state(runtime) != _WRAP_UP_PENDING:
            return None
        _set_wrap_up_state(runtime, _WRAP_UP_GRANTED)
        return {"jump_to": "model"}

    @hook_config(can_jump_to=["model"])
    @override
    async def aafter_agent(self, state: AgentState, runtime: Runtime) -> dict | None:
        return self.after_agent(state, runtime)
