import asyncio
import copy

import pytest
from deerflow_extension_api import ExtensionData
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver, empty_checkpoint, uuid6
from langgraph.checkpoint.memory import InMemorySaver

from deerflow.extensions.registry import ExtensionRegistry
from deerflow.runtime.checkpoint_state import CheckpointStateAccessor, build_state_mutation_graph
from deerflow.runtime.goal import GoalEvaluation, attach_goal_evaluation, build_goal_state, latest_visible_assistant_signature, read_thread_goal, write_thread_goal
from deerflow.runtime.runs import worker
from deerflow.runtime.runs.manager import RunRecord, RunStartOutcome
from deerflow.runtime.runs.schemas import DisconnectMode, RunStatus


@pytest.mark.asyncio
@pytest.mark.parametrize("successful_work", [True, False], ids=["new-work-same-reply", "failed-work-paraphrased-reply"])
async def test_goal_progress_uses_operation_results_instead_of_reply_wording(monkeypatch, successful_work):
    saver = InMemorySaver()
    thread_id = "operation-progress-behavior"
    await _seed_goal_thread(saver, thread_id=thread_id, goal_text="Finish the controlled task")
    goal = await read_thread_goal(saver, thread_id)
    goal["max_continuations"] = 8
    await write_thread_goal(saver, thread_id, goal)

    async def fixed_evaluator(*_args, **_kwargs):
        return GoalEvaluation(satisfied=False, blocker="goal_not_met_yet", reason="Work remains", evidence_summary="Fixed local result")

    monkeypatch.setattr(worker, "evaluate_goal_completion", fixed_evaluator)
    messages = [HumanMessage(content="Finish the controlled task")]
    decisions = []
    for turn in range(3):
        call = {"id": f"call-{turn}", "name": "write_file" if successful_work else "read_file", "args": {"path": f"/outputs/part-{turn}.txt"}}
        if turn:
            messages.append(HumanMessage(content="Continue", additional_kwargs={"hide_from_ui": True, "deerflow_goal_continuation": True}))
        messages.extend(
            [
                AIMessage(content="", tool_calls=[call]),
                ToolMessage(content=f"Created part {turn}" if successful_work else "File not found", tool_call_id=call["id"], name=call["name"], status="success" if successful_work else "error"),
                AIMessage(content="More work remains." if successful_work else f"Investigating another approach, attempt {turn}."),
            ]
        )
        await _write_messages(saver, thread_id=thread_id, messages=messages)
        result = await worker._prepare_goal_continuation_input(accessor=_full_accessor(saver), bridge=_CollectingBridge(), checkpointer=saver, thread_id=thread_id, run_id="controlled-run", model_name=None, app_config=None)
        decisions.append(result is not None)
    saved = await read_thread_goal(saver, thread_id)
    assert decisions == ([True, True, True] if successful_work else [True, True, False])
    assert saved["no_progress_count"] == (0 if successful_work else 2)


def _full_accessor(checkpointer) -> CheckpointStateAccessor:
    """Bind a full-mode accessor over a state-only graph for materialized reads."""
    graph = build_state_mutation_graph("goal_evaluator", "full")
    return CheckpointStateAccessor.bind(graph, checkpointer, mode="full")


class _CollectingBridge:
    def __init__(self) -> None:
        self.events: list[tuple[str, object]] = []

    async def publish(self, _run_id: str, event: str, payload: object) -> None:
        self.events.append((event, payload))


class _ClearBeforeSecondGoalReadCheckpointer:
    """Wrap a saver and clear the goal just before the evaluator write rereads.

    The first ``aget_tuple`` is the evaluator's current-goal read. The second is
    ``write_thread_goal`` preparing its read-modify-write. Clearing at that point
    models a user ``/goal clear`` landing between those two operations.
    """

    def __init__(self, inner: InMemorySaver, thread_id: str) -> None:
        self.inner = inner
        self.thread_id = thread_id
        self.read_count = 0
        self.cleared = False

    def get_next_version(self, current, channel):
        return self.inner.get_next_version(current, channel)

    async def aget_tuple(self, config):
        self.read_count += 1
        if self.read_count == 2 and not self.cleared:
            self.cleared = True
            await write_thread_goal(self.inner, self.thread_id, None, as_node="test_clear")
        return await self.inner.aget_tuple(config)

    async def aput(self, *args, **kwargs):
        return await self.inner.aput(*args, **kwargs)


class _RaceAfterFirstContinuationCommitCheckpointer(BaseCheckpointSaver):
    """Wrap a saver and inject a racing user message right after the first
    goal-continuation commit lands.

    ``_prepare_goal_continuation_input``'s real continuation commit (the
    ``_persist(..., continuation_count=next_count)`` call that records the
    evaluator's decision to continue) performs this scenario's first
    ``aput``. Injecting a racing visible message immediately after that write
    lands lets the worker's trailing visible-conversation-signature re-check
    observe a thread change that happened *after* the continuation was
    committed but *before* that re-check runs -- modelling the
    ``thread_changed_before_continuation`` race.
    """

    def __init__(self, inner: InMemorySaver, thread_id: str) -> None:
        super().__init__(serde=inner.serde)
        self.inner = inner
        self.thread_id = thread_id
        self.put_count = 0

    def get_next_version(self, current, channel):
        return self.inner.get_next_version(current, channel)

    async def aget_tuple(self, config):
        return await self.inner.aget_tuple(config)

    async def aput(self, *args, **kwargs):
        result = await self.inner.aput(*args, **kwargs)
        self.put_count += 1
        if self.put_count == 1:
            checkpoint_tuple = await self.inner.aget_tuple({"configurable": {"thread_id": self.thread_id, "checkpoint_ns": ""}})
            checkpoint = getattr(checkpoint_tuple, "checkpoint", {}) or {}
            channel_values = checkpoint.get("channel_values", {}) or {}
            current_messages = channel_values.get("messages", []) or []
            await _write_messages(
                self.inner,
                thread_id=self.thread_id,
                messages=[*current_messages, HumanMessage(content="Actually, stop and wait.")],
            )
        return result


async def _seed_goal_thread(
    checkpointer: InMemorySaver,
    *,
    thread_id: str,
    goal_text: str,
    messages: list | None = None,
) -> None:
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = {
        "messages": messages
        or [
            HumanMessage(content="Please finish this task."),
            AIMessage(content="I made a start, but I am not done."),
        ]
    }
    checkpoint["channel_versions"] = {"messages": 1}
    checkpointer.put(
        {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        checkpoint,
        {"step": 1},
        {"messages": 1},
    )
    await write_thread_goal(checkpointer, thread_id, build_goal_state(goal_text, max_continuations=2))


async def _write_messages(checkpointer: InMemorySaver, *, thread_id: str, messages: list) -> None:
    checkpoint_tuple = await checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})
    assert checkpoint_tuple is not None
    checkpoint = copy.deepcopy(getattr(checkpoint_tuple, "checkpoint", {}) or {})
    metadata = copy.deepcopy(getattr(checkpoint_tuple, "metadata", {}) or {})
    channel_values = dict(checkpoint.get("channel_values", {}) or {})
    channel_values["messages"] = messages
    checkpoint["channel_values"] = channel_values
    channel_versions = dict(checkpoint.get("channel_versions", {}) or {})
    current_version = channel_versions.get("messages")
    channel_versions["messages"] = checkpointer.get_next_version(current_version, None)
    checkpoint["channel_versions"] = channel_versions
    checkpoint["id"] = str(uuid6())
    metadata["step"] = metadata.get("step", 0) + 1
    metadata["writes"] = {"test": {"messages": messages}}
    await checkpointer.aput(
        {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        checkpoint,
        metadata,
        {"messages": channel_versions["messages"]},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("run_stop_reason", [None, "subagent_limit_capped", "unknown_reason"])
async def test_goal_worker_returns_hidden_continuation_when_goal_is_unmet(monkeypatch, run_stop_reason):
    checkpointer = InMemorySaver()
    thread_id = "goal-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")
    bridge = _CollectingBridge()
    task_store = ExtensionData("run-1")
    extensions = ExtensionRegistry().build()

    async def fake_evaluate_goal_completion(goal, messages, **kwargs):
        assert goal["objective"] == "Finish all tests"
        assert [message.content for message in messages][-1] == "I made a start, but I am not done."
        assert kwargs["task_store"] is task_store
        assert kwargs["extensions"] is extensions
        return GoalEvaluation(
            satisfied=False,
            blocker="goal_not_met_yet",
            reason="Tests have not passed yet.",
            evidence_summary="Implementation is incomplete.",
        )

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-1",
        model_name="test-model",
        app_config=None,
        run_stop_reason=run_stop_reason,
        task_store=task_store,
        extensions=extensions,
    )

    assert continuation is not None
    [message] = continuation["messages"]
    assert message.additional_kwargs["hide_from_ui"] is True
    assert "Finish all tests" in message.content
    assert "Tests have not passed yet." in message.content
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal is not None
    assert latest_goal["continuation_count"] == 1
    assert latest_goal["last_evaluation"]["run_id"] == "run-1"
    assert latest_goal["last_evaluation"]["blocker"] == "goal_not_met_yet"
    assert "stand_down_reason" not in latest_goal["last_evaluation"]
    assert bridge.events[0][0] == "values"


