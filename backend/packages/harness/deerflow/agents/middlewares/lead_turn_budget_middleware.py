"""Enforce the model-turn limit on a Gateway run's lead graph."""

from collections.abc import Awaitable, Callable

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain.agents.middleware.types import ModelCallResult
from langgraph.errors import GraphRecursionError


class LeadTurnLimitExceeded(GraphRecursionError):
    def __init__(self, max_turns: int) -> None:
        self.max_turns = max_turns
        super().__init__(f"Lead agent model-turn limit of {max_turns} reached")


class LeadTurnBudgetMiddleware(AgentMiddleware):
    """Share a turn counter across graph entries in one Gateway run.

    Construct a fresh middleware for each run, including on the same thread.
    """

    def __init__(self, max_turns: int) -> None:
        self._max_turns = max_turns
        self._remaining_turns = max_turns

    def release_policy_parameters(self) -> dict[str, int]:
        return {"max_turns": self._max_turns}

    @property
    def max_turns(self) -> int:
        return self._max_turns

    @property
    def remaining_turns(self) -> int:
        return self._remaining_turns

    def _start_turn(self) -> None:
        if self._remaining_turns <= 0:
            raise LeadTurnLimitExceeded(self._max_turns)
        self._remaining_turns -= 1

    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]) -> ModelCallResult:
        self._start_turn()
        return handler(request)

    async def awrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]) -> ModelCallResult:
        self._start_turn()
        return await handler(request)
