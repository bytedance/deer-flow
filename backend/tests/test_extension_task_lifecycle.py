"""Task lifecycle extension notifications and outcome classification."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from deerflow_extension_api import (
    EXTENSION_TASK_STORE_KEY,
    ExtensionData,
    TaskInfo,
    TaskOutcome,
)
from langgraph.checkpoint.memory import InMemorySaver

from deerflow.extensions.notify import (
    lead_task_id,
    lead_task_outcome,
    notify_task_start,
    notify_task_stop,
    subagent_task_outcome,
)
from deerflow.extensions.registry import ExtensionRegistry
from deerflow.runtime.runs.manager import RunManager
from deerflow.runtime.runs.schemas import RunStatus
from deerflow.runtime.runs.worker import RunContext, run_agent


class _Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str]] = []

    async def on_task_start(self, app_store, task_store, info):
        self.events.append(("start", info.task_id, info.kind))

    async def on_task_stop(self, app_store, task_store, info, outcome):
        self.events.append(("stop", info.task_id, outcome.value))


def _extensions(*contributors):
    registry = ExtensionRegistry()
    for index, contributor in enumerate(contributors):
        with registry.attributed_to(f"ext{index}:install"):
            registry.task_lifecycle(contributor)
    return registry.build()


def _info(task_id: str = "task-1", kind: str = "lead") -> TaskInfo:
    return TaskInfo(task_id=task_id, run_id="run-1", thread_id="thread-1", kind=kind)


def test_task_identity_and_outcome_classification_are_explicit():
    assert lead_task_id("run-abc") == "run-abc"
    assert lead_task_outcome(aborted=True, succeeded=True) is TaskOutcome.ABORTED
    assert lead_task_outcome(aborted=False, succeeded=True) is TaskOutcome.COMPLETED
    assert lead_task_outcome(aborted=False, succeeded=False) is TaskOutcome.FAILED
    assert subagent_task_outcome(cancelled=True, succeeded=True) is TaskOutcome.ABORTED
    assert subagent_task_outcome(cancelled=False, succeeded=True) is TaskOutcome.COMPLETED
    assert subagent_task_outcome(cancelled=False, succeeded=False) is TaskOutcome.FAILED


@pytest.mark.asyncio
async def test_start_and_stop_reach_contributors_in_order():
    first = _Recorder()
    second = _Recorder()
    extensions = _extensions(first, second)
    store = ExtensionData("task-1")

    await notify_task_start(extensions, store, _info())
    await notify_task_stop(extensions, store, _info(), TaskOutcome.COMPLETED)

    assert first.events == [("start", "task-1", "lead"), ("stop", "task-1", "completed")]
    assert second.events == first.events


@pytest.mark.asyncio
async def test_one_malformed_or_failing_contributor_does_not_stop_the_rest():
    class _WrongShape:
        def on_task_start(self, app_store, task_store, info):
            raise RuntimeError("sync boom")

    survivor = _Recorder()
    await notify_task_start(
        _extensions(_WrongShape(), survivor),
        ExtensionData("task-1"),
        _info(),
    )

    assert survivor.events == [("start", "task-1", "lead")]


@pytest.mark.asyncio
async def test_notification_timeout_is_one_shared_budget():
    reached: list[str] = []

    class _Hang:
        async def on_task_stop(self, app_store, task_store, info, outcome):
            reached.append("hang")
            await asyncio.sleep(10)

    class _Starved:
        async def on_task_stop(self, app_store, task_store, info, outcome):
            reached.append("starved")

    loop = asyncio.get_running_loop()
    started = loop.time()
    await notify_task_stop(
        _extensions(_Hang(), _Starved()),
        ExtensionData("task-1"),
        _info(),
        TaskOutcome.COMPLETED,
        timeout=0.02,
    )

    assert reached == ["hang"]
    assert loop.time() - started < 1


@pytest.mark.asyncio
async def test_budget_exhaustion_mid_hook_logs_a_warning_not_a_traceback(caplog):
    # Spending the shared budget mid-hook is the same expected operational
    # condition as the pre-hook skip, not a hook failure.
    class _Hang:
        async def on_task_stop(self, app_store, task_store, info, outcome):
            await asyncio.sleep(10)

    with caplog.at_level(logging.WARNING, logger="deerflow.extensions.notify"):
        await notify_task_stop(
            _extensions(_Hang()),
            ExtensionData("task-1"),
            _info(),
            TaskOutcome.COMPLETED,
            timeout=0.02,
        )

    records = [record for record in caplog.records if record.name == "deerflow.extensions.notify"]
    assert [record.levelno for record in records] == [logging.WARNING]
    assert "timed out" in records[0].getMessage()
    assert "task-1" in records[0].getMessage()
    assert records[0].exc_info is None


@pytest.mark.asyncio
async def test_budget_exhaustion_is_classified_without_a_clock_recheck(monkeypatch, caplog):
    # ``BaseEventLoop._run_once`` runs a scheduled timeout up to one
    # ``clock_resolution`` *early* (it compares each handle's ``_when`` against
    # ``now + clock_resolution``), so on a coarse clock the budget can expire
    # while ``loop.time()`` still sits strictly before ``deadline`` — the
    # Windows behaviour in #6453. Freezing the clock the handler reads makes
    # that race deterministic on every platform; the timeout itself still
    # schedules against the real loop, exactly as it does in production.
    class _FrozenClockLoop:
        """Loop proxy whose ``time()`` never advances."""

        def __init__(self, loop, frozen_at):
            self._loop = loop
            self._frozen_at = frozen_at

        def time(self):
            return self._frozen_at

        def __getattr__(self, name):
            return getattr(self._loop, name)

    class _AsyncioWithFrozenLoop:
        """The ``asyncio`` module, but reporting a frozen running loop."""

        def __init__(self, module, loop):
            self._module = module
            self._loop = loop

        def get_running_loop(self):
            return self._loop

        def __getattr__(self, name):
            return getattr(self._module, name)

    class _Hang:
        async def on_task_stop(self, app_store, task_store, info, outcome):
            await asyncio.sleep(10)

    real_loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        "deerflow.extensions.notify.asyncio",
        _AsyncioWithFrozenLoop(asyncio, _FrozenClockLoop(real_loop, real_loop.time())),
    )

    with caplog.at_level(logging.WARNING, logger="deerflow.extensions.notify"):
        await notify_task_stop(
            _extensions(_Hang()),
            ExtensionData("task-1"),
            _info(),
            TaskOutcome.COMPLETED,
            timeout=0.02,
        )

    records = [record for record in caplog.records if record.name == "deerflow.extensions.notify"]
    assert [record.levelno for record in records] == [logging.WARNING]
    assert "timed out" in records[0].getMessage()
    assert records[0].exc_info is None


@pytest.mark.asyncio
async def test_contributor_timeout_error_before_budget_is_a_hook_failure(caplog):
    # A TimeoutError the contributor raises on its own is not budget
    # exhaustion; it stays classified as a hook failure.
    class _TimedOut:
        async def on_task_stop(self, app_store, task_store, info, outcome):
            raise TimeoutError("the contributor's own downstream call timed out")

    with caplog.at_level(logging.WARNING, logger="deerflow.extensions.notify"):
        await notify_task_stop(
            _extensions(_TimedOut()),
            ExtensionData("task-1"),
            _info(),
            TaskOutcome.COMPLETED,
            timeout=30,
        )
        # And with no notification budget at all.
        await notify_task_stop(
            _extensions(_TimedOut()),
            ExtensionData("task-1"),
            _info(),
            TaskOutcome.COMPLETED,
        )

    records = [record for record in caplog.records if record.name == "deerflow.extensions.notify"]
    assert [record.levelno for record in records] == [logging.ERROR, logging.ERROR]
    assert all("failed" in record.getMessage() for record in records)


class _RunRecorder(_Recorder):
    def __init__(self) -> None:
        super().__init__()
        self.start_infos: list[TaskInfo] = []
        self.start_stores: list[ExtensionData] = []

    async def on_task_start(self, app_store, task_store, info):
        self.start_infos.append(info)
        self.start_stores.append(task_store)
        await super().on_task_start(app_store, task_store, info)


class _OkAgent:
    def __init__(self) -> None:
        self.runtime_context = None
        self.runtime_task_store = None

    async def astream(self, graph_input, config=None, stream_mode=None, subgraphs=False):
        self.runtime_context = (config or {}).get("context")
        self.runtime_task_store = self.runtime_context.get(EXTENSION_TASK_STORE_KEY)
        yield {"messages": []}


class _BoomAgent:
    async def astream(self, graph_input, config=None, stream_mode=None, subgraphs=False):
        raise RuntimeError("agent exploded")
        yield  # pragma: no cover


def _bridge():
    return SimpleNamespace(
        publish=AsyncMock(),
        publish_end=AsyncMock(),
        cleanup=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_run_agent_uses_the_run_bound_snapshot_for_lifecycle_and_task_store():
    recorder = _RunRecorder()
    extensions = _extensions(recorder)
    manager = RunManager()
    record = await manager.create("thread-ext", assistant_id="custom-agent")
    agent = _OkAgent()

    await run_agent(
        _bridge(),
        manager,
        record,
        ctx=RunContext(checkpointer=InMemorySaver(), extensions=extensions),
        agent_factory=lambda *, config: agent,
        graph_input={},
        config={},
    )

    assert record.status is RunStatus.success
    assert recorder.events == [
        ("start", record.run_id, "lead"),
        ("stop", record.run_id, "completed"),
    ]
    assert recorder.start_infos[0].agent_name == "custom-agent"
    assert agent.runtime_task_store is recorder.start_stores[0]


@pytest.mark.asyncio
async def test_run_agent_reports_failed_and_skips_runs_that_never_started():
    recorder = _RunRecorder()
    extensions = _extensions(recorder)
    manager = RunManager()

    failed = await manager.create("thread-failed")
    await run_agent(
        _bridge(),
        manager,
        failed,
        ctx=RunContext(checkpointer=InMemorySaver(), extensions=extensions),
        agent_factory=lambda *, config: _BoomAgent(),
        graph_input={},
        config={},
    )
    assert failed.status is RunStatus.error
    assert recorder.events[-1] == ("stop", failed.run_id, "failed")

    skipped = await manager.create("thread-skipped")
    await manager.cancel(skipped.run_id)
    before = list(recorder.events)
    await run_agent(
        _bridge(),
        manager,
        skipped,
        ctx=RunContext(checkpointer=InMemorySaver(), extensions=extensions),
        agent_factory=lambda *, config: _OkAgent(),
        graph_input={},
        config={},
    )
    assert recorder.events == before


@pytest.mark.asyncio
async def test_lead_stop_runs_after_completion_hook_and_before_stream_end():
    events: list[str] = []
    manager = RunManager()
    record = await manager.create("thread-order")
    bridge = _bridge()
    bridge.publish_end.side_effect = lambda run_id: events.append("stream-end")

    class _OrderingRecorder(_RunRecorder):
        async def on_task_stop(self, app_store, task_store, info, outcome):
            assert record.finalizing is True
            assert bridge.publish_end.await_count == 0
            events.append("task-stop")
            await super().on_task_stop(
                app_store,
                task_store,
                info,
                outcome,
            )

    async def _on_completed(_record):
        events.append("run-completed")

    class _CancelledAgent:
        async def astream(
            self,
            graph_input,
            config=None,
            stream_mode=None,
            subgraphs=False,
        ):
            raise asyncio.CancelledError()
            yield  # pragma: no cover

    await run_agent(
        bridge,
        manager,
        record,
        ctx=RunContext(
            checkpointer=InMemorySaver(),
            extensions=_extensions(_OrderingRecorder()),
            on_run_completed=_on_completed,
        ),
        agent_factory=lambda *, config: _CancelledAgent(),
        graph_input={},
        config={},
    )

    assert events == ["run-completed", "task-stop", "stream-end"]
    assert record.finalizing is False


@pytest.mark.asyncio
async def test_lead_stop_interrupt_is_deferred_until_final_cleanup():
    class _StopInterrupt(BaseException):
        pass

    class _InterruptingRecorder(_RunRecorder):
        async def on_task_stop(self, app_store, task_store, info, outcome):
            await super().on_task_stop(
                app_store,
                task_store,
                info,
                outcome,
            )
            raise _StopInterrupt("shutdown")

    manager = RunManager()
    record = await manager.create("thread-interrupt")
    bridge = _bridge()

    with pytest.raises(_StopInterrupt, match="shutdown"):
        await run_agent(
            bridge,
            manager,
            record,
            ctx=RunContext(
                checkpointer=InMemorySaver(),
                extensions=_extensions(_InterruptingRecorder()),
            ),
            agent_factory=lambda *, config: _OkAgent(),
            graph_input={},
            config={},
        )

    assert record.finalizing is False
    bridge.publish_end.assert_awaited_once_with(record.run_id)


@pytest.mark.asyncio
async def test_completion_cancellation_does_not_skip_survivor_after_rogue_stop_cancel():
    completion_hook_entered = asyncio.Event()

    async def _block_completion(_record):
        completion_hook_entered.set()
        await asyncio.wait_for(asyncio.Event().wait(), timeout=10)

    class _Rogue:
        async def on_task_stop(self, app_store, task_store, info, outcome):
            raise asyncio.CancelledError()

    survivor = _RunRecorder()
    manager = RunManager()
    record = await manager.create("thread-completion-cancel-rogue-stop")
    bridge = _bridge()
    task = asyncio.create_task(
        run_agent(
            bridge,
            manager,
            record,
            ctx=RunContext(
                checkpointer=InMemorySaver(),
                extensions=_extensions(_Rogue(), survivor),
                on_run_completed=_block_completion,
            ),
            agent_factory=lambda *, config: _OkAgent(),
            graph_input={},
            config={},
        )
    )

    await asyncio.wait_for(completion_hook_entered.wait(), timeout=10)
    task.cancel("first completion cancellation")

    with pytest.raises(asyncio.CancelledError, match="first completion cancellation"):
        await asyncio.wait_for(task, timeout=1)

    assert survivor.events[-1] == ("stop", record.run_id, "completed")
    assert task.cancelling() == 0
    assert record.finalizing is False
    bridge.publish_end.assert_awaited_once_with(record.run_id)


@pytest.mark.asyncio
async def test_second_real_stop_cancellation_finishes_all_observers_and_cleanup():
    class _CleanupTrackingRunManager(RunManager):
        def __init__(self) -> None:
            super().__init__()
            self.cleanup_calls: list[tuple[str, float]] = []

        async def cleanup(self, run_id: str, *, delay: float = 300) -> None:
            self.cleanup_calls.append((run_id, delay))

    completion_hook_entered = asyncio.Event()
    first_stop_entered = asyncio.Event()
    release_first_stop = asyncio.Event()

    async def _block_completion(_record):
        completion_hook_entered.set()
        await asyncio.Event().wait()

    class _FirstStop(_RunRecorder):
        async def on_task_stop(self, app_store, task_store, info, outcome):
            await super().on_task_stop(app_store, task_store, info, outcome)
            first_stop_entered.set()
            await release_first_stop.wait()

    first = _FirstStop()
    second = _RunRecorder()
    manager = _CleanupTrackingRunManager()
    record = await manager.create("thread-double-finalization-cancel")
    bridge = _bridge()
    task = asyncio.create_task(
        run_agent(
            bridge,
            manager,
            record,
            ctx=RunContext(
                checkpointer=InMemorySaver(),
                extensions=_extensions(first, second),
                on_run_completed=_block_completion,
            ),
            agent_factory=lambda *, config: _OkAgent(),
            graph_input={},
            config={},
        )
    )

    await asyncio.wait_for(completion_hook_entered.wait(), timeout=10)
    task.cancel("first completion cancellation")
    await asyncio.wait_for(first_stop_entered.wait(), timeout=10)
    task.cancel("second task-stop cancellation")
    await asyncio.sleep(0)
    release_first_stop.set()

    with pytest.raises(asyncio.CancelledError, match="first completion cancellation"):
        await asyncio.wait_for(task, timeout=1)
    await asyncio.sleep(0)

    expected = [("stop", record.run_id, "completed")]
    assert first.events[-1:] == expected
    assert second.events[-1:] == expected
    assert task.cancelling() == 0
    assert record.finalizing is False
    bridge.publish_end.assert_awaited_once_with(record.run_id)
    bridge.cleanup.assert_awaited_once_with(record.run_id, delay=60)
    assert manager.cleanup_calls == [(record.run_id, 300)]


@pytest.mark.asyncio
async def test_contributor_raising_cancellederror_cannot_interrupt_run_cleanup():
    # Fail-open is decided by origin, not base class: a contributor that lets a
    # CancelledError escape must not skip its successors, and must not reach the
    # worker's deferred-interrupt path, which would end an otherwise successful
    # run as cancelled.
    class _Rogue:
        async def on_task_stop(self, app_store, task_store, info, outcome):
            raise asyncio.CancelledError()

    survivor = _RunRecorder()
    manager = RunManager()
    record = await manager.create("thread-rogue-stop")
    bridge = _bridge()

    await run_agent(
        bridge,
        manager,
        record,
        ctx=RunContext(
            checkpointer=InMemorySaver(),
            extensions=_extensions(_Rogue(), survivor),
        ),
        agent_factory=lambda *, config: _OkAgent(),
        graph_input={},
        config={},
    )

    assert record.status is RunStatus.success
    assert survivor.events[-1] == ("stop", record.run_id, "completed")
    assert record.finalizing is False
    bridge.publish_end.assert_awaited_once_with(record.run_id)


@pytest.mark.asyncio
async def test_lead_stop_cancellation_is_deferred_rather_than_swallowed(monkeypatch):
    # CancelledError derives from BaseException, so the non-fatal `except
    # Exception` guard around the stop notification must not absorb it. The
    # stimulus has to be a genuine cancellation of the run task — a contributor
    # raising CancelledError is contained as an extension failure instead.
    # The hook below never returns in time, so the run waits out this budget.
    monkeypatch.setattr("deerflow.runtime.runs.worker._EXTENSION_TASK_NOTIFY_TIMEOUT_SECONDS", 0.25)
    entered = asyncio.Event()

    class _SlowRecorder(_RunRecorder):
        async def on_task_stop(self, app_store, task_store, info, outcome):
            await super().on_task_stop(
                app_store,
                task_store,
                info,
                outcome,
            )
            entered.set()
            await asyncio.sleep(10)

    manager = RunManager()
    record = await manager.create("thread-cancel-stop")
    bridge = _bridge()

    task = asyncio.create_task(
        run_agent(
            bridge,
            manager,
            record,
            ctx=RunContext(
                checkpointer=InMemorySaver(),
                extensions=_extensions(_SlowRecorder()),
            ),
            agent_factory=lambda *, config: _OkAgent(),
            graph_input={},
            config={},
        )
    )
    await entered.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert record.finalizing is False
    bridge.publish_end.assert_awaited_once_with(record.run_id)


def test_stopped_task_info_detaches_goal_verdict_and_keeps_identity():
    from deerflow_extension_api import TaskStopDetail

    from deerflow.extensions.notify import stopped_task_info

    verdict = {"satisfied": False, "blocker": "missing_input", "stand_down_reason": "no data"}
    info = _info()
    stopped = stopped_task_info(info, status="success", goal_verdict=verdict)

    assert stopped.task_id == info.task_id and stopped.metadata == info.metadata
    assert info.stop is None
    assert stopped.stop == TaskStopDetail(status="success", goal_verdict=verdict)
    verdict["satisfied"] = True
    assert stopped.stop.goal_verdict["satisfied"] is False
    with pytest.raises(TypeError):
        stopped.stop.goal_verdict["satisfied"] = True  # type: ignore[index]
    assert hash(stopped) == hash(info)
    assert stopped == info
    assert {info: "span"}[stopped] == "span"


def test_task_info_with_read_only_data_survives_asdict_deepcopy_and_pickle():
    import copy
    import dataclasses
    import json
    import pickle

    from deerflow.extensions.notify import read_only_copy, stopped_task_info

    info = dataclasses.replace(_info(), metadata=read_only_copy({"scheduled_task_id": "t1", "labels": {"team": ["a", "b"]}}))
    stopped = stopped_task_info(info, status="success", goal_verdict={"satisfied": True, "evidence": [{"k": "v"}]})

    for value in (TaskInfo(task_id="t", run_id="r", thread_id="th", kind="lead"), info, stopped):
        exported = dataclasses.asdict(value)
        json.dumps(exported)
        assert copy.deepcopy(value) == value
        assert pickle.loads(pickle.dumps(value)) == value
    exported = dataclasses.asdict(stopped)
    assert exported["metadata"] == {"scheduled_task_id": "t1", "labels": {"team": ("a", "b")}}
    assert exported["stop"]["goal_verdict"]["evidence"][0] == {"k": "v"}
    assert pickle.loads(pickle.dumps(stopped)).stop == stopped.stop


def test_read_only_copy_freezes_nested_values():
    from deerflow.extensions.notify import read_only_copy

    source = {"labels": {"team": "a"}, "items": [{"k": "v"}]}
    snapshot = read_only_copy(source)
    source["labels"]["team"] = "b"
    assert snapshot["labels"]["team"] == "a"
    for mutate in (
        lambda: snapshot.__setitem__("x", 1),
        lambda: snapshot["labels"].pop("team"),
        lambda: snapshot["labels"].update(team="b"),
        lambda: snapshot["items"][0].clear(),
        lambda: snapshot.setdefault("x", 1),
    ):
        with pytest.raises(TypeError):
            mutate()
    with pytest.raises(AttributeError):
        snapshot["items"].append({})  # type: ignore[attr-defined]
    assert snapshot == {"labels": {"team": "a"}, "items": ({"k": "v"},)}


def test_stopped_task_info_carries_persisted_flag():
    from deerflow.extensions.notify import stopped_task_info

    assert stopped_task_info(_info(), status="success").stop.persisted is True
    assert stopped_task_info(_info(), status="success", persisted=False).stop.persisted is False