@pytest.mark.asyncio
async def test_goal_worker_defers_satisfied_goal_completion_until_run_finalization(monkeypatch):
    checkpointer = InMemorySaver()
    thread_id = "done-goal-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")
    bridge = _CollectingBridge()

    async def fake_evaluate_goal_completion(_goal, _messages, **_kwargs):
        return GoalEvaluation(
            satisfied=True,
            blocker="none",
            reason="The visible conversation says the task is done.",
            evidence_summary="Done.",
        )

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-2",
        model_name="test-model",
        app_config=None,
    )

    assert isinstance(continuation, worker._GoalCompletionCandidate)
    assert await read_thread_goal(checkpointer, thread_id) == continuation.goal
    assert bridge.events == []


@pytest.mark.asyncio
async def test_goal_worker_evaluates_materialized_messages_in_delta_mode(monkeypatch):
    """Delta checkpoints store no ``channel_values.messages``; the goal flow must
    read messages through the mode-matched accessor or it sees an empty list,
    loses the durable-receipt check, and stands down every continuation.
    """
    checkpointer = InMemorySaver()
    thread_id = "delta-goal-thread"
    accessor = CheckpointStateAccessor.bind(build_state_mutation_graph("goal_evaluator", "delta"), checkpointer, mode="delta")
    await accessor.aupdate(
        {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        {
            "messages": [
                HumanMessage(content="Please finish this task."),
                AIMessage(content="I made a start, but I am not done."),
            ]
        },
        as_node="goal_evaluator",
    )
    await write_thread_goal(checkpointer, thread_id, build_goal_state("Finish all tests", max_continuations=2))
    bridge = _CollectingBridge()
    seen: dict[str, list] = {}

    async def fake_evaluate_goal_completion(_goal, messages, **_kwargs):
        seen["messages"] = list(messages)
        return GoalEvaluation(
            satisfied=False,
            blocker="goal_not_met_yet",
            reason="Tests have not passed yet.",
            evidence_summary="Implementation is incomplete.",
        )

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)

    continuation = await worker._prepare_goal_continuation_input(accessor=accessor, bridge=bridge, checkpointer=checkpointer, thread_id=thread_id, run_id="run-delta", model_name="test-model", app_config=None)

    assert continuation is not None
    assert [message.content for message in seen["messages"]] == [
        "Please finish this task.",
        "I made a start, but I am not done.",
    ]
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal is not None
    assert latest_goal["continuation_count"] == 1
    assert "stand_down_reason" not in latest_goal["last_evaluation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot_frequency", [10, 1], ids=["non-snapshot-step", "snapshot-step"])
