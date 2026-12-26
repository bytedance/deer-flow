"""Let a subagent report its findings before ``max_turns`` ends the run.

A subagent that is still calling tools when its turns run out never writes a
report. The executor can then only recover the text next to the last tool calls,
which is usually empty or a line such as "Let me search for X", so everything
the subagent gathered is lost to the lead. The results of those last tool calls
are lost as well, because no model call is left to read them.

This middleware tells the model when it is on its last turn, so that turn is
spent on the report. The notice exists only in that model request. It is not
written to state, and no extra turn is granted. ``ContextBudgetMiddleware``
leaves it out when the gathered results would not fit next to it. A model that
calls tools anyway runs into the existing ``GraphRecursionError`` handling in
the executor.
"""

from collections.abc import Awaitable, Callable
from typing import override

from deerflow_extension_api.provenance import ContentKind, provenance_kwargs
from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse
from langchain_core.messages import HumanMessage
from langgraph.runtime import Runtime

from deerflow.agents.middlewares.context_budget_middleware import delivered_model_request
from deerflow.agents.middlewares.context_window import ends_with_final_turn_notice
from deerflow.utils.messages import FINAL_TURN_MESSAGE_NAME

FINAL_TURN_NOTICE = (
    "[FINAL TURN] This is your last turn: the turn budget for this task ends with this reply. "
    "Do not call any more tools, because you will not see their results. "
    "Write your final report now from what you have already gathered, and state clearly what is unfinished."
)


class FinalTurnMiddleware(AgentMiddleware[AgentState]):
    """Ask for the final report on the last turn of one subagent execution.

    Construct a fresh instance per execution: its state covers one run.
    """

    def __init__(self, max_turns: int) -> None:
        super().__init__()
        self._max_turns = max_turns
        self._turn = 0
        self._report_requested = False

    def release_policy_parameters(self) -> dict[str, object]:
        return {"max_turns": self._max_turns}

    @property
    def _is_final_turn(self) -> bool:
        # With a single turn there is no earlier work to report, so the notice
        # would only keep the agent from acting at all.
        return self._max_turns > 1 and self._turn >= self._max_turns

    def consume_stop_reason(self, run_id: str | None) -> str | None:
        """Report ``turn_capped`` when the model was asked to wrap up.

        A last turn without the notice ended on its own, or runs out of turns
        and is marked by the executor.
        """
        return "turn_capped" if self._report_requested else None

    # Turns are counted here rather than in ``wrap_model_call``, which runs
    # again for every retry of a failed model request.
    @override
    def before_model(self, state: AgentState, runtime: Runtime) -> None:
        self._turn += 1

    @override
    async def abefore_model(self, state: AgentState, runtime: Runtime) -> None:
        self._turn += 1

    def _with_notice(self, request: ModelRequest) -> ModelRequest:
        if not self._is_final_turn:
            return request
        notice = HumanMessage(
            content=FINAL_TURN_NOTICE,
            name=FINAL_TURN_MESSAGE_NAME,
            additional_kwargs={"hide_from_ui": True, **provenance_kwargs(ContentKind.MIDDLEWARE_INJECTION, "final_turn")},
        )
        return request.override(messages=[*request.messages, notice])

    @override
    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]) -> ModelCallResult:
        self._report_requested = False
        request = self._with_notice(request)
        response = handler(request)
        self._report_requested = ends_with_final_turn_notice(delivered_model_request(request).messages)
        return response

    @override
    async def awrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]) -> ModelCallResult:
        self._report_requested = False
        request = self._with_notice(request)
        response = await handler(request)
        self._report_requested = ends_with_final_turn_notice(delivered_model_request(request).messages)
        return response
