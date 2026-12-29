"""Stop the Lead Agent loop before it starts a model call past max_turns.

``resolve_recursion_limit`` sizes the graph budget from the middleware chain,
but the graph can borrow the steps reserved for one-time ``after_agent`` hooks
to start one more model call when the loop is still running. This middleware
enforces the operator-facing turn budget at the model boundary so the graph
stops before that extra call, while a final response still exits through the
``after_agent`` hooks.

The budget belongs to the run, not to one graph invocation. The worker starts
a Goal continuation as a fresh invocation under the same run ID, where the
untracked state counter begins at zero again, so the run-scoped record the
worker installs under ``LEAD_TURN_BUDGET_CONTEXT_KEY`` keeps the running
total. A new run gets a new record and with it a fresh budget.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, NotRequired

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.types import PrivateStateAttr
from langgraph.channels.untracked_value import UntrackedValue
from langgraph.errors import GraphRecursionError
from langgraph.runtime import Runtime

from deerflow.runtime.context_keys import LEAD_TURN_BUDGET_CONTEXT_KEY


class LeadAgentTurnLimitState(AgentState):
    """Per-invocation model-call counter; untracked so it is never checkpointed."""

    lead_agent_turn_count: NotRequired[Annotated[int, UntrackedValue, PrivateStateAttr]]


def _turn_record(runtime: Runtime[Any]) -> dict[str, int] | None:
    """The run-scoped turn record, when the worker installed one."""
    context = getattr(runtime, "context", None)
    record = context.get(LEAD_TURN_BUDGET_CONTEXT_KEY) if isinstance(context, Mapping) else None
    return record if isinstance(record, dict) else None


def inheritable_recursion_limit(runtime: Any) -> dict[str, Any]:
    """The ``recursion_limit`` a run launched from *runtime* inherits from it.

    A limit derived from ``lead_agent.max_turns`` is spent on the launching
    run's own middleware chain and is paired with its turn guard, so it is not
    passed on: the launched run resolves its own budget. Any other limit — an
    explicit request value or the raw fallback — is inherited unchanged.
    """
    context = getattr(runtime, "context", None)
    if isinstance(context, Mapping) and LEAD_TURN_BUDGET_CONTEXT_KEY in context:
        return {}
    if "recursion_limit" not in runtime.config:
        return {}
    return {"recursion_limit": runtime.config["recursion_limit"]}


class LeadAgentTurnLimitMiddleware(AgentMiddleware[LeadAgentTurnLimitState]):
    """Raise ``GraphRecursionError`` before starting a model call past *max_turns*."""

    state_schema = LeadAgentTurnLimitState

    def __init__(self, max_turns: int) -> None:
        super().__init__()
        if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1:
            raise ValueError("max_turns must be a positive integer")
        self.max_turns = max_turns

    def release_policy_parameters(self) -> dict[str, object]:
        return {"max_turns": self.max_turns}

    def _turns_used(self, state: LeadAgentTurnLimitState, runtime: Runtime[Any]) -> int:
        record = _turn_record(runtime)
        if record is not None:
            return record["used"]
        # Without a run-scoped record (a graph driven outside the run worker)
        # the budget still holds within the invocation.
        return state.get("lead_agent_turn_count", 0)

    def _check_budget(self, state: LeadAgentTurnLimitState, runtime: Runtime[Any]) -> None:
        if self._turns_used(state, runtime) >= self.max_turns:
            raise GraphRecursionError(f"Lead Agent reached its turn budget (max_turns={self.max_turns})")

    def before_model(self, state: LeadAgentTurnLimitState, runtime: Runtime[Any]) -> None:
        self._check_budget(state, runtime)
        return None

    async def abefore_model(self, state: LeadAgentTurnLimitState, runtime: Runtime[Any]) -> None:
        self._check_budget(state, runtime)
        return None

    def after_model(self, state: LeadAgentTurnLimitState, runtime: Runtime[Any]) -> dict[str, int] | None:
        record = _turn_record(runtime)
        if record is not None:
            record["used"] += 1
            return None
        return {"lead_agent_turn_count": state.get("lead_agent_turn_count", 0) + 1}

    async def aafter_model(self, state: LeadAgentTurnLimitState, runtime: Runtime[Any]) -> dict[str, int] | None:
        return self.after_model(state, runtime)