async def test_goal_worker_publishes_materialized_values_in_delta_mode(monkeypatch, snapshot_frequency):
    """All Goal SSE ``values`` writes must materialize delta-channel messages instead of omitting them or leaking ``_DeltaSnapshot`` tuples."""
    from deerflow.runtime.goal import visible_conversation_signature
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.store.base import canonical_run_created_at
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    checkpointer = InMemorySaver()
    thread_id = f"delta-goal-values-{snapshot_frequency}"
    accessor = CheckpointStateAccessor.bind(
        build_state_mutation_graph("goal_evaluator", "delta", snapshot_frequency=snapshot_frequency),
        checkpointer,
        mode="delta",
    )
    await accessor.aupdate(
        {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        {
            "messages": [
                HumanMessage(content="Please finish this task."),
                HumanMessage(
                    content=[
                        {"type": "text", "text": "screenshot"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
                    ],
                    additional_kwargs={"hide_from_ui": True},
                ),
                AIMessage(content="I made a start, but I am not done.", id="ai-1"),
            ]
        },
        as_node="goal_evaluator",
    )

    def _assert_materialized_values_frame(events: list[tuple[str, object]]) -> dict:
        assert events and events[-1][0] == "values"
        payload = events[-1][1]
        assert isinstance(payload, dict)
        msgs = payload.get("messages")
        assert isinstance(msgs, list) and len(msgs) == 3
        assert all(isinstance(msg, dict) for msg in msgs), f"Expected flat message dicts, got {msgs!r}"
        visible_contents = [msg["content"] for msg in msgs if not (msg.get("additional_kwargs") or {}).get("hide_from_ui")]
        assert visible_contents == ["Please finish this task.", "I made a start, but I am not done."]
        hidden_msgs = [msg for msg in msgs if (msg.get("additional_kwargs") or {}).get("hide_from_ui")]
        assert hidden_msgs[0]["content"] == [{"type": "text", "text": "screenshot"}]
        return payload

    # 1. _persist_goal_evaluation (via _prepare_goal_continuation_input)
    await write_thread_goal(checkpointer, thread_id, build_goal_state("Finish all tests", max_continuations=2))
    bridge = _CollectingBridge()

    async def fake_eval(_goal, _messages, **_kwargs):
        return GoalEvaluation(satisfied=False, blocker="goal_not_met_yet", reason="More work needed.", evidence_summary="Partial")

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_eval)
    await worker._prepare_goal_continuation_input(
        accessor=accessor,
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-persist",
        model_name="test-model",
        app_config=None,
    )
    frame = _assert_materialized_values_frame(bridge.events)
    assert frame["goal"]["continuation_count"] == 1

    # 2. _clear_completed_goal
    run_manager = RunManager(store=MemoryRunStore())
    try:
        completed_record = await run_manager.create_or_reject(thread_id, user_id="alice")
        assert await run_manager.try_start(completed_record.run_id) is RunStartOutcome.started
        await run_manager.set_status(completed_record.run_id, RunStatus.success)
        current_goal = await read_thread_goal(checkpointer, thread_id)
        msgs = await worker._materialized_checkpoint_messages(accessor, thread_id)
        candidate = worker._GoalCompletionCandidate(
            goal=current_goal,
            conversation_signature=visible_conversation_signature(msgs),
            evaluation=GoalEvaluation(satisfied=True, blocker="none", reason="Done.", evidence_summary="All done."),
        )
        bridge.events.clear()
        await worker._clear_completed_goal(
            candidate=candidate,
            record=completed_record,
            run_manager=run_manager,
            bridge=bridge,
            accessor=accessor,
            checkpointer=checkpointer,
        )
        frame = _assert_materialized_values_frame(bridge.events)
        assert frame.get("goal") is None
        assert frame.get("goal_outcome", {}).get("status") == "achieved"

        # 3. _clear_scheduled_goal
        scheduled_record = await run_manager.create_or_reject(thread_id, user_id="alice")
        assert await run_manager.try_start(scheduled_record.run_id) is RunStartOutcome.started
        scheduled_goal = build_goal_state("Scheduled", now=canonical_run_created_at(scheduled_record.created_at))
        await write_thread_goal(checkpointer, thread_id, scheduled_goal, as_node="scheduled_goal")
        bridge.events.clear()
        await worker._clear_scheduled_goal(
            goal=scheduled_goal,
            record=scheduled_record,
            run_manager=run_manager,
            bridge=bridge,
            checkpointer=checkpointer,
            owned_admission=True,
            accessor=accessor,
        )
        frame = _assert_materialized_values_frame(bridge.events)
        assert frame.get("goal") is None
        await run_manager.set_status(scheduled_record.run_id, RunStatus.success)

        # 4. _clear_stale_scheduled_goal
        stale_source = await run_manager.create_or_reject(
            thread_id,
            user_id="alice",
            metadata={
                "scheduled_task_id": "task",
                "scheduled_task_run_id": "occ-1",
                "scheduled_goal_objective": "Stale scheduled",
            },
        )
        assert await run_manager.try_start(stale_source.run_id) is RunStartOutcome.started
        await run_manager.set_status(stale_source.run_id, RunStatus.error)
        stale_goal = build_goal_state("Stale scheduled", now=canonical_run_created_at(stale_source.created_at))
        await write_thread_goal(checkpointer, thread_id, stale_goal, as_node="scheduled_goal")
        active_record = await run_manager.create_or_reject(thread_id, user_id="alice")
        assert await run_manager.try_start(active_record.run_id) is RunStartOutcome.started
        bridge.events.clear()
        await worker._clear_stale_scheduled_goal(
            record=active_record,
            run_manager=run_manager,
            bridge=bridge,
            checkpointer=checkpointer,
            accessor=accessor,
        )
        frame = _assert_materialized_values_frame(bridge.events)
        assert frame.get("goal") is None
    finally:
        await run_manager.shutdown()


@pytest.mark.asyncio
async def test_goal_worker_skips_values_frame_when_materialization_fails(monkeypatch):
    """Materialization failures for the informational values frame must not fail goal writes or cleanups."""
    from deerflow.runtime.goal import visible_conversation_signature
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.store.base import canonical_run_created_at
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    class _FailingValuesAccessor:
        def __init__(self, inner, *, fail_after_reads: int = 0) -> None:
            self._inner = inner
            self._fail_after_reads = fail_after_reads
            self.reads = 0

        async def aget(self, config):
            self.reads += 1
            if self.reads > self._fail_after_reads:
                raise RuntimeError("materialization boom")
            return await self._inner.aget(config)

    checkpointer = InMemorySaver()
    thread_id = "delta-goal-values-failure"
    base_accessor = CheckpointStateAccessor.bind(
        build_state_mutation_graph("goal_evaluator", "delta"),
        checkpointer,
        mode="delta",
    )
    await base_accessor.aupdate(
        {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        {"messages": [HumanMessage(content="Please finish this task."), AIMessage(content="Working on it.", id="ai-1")]},
        as_node="goal_evaluator",
    )

    # 1. _persist_goal_evaluation must return updated_goal and commit continuation_count.
    await write_thread_goal(checkpointer, thread_id, build_goal_state("Finish all tests", max_continuations=2))
    bridge = _CollectingBridge()

    async def fake_eval(_goal, _messages, **_kwargs):
        return GoalEvaluation(satisfied=False, blocker="goal_not_met_yet", reason="More work needed.", evidence_summary="Partial")

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_eval)
    # Fail on the post-write values frame read inside _persist_goal_evaluation (read #3):
    # reads #1 and #2 are _materialized_checkpoint_messages in _prepare_goal_continuation_input,
    # read #3 is _persist_goal_evaluation's _materialized_goal_checkpoint_values,
    # and read #4 is the post-persist conversation signature check.

    class _FailOnceOnReadAccessor:
        def __init__(self, inner, *, fail_on_read: int) -> None:
            self._inner = inner
            self._fail_on_read = fail_on_read
            self.reads = 0

        async def aget(self, config):
            self.reads += 1
            if self.reads == self._fail_on_read:
                raise RuntimeError("materialization boom")
            return await self._inner.aget(config)

    persist_accessor = _FailOnceOnReadAccessor(base_accessor, fail_on_read=3)
    continuation = await worker._prepare_goal_continuation_input(
        accessor=persist_accessor,
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-persist-fail",
        model_name="test-model",
        app_config=None,
    )
    assert continuation is not None
    assert persist_accessor.reads >= 4
    persisted_goal = await read_thread_goal(checkpointer, thread_id)
    assert persisted_goal is not None and persisted_goal["continuation_count"] == 1
    assert [event for event in bridge.events if event[0] == "values"] == []

    # 2. _clear_scheduled_goal must succeed cleanly and emit no values frame.
    run_manager = RunManager(store=MemoryRunStore())
    try:
        scheduled_record = await run_manager.create_or_reject(thread_id, user_id="alice")
        assert await run_manager.try_start(scheduled_record.run_id) is RunStartOutcome.started
        scheduled_goal = build_goal_state("Scheduled", now=canonical_run_created_at(scheduled_record.created_at))
        await write_thread_goal(checkpointer, thread_id, scheduled_goal, as_node="scheduled_goal")
        bridge.events.clear()
        await worker._clear_scheduled_goal(
            goal=scheduled_goal,
            record=scheduled_record,
            run_manager=run_manager,
            bridge=bridge,
            checkpointer=checkpointer,
            owned_admission=True,
            accessor=_FailingValuesAccessor(base_accessor),
        )
        assert await read_thread_goal(checkpointer, thread_id) is None
        assert [event for event in bridge.events if event[0] == "values"] == []
        await run_manager.set_status(scheduled_record.run_id, RunStatus.success)

        # 3. _clear_stale_scheduled_goal must succeed cleanly and emit no values frame.
        stale_source = await run_manager.create_or_reject(
            thread_id,
            user_id="alice",
            metadata={
                "scheduled_task_id": "task",
                "scheduled_task_run_id": "occ-1",
                "scheduled_goal_objective": "Stale scheduled",
            },
        )
        assert await run_manager.try_start(stale_source.run_id) is RunStartOutcome.started
        await run_manager.set_status(stale_source.run_id, RunStatus.error)
        stale_goal = build_goal_state("Stale scheduled", now=canonical_run_created_at(stale_source.created_at))
        await write_thread_goal(checkpointer, thread_id, stale_goal, as_node="scheduled_goal")
        active_record = await run_manager.create_or_reject(thread_id, user_id="alice")
        assert await run_manager.try_start(active_record.run_id) is RunStartOutcome.started
        bridge.events.clear()
        await worker._clear_stale_scheduled_goal(
            record=active_record,
            run_manager=run_manager,
            bridge=bridge,
            checkpointer=checkpointer,
            accessor=_FailingValuesAccessor(base_accessor),
        )
        assert await read_thread_goal(checkpointer, thread_id) is None
        assert [event for event in bridge.events if event[0] == "values"] == []
        await run_manager.set_status(active_record.run_id, RunStatus.success)

        # 4. _clear_completed_goal must clear the goal + write goal_outcome even if the values read fails.
        await write_thread_goal(checkpointer, thread_id, build_goal_state("Complete me"))
        completed_record = await run_manager.create_or_reject(thread_id, user_id="alice")
        assert await run_manager.try_start(completed_record.run_id) is RunStartOutcome.started
        await run_manager.set_status(completed_record.run_id, RunStatus.success)
        current_goal = await read_thread_goal(checkpointer, thread_id)
        msgs = await worker._materialized_checkpoint_messages(base_accessor, thread_id)
        candidate = worker._GoalCompletionCandidate(
            goal=current_goal,
            conversation_signature=visible_conversation_signature(msgs),
            evaluation=GoalEvaluation(satisfied=True, blocker="none", reason="Done.", evidence_summary="All done."),
        )
        bridge.events.clear()
        await worker._clear_completed_goal(
            candidate=candidate,
            record=completed_record,
            run_manager=run_manager,
            bridge=bridge,
            accessor=_FailingValuesAccessor(base_accessor, fail_after_reads=1),
            checkpointer=checkpointer,
        )
        assert await read_thread_goal(checkpointer, thread_id) is None
        final_values = (await base_accessor.aget({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})).values
        assert (final_values.get("goal_outcome") or {}).get("status") == "achieved"
        assert [event for event in bridge.events if event[0] == "values"] == []
    finally:
        await run_manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("run_stop_reason", [None, "loop_capped"])
async def test_goal_worker_stands_down_for_non_continuable_blocker(monkeypatch, run_stop_reason):
    checkpointer = InMemorySaver()
    thread_id = "blocked-goal-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")
    bridge = _CollectingBridge()

    async def fake_evaluate_goal_completion(_goal, _messages, **_kwargs):
        return GoalEvaluation(
            satisfied=False,
            blocker="missing_evidence",
            reason="The transcript does not prove any verification.",
            evidence_summary="No test result is visible.",
        )

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-3",
        model_name="test-model",
        app_config=None,
        run_stop_reason=run_stop_reason,
    )

    assert continuation is None
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal is not None
    assert latest_goal["continuation_count"] == 0
    assert latest_goal["last_evaluation"]["blocker"] == "missing_evidence"
    assert latest_goal["last_evaluation"]["stand_down_reason"] == "blocked:missing_evidence"


@pytest.mark.asyncio
@pytest.mark.parametrize("run_stop_reason", ["token_capped", "loop_capped"])
async def test_goal_worker_stands_down_after_run_hard_stop(monkeypatch, run_stop_reason):
    checkpointer = InMemorySaver()
    thread_id = "hard-stop-goal-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")
    bridge = _CollectingBridge()

    async def fake_evaluate_goal_completion(_goal, _messages, **_kwargs):
        return GoalEvaluation(
            satisfied=False,
            blocker="goal_not_met_yet",
            reason="Tests have not passed yet.",
            evidence_summary="Implementation is incomplete.",
        )

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-capped",
        model_name="test-model",
        app_config=None,
        run_stop_reason=run_stop_reason,
    )

    assert continuation is None
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal is not None
    assert latest_goal["continuation_count"] == 0
    assert latest_goal["last_evaluation"]["blocker"] == "goal_not_met_yet"
    assert latest_goal["last_evaluation"]["stand_down_reason"] == run_stop_reason


