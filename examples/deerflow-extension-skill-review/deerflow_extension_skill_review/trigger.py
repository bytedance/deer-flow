"""When to review: count tool-call rounds per thread, review after the run ends.

The middleware only counts. It never starts a review, because a run's evidence
is sealed after the run ends and the host stages a revision only against sealed
evidence. The lifecycle observer hands a finished run to the review service when
its thread reached the threshold.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING, Any

from deerflow_extension_api import (
    AgentBuildContext,
    AgentScope,
    ExtensionData,
    MiddlewarePlacement,
    Placement,
    TaskInfo,
    TaskOutcome,
    task_store_from_runtime,
)
from langchain.agents.middleware import AgentMiddleware

if TYPE_CHECKING:  # pragma: no cover - typing only
    from deerflow_extension_skill_review.service import ReviewService

logger = logging.getLogger(__name__)

#: The lead agent's own skill tool. A call means the agent curated skills itself.
SKILL_MANAGE_TOOL = "skill_manage"


@dataclass(frozen=True)
class RunScope:
    """Identity of the running lead task, kept in the task store for the middleware."""

    thread_id: str
    run_id: str


class ThreadRoundCounter:
    """Tool-call rounds per thread, bounded by least-recently-used eviction.

    The counts live in this process only. The host skill mutation capability is
    single-host, so a multi-process Gateway is out of scope for this example.
    """

    def __init__(self, *, max_threads: int = 256) -> None:
        if max_threads < 1:
            raise ValueError("max_threads must be at least 1")
        self._max_threads = max_threads
        self._counts: OrderedDict[str, int] = OrderedDict()
        self._lock = Lock()

    def add(self, thread_id: str, rounds: int = 1) -> int:
        with self._lock:
            count = self._counts.pop(thread_id, 0) + rounds
            self._counts[thread_id] = count
            while len(self._counts) > self._max_threads:
                self._counts.popitem(last=False)
            return count

    def reset(self, thread_id: str) -> None:
        with self._lock:
            self._counts.pop(thread_id, None)

    def get(self, thread_id: str) -> int:
        with self._lock:
            return self._counts.get(thread_id, 0)

    def take_if_due(self, thread_id: str, threshold: int) -> int:
        """Return the count and reset it when it reached ``threshold``; else 0."""
        with self._lock:
            count = self._counts.get(thread_id, 0)
            if count < threshold:
                return 0
            del self._counts[thread_id]
            return count


def _messages(response: Any) -> list[Any]:
    """The messages of a model-call result, whatever wrapper an inner layer returned."""
    if response is None:
        return []
    inner = getattr(response, "model_response", None)
    if inner is not None:
        return _messages(inner)
    result = getattr(response, "result", None)
    if isinstance(result, list):
        return result
    return [response]


def tool_call_names(response: Any) -> list[str]:
    """Names of the tool calls the model requested in this response."""
    names: list[str] = []
    for message in _messages(response):
        for call in getattr(message, "tool_calls", None) or ():
            name = call.get("name") if isinstance(call, dict) else getattr(call, "name", None)
            names.append(str(name or ""))
    return names


class ToolRoundMiddleware(AgentMiddleware):
    """Counts one round per logical model decision that requests tools.

    It sits at ``Placement.MODEL_LOGICAL``, outside the host retry layer, so a
    retried provider call counts once. A parallel tool batch is one round.
    """

    def __init__(self, counter: ThreadRoundCounter) -> None:
        super().__init__()
        self._counter = counter

    def _observe(self, request: Any, response: Any) -> None:
        task_store = task_store_from_runtime(getattr(request, "runtime", None))
        scope = task_store.get(RunScope) if task_store is not None else None
        if scope is None:
            return
        names = tool_call_names(response)
        if not names:
            return
        if SKILL_MANAGE_TOOL in names:
            # The agent maintained its skills in this thread; a review now would
            # second-guess that edit, so the count starts over.
            self._counter.reset(scope.thread_id)
            return
        self._counter.add(scope.thread_id)

    def wrap_model_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        response = handler(request)
        self._observe(request, response)
        return response

    async def awrap_model_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        response = await handler(request)
        self._observe(request, response)
        return response


class ReviewMiddlewareContributor:
    def __init__(self, counter: ThreadRoundCounter) -> None:
        self._counter = counter

    def contribute_middlewares(self, app_store: ExtensionData, ctx: AgentBuildContext) -> Sequence[MiddlewarePlacement]:
        if AgentScope.LEAD not in ctx.scope:
            return ()
        return (MiddlewarePlacement(ToolRoundMiddleware(self._counter), Placement.MODEL_LOGICAL, AgentScope.LEAD),)


class ReviewTaskLifecycle:
    """Binds the middleware to its run and hands finished runs to the service."""

    def __init__(self, service: ReviewService) -> None:
        self._service = service

    async def on_task_start(self, app_store: ExtensionData, task_store: ExtensionData, info: TaskInfo) -> None:
        if info.kind == "lead":
            task_store.set(RunScope(thread_id=info.thread_id, run_id=info.run_id))

    async def on_task_stop(self, app_store: ExtensionData, task_store: ExtensionData, info: TaskInfo, outcome: TaskOutcome) -> None:
        if info.kind != "lead":
            return
        task_store.remove(RunScope)
        if outcome is not TaskOutcome.COMPLETED:
            return
        if info.stop is not None and info.stop.status != "success":
            # A paused or failed run keeps its count; a later successful run in
            # the same thread can still reach the threshold.
            return
        self._service.on_run_completed(thread_id=info.thread_id, run_id=info.run_id)
