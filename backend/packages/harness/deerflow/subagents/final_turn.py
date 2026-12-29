"""Let a subagent report its findings before its turns or its time run out.

A subagent that is still calling tools when its turns run out never writes a
report. The executor can then only recover the text next to the last tool calls,
which is usually empty or a line such as "Let me search for X", so everything
the subagent gathered is lost to the lead. The results of those last tool calls
are lost as well, because no model call is left to read them.

The same happens when ``timeout_seconds`` elapses: the lead receives only the
timeout error.

This middleware tells the model when it is on its last turn or when its time is
almost up, so what is left is spent on the report. The notice exists only in that
model request. It is not written to state, and no extra turn or time is granted.
``ContextBudgetMiddleware`` leaves it out when the gathered results would not fit
next to it. A model that calls tools anyway runs into the existing
``GraphRecursionError`` handling in the executor, or into the timeout. The clock
is only read before a model call, so a tool or a reply that is still running when
the time ends is cut off as before.
"""

import time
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

TIME_LIMIT_NOTICE = (
    "[TIME ALMOST UP] The time limit for this task is about to end, and work that is not reported by then is lost. "
    "Do not call any more tools. "
    "Write your final report now from what you have already gathered, and state clearly what is unfinished."
)

# Time kept for the report: a share of the limit, so that a short limit still
# leaves most of it for work, up to a maximum that is ample for one reply.
_REPORT_TIME_SHARE = 0.2
_MAX_REPORT_SECONDS = 180.0


def report_start_time(deadline: float, timeout_seconds: float) -> float:
    """Return the ``time.monotonic()`` value from which to ask for the report."""
    return deadline - min(timeout_seconds * _REPORT_TIME_SHARE, _MAX_REPORT_SECONDS)


class FinalTurnMiddleware(AgentMiddleware[AgentState]):
    """Ask for the final report when one subagent execution is about to end.

    ``report_at`` is the ``time.monotonic()`` value from which every model call
    asks for the report, or ``None`` when the execution has no time limit.

    Construct a fresh instance per execution: its state covers one run.
    """

    def __init__(self, max_turns: int, *, report_at: float | None = None) -> None:
        super().__init__()
        self._max_turns = max_turns
        self._report_at = report_at
        self._turn = 0
        self._report_reason: str | None = None

    def release_policy_parameters(self) -> dict[str, object]:
        return {"max_turns": self._max_turns}

    def _due_report(self) -> tuple[str, str] | None:
        """Return the notice to send and the stop reason it stands for, if any."""
        # On the first turn there is no earlier work to report, so a notice
        # would only keep the agent from acting at all.
        if self._turn <= 1:
            return None
        if self._turn >= self._max_turns:
            return FINAL_TURN_NOTICE, "turn_capped"
        if self._report_at is not None and time.monotonic() >= self._report_at:
            return TIME_LIMIT_NOTICE, "time_capped"
        return None

    def consume_stop_reason(self, run_id: str | None) -> str | None:
        """Report the limit that made the last model call ask for the report.

        A last turn without the notice ended on its own, or runs out of turns
        and is marked by the executor.
        """
        return self._report_reason

    # Turns are counted here rather than in ``wrap_model_call``, which runs
    # again for every retry of a failed model request.
    @override
    def before_model(self, state: AgentState, runtime: Runtime) -> None:
        self._turn += 1

    @override
    async def abefore_model(self, state: AgentState, runtime: Runtime) -> None:
        self._turn += 1

    def _with_notice(self, request: ModelRequest, content: str) -> ModelRequest:
        notice = HumanMessage(
            content=content,
            name=FINAL_TURN_MESSAGE_NAME,
            additional_kwargs={"hide_from_ui": True, **provenance_kwargs(ContentKind.MIDDLEWARE_INJECTION, "final_turn")},
        )
        return request.override(messages=[*request.messages, notice])

    @override
    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]) -> ModelCallResult:
        self._report_reason = None
        report = self._due_report()
        if report is None:
            return handler(request)
        notice, reason = report
        request = self._with_notice(request, notice)
        response = handler(request)
        if ends_with_final_turn_notice(delivered_model_request(request).messages):
            self._report_reason = reason
        return response

    @override
    async def awrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]) -> ModelCallResult:
        self._report_reason = None
        report = self._due_report()
        if report is None:
            return await handler(request)
        notice, reason = report
        request = self._with_notice(request, notice)
        response = await handler(request)
        if ends_with_final_turn_notice(delivered_model_request(request).messages):
            self._report_reason = reason
        return response


class RunEndMarkerMiddleware(AgentMiddleware[AgentState]):
    """Record whether the graph ran to its end.

    Must be the first middleware, so that its ``after_agent`` hook is the last
    node of the graph. A hook that jumps back to the model skips it.

    The turn budget pays for the extra ``after_agent`` step. The matching
    ``before_model`` step keeps the last turn from spending it on a model call.

    Construct a fresh instance per execution: its state covers one run.
    """

    def __init__(self) -> None:
        super().__init__()
        self.reached_end = False

    @override
    def before_model(self, state: AgentState, runtime: Runtime) -> None:
        self.reached_end = False

    @override
    async def abefore_model(self, state: AgentState, runtime: Runtime) -> None:
        self.reached_end = False

    @override
    def after_agent(self, state: AgentState, runtime: Runtime) -> None:
        self.reached_end = True

    @override
    async def aafter_agent(self, state: AgentState, runtime: Runtime) -> None:
        self.reached_end = True