@pytest.mark.asyncio
@pytest.mark.parametrize("assistant_text", ["Let me check one thing first.", ""])
@pytest.mark.parametrize("with_parallel_tool_result", [False, True])
async def test_goal_worker_waits_for_an_unanswered_clarification(monkeypatch, assistant_text, with_parallel_tool_result):
    """The clarification question lives in a ToolMessage the evaluator never reads."""
    checkpointer = InMemorySaver()
    thread_id = "clarification-goal-thread"
    ask = {"name": "ask_clarification", "args": {"question": "Drop the legacy table?"}, "id": "call-ask"}
    look = {"name": "bash", "args": {"command": "ls"}, "id": "call-ls"}
    messages = [
        HumanMessage(content="Migrate the orders database."),
        AIMessage(content=assistant_text, tool_calls=[look, ask] if with_parallel_tool_result else [ask]),
        ToolMessage(
            content="Drop the legacy table?",
            tool_call_id="call-ask",
            name="ask_clarification",
            artifact={"human_input": {"version": 1, "kind": "human_input_request", "source": "ask_clarification", "request_id": "req-1", "question": "Drop the legacy table?"}},
        ),
    ]
    if with_parallel_tool_result:
        messages.append(ToolMessage(content="orders_v1 orders_v2", tool_call_id="call-ls", name="bash"))
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish the migration", messages=messages)
    evaluator_calls = []

    async def fake_evaluate_goal_completion(_goal, _messages, **_kwargs):
        evaluator_calls.append(_messages)
        return GoalEvaluation(satisfied=False, blocker="goal_not_met_yet", reason="Not migrated yet.", evidence_summary="")

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=_CollectingBridge(),
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-clarification",
        model_name="test-model",
        app_config=None,
    )

    assert continuation is None
    assert evaluator_calls == []
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal is not None
    assert latest_goal["continuation_count"] == 0
    assert latest_goal["last_evaluation"]["blocker"] == "needs_user_input"
    assert latest_goal["last_evaluation"]["stand_down_reason"] == "blocked:needs_user_input"


@pytest.mark.asyncio
@pytest.mark.parametrize("with_later_tool_result", [False, True])
async def test_goal_worker_resumes_after_the_user_answers_clarification(monkeypatch, with_later_tool_result):
    """An old card remains in history, but cannot block the answered turn."""
    checkpointer = InMemorySaver()
    thread_id = "answered-clarification-goal-thread"
    messages = [
        HumanMessage(content="Migrate the orders database."),
        AIMessage(content="", tool_calls=[{"name": "ask_clarification", "args": {"question": "Keep the legacy table?"}, "id": "call-ask"}]),
        ToolMessage(
            content="Keep the legacy table?",
            tool_call_id="call-ask",
            name="ask_clarification",
            artifact={"human_input": {"kind": "human_input_request"}},
        ),
    ]
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish the migration", messages=messages)
    evaluator_calls = []

    async def fake_evaluate_goal_completion(_goal, evaluated_messages, **_kwargs):
        evaluator_calls.append(evaluated_messages)
        return GoalEvaluation(satisfied=False, blocker="goal_not_met_yet", reason="Validation remains.", evidence_summary="Migrated while retaining the legacy table.")

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)
    kwargs = {
        "accessor": _full_accessor(checkpointer),
        "bridge": _CollectingBridge(),
        "checkpointer": checkpointer,
        "thread_id": thread_id,
        "model_name": "test-model",
        "app_config": None,
    }
    assert await worker._prepare_goal_continuation_input(**kwargs, run_id="run-question") is None
    assert evaluator_calls == []
    waiting_goal = await read_thread_goal(checkpointer, thread_id)
    assert waiting_goal["last_evaluation"]["stand_down_reason"] == "blocked:needs_user_input"

    messages.extend(
        [
            HumanMessage(content="Yes, keep the legacy table."),
            AIMessage(
                content="Migrated the schema and kept the legacy table. Validation remains.",
                tool_calls=[{"name": "bash", "args": {"command": "ls"}, "id": "call-ls"}] if with_later_tool_result else [],
            ),
        ]
    )
    if with_later_tool_result:
        messages.append(ToolMessage(content="orders_v1 orders_v2", tool_call_id="call-ls", name="bash"))
    await _write_messages(checkpointer, thread_id=thread_id, messages=messages)

    continuation = await worker._prepare_goal_continuation_input(**kwargs, run_id="run-answer")

    assert len(evaluator_calls) == 1
    assert any(isinstance(message, HumanMessage) and message.content == "Yes, keep the legacy table." for message in evaluator_calls[0])
    assert continuation is not None
    assert continuation["messages"][0].additional_kwargs["hide_from_ui"] is True
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal["continuation_count"] == 1
    assert latest_goal["last_evaluation"]["blocker"] == "goal_not_met_yet"
    assert "stand_down_reason" not in latest_goal["last_evaluation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("run_stop_reason", ["token_capped", "loop_capped"])
async def test_goal_worker_defers_satisfied_goal_completion_even_after_hard_stop(monkeypatch, run_stop_reason):
    checkpointer = InMemorySaver()
    thread_id = "token-capped-done-goal-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")
    bridge = _CollectingBridge()

    async def fake_evaluate_goal_completion(_goal, _messages, **_kwargs):
        return GoalEvaluation(
            satisfied=True,
            blocker="none",
            reason="The visible conversation says the task is done.",
            evidence_summary="Done.",
        )

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-capped-done",
        model_name="test-model",
        app_config=None,
        run_stop_reason=run_stop_reason,
    )

    # A hard stop does not veto completion, but delivery must still succeed.
    assert isinstance(continuation, worker._GoalCompletionCandidate)
    assert await read_thread_goal(checkpointer, thread_id) == continuation.goal


@pytest.mark.asyncio
async def test_goal_worker_stands_down_when_no_progress_repeats(monkeypatch):
    checkpointer = InMemorySaver()
    thread_id = "no-progress-goal-thread"
    messages = [HumanMessage(content="Please finish this task."), AIMessage(content="I made a start, but I am not done.")]
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests", messages=messages)
    previous_goal = await read_thread_goal(checkpointer, thread_id)
    assert previous_goal is not None
    repeated_evaluation = GoalEvaluation(
        satisfied=False,
        blocker="goal_not_met_yet",
        reason="The same work remains.",
        evidence_summary="No new verification evidence.",
    )
    # Seed the prior evaluation with the SAME visible assistant evidence the worker
    # will recompute, so the no-progress breaker recognises the stalled turn even
    # though the evaluator may reword its free-text reason.
    evidence_signature = latest_visible_assistant_signature(messages)
    await write_thread_goal(
        checkpointer,
        thread_id,
        attach_goal_evaluation(previous_goal, repeated_evaluation, run_id="previous-run", no_progress_count=1, evidence_signature=evidence_signature),
    )
    bridge = _CollectingBridge()

    async def fake_evaluate_goal_completion(_goal, _messages, **_kwargs):
        return repeated_evaluation

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-4",
        model_name="test-model",
        app_config=None,
    )

    assert continuation is None
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal is not None
    assert latest_goal["no_progress_count"] == 2
    assert latest_goal["last_evaluation"]["stand_down_reason"] == "no_progress_detected"


@pytest.mark.asyncio
async def test_goal_worker_does_not_resurrect_goal_cleared_during_evaluation(monkeypatch):
    checkpointer = InMemorySaver()
    thread_id = "clear-during-eval-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")
    bridge = _CollectingBridge()

    async def fake_evaluate_goal_completion(_goal, _messages, **_kwargs):
        await write_thread_goal(checkpointer, thread_id, None, as_node="test")
        return GoalEvaluation(
            satisfied=False,
            blocker="goal_not_met_yet",
            reason="More work remains.",
            evidence_summary="Work remains.",
        )

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-5",
        model_name="test-model",
        app_config=None,
    )

    assert continuation is None
    assert await read_thread_goal(checkpointer, thread_id) is None


@pytest.mark.asyncio
async def test_goal_worker_does_not_resurrect_goal_cleared_during_persist():
    checkpointer = InMemorySaver()
    thread_id = "clear-during-persist-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")
    existing_goal = await read_thread_goal(checkpointer, thread_id)
    assert existing_goal is not None
    wrapped_checkpointer = _ClearBeforeSecondGoalReadCheckpointer(checkpointer, thread_id)
    bridge = _CollectingBridge()

    result = await worker._persist_goal_evaluation(
        bridge=bridge,
        checkpointer=wrapped_checkpointer,
        thread_id=thread_id,
        run_id="run-clear-during-persist",
        goal=existing_goal,
        evaluation=GoalEvaluation(
            satisfied=False,
            blocker="goal_not_met_yet",
            reason="More work remains.",
            evidence_summary="Work remains.",
        ),
        no_progress_count=0,
    )

    assert result is None
    assert wrapped_checkpointer.cleared is True
    assert await read_thread_goal(checkpointer, thread_id) is None


