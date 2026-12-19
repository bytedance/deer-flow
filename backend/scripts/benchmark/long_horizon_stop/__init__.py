"""Compare graph step exhaustion with a native loop stop on synthetic work."""

from importlib.metadata import version
from typing import Any

from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.errors import GraphRecursionError
from langsmith import tracing_context

from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware

ROUNDS = 12
LIMITS = (32, 100)
GUARD = {"warn_threshold": 3, "hard_limit": 5, "window_size": 20}
PROMPT = "Poll the job until all twelve steps have completed."


class _PollingModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def run_case(*, advancing: bool, recursion_limit: int) -> dict[str, Any]:
    """Hold the requested calls constant and vary only the returned job state."""
    case = "advancing" if advancing else "stalled"
    observations: list[int] = []

    @tool
    def inspect_job() -> str:
        """Read the latest completed step of the synthetic job."""
        step = len(observations) + 1 if advancing else 1
        observations.append(step)
        return f"Completed step {step}"

    requests = [AIMessage(content="", tool_calls=[{"id": f"poll-{index}", "name": "inspect_job", "args": {}}]) for index in range(ROUNDS)]
    model = _PollingModel(responses=[*requests, AIMessage(content="Done.")])
    guard = LoopDetectionMiddleware(**GUARD)
    graph = create_agent(model=model, tools=[inspect_job], middleware=[guard])
    context = {"thread_id": case, "run_id": case}
    with tracing_context(enabled=False):
        try:
            result = graph.invoke({"messages": [("user", PROMPT)]}, config={"recursion_limit": recursion_limit}, context=context)
        except GraphRecursionError:
            reason = "recursion_capped"
        else:
            reason = context.get("stop_reason")
            if reason is None:
                complete = observations == list(range(1, ROUNDS + 1)) and result["messages"][-1].content == "Done."
                reason = "completed" if complete else "incomplete"

    last_progress = None
    highest_step = 0
    for call, step in enumerate(observations, start=1):
        if step > highest_step:
            last_progress = call
            highest_step = step
    return {
        "case": case,
        "recursion_limit": recursion_limit,
        "stop_reason": reason,
        "tool_executions": len(observations),
        "last_progress_call": last_progress,
        "highest_step": highest_step,
    }


def run_matrix() -> dict[str, Any]:
    """Run each case in a fresh graph so guard history cannot leak between runs."""
    return {
        "fixture": "synthetic-job-polling-v1",
        "prompt": PROMPT,
        "planned_tool_rounds": ROUNDS,
        "loop_detection": GUARD,
        "versions": {name: version(name) for name in ("langgraph", "langchain")},
        "results": [run_case(advancing=advancing, recursion_limit=limit) for advancing in (True, False) for limit in LIMITS],
    }
