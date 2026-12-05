"""When a review starts: round counting, scope, and the end-of-run trigger."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from deerflow_extension_api import (
    AgentBuildContext,
    AgentScope,
    ExtensionData,
    Placement,
    TaskInfo,
    TaskOutcome,
    TaskStopDetail,
)
from deerflow_extension_api.runtime_bridge import EXTENSION_TASK_STORE_KEY
from langchain.agents.middleware import ModelResponse
from langchain_core.messages import AIMessage

from deerflow_extension_skill_review.service import ReviewService, ReviewSettings
from deerflow_extension_skill_review.trigger import (
    ReviewMiddlewareContributor,
    ReviewTaskLifecycle,
    RunScope,
    ThreadRoundCounter,
    ToolRoundMiddleware,
)

THREAD = "thread-1"


def _request(task_store: ExtensionData | None) -> SimpleNamespace:
    context = {EXTENSION_TASK_STORE_KEY: task_store} if task_store is not None else {}
    return SimpleNamespace(runtime=SimpleNamespace(context=context))


def _store(thread_id: str = THREAD) -> ExtensionData:
    store = ExtensionData("task-1")
    store.set(RunScope(thread_id=thread_id, run_id="run-1"))
    return store


def _ai(*names: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": f"c{i}"} for i, name in enumerate(names)])


async def _call(middleware: ToolRoundMiddleware, store: ExtensionData | None, message: AIMessage, *, wrap: bool = True):
    async def handler(_request):
        return ModelResponse(result=[message]) if wrap else message

    return await middleware.awrap_model_call(_request(store), handler)


def test_counter_takes_only_when_due_and_resets():
    counter = ThreadRoundCounter()
    for _ in range(3):
        counter.add(THREAD)
    assert counter.take_if_due(THREAD, 4) == 0
    assert counter.get(THREAD) == 3
    counter.add(THREAD)
    assert counter.take_if_due(THREAD, 4) == 4
    assert counter.get(THREAD) == 0


def test_counter_evicts_the_least_recently_used_thread():
    counter = ThreadRoundCounter(max_threads=2)
    counter.add("a")
    counter.add("b")
    counter.add("a")
    counter.add("c")
    assert (counter.get("a"), counter.get("b"), counter.get("c")) == (2, 0, 1)


async def test_middleware_counts_one_round_per_tool_requesting_decision():
    counter = ThreadRoundCounter()
    middleware = ToolRoundMiddleware(counter)
    store = _store()

    response = await _call(middleware, store, _ai("bash", "read_file"))  # a parallel batch is one round
    await _call(middleware, store, AIMessage(content="done"))  # no tool call, no round
    await _call(middleware, store, _ai("bash"), wrap=False)  # an inner layer may return the bare message

    assert counter.get(THREAD) == 2
    assert response.result[0].tool_calls[0]["name"] == "bash"  # the response passes through unchanged


async def test_a_direct_skill_manage_call_starts_the_count_over():
    counter = ThreadRoundCounter()
    middleware = ToolRoundMiddleware(counter)
    store = _store()
    for _ in range(5):
        await _call(middleware, store, _ai("bash"))
    await _call(middleware, store, _ai("skill_manage", "bash"))
    assert counter.get(THREAD) == 0


async def test_middleware_ignores_calls_outside_a_bound_lead_run():
    counter = ThreadRoundCounter()
    middleware = ToolRoundMiddleware(counter)
    await _call(middleware, None, _ai("bash"))
    await _call(middleware, ExtensionData("task-2"), _ai("bash"))
    assert counter.get(THREAD) == 0


def test_sync_model_calls_count_too():
    counter = ThreadRoundCounter()
    middleware = ToolRoundMiddleware(counter)
    middleware.wrap_model_call(_request(_store()), lambda _request: ModelResponse(result=[_ai("bash")]))
    assert counter.get(THREAD) == 1


def test_contributor_places_the_counter_on_the_lead_model_axis_only():
    contributor = ReviewMiddlewareContributor(ThreadRoundCounter())
    store = ExtensionData("app")
    (placement,) = contributor.contribute_middlewares(store, AgentBuildContext(scope=AgentScope.LEAD))
    assert placement.placement is Placement.MODEL_LOGICAL
    assert placement.scope is AgentScope.LEAD
    assert isinstance(placement.middleware, ToolRoundMiddleware)
    assert contributor.contribute_middlewares(store, AgentBuildContext(scope=AgentScope.SUBAGENT)) == ()


class _RecordingService(ReviewService):
    def __init__(self) -> None:
        super().__init__(ReviewSettings(threshold=2))
        self.completed: list[tuple[str, str]] = []

    def on_run_completed(self, *, thread_id: str, run_id: str) -> None:
        self.completed.append((thread_id, run_id))


def _info(kind: str = "lead", status: str | None = "success") -> TaskInfo:
    stop = TaskStopDetail(status=status) if status is not None else None
    return TaskInfo(task_id="task-1", run_id="run-1", thread_id=THREAD, kind=kind, stop=stop)


async def test_lifecycle_binds_lead_runs_and_reports_successful_ones():
    service = _RecordingService()
    lifecycle = ReviewTaskLifecycle(service)
    app_store, task_store = ExtensionData("app"), ExtensionData("task-1")

    await lifecycle.on_task_start(app_store, task_store, _info(status=None))
    assert task_store.get(RunScope) == RunScope(THREAD, "run-1")
    await lifecycle.on_task_stop(app_store, task_store, _info(), TaskOutcome.COMPLETED)

    assert task_store.get(RunScope) is None
    assert service.completed == [(THREAD, "run-1")]


@pytest.mark.parametrize(
    ("kind", "outcome", "status"),
    [
        ("subagent", TaskOutcome.COMPLETED, "completed"),
        ("lead", TaskOutcome.FAILED, "error"),
        ("lead", TaskOutcome.ABORTED, "interrupted"),
        ("lead", TaskOutcome.COMPLETED, "waiting_for_input"),
    ],
)
async def test_lifecycle_does_not_report_other_runs(kind, outcome, status):
    service = _RecordingService()
    lifecycle = ReviewTaskLifecycle(service)
    task_store = ExtensionData("task-1")
    await lifecycle.on_task_start(ExtensionData("app"), task_store, _info(kind=kind, status=None))
    await lifecycle.on_task_stop(ExtensionData("app"), task_store, _info(kind=kind, status=status), outcome)
    assert service.completed == []