@pytest.mark.asyncio
async def test_goal_worker_stops_when_abort_is_requested_during_evaluation(monkeypatch):
    checkpointer = InMemorySaver()
    thread_id = "abort-during-eval-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")
    bridge = _CollectingBridge()
    abort_event = asyncio.Event()

    async def fake_evaluate_goal_completion(_goal, _messages, **_kwargs):
        abort_event.set()
        return GoalEvaluation(
            satisfied=False,
            blocker="goal_not_met_yet",
            reason="More work remains.",
            evidence_summary="Work remains.",
        )

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-abort",
        model_name="test-model",
        app_config=None,
        abort_event=abort_event,
    )

    assert continuation is None
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal is not None
    assert latest_goal["continuation_count"] == 0
    assert "last_evaluation" not in latest_goal


@pytest.mark.asyncio
async def test_goal_worker_stands_down_when_thread_changes_after_evaluation(monkeypatch):
    checkpointer = InMemorySaver()
    thread_id = "user-wins-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")
    bridge = _CollectingBridge()

    async def fake_evaluate_goal_completion(_goal, messages, **_kwargs):
        await _write_messages(
            checkpointer,
            thread_id=thread_id,
            messages=[*messages, HumanMessage(content="Actually, stop and wait.")],
        )
        return GoalEvaluation(
            satisfied=False,
            blocker="goal_not_met_yet",
            reason="More work remains.",
            evidence_summary="Work remains.",
        )

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-6",
        model_name="test-model",
        app_config=None,
    )

    assert continuation is None
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal is not None
    assert latest_goal["continuation_count"] == 0
    assert latest_goal["last_evaluation"]["stand_down_reason"] == "thread_changed_after_evaluation"


@pytest.mark.asyncio
async def test_goal_worker_stands_down_when_thread_changes_before_continuation(monkeypatch):
    """A user message racing in right after the continuation commits must not
    double-bump continuation_count.

    Sibling scenario to ``..._after_evaluation`` above, but the race lands
    later: after the evaluator runs and after _prepare_goal_continuation_input
    commits the real continuation (``_persist(..., continuation_count=next_count)``),
    a racing visible message arrives before the function's trailing re-check.
    That re-check detects the changed thread and stands down via a second
    ``_persist(..., continuation_count=next_count, stand_down_reason=...)``
    call using the *same* next_count as the first, already-successful call.

    Without the fix, that second call re-triggers PR #4088's
    max(continuation_count, current_count + 1) guard against its own sibling
    call's prior write (current_count is already next_count from the first
    call), bumping continuation_count to next_count + 1 a second time --
    consuming 2 units of the continuation budget for a cycle that delivered
    zero actual continuations. The fix must leave it at next_count (1).
    """
    inner = InMemorySaver()
    thread_id = "race-before-continuation-thread"
    await _seed_goal_thread(inner, thread_id=thread_id, goal_text="Finish all tests")
    checkpointer = _RaceAfterFirstContinuationCommitCheckpointer(inner, thread_id)
    bridge = _CollectingBridge()

    async def fake_evaluate_goal_completion(_goal, _messages, **_kwargs):
        return GoalEvaluation(
            satisfied=False,
            blocker="goal_not_met_yet",
            reason="More work remains.",
            evidence_summary="Work remains.",
        )

    monkeypatch.setattr(worker, "evaluate_goal_completion", fake_evaluate_goal_completion)

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-race-before-continuation",
        model_name="test-model",
        app_config=None,
    )

    assert continuation is None
    latest_goal = await read_thread_goal(inner, thread_id)
    assert latest_goal is not None
    # Without the fix this is 2 (double-bumped). It must be 1: one real
    # continuation attempt was committed and then stood down, not two.
    assert latest_goal["continuation_count"] == 1
    assert latest_goal["last_evaluation"]["stand_down_reason"] == "thread_changed_before_continuation"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "messages",
    [
        [HumanMessage(content="Please finish this task.")],
        [
            HumanMessage(content="Please finish this task."),
            AIMessage(content="Part one is ready."),
            HumanMessage(content="Continue", additional_kwargs={"hide_from_ui": True, "deerflow_goal_continuation": True}),
            AIMessage(content="<think>Planning part two</think>"),
        ],
        [
            HumanMessage(content="Please finish this task."),
            AIMessage(content="Part one is ready."),
            HumanMessage(content="Continue", additional_kwargs={"hide_from_ui": True, "deerflow_goal_continuation": True}),
            AIMessage(content="", tool_calls=[{"name": "report_status", "args": {}, "id": "status"}]),
            ToolMessage(content="Part one is ready.", tool_call_id="status", name="report_status"),
        ],
        [HumanMessage(content="Review the chart."), AIMessage(content="Please upload it."), HumanMessage(content=[{"type": "image_url", "image_url": {"url": "https://example.invalid/chart.png"}}])],
    ],
    ids=["first-turn", "thinking-only-continuation", "tool-only-continuation", "image-only-followup"],
)
async def test_goal_worker_stands_down_without_durable_assistant_receipt(messages):
    evaluator = _FailingEvaluatorModel(AssertionError("Unexpected evaluation"))
    checkpointer = InMemorySaver()
    thread_id = "no-receipt-thread"
    await _seed_goal_thread(
        checkpointer,
        thread_id=thread_id,
        goal_text="Finish all tests",
        messages=messages,
    )
    bridge = _CollectingBridge()

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-7",
        model_name="test-model",
        app_config=None,
        evaluator_model_factory=lambda: evaluator,
    )

    assert evaluator.calls == 0
    assert continuation is None
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal is not None
    assert latest_goal["continuation_count"] == 0
    assert latest_goal["last_evaluation"]["blocker"] == "run_failed"
    assert latest_goal["last_evaluation"]["stand_down_reason"] == "no_durable_end_of_turn"


class _FailingEvaluatorModel:
    """Evaluator chat model whose provider call raises, or whose answer is not valid JSON."""

    def __init__(self, outcome: Exception | str, before=None, *, normal_completion=False) -> None:
        self._normal_completion = normal_completion
        self._outcome = outcome
        self._before = before
        self.calls = 0

    async def ainvoke(self, _messages, config=None):
        self.calls += 1
        if self._before is not None:
            await self._before()
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return AIMessage(content=self._outcome, response_metadata={"finish_reason": "stop"} if self._normal_completion else {})


@pytest.mark.asyncio
@pytest.mark.parametrize("after_earlier_evaluation", [False, True])
@pytest.mark.parametrize(
    ("outcome", "error_type"),
    [
        (ConnectionError("Connection error: request-detail-7f3a"), "ConnectionError"),
        ('{"satisfied": false "blocker": "request-detail-7f3a"}', "ValueError"),
    ],
    ids=["provider-error", "malformed-json"],
)
async def test_goal_worker_records_a_failed_evaluator_call(outcome, error_type, after_earlier_evaluation):
    checkpointer = InMemorySaver()
    thread_id = "evaluator-failed-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")
    if after_earlier_evaluation:
        goal = await read_thread_goal(checkpointer, thread_id)
        unmet = GoalEvaluation(satisfied=False, blocker="goal_not_met_yet", reason="More work remains.", evidence_summary="")
        await write_thread_goal(checkpointer, thread_id, attach_goal_evaluation(goal, unmet, run_id="run-earlier", continuation_count=1))
    bridge = _CollectingBridge()

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-8",
        model_name="test-model",
        app_config=None,
        evaluator_model_factory=lambda: _FailingEvaluatorModel(outcome),
    )

    assert continuation is None
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal is not None
    assert latest_goal["continuation_count"] == (1 if after_earlier_evaluation else 0)
    evaluation = latest_goal["last_evaluation"]
    assert evaluation["run_id"] == "run-8"
    assert evaluation["blocker"] == "run_failed"
    assert evaluation["stand_down_reason"] == "evaluator_failed"
    assert evaluation["reason"] == f"The goal evaluator did not return a verdict ({error_type})."
    assert evaluation["evidence_summary"] == ""
    # Only the exception type: neither a provider's error message nor the model's answer
    # is stored or streamed, since they can carry request details.
    assert "request-detail-7f3a" not in repr(latest_goal)
    assert [event for event, _ in bridge.events] == ["values"]
    assert "request-detail-7f3a" not in repr(bridge.events)


