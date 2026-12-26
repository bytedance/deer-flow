"""Stop the Lead Agent loop before it starts a model call past max_turns.

``resolve_recursion_limit`` sizes the graph budget from the middleware chain,
but the graph can borrow the steps reserved for one-time ``after_agent`` hooks
to start one more model call when the loop is still running. This middleware
enforces the operator-facing turn budget at the model boundary so the graph
stops before that extra call, while a final response still exits through the
``after_agent`` hooks.
"""

from __future__ import annotations

from typing import Annotated, Any, NotRequired

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.types import PrivateStateAttr
from langgraph.channels.untracked_value import UntrackedValue
from langgraph.errors import GraphRecursionError
from langgraph.runtime import Runtime


class LeadAgentTurnLimitState(AgentState):
    """Per-run model-call counter; untracked so it is never checkpointed."""

    lead_agent_turn_count: NotRequired[Annotated[int, UntrackedValue, PrivateStateAttr]]


class LeadAgentTurnLimitMiddleware(AgentMiddleware[LeadAgentTurnLimitState]):
    """Raise ``GraphRecursionError`` before starting a model call past *max_turns*."""

    state_schema = LeadAgentTurnLimitState

    def __init__(self, max_turns: int) -> None:
        super().__init__()
        if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1:
            raise ValueError("max_turns must be a positive integer")
        self.max_turns = max_turns

    def _check_budget(self, state: LeadAgentTurnLimitState) -> None:
        used = state.get("lead_agent_turn_count", 0)
        if used >= self.max_turns:
            raise GraphRecursionError(f"Lead Agent reached its turn budget (max_turns={self.max_turns})")

    def before_model(self, state: LeadAgentTurnLimitState, runtime: Runtime[Any]) -> None:
        self._check_budget(state)
        return None

    async def abefore_model(self, state: LeadAgentTurnLimitState, runtime: Runtime[Any]) -> None:
        self._check_budget(state)
        return None

    def after_model(self, state: LeadAgentTurnLimitState, runtime: Runtime[Any]) -> dict[str, int]:
        return {"lead_agent_turn_count": state.get("lead_agent_turn_count", 0) + 1}

    async def aafter_model(self, state: LeadAgentTurnLimitState, runtime: Runtime[Any]) -> dict[str, int]:
        return self.after_model(state, runtime)