@pytest.mark.asyncio
@pytest.mark.parametrize("user_change", ["abort", "clear", "replace", "message"])
async def test_goal_format_retry_does_not_outlive_a_user_change(user_change):
    saver = InMemorySaver()
    thread_id = "format-retry-user-change"
    await _seed_goal_thread(saver, thread_id=thread_id, goal_text="Finish the report")
    abort_event = asyncio.Event()

    async def change():
        if user_change == "abort":
            abort_event.set()
        elif user_change == "clear":
            await write_thread_goal(saver, thread_id, None)
        elif user_change == "replace":
            await write_thread_goal(saver, thread_id, build_goal_state("A different request"))
        else:
            await _write_messages(saver, thread_id=thread_id, messages=[HumanMessage(content="Actually, wait for me.")])

    critic = _FailingEvaluatorModel("{PRIVATE_CRITIC", before=change, normal_completion=True)
    result = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(saver),
        bridge=_CollectingBridge(),
        checkpointer=saver,
        thread_id=thread_id,
        run_id="format-retry",
        model_name=None,
        app_config=None,
        evaluator_model_factory=lambda: critic,
        abort_event=abort_event,
    )
    assert result is None
    assert critic.calls == 1
    current_goal = await read_thread_goal(saver, thread_id)
    if user_change == "clear":
        assert current_goal is None
    else:
        assert current_goal["continuation_count"] == current_goal["no_progress_count"] == 0
        assert "last_evaluation" not in current_goal


@pytest.mark.asyncio
async def test_goal_worker_does_not_record_a_failed_evaluator_call_after_abort():
    checkpointer = InMemorySaver()
    thread_id = "evaluator-failed-abort-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")
    abort_event = asyncio.Event()

    async def abort():
        abort_event.set()

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=_CollectingBridge(),
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-abort-failed",
        model_name="test-model",
        app_config=None,
        evaluator_model_factory=lambda: _FailingEvaluatorModel(ConnectionError("Connection error."), before=abort),
        abort_event=abort_event,
    )

    assert continuation is None
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal is not None
    assert "last_evaluation" not in latest_goal


@pytest.mark.asyncio
async def test_goal_worker_does_not_resurrect_a_goal_cleared_during_a_failed_evaluator_call():
    checkpointer = InMemorySaver()
    thread_id = "evaluator-failed-clear-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")

    async def clear_goal():
        await write_thread_goal(checkpointer, thread_id, None, as_node="test")

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=_CollectingBridge(),
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-clear-failed",
        model_name="test-model",
        app_config=None,
        evaluator_model_factory=lambda: _FailingEvaluatorModel(ConnectionError("Connection error."), before=clear_goal),
    )

    assert continuation is None
    assert await read_thread_goal(checkpointer, thread_id) is None


@pytest.mark.asyncio
async def test_goal_worker_records_nothing_when_the_conversation_cannot_be_read(monkeypatch):
    checkpointer = InMemorySaver()
    thread_id = "prepare-failed-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Finish all tests")
    model = _FailingEvaluatorModel("unused")

    async def unreadable_messages(_accessor, _thread_id):
        raise RuntimeError("checkpoint store unavailable")

    monkeypatch.setattr(worker, "_materialized_checkpoint_messages", unreadable_messages)

    continuation = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(checkpointer),
        bridge=_CollectingBridge(),
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-unreadable",
        model_name="test-model",
        app_config=None,
        evaluator_model_factory=lambda: model,
    )

    # A failure before the evaluator is asked is not an evaluator failure: nothing is recorded.
    assert continuation is None
    latest_goal = await read_thread_goal(checkpointer, thread_id)
    assert latest_goal is not None
    assert "last_evaluation" not in latest_goal
    assert model.calls == 0


def test_stand_down_reason_uses_documented_default_caps_when_missing():
    """_stand_down_reason must fall back to the same default caps as
    should_continue_goal (8 / 2). A bare goal dict missing the cap fields must
    not be reported as 'max reached' / 'no progress' when it has not actually
    exhausted the documented defaults.
    """
    bare_goal = {"objective": "x", "status": "active", "continuation_count": 0}
    unmet = GoalEvaluation(satisfied=False, blocker="goal_not_met_yet", reason="", evidence_summary="")

    assert worker._stand_down_reason(bare_goal, unmet, no_progress_count=0) is None
    # And the two gate functions agree on the same bare goal.
    from deerflow.runtime.goal import should_continue_goal

    assert should_continue_goal(bare_goal, unmet, no_progress_count=0) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["transport", "stream-rejected", "step-cap"])
async def test_run_agent_errors_when_committed_goal_values_cannot_be_published(monkeypatch, scenario):
    from langgraph.graph import END, START, StateGraph
    from redis.exceptions import ConnectionError as RedisConnectionError

    from deerflow.agents.thread_state import get_thread_state_schema
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.store.memory import MemoryRunStore
    from deerflow.runtime.stream_bridge import MemoryStreamBridge

    saver = InMemorySaver()
    thread_id = "goal-values-publication-error"
    model_invocations = []
    failure_message = "Could not publish the committed goal snapshot"
    failure_type = RuntimeError if scenario == "stream-rejected" else RedisConnectionError
    capped = scenario == "step-cap"

    async def model_turn(state):
        model_invocations.append(len(state["messages"]))
        return {"messages": [AIMessage(content="I made progress but still have more work.")]}

    builder = StateGraph(get_thread_state_schema("full"))
    builder.add_node("agent", model_turn)
    builder.add_edge(START, "agent")
    builder.add_edge("agent", "agent" if capped else END)
    graph = builder.compile(checkpointer=saver)

    class FailingGoalValuesBridge(MemoryStreamBridge):
        failed_snapshots = 0

        async def publish(self, run_id, event, data):
            goal = data.get("goal") if event == "values" and isinstance(data, dict) else None
            verdict = goal.get("last_evaluation") if isinstance(goal, dict) else None
            if verdict is not None:
                self.failed_snapshots += 1
                raise failure_type(failure_message)
            await super().publish(run_id, event, data)

    async def fixed_evaluator(*args, **kwargs):
        return GoalEvaluation(satisfied=False, blocker="goal_not_met_yet", reason="More work remains.", evidence_summary="One step done.")

    monkeypatch.setattr(worker, "create_goal_evaluator_model", lambda **kwargs: object())
    monkeypatch.setattr(worker, "evaluate_goal_completion", fixed_evaluator)
    manager = RunManager(store=MemoryRunStore())
    bridge = FailingGoalValuesBridge()
    record = await manager.create(thread_id)
    try:
        await worker.run_agent(
            bridge,
            manager,
            record,
            ctx=worker.RunContext(checkpointer=saver),
            agent_factory=lambda **kwargs: graph,
            graph_input={"messages": [HumanMessage(content="Finish the task")], "goal": build_goal_state("Finish the task")},
            config={"configurable": {"thread_id": thread_id}, "recursion_limit": 2},
        )
        assert bridge.failed_snapshots == 1
        assert record.status is RunStatus.error
        goal = await read_thread_goal(saver, thread_id)
        assert goal is not None and goal["status"] == "active"
        if capped:
            assert record.stop_reason == "recursion_capped"
            assert "step limit" in record.error
            assert goal["continuation_count"] == 0
        else:
            assert len(model_invocations) == 1
            assert record.error == failure_message
            assert goal["continuation_count"] == 1
            events = [event async for event in bridge.subscribe(record.run_id)]
            [failure] = [event.data for event in events if event.event == "error"]
            assert failure["name"] == failure_type.__name__
    finally:
        await manager.shutdown()
        await bridge.close()


@pytest.mark.asyncio
async def test_run_agent_does_not_stream_continuation_after_abort(monkeypatch):
    class FakeAgent:
        def __init__(self) -> None:
            self.inputs = []
            self.metadata = {}
            self.checkpointer = None
            self.store = None
            self.interrupt_before_nodes = []
            self.interrupt_after_nodes = []

        def astream(self, input_payload, **_kwargs):
            self.inputs.append(input_payload)

            async def _gen():
                yield {"messages": []}

            return _gen()

    class FakeRunManager:
        async def try_start(self, _run_id):
            record.status = RunStatus.running
            return RunStartOutcome.started

        async def set_status(self, _run_id, status, **_kwargs):
            record.status = status

        async def set_status_if_not_cancelled(self, _run_id, status, **kwargs):
            await self.set_status(_run_id, status, **kwargs)
            return None

        async def update_model_name(self, *_args, **_kwargs):
            return None

        async def update_run_completion(self, *_args, **_kwargs):
            return None

        async def wait_for_prior_finalizing(self, *_args, **_kwargs):
            return None

        async def set_finalizing(self, _run_id, finalizing):
            record.finalizing = finalizing

        async def cleanup(self, *_args, **_kwargs):
            return None

    class FakeBridge:
        async def publish(self, *_args, **_kwargs):
            return None

        async def publish_end(self, *_args, **_kwargs):
            return None

        async def cleanup(self, *_args, **_kwargs):
            return None

    async def fake_prepare(**kwargs):
        kwargs["abort_event"].set()
        return {"messages": [HumanMessage(content="continue", additional_kwargs={"hide_from_ui": True})]}

    monkeypatch.setattr(worker, "_prepare_goal_continuation_input", fake_prepare)

    fake_agent = FakeAgent()
    record = RunRecord(
        run_id="run-abort-loop",
        thread_id="thread-abort-loop",
        assistant_id="lead-agent",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
        model_name="test-model",
    )
    record.abort_event = asyncio.Event()

    await worker.run_agent(
        FakeBridge(),
        FakeRunManager(),
        record,
        ctx=worker.RunContext(checkpointer=None),
        agent_factory=lambda config: fake_agent,
        graph_input={"messages": [HumanMessage(content="start")]},
        config={"configurable": {"thread_id": "thread-abort-loop"}},
    )

    assert len(fake_agent.inputs) == 1
    assert fake_agent.inputs[0] == {"messages": [HumanMessage(content="start")]}
    assert record.status == RunStatus.interrupted


@pytest.mark.asyncio
async def test_run_agent_passes_the_run_stop_reason_to_the_goal_loop(monkeypatch):
    class FakeAgent:
        def __init__(self) -> None:
            self.inputs = []
            self.metadata = {}
            self.checkpointer = None
            self.store = None
            self.interrupt_before_nodes = []
            self.interrupt_after_nodes = []

        def astream(self, input_payload, **kwargs):
            self.inputs.append(input_payload)
            # TokenBudgetMiddleware stamps the cap into the run's runtime context.
            kwargs["config"]["configurable"]["__pregel_runtime"].context["stop_reason"] = "token_capped"

            async def _gen():
                yield {"messages": []}

            return _gen()

    class FakeRunManager:
        async def try_start(self, _run_id):
            record.status = RunStatus.running
            return RunStartOutcome.started

        async def set_status(self, _run_id, status, **_kwargs):
            record.status = status

        async def set_status_if_not_cancelled(self, _run_id, status, **kwargs):
            await self.set_status(_run_id, status, **kwargs)
            return None

        async def update_model_name(self, *_args, **_kwargs):
            return None

        async def update_run_completion(self, *_args, **_kwargs):
            return None

        async def wait_for_prior_finalizing(self, *_args, **_kwargs):
            return None

        async def set_finalizing(self, _run_id, finalizing):
            record.finalizing = finalizing

        async def cleanup(self, *_args, **_kwargs):
            return None

    class FakeBridge:
        async def publish(self, *_args, **_kwargs):
            return None

        async def publish_end(self, *_args, **_kwargs):
            return None

        async def cleanup(self, *_args, **_kwargs):
            return None

    stop_reasons = []

    async def fake_prepare(**kwargs):
        stop_reasons.append(kwargs.get("run_stop_reason"))
        return None

    monkeypatch.setattr(worker, "_prepare_goal_continuation_input", fake_prepare)

    fake_agent = FakeAgent()
    record = RunRecord(
        run_id="run-token-capped",
        thread_id="thread-token-capped",
        assistant_id="lead-agent",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
        model_name="test-model",
    )
    record.abort_event = asyncio.Event()

    await worker.run_agent(
        FakeBridge(),
        FakeRunManager(),
        record,
        ctx=worker.RunContext(checkpointer=None),
        agent_factory=lambda config: fake_agent,
        graph_input={"messages": [HumanMessage(content="start")]},
        config={"configurable": {"thread_id": "thread-token-capped"}},
    )

    assert stop_reasons == ["token_capped"]
    assert len(fake_agent.inputs) == 1


@pytest.mark.asyncio
async def test_run_agent_reuses_goal_evaluator_model_for_goal_loop(monkeypatch):
    class FakeAgent:
        def __init__(self) -> None:
            self.inputs = []
            self.metadata = {}
            self.checkpointer = None
            self.store = None
            self.interrupt_before_nodes = []
            self.interrupt_after_nodes = []

        def astream(self, input_payload, **_kwargs):
            self.inputs.append(input_payload)

            async def _gen():
                yield {"messages": []}

            return _gen()

    class FakeRunManager:
        async def try_start(self, _run_id):
            record.status = RunStatus.running
            return RunStartOutcome.started

        async def set_status(self, _run_id, status, **_kwargs):
            record.status = status

        async def set_status_if_not_cancelled(self, _run_id, status, **kwargs):
            await self.set_status(_run_id, status, **kwargs)
            return None

        async def update_model_name(self, *_args, **_kwargs):
            return None

        async def update_run_completion(self, *_args, **_kwargs):
            return None

        async def wait_for_prior_finalizing(self, *_args, **_kwargs):
            return None

        async def set_finalizing(self, _run_id, finalizing):
            record.finalizing = finalizing

        async def cleanup(self, *_args, **_kwargs):
            return None

    class FakeBridge:
        async def publish(self, *_args, **_kwargs):
            return None

        async def publish_end(self, *_args, **_kwargs):
            return None

        async def cleanup(self, *_args, **_kwargs):
            return None

    evaluator_model = object()
    create_calls = []

    def fake_create_goal_evaluator_model(**kwargs):
        create_calls.append(kwargs)
        return evaluator_model

    prepare_models = []

    async def fake_prepare(**kwargs):
        prepare_models.append(kwargs["evaluator_model_factory"]())
        if len(prepare_models) == 1:
            return {"messages": [HumanMessage(content="continue", additional_kwargs={"hide_from_ui": True})]}
        return None

    monkeypatch.setattr(worker, "create_goal_evaluator_model", fake_create_goal_evaluator_model)
    monkeypatch.setattr(worker, "_prepare_goal_continuation_input", fake_prepare)

    fake_agent = FakeAgent()
    record = RunRecord(
        run_id="run-model-cache",
        thread_id="thread-model-cache",
        assistant_id="lead-agent",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
        model_name="test-model",
    )
    record.abort_event = asyncio.Event()

    await worker.run_agent(
        FakeBridge(),
        FakeRunManager(),
        record,
        ctx=worker.RunContext(checkpointer=None, app_config=object()),
        agent_factory=lambda config: fake_agent,
        graph_input={"messages": [HumanMessage(content="start")]},
        config={"configurable": {"thread_id": "thread-model-cache"}},
    )

    assert len(fake_agent.inputs) == 2
    assert prepare_models == [evaluator_model, evaluator_model]
    assert len(create_calls) == 1
    assert create_calls[0]["model_name"] == "test-model"
    assert record.status == RunStatus.success


@pytest.mark.asyncio
async def test_persist_goal_evaluation_does_not_regress_continuation_count_on_race():
    """A racing continuation must not overwrite a higher count with a lower one.

    Scenario: two goal continuations run concurrently.  Continuation A reads
    continuation_count=1, computes next=2.  Continuation B reads the same
    count=1, computes next=2, but acquires the lock first and writes count=2.
    When A acquires the lock, the current_goal already has count=2.  Without
    the defensive guard, A would write count=2 again (stale computation),
    effectively losing one continuation event.  The guard must compute
    ``max(stale_next, current_count + 1)`` so A writes count=3.
    """
    checkpointer = InMemorySaver()
    thread_id = "race-count-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="Race test")
    # Simulate a racing continuation: bump the persisted continuation_count to 2
    # before calling _persist_goal_evaluation with a next_count computed from
    # stale state (count=1 → next=2).
    existing_goal = await read_thread_goal(checkpointer, thread_id)
    assert existing_goal is not None
    bumped_goal = attach_goal_evaluation(
        existing_goal,
        GoalEvaluation(satisfied=False, blocker="goal_not_met_yet", reason="racing", evidence_summary=""),
        run_id="racing-run",
        continuation_count=2,  # racing continuation already bumped to 2
    )
    await write_thread_goal(checkpointer, thread_id, bumped_goal)

    # Now call _persist_goal_evaluation with continuation_count=2 computed from
    # stale state (old count was 1).  The guard should detect current_count=2
    # and write max(2, 2+1) = 3.
    bridge = _CollectingBridge()
    result = await worker._persist_goal_evaluation(
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-late",
        goal=existing_goal,  # stale goal with continuation_count=1
        evaluation=GoalEvaluation(
            satisfied=False,
            blocker="goal_not_met_yet",
            reason="More work remains.",
            evidence_summary="Work remains.",
        ),
        no_progress_count=1,
        continuation_count=2,  # computed from stale state: stale_count(1) + 1
    )

    assert result is not None
    # Without the guard this would be 2 (stale computation wins).  With the
    # guard it must be 3 (current_count + 1 taken inside the lock).
    assert result["continuation_count"] == 3


@pytest.mark.asyncio
async def test_persist_goal_evaluation_no_race_uses_caller_count():
    """When no racing continuation exists, the caller's continuation_count is used."""
    checkpointer = InMemorySaver()
    thread_id = "no-race-thread"
    await _seed_goal_thread(checkpointer, thread_id=thread_id, goal_text="No race test")
    existing_goal = await read_thread_goal(checkpointer, thread_id)
    assert existing_goal is not None

    bridge = _CollectingBridge()
    result = await worker._persist_goal_evaluation(
        bridge=bridge,
        checkpointer=checkpointer,
        thread_id=thread_id,
        run_id="run-normal",
        goal=existing_goal,
        evaluation=GoalEvaluation(
            satisfied=False,
            blocker="goal_not_met_yet",
            reason="More work.",
            evidence_summary="Work.",
        ),
        no_progress_count=1,
        continuation_count=1,  # 0 + 1 = 1
    )

    assert result is not None
    assert result["continuation_count"] == 1


@pytest.mark.asyncio
async def test_run_agent_strips_branch_checkpoint_for_goal_continuation(monkeypatch):
    class FakeAgent:
        def __init__(self) -> None:
            self.calls = []
            self.metadata = {}
            self.checkpointer = None
            self.store = None
            self.interrupt_before_nodes = []
            self.interrupt_after_nodes = []

        def astream(self, input_payload, **kwargs):
            configurable = dict(kwargs["config"].get("configurable", {}))
            self.calls.append((input_payload, configurable))

            async def _gen():
                yield {"messages": []}

            return _gen()

    class FakeRunManager:
        async def try_start(self, _run_id):
            record.status = RunStatus.running
            return RunStartOutcome.started

        async def set_status(self, _run_id, status, **_kwargs):
            record.status = status

        async def set_status_if_not_cancelled(self, _run_id, status, **kwargs):
            await self.set_status(_run_id, status, **kwargs)
            return None

        async def update_model_name(self, *_args, **_kwargs):
            return None

        async def update_run_completion(self, *_args, **_kwargs):
            return None

        async def wait_for_prior_finalizing(self, *_args, **_kwargs):
            return None

        async def set_finalizing(self, _run_id, finalizing):
            record.finalizing = finalizing

        async def cleanup(self, *_args, **_kwargs):
            return None

    class FakeBridge:
        async def publish(self, *_args, **_kwargs):
            return None

        async def publish_end(self, *_args, **_kwargs):
            return None

        async def cleanup(self, *_args, **_kwargs):
            return None

    async def fake_prepare(**_kwargs):
        if len(fake_agent.calls) == 1:
            return {"messages": [HumanMessage(content="continue", additional_kwargs={"hide_from_ui": True})]}
        return None

    monkeypatch.setattr(worker, "_prepare_goal_continuation_input", fake_prepare)

    fake_agent = FakeAgent()
    record = RunRecord(
        run_id="run-branch-continuation",
        thread_id="thread-branch-continuation",
        assistant_id="lead-agent",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
        model_name="test-model",
    )
    record.abort_event = asyncio.Event()

    await worker.run_agent(
        FakeBridge(),
        FakeRunManager(),
        record,
        ctx=worker.RunContext(checkpointer=None),
        agent_factory=lambda config: fake_agent,
        graph_input={"messages": [HumanMessage(content="start")]},
        config={
            "configurable": {
                "thread_id": "thread-branch-continuation",
                "checkpoint_ns": "branch",
                "checkpoint_id": "old-checkpoint",
                "checkpoint_map": {"": "old-checkpoint"},
            }
        },
    )

    assert len(fake_agent.calls) == 2
    first_config = fake_agent.calls[0][1]
    second_config = fake_agent.calls[1][1]
    assert first_config["checkpoint_ns"] == "branch"
    assert first_config["checkpoint_id"] == "old-checkpoint"
    assert first_config["checkpoint_map"] == {"": "old-checkpoint"}
    assert second_config["checkpoint_ns"] == ""
    assert "checkpoint_id" not in second_config
    assert "checkpoint_map" not in second_config
    assert second_config["thread_id"] == "thread-branch-continuation"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["full", "delta"])
async def test_rollback_restores_the_met_goal_record_a_cancelled_run_dropped(mode):
    """A rolled-back run whose input replaced the goal must not lose the earlier record."""
    from langgraph.graph import END, START, StateGraph

    from deerflow.agents.thread_state import get_thread_state_schema
    from deerflow.runtime.goal import build_goal_outcome

    checkpointer = InMemorySaver()
    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("agent", lambda state: {"messages": [AIMessage(content="Working on it.")]})
    builder.add_edge(START, "agent")
    builder.add_edge("agent", END)
    graph = builder.compile(checkpointer=checkpointer)
    accessor = CheckpointStateAccessor.bind(graph, checkpointer, mode=mode)
    thread_id = "rollback-outcome-thread"
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    record = build_goal_outcome(build_goal_state("Ship it"), GoalEvaluation(satisfied=True, blocker="none", reason="Shipped."), reply_message_id=None)

    await graph.ainvoke({"messages": [HumanMessage(content="Ship it")]}, config)
    await write_thread_goal(checkpointer, thread_id, None, outcome=record)
    rollback_point = await worker._capture_rollback_point(accessor, checkpointer, config)
    await graph.ainvoke({"messages": [HumanMessage(content="Next")], "goal": build_goal_state("Next goal"), "goal_outcome": None}, config)
    assert (await accessor.aget(config)).values["goal_outcome"] is None

    restored = await worker._rollback_to_pre_run_checkpoint(accessor=accessor, checkpointer=checkpointer, thread_id=thread_id, run_id="run-1", rollback_point=rollback_point, snapshot_capture_failed=False)

    values = (await accessor.aget(config)).values
    assert restored is True
    assert values["goal_outcome"] == record
    assert values.get("goal") is None


@pytest.mark.asyncio
async def test_participation_callback_fires_before_the_goal_verdict_is_persisted(monkeypatch):
    """Delivery enforcement must not depend on the verdict write succeeding."""
    saver = InMemorySaver()
    thread_id = "participation-before-verdict"
    await _seed_goal_thread(saver, thread_id=thread_id, goal_text="Finish the controlled task")
    participated: list[dict] = []

    async def failing_persist(*_args, **_kwargs):
        raise RuntimeError("checkpoint write failed")

    monkeypatch.setattr(worker, "_persist_goal_evaluation", failing_persist)

    with pytest.raises(RuntimeError, match="checkpoint write failed"):
        await worker._prepare_goal_continuation_input(
            accessor=_full_accessor(saver),
            bridge=_CollectingBridge(),
            checkpointer=saver,
            thread_id=thread_id,
            run_id="run-1",
            model_name=None,
            app_config=None,
            participation_callback=participated.append,
        )

    assert participated and participated[0]["status"] == "active"


@pytest.mark.asyncio
async def test_participation_callback_skips_a_run_without_a_goal():
    saver = InMemorySaver()
    thread_id = "participation-no-goal"
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = {"messages": [HumanMessage(content="hello")]}
    checkpoint["channel_versions"] = {"messages": 1}
    saver.put(
        {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        checkpoint,
        {"step": 1},
        {"messages": 1},
    )
    participated: list[dict] = []

    result = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(saver),
        bridge=_CollectingBridge(),
        checkpointer=saver,
        thread_id=thread_id,
        run_id="run-1",
        model_name=None,
        app_config=None,
        participation_callback=participated.append,
    )

    assert result is None
    assert participated == []


@pytest.mark.asyncio
async def test_participation_callback_fires_when_the_goal_read_fails(monkeypatch):
    """An unreadable goal is unknown, not absent: delivery stays required."""
    saver = InMemorySaver()
    thread_id = "participation-goal-read-fails"
    await _seed_goal_thread(saver, thread_id=thread_id, goal_text="Finish the controlled task")
    participated: list = []

    async def failing_read(*_args, **_kwargs):
        raise RuntimeError("checkpoint read failed")

    monkeypatch.setattr(worker, "read_thread_goal", failing_read)

    result = await worker._prepare_goal_continuation_input(
        accessor=_full_accessor(saver),
        bridge=_CollectingBridge(),
        checkpointer=saver,
        thread_id=thread_id,
        run_id="run-1",
        model_name=None,
        app_config=None,
        participation_callback=participated.append,
    )

    assert result is None
    assert participated == [None]
