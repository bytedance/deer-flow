from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Annotated, TypedDict

import pytest
from langchain_core.messages import HumanMessage
from langgraph._internal._constants import ERROR, INTERRUPT, NO_WRITES, NULL_TASK_ID, RESUME, TASKS
from langgraph.checkpoint.base import CheckpointTuple, empty_checkpoint
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.constants import START
from langgraph.graph import StateGraph
from langgraph.types import Command, Interrupt, Send, interrupt
from pydantic import BaseModel

from deerflow.runtime.checkpoint_state import CheckpointStateAccessor, CheckpointStateUnavailable, build_state_mutation_graph

_HEAD_ID = "00000000000000000000000000000001"
_REPLACEMENT_ID = "00000000000000000000000000000002"


def _tuple(
    *,
    metadata=None,
    versions=None,
    pending_writes=None,
    parent_config=None,
    messages=None,
) -> CheckpointTuple:
    checkpoint = empty_checkpoint()
    checkpoint["id"] = _HEAD_ID
    checkpoint["channel_values"] = {"messages": list(messages or [])}
    checkpoint["channel_versions"] = dict(versions if versions is not None else {"messages": 1})
    return CheckpointTuple(
        config={"configurable": {"thread_id": "thread", "checkpoint_ns": "", "checkpoint_id": _HEAD_ID}},
        checkpoint=checkpoint,
        metadata=metadata if metadata is not None else {"source": "input", "step": 0},
        parent_config=parent_config,
        pending_writes=pending_writes,
    )


class _Saver:
    def __init__(self, head, parent=None, *, parent_error=None):
        self.head = head
        self.parent = parent
        self.parent_error = parent_error
        self.configs = []

    async def aget_tuple(self, config):
        self.configs.append(config)
        if config.get("configurable", {}).get("checkpoint_id") == "parent":
            if self.parent_error is not None:
                raise self.parent_error
            return self.parent
        return self.head


class _Graph:
    def __init__(self):
        self.checkpointer = None
        self.store = None
        self.calls = []
        self.tasks = ()

    async def _aprepare_state_snapshot(self, config, saved, *, saver, recurse=False, live=False):
        self.calls.append((config, saved, saver, recurse, live))
        return SimpleNamespace(
            values=copy.deepcopy(saved.checkpoint["channel_values"]),
            config=saved.config,
            metadata=saved.metadata,
            parent_config=saved.parent_config,
            created_at=saved.checkpoint["ts"],
            tasks=self.tasks,
            interrupts=(),
        )

    async def aget_state(self, config):
        raise AssertionError("forbidden second/high-level state read")


@pytest.mark.anyio
@pytest.mark.parametrize("historical", [False, True])
async def test_pending_read_uses_pinned_materializer_once_and_copies_saver_state(historical):
    original = _tuple(pending_writes=[("task", NO_WRITES, None)])
    saver = _Saver(original)
    graph = _Graph()
    accessor = CheckpointStateAccessor.bind(graph, saver)
    config = {"configurable": {"thread_id": "thread", **({"checkpoint_id": _HEAD_ID} if historical else {})}}

    result = await accessor.aget_with_pending_writes(config)

    assert len(saver.configs) == 1
    assert len(graph.calls) == 1
    prepared, saved, bound_saver, recurse, live = graph.calls[0]
    assert prepared is not config
    assert prepared["configurable"]["__deerflow_checkpoint_channel_mode"] == "full"
    assert saved is not original
    assert saved.checkpoint is not original.checkpoint
    assert saved.metadata is not original.metadata
    assert saved.pending_writes is not original.pending_writes
    assert saved.pending_writes[0][2] is original.pending_writes[0][2]
    assert bound_saver is saver
    assert recurse is False
    assert live is not historical
    assert result.materialized is True
    assert result.tasks_known is True
    assert result.head_classification == "normal"
    assert result.checkpoint_id == _HEAD_ID
    assert result.pending_writes_known is True


@pytest.mark.anyio
async def test_empty_head_has_unique_empty_classification_without_materializing():
    graph = _Graph()
    saver = _Saver(None)
    result = await CheckpointStateAccessor.bind(graph, saver).aget_with_pending_writes({"configurable": {"thread_id": "missing"}})
    assert result.snapshot is None
    assert result.head_classification == "empty"
    assert result.pending_writes_known and result.tasks_known
    assert graph.calls == []
    assert len(saver.configs) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("pinned", [False, True])
async def test_first_read_none_only_fails_closed_for_pinned_delta(mode, pinned):
    graph = _Graph()
    saver = _Saver(None)
    config = {"configurable": {"thread_id": "thread", **({"checkpoint_id": _HEAD_ID} if pinned else {})}}
    accessor = CheckpointStateAccessor.bind(graph, saver, mode=mode)

    if mode == "delta" and pinned:
        with pytest.raises(CheckpointStateUnavailable, match="pinned checkpoint target is unavailable"):
            await accessor.aget_with_pending_writes(config)
    else:
        result = await accessor.aget_with_pending_writes(config)
        assert result.snapshot is None
        assert result.head_classification == "empty"
        assert result.pending_writes_known and result.tasks_known
    assert graph.calls == []
    assert len(saver.configs) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["input", "loop", "step", "fork"])
async def test_normal_sources_never_read_parent(source):
    head = _tuple(metadata={"source": source, "step": 2}, parent_config={"configurable": {"thread_id": "thread", "checkpoint_ns": "", "checkpoint_id": "parent"}})
    saver = _Saver(head, _tuple())
    result = await CheckpointStateAccessor.bind(_Graph(), saver).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})
    assert result.head_classification == "normal"
    assert result.materialized is True
    assert result.tasks_known is True
    assert result.pending_writes_known is True
    assert len(saver.configs) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "metadata,parent,expected,parent_error,expected_reads",
    [
        ({"source": "update", "writes": {"runtime_run_duration": {}}}, None, "duration_only", None, 1),
        ({"source": "update", "writes": {"goal": {}}}, None, "unresolved", None, 1),
        ({"source": "update", "run_durations": {"run": 1}}, _tuple(versions={"messages": 1}), "duration_only", None, 2),
        ({"source": "update", "run_message_ids": {"m": "run"}}, _tuple(versions={"messages": 2}), "unresolved", None, 2),
        ({"source": "update", "run_durations": {}}, None, "unresolved", None, 2),
        ({"source": "update", "run_durations": {}}, None, "unresolved", RuntimeError("parent unavailable"), 2),
        ({"source": "update", "run_durations": {}}, SimpleNamespace(checkpoint={}), "unresolved", None, 2),
        ({"source": "update"}, None, "unresolved", None, 1),
        ({"source": "update", "writes": None, "run_durations": {}}, None, "unresolved", None, 1),
        ({"source": "unknown"}, None, "unresolved", None, 1),
    ],
)
async def test_update_head_classification_bounds_parent_reads(metadata, parent, expected, parent_error, expected_reads):
    parent_config = {"configurable": {"thread_id": "thread", "checkpoint_ns": "", "checkpoint_id": "parent"}}
    head = _tuple(metadata=metadata, versions={"messages": 1}, parent_config=parent_config)
    saver = _Saver(head, parent, parent_error=parent_error)
    result = await CheckpointStateAccessor.bind(_Graph(), saver).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})
    assert result.head_classification == expected
    assert len(saver.configs) == expected_reads


@pytest.mark.anyio
@pytest.mark.parametrize("parent_id", [None, _HEAD_ID])
async def test_postgres_duration_classification_requires_distinct_parent_identity(parent_id):
    parent_config = {"configurable": {"thread_id": "thread", "checkpoint_ns": ""}}
    if parent_id is not None:
        parent_config["configurable"]["checkpoint_id"] = parent_id
    head = _tuple(metadata={"source": "update", "run_durations": {"run": 1}}, versions={"messages": 1}, parent_config=parent_config)
    saver = _Saver(head, _tuple(versions={"messages": 1}))

    result = await CheckpointStateAccessor.bind(_Graph(), saver).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert result.head_classification == "unresolved"
    assert len(saver.configs) == 1


@pytest.mark.anyio
async def test_full_fallback_preserves_raw_values_but_delta_fails_closed():
    messages = [HumanMessage(content="visible")]
    head = _tuple(messages=messages)
    graph = SimpleNamespace(checkpointer=None, store=None)
    result = await CheckpointStateAccessor.bind(graph, _Saver(head), mode="full").aget_with_pending_writes({"configurable": {"thread_id": "thread"}})
    assert result.materialized is False
    assert result.tasks_known is False
    assert result.snapshot.values["messages"] == messages
    assert result.snapshot.tasks == ()

    with pytest.raises(CheckpointStateUnavailable):
        await CheckpointStateAccessor.bind(SimpleNamespace(checkpointer=None, store=None), _Saver(head), mode="delta").aget_with_pending_writes({"configurable": {"thread_id": "thread"}})


@pytest.mark.anyio
async def test_full_high_level_fallback_preserves_live_selected_checkpoint():
    messages = [HumanMessage(content="visible")]
    saver = InMemorySaver()
    state_graph = build_state_mutation_graph("seed", "full")
    state_graph.checkpointer = saver
    config = {"configurable": {"thread_id": "thread"}}
    await state_graph.aupdate_state(config, {"messages": messages}, as_node="seed")
    head = await saver.aget_tuple(config)

    class HighLevelOnlyGraph:
        def __init__(self):
            self.checkpointer = None
            self.store = None
            self.configs = []

        async def aget_state(self, config):
            self.configs.append(config)
            state_graph.checkpointer = self.checkpointer
            state_graph.store = self.store
            return await state_graph.aget_state(config)

    graph = HighLevelOnlyGraph()
    result = await CheckpointStateAccessor.bind(graph, saver, mode="full").aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert len(graph.configs) == 1
    assert "checkpoint_id" not in graph.configs[0]["configurable"]
    assert graph.configs[0]["configurable"]["__deerflow_checkpoint_channel_mode"] == "full"
    assert result.materialized is True
    assert result.tasks_known is True
    assert result.snapshot.values["messages"] == messages
    assert result.snapshot.config["configurable"]["checkpoint_id"] == head.config["configurable"]["checkpoint_id"]


@pytest.mark.anyio
async def test_real_langgraph_migration_cannot_mutate_saver_tuple():
    checkpoint = empty_checkpoint()
    checkpoint["v"] = 3
    checkpoint["id"] = "00000000000000000000000000000001"
    checkpoint["channel_versions"] = {"messages": 1}
    checkpoint["pending_sends"] = [Send("seed", {})]
    original = CheckpointTuple(
        config={"configurable": {"thread_id": "thread", "checkpoint_ns": "", "checkpoint_id": "00000000000000000000000000000001"}},
        checkpoint=checkpoint,
        metadata={"source": "input", "step": -1},
    )
    saver = _Saver(original)
    graph = build_state_mutation_graph("seed", "full")
    result = await CheckpointStateAccessor.bind(graph, saver).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})
    assert "pending_sends" in original.checkpoint
    assert TASKS not in original.checkpoint["channel_values"]
    assert result.snapshot is not None


class _State(TypedDict):
    value: int


class _Count(BaseModel):
    value: int = 0


def _add_counts(left, right):
    return _Count(value=left.value + right.value)


def _graph(saver):
    def noop(state):
        return {}

    builder = StateGraph(_State)
    builder.add_node("noop", noop)
    builder.set_entry_point("noop")
    builder.set_finish_point("noop")
    return builder.compile(checkpointer=saver)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["full", "delta"])
async def test_real_saver_writes_cover_control_output_and_interrupt_sequences(mode):
    saver = InMemorySaver()
    graph = _graph(saver)
    config = {"configurable": {"thread_id": "writes"}}
    await graph.ainvoke({"value": 1}, config)
    head = await saver.aget_tuple(config)
    await saver.aput_writes(head.config, [(NO_WRITES, None), (START, "start"), (TASKS, []), ("__metadata__", {"safe": True})], "outputs")
    await saver.aput_writes(head.config, [(INTERRUPT, Interrupt(id="one", value={"question": "one"}))], "single")
    await saver.aput_writes(head.config, [(INTERRUPT, [Interrupt(id="two", value={"question": "two"}), Interrupt(id="three", value={"question": "three"})])], "sequence")

    result = await CheckpointStateAccessor.bind(graph, saver, mode=mode).aget_with_pending_writes(config)

    assert result.materialized is True
    assert result.tasks_known is True
    assert result.head_classification == "normal"
    assert {channel for channel, _ in result.task_statuses["outputs"].output} == {NO_WRITES, START, TASKS, "__metadata__"}
    assert [interrupt.id for interrupt in result.task_statuses["single"].interrupts] == ["one"]
    assert [interrupt.id for interrupt in result.task_statuses["sequence"].interrupts] == ["two", "three"]
    assert result.pending_writes_known is True


@pytest.mark.anyio
@pytest.mark.parametrize("terminal", ["output", "error"])
async def test_output_or_error_plus_interrupt_retains_candidate_but_degrades_known(terminal):
    saver = InMemorySaver()
    graph = _graph(saver)
    config = {"configurable": {"thread_id": f"terminal-{terminal}"}}
    await graph.ainvoke({"value": 1}, config)
    head = await saver.aget_tuple(config)
    writes = [(INTERRUPT, Interrupt(id="pending", value={"kind": "hitl_approval", "actions": []})), (NO_WRITES, None) if terminal == "output" else (ERROR, RuntimeError("failed"))]
    await saver.aput_writes(head.config, writes, "task")

    result = await CheckpointStateAccessor.bind(graph, saver).aget_with_pending_writes(config)

    assert result.pending_writes_known is False
    assert [interrupt.id for interrupt in result.task_statuses["task"].interrupts] == ["pending"]


@pytest.mark.anyio
async def test_unconfirmed_resumed_raw_interrupt_is_removed_and_degrades_known():
    old = Interrupt(id="old", value="old")
    graph = _Graph()
    head = _tuple(pending_writes=[("task", RESUME, {"answer": "yes"}), ("task", INTERRUPT, old)])

    result = await CheckpointStateAccessor.bind(graph, _Saver(head)).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert result.pending_writes_known is False
    assert result.task_statuses["task"].interrupts == ()


@pytest.mark.anyio
@pytest.mark.parametrize("resume_task_id", ["task", NULL_TASK_ID])
async def test_confirmed_resumed_raw_interrupt_is_retained(resume_task_id):
    resumed = Interrupt(id="confirmed", value="answer")
    graph = _Graph()
    graph.tasks = (SimpleNamespace(id="task", interrupts=(resumed,)),)
    head = _tuple(pending_writes=[(resume_task_id, RESUME, {"answer": "yes"}), ("task", INTERRUPT, resumed)])

    result = await CheckpointStateAccessor.bind(graph, _Saver(head)).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert result.pending_writes_known is True
    assert result.task_statuses["task"].interrupts == (resumed,)


@pytest.mark.anyio
async def test_global_resume_retains_raw_interrupt_when_materialized_snapshot_tasks_are_unknown(monkeypatch):
    saver = InMemorySaver()

    def ask(state):
        answer = interrupt("continue?")
        return {"value": answer}

    builder = StateGraph(_State)
    builder.add_node("ask", ask)
    builder.set_entry_point("ask")
    builder.set_finish_point("ask")
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "global-resume"}}
    paused = await graph.ainvoke({"value": ""}, config)
    paused_head = await saver.aget_tuple(config)
    task_id, channel, _ = paused_head.pending_writes[0]
    assert channel == INTERRUPT
    answered = paused["__interrupt__"][0]

    await graph.ainvoke(Command(resume="yes"), config)
    head = await saver.aget_tuple(config)
    # Preserve the real interrupted task's write while modeling a global-only
    # resume record on the now-answered checkpoint.
    await saver.aput_writes(head.config, [(RESUME, "yes")], NULL_TASK_ID)
    await saver.aput_writes(head.config, [(INTERRUPT, [answered])], task_id)

    materialize = graph._aprepare_state_snapshot

    async def materialize_with_unknown_tasks(*args, **kwargs):
        snapshot = await materialize(*args, **kwargs)
        assert snapshot.tasks == ()
        return SimpleNamespace(**snapshot._asdict(), tasks_known=False)

    monkeypatch.setattr(graph, "_aprepare_state_snapshot", materialize_with_unknown_tasks)
    result = await CheckpointStateAccessor.bind(graph, saver).aget_with_pending_writes(config)

    assert result.materialized is True
    assert result.tasks_known is True
    assert result.head_classification == "normal"
    assert result.snapshot.tasks == ()
    assert result.snapshot.tasks_known is False
    assert result.pending_writes_known is False
    assert result.task_statuses[task_id].interrupts == (answered,)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("location", ["head", "parent"])
async def test_missing_checkpoint_namespace_defaults_to_root(mode, location):
    head = _tuple(parent_config={"configurable": {"thread_id": "thread", "checkpoint_ns": "", "checkpoint_id": "parent"}})
    config = head.config if location == "head" else head.parent_config
    config["configurable"].pop("checkpoint_ns")
    graph = _Graph()

    result = await CheckpointStateAccessor.bind(graph, _Saver(head), mode=mode).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert result.materialized is True
    assert result.tasks_known is True
    assert result.pending_writes_known is True
    assert result.head_classification == "normal"
    assert len(graph.calls) == 1


@pytest.mark.anyio
async def test_degraded_full_interrupted_head_preserves_raw_approval_with_resume_write():
    saver = InMemorySaver()

    def ask(state):
        answer = interrupt({"kind": "hitl_approval", "actions": [{"request_id": "approval-1", "tool_call_id": "call-1", "tool_name": "shell"}], "allowed_decisions": ["approve"]})
        return {"value": answer}

    builder = StateGraph(_State)
    builder.add_node("ask", ask)
    builder.set_entry_point("ask")
    builder.set_finish_point("ask")
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "degraded-resume"}}
    paused = await graph.ainvoke({"value": ""}, config)
    head = await saver.aget_tuple(config)
    task_id, channel, _ = head.pending_writes[0]
    assert channel == INTERRUPT
    approval = paused["__interrupt__"][0]
    await saver.aput_writes(head.config, [(RESUME, "yes"), (INTERRUPT, approval)], task_id)

    result = await CheckpointStateAccessor.bind(SimpleNamespace(checkpointer=None, store=None), saver, mode="full").aget_with_pending_writes(config)

    assert result.materialized is False
    assert result.tasks_known is False
    assert result.pending_writes_known is False
    assert result.snapshot.tasks == ()
    assert result.task_statuses[task_id].interrupts == (approval,)


@pytest.mark.anyio
async def test_non_dataclass_resume_status_degrades_known_instead_of_escaping(monkeypatch):
    status = SimpleNamespace(output=[], error=None, interrupts=(Interrupt(id="old", value="old"),))
    monkeypatch.setattr("deerflow.runtime.checkpoint_state.read_task_statuses", lambda writes: {"task": status})
    head = _tuple(pending_writes=[("task", RESUME, {"answer": "yes"}), ("task", INTERRUPT, status.interrupts[0])])

    result = await CheckpointStateAccessor.bind(_Graph(), _Saver(head)).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert result.pending_writes_known is False
    assert result.task_statuses == {}
    assert result.snapshot.values["messages"] == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "writes",
    [
        {"not": "a container"},
        [("only", "two")],
        [[("list", "items", "invalid")]],
        [("task", INTERRUPT, "not an Interrupt")],
    ],
)
async def test_malformed_write_batch_is_all_or_nothing(writes):
    saver = _Saver(_tuple(pending_writes=writes))
    result = await CheckpointStateAccessor.bind(_Graph(), saver).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})
    assert result.pending_writes_known is False
    assert result.task_statuses == {}
    assert result.snapshot.values["messages"] == []


@pytest.mark.anyio
async def test_task_status_helper_failure_preserves_snapshot_tasks(monkeypatch):
    snapshot_interrupt = Interrupt(id="snapshot", value={"kind": "hitl_approval"})
    graph = _Graph()
    graph.tasks = (SimpleNamespace(id="snapshot-task", interrupts=(snapshot_interrupt,)),)
    head = _tuple(pending_writes=[("raw-task", INTERRUPT, Interrupt(id="raw", value={"kind": "hitl_approval"}))])
    monkeypatch.setattr("deerflow.runtime.checkpoint_state.read_task_statuses", lambda writes: (_ for _ in ()).throw(RuntimeError("incompatible")))

    result = await CheckpointStateAccessor.bind(graph, _Saver(head)).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert result.pending_writes_known is False
    assert result.task_statuses == {}
    assert result.tasks_known is True
    assert result.snapshot.tasks[0].interrupts == (snapshot_interrupt,)


@pytest.mark.anyio
async def test_delta_mode_materializes_successfully_with_pinned_graph():
    graph = _Graph()
    result = await CheckpointStateAccessor.bind(graph, _Saver(_tuple()), mode="delta").aget_with_pending_writes({"configurable": {"thread_id": "delta-thread"}})

    assert result.materialized is True
    assert result.tasks_known is True
    assert result.pending_writes_known is True
    assert result.snapshot.values["messages"] == []


@pytest.mark.anyio
async def test_delta_pending_read_retries_when_retention_removes_materialized_head():
    vanished = _tuple()
    replacement = _tuple(messages=[HumanMessage(content="new head")])
    replacement.checkpoint["id"] = _REPLACEMENT_ID
    replacement.config["configurable"]["checkpoint_id"] = _REPLACEMENT_ID

    class RetentionSaver:
        def __init__(self):
            self.responses = iter([vanished, None, replacement, replacement])
            self.configs = []

        async def aget_tuple(self, config):
            self.configs.append(config)
            return next(self.responses)

    graph = _Graph()
    saver = RetentionSaver()
    result = await CheckpointStateAccessor.bind(graph, saver, mode="delta").aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert result.checkpoint_id == _REPLACEMENT_ID
    assert result.snapshot.values["messages"][0].content == "new head"
    assert result.materialized and result.tasks_known and result.pending_writes_known
    assert result.head_classification == "normal"
    assert len(graph.calls) == 2
    assert len(saver.configs) == 4


@pytest.mark.anyio
async def test_delta_pinned_pending_read_fails_closed_when_target_disappears():
    vanished = _tuple()

    class RetentionSaver:
        def __init__(self):
            self.responses = iter([vanished, None])
            self.configs = []

        async def aget_tuple(self, config):
            self.configs.append(config)
            return next(self.responses)

    graph = _Graph()
    saver = RetentionSaver()
    with pytest.raises(CheckpointStateUnavailable, match="disappeared during materialization"):
        await CheckpointStateAccessor.bind(graph, saver, mode="delta").aget_with_pending_writes({"configurable": {"thread_id": "thread", "checkpoint_id": _HEAD_ID}})

    assert len(graph.calls) == 1
    assert len(saver.configs) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("pinned", [False, True])
async def test_delta_aget_retention_race_only_retries_unpinned(pinned):
    vanished = _tuple()
    replacement = _tuple(messages=[HumanMessage(content="new head")])
    replacement.checkpoint["id"] = _REPLACEMENT_ID
    replacement.config["configurable"]["checkpoint_id"] = _REPLACEMENT_ID

    class RetentionSaver:
        def __init__(self):
            self.responses = iter([None] if pinned else [None, replacement])
            self.configs = []

        async def aget_tuple(self, config):
            self.configs.append(config)
            return next(self.responses)

    class Graph:
        def __init__(self):
            self.checkpointer = None
            self.store = None
            self.calls = []

        async def aget_state(self, config):
            self.calls.append(config)
            saved = vanished if len(self.calls) == 1 else replacement
            return SimpleNamespace(values=copy.deepcopy(saved.checkpoint["channel_values"]), config=saved.config, metadata=saved.metadata)

    graph = Graph()
    saver = RetentionSaver()
    config = {"configurable": {"thread_id": "thread", **({"checkpoint_id": _HEAD_ID} if pinned else {})}}
    accessor = CheckpointStateAccessor.bind(graph, saver, mode="delta")
    if pinned:
        with pytest.raises(CheckpointStateUnavailable, match="disappeared during materialization"):
            await accessor.aget(config)
    else:
        snapshot = await accessor.aget(config)
        assert snapshot.values["messages"][0].content == "new head"

    assert len(graph.calls) == (1 if pinned else 2)
    assert len(saver.configs) == (1 if pinned else 2)


@pytest.mark.anyio
async def test_delta_aget_fails_after_retention_removes_both_unpinned_targets():
    vanished = _tuple()

    class RetentionSaver:
        def __init__(self):
            self.configs = []

        async def aget_tuple(self, config):
            self.configs.append(config)
            return None

    class Graph:
        def __init__(self):
            self.checkpointer = None
            self.store = None
            self.calls = []

        async def aget_state(self, config):
            self.calls.append(config)
            return SimpleNamespace(values={}, config=vanished.config, metadata=vanished.metadata)

    graph = Graph()
    saver = RetentionSaver()
    with pytest.raises(CheckpointStateUnavailable, match="disappeared during materialization"):
        await CheckpointStateAccessor.bind(graph, saver, mode="delta").aget({"configurable": {"thread_id": "thread"}})

    assert len(graph.calls) == 2
    assert len(saver.configs) == 2


@pytest.mark.anyio
async def test_malformed_raw_writes_never_reach_langgraph_materializer():
    graph = _Graph()
    saver = _Saver(_tuple(pending_writes=[("not-a-triple",)]))
    result = await CheckpointStateAccessor.bind(graph, saver).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert graph.calls[0][1].pending_writes is None
    assert result.pending_writes_known is False
    assert result.task_statuses == {}


@pytest.mark.anyio
async def test_historical_resume_uses_non_live_materialization():
    graph = _Graph()
    head = _tuple(pending_writes=[("task", RESUME, {"answer": "yes"}), ("task", INTERRUPT, Interrupt(id="old", value="old"))])
    result = await CheckpointStateAccessor.bind(graph, _Saver(head)).aget_with_pending_writes({"configurable": {"thread_id": "thread", "checkpoint_id": _HEAD_ID}})

    assert graph.calls[0][-1] is False
    assert result.pending_writes_known is False
    assert result.task_statuses["task"].interrupts == ()


@pytest.mark.anyio
async def test_namespaced_checkpoint_materializes_through_compiled_child_graph():
    from langchain_core.messages import HumanMessage

    child = build_state_mutation_graph("child", "full")
    parent = SimpleNamespace(checkpointer=None, store=None)
    parent._subgraph_for_namespace = lambda config, saver: (child, config) if config["configurable"].get("checkpoint_ns") else None
    head = _tuple(messages=[HumanMessage(content="child state")])
    head.checkpoint["id"] = "00000000000000000000000000000002"
    head.config["configurable"]["checkpoint_id"] = head.checkpoint["id"]
    saver = _Saver(head)

    result = await CheckpointStateAccessor.bind(parent, saver).aget_with_pending_writes({"configurable": {"thread_id": "thread", "checkpoint_ns": "child:task-1"}})

    assert result.materialized is True
    assert result.tasks_known is True
    assert result.snapshot.values["messages"][0].content == "child state"


@pytest.mark.anyio
async def test_checkpointer_true_own_config_normalizes_namespace_before_read():
    graph = _graph(True)
    head = _tuple()
    head.checkpoint["id"] = "00000000000000000000000000000002"
    head.config["configurable"]["checkpoint_id"] = head.checkpoint["id"]
    saver = _Saver(head)
    accessor = CheckpointStateAccessor(graph=graph, checkpointer=saver, mode="full", direct_namespace=True)

    result = await accessor.aget_with_pending_writes({"configurable": {"thread_id": "thread", "checkpoint_ns": "child:task-one|grand:task-two"}})

    assert saver.configs[0]["configurable"]["checkpoint_ns"] == "child|grand"
    assert result.snapshot is not None
    assert result.pending_writes_known is True


@pytest.mark.anyio
async def test_unhashable_checkpoint_source_is_unresolved_not_an_exception():
    result = await CheckpointStateAccessor.bind(_Graph(), _Saver(_tuple(metadata={"source": []}))).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})
    assert result.head_classification == "unresolved"


@pytest.mark.anyio
async def test_delta_pending_read_fails_after_consecutive_retention_disappearances():
    vanished = _tuple()

    class RetentionSaver:
        def __init__(self):
            self.responses = iter([vanished, None, vanished, None])
            self.configs = []

        async def aget_tuple(self, config):
            self.configs.append(config)
            return next(self.responses)

    graph = _Graph()
    saver = RetentionSaver()
    with pytest.raises(CheckpointStateUnavailable, match="disappeared during materialization"):
        await CheckpointStateAccessor.bind(graph, saver, mode="delta").aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert len(graph.calls) == 2
    assert len(saver.configs) == 4


@pytest.mark.anyio
async def test_materializer_signature_mismatch_uses_raw_full_fallback_and_delta_fails_closed():
    messages = [HumanMessage(content="visible")]

    class IncompatibleGraph:
        def __init__(self):
            self.checkpointer = None
            self.store = None
            self.calls = 0

        async def _aprepare_state_snapshot(self, config, saved):
            self.calls += 1
            raise AssertionError("incompatible materializer must not be called")

    graph = IncompatibleGraph()
    result = await CheckpointStateAccessor.bind(graph, _Saver(_tuple(messages=messages)), mode="full").aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert graph.calls == 0
    assert result.materialized is False
    assert result.tasks_known is False
    assert result.snapshot.values["messages"] == messages
    assert not (result.snapshot.values["messages"] == [] and result.tasks_known and result.pending_writes_known)

    with pytest.raises(CheckpointStateUnavailable, match="pinned LangGraph snapshot API"):
        await CheckpointStateAccessor.bind(IncompatibleGraph(), _Saver(_tuple(messages=messages)), mode="delta").aget_with_pending_writes({"configurable": {"thread_id": "thread"}})


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("location", ["parent", "head"])
@pytest.mark.parametrize("malformed", [None, []])
async def test_malformed_nested_checkpoint_config_never_reaches_private_materializer(mode, location, malformed):
    parent_config = {"configurable": {"thread_id": "thread", "checkpoint_ns": "", "checkpoint_id": "parent"}}
    head = _tuple(metadata={"source": "update", "run_durations": {"run": 1}}, parent_config=parent_config)
    if location == "parent":
        head.parent_config["configurable"] = malformed
    else:
        head.config["configurable"] = malformed
    graph = _Graph()
    saver = _Saver(head, _tuple())
    accessor = CheckpointStateAccessor.bind(graph, saver, mode=mode)

    if mode == "delta":
        with pytest.raises(CheckpointStateUnavailable, match="malformed checkpoint tuple"):
            await accessor.aget_with_pending_writes({"configurable": {"thread_id": "thread"}})
    else:
        result = await accessor.aget_with_pending_writes({"configurable": {"thread_id": "thread"}})
        assert result.head_classification == "unresolved"
        assert result.materialized is False
        assert result.tasks_known is False
        assert result.snapshot is not None
    assert graph.calls == []
    assert len(saver.configs) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize(
    ("field", "malformed"),
    [
        ("config", None),
        ("config", []),
        ("configurable", None),
        ("configurable", []),
        ("checkpoint", None),
        ("checkpoint", []),
        ("metadata", ["not-a-mapping"]),
        ("parent_config", []),
        ("parent_config", {"configurable": None}),
        ("parent_config", {"configurable": {"checkpoint_ns": None}}),
        ("parent_config", {"configurable": {"checkpoint_ns": []}}),
        ("parent_config", {"configurable": {"checkpoint_ns": {}}}),
        ("checkpoint_ns", None),
        ("checkpoint_ns", 0),
        ("checkpoint_ns", []),
        ("checkpoint_ns", {}),
    ],
)
async def test_malformed_saved_state_never_reaches_private_materializer(mode, field, malformed):
    head = _tuple(metadata={"source": "update", "run_durations": {}}, parent_config={"configurable": {"thread_id": "thread", "checkpoint_ns": "", "checkpoint_id": "parent"}})
    if field == "config":
        head = head._replace(config=malformed)
    elif field == "configurable":
        head.config["configurable"] = malformed
    elif field == "checkpoint_ns":
        head.config["configurable"][field] = malformed
    else:
        head = head._replace(**{field: malformed})
    graph = _Graph()
    accessor = CheckpointStateAccessor.bind(graph, _Saver(head), mode=mode)

    if mode == "delta":
        with pytest.raises(CheckpointStateUnavailable, match="malformed checkpoint tuple"):
            await accessor.aget_with_pending_writes({"configurable": {"thread_id": "thread"}})
    else:
        result = await accessor.aget_with_pending_writes({"configurable": {"thread_id": "thread"}})
        assert result.snapshot is not None
        assert result.materialized is False
        assert result.tasks_known is False
        assert result.head_classification == "unresolved"
        assert result.snapshot.values == ({} if field == "checkpoint" else {"messages": []})
    assert graph.calls == []


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("field", ["channel_versions", "versions_seen"])
@pytest.mark.parametrize("version", [1, 1.5, "1"])
async def test_supported_checkpoint_version_types_materialize(mode, field, version):
    head = _tuple()
    if field == "channel_versions":
        head.checkpoint[field] = {"messages": version}
    else:
        head.checkpoint[field] = {"task": {"messages": version}}
    graph = _Graph()

    result = await CheckpointStateAccessor.bind(graph, _Saver(head), mode=mode).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert result.materialized is True
    assert result.tasks_known is True
    assert result.pending_writes_known is True
    assert result.head_classification == "normal"
    assert len(graph.calls) == 1


_MISSING_CHECKPOINT_FIELD = object()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize(
    ("field", "malformed"),
    [
        ("v", _MISSING_CHECKPOINT_FIELD),
        ("v", "1"),
        ("v", True),
        ("id", _MISSING_CHECKPOINT_FIELD),
        ("id", 1),
        ("id", "not-a-hex-checkpoint-id"),
        ("id", "not-hex-é"),
        ("channel_values", _MISSING_CHECKPOINT_FIELD),
        ("channel_values", []),
        ("channel_versions", _MISSING_CHECKPOINT_FIELD),
        ("channel_versions", []),
        ("channel_versions", {"messages": None}),
        ("channel_versions", {"messages": True}),
        ("versions_seen", _MISSING_CHECKPOINT_FIELD),
        ("versions_seen", []),
        ("versions_seen", {"task": None}),
        ("versions_seen", {"task": []}),
        ("versions_seen", {"task": {"messages": None}}),
        ("versions_seen", {"task": {"messages": True}}),
        ("step", True),
        ("step", "0"),
        ("parents", []),
    ],
)
async def test_partially_malformed_checkpoint_mapping_never_reaches_private_materializer(mode, field, malformed):
    head = _tuple()
    if field in {"step", "parents"}:
        head.metadata[field] = malformed
    elif malformed is _MISSING_CHECKPOINT_FIELD:
        head.checkpoint.pop(field)
    else:
        head.checkpoint[field] = malformed
    graph = _Graph()
    accessor = CheckpointStateAccessor.bind(graph, _Saver(head), mode=mode)

    if mode == "delta":
        with pytest.raises(CheckpointStateUnavailable, match="malformed checkpoint tuple"):
            await accessor.aget_with_pending_writes({"configurable": {"thread_id": "thread"}})
    else:
        result = await accessor.aget_with_pending_writes({"configurable": {"thread_id": "thread"}})
        assert result.snapshot is not None
        assert result.materialized is False
        assert result.tasks_known is False
        assert result.head_classification == "unresolved"
        assert result.snapshot.values == ({} if field == "channel_values" else {"messages": []})
    assert graph.calls == []


@pytest.mark.anyio
async def test_legacy_materializer_signature_receives_saver_and_live_flag():
    class LegacyGraph:
        def __init__(self):
            self.checkpointer = None
            self.store = None
            self.calls = []

        async def _aprepare_state_snapshot(self, config, saved, recurse=None, apply_pending_writes=False):
            self.calls.append((recurse, apply_pending_writes))
            return SimpleNamespace(
                values=copy.deepcopy(saved.checkpoint["channel_values"]),
                config=saved.config,
                metadata=saved.metadata,
                parent_config=saved.parent_config,
                created_at=saved.checkpoint["ts"],
                tasks=(),
                interrupts=(),
            )

    graph = LegacyGraph()
    saver = _Saver(_tuple(messages=[HumanMessage(content="delta")]))
    result = await CheckpointStateAccessor.bind(graph, saver, mode="delta").aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert graph.calls == [(saver, True)]
    assert result.materialized is True
    assert result.snapshot.values["messages"][0].content == "delta"


@pytest.mark.anyio
async def test_real_delta_graph_materializes_with_supported_langgraph_signature():
    saver = InMemorySaver()
    graph = build_state_mutation_graph("seed", "delta")
    graph.checkpointer = saver
    config = {"configurable": {"thread_id": "delta-version-compat"}}
    await graph.aupdate_state(config, {"messages": [HumanMessage(content="delta")]}, as_node="seed")

    result = await CheckpointStateAccessor.bind(graph, saver, mode="delta").aget_with_pending_writes(config)

    assert result.snapshot.values["messages"][0].content == "delta"
    assert result.pending_writes_known is True


@pytest.mark.anyio
async def test_empty_writes_are_known_without_task_status_helper(monkeypatch):
    import deerflow.runtime.checkpoint_state as checkpoint_state

    monkeypatch.setattr(checkpoint_state, "read_task_statuses", None)
    result = await CheckpointStateAccessor.bind(_Graph(), _Saver(_tuple(pending_writes=[]))).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert result.pending_writes_known is True
    assert result.task_statuses == {}


@pytest.mark.anyio
async def test_pending_read_uses_graph_resolved_saver_for_tuple_and_materializer():
    head = _tuple()
    raw_saver = _Saver(head)
    resolved_saver = _Saver(head)
    graph = _Graph()
    graph._state_checkpointer = lambda config: resolved_saver

    result = await CheckpointStateAccessor.bind(graph, raw_saver).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert raw_saver.configs == []
    assert len(resolved_saver.configs) == 1
    assert graph.calls[0][2] is resolved_saver
    assert result.materialized is True


@pytest.mark.anyio
async def test_high_level_fallback_preserves_partially_resumed_live_state():

    class ParallelState(TypedDict):
        value: int

    def pause_a(state):
        answer = interrupt("A")
        return {"value": answer}

    def pause_b(state):
        interrupt("B")
        return {}

    builder = StateGraph(ParallelState)
    builder.add_node("a", pause_a)
    builder.add_node("b", pause_b)
    builder.add_edge(START, "a")
    builder.add_edge(START, "b")
    builder.set_finish_point("a")
    builder.set_finish_point("b")
    saver = InMemorySaver()
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "partial-resume"}}
    paused = await graph.ainvoke({"value": 0}, config)
    interrupts = {item.value: item.id for item in paused["__interrupt__"]}
    await graph.ainvoke(Command(resume={interrupts["A"]: 1}), config)

    class HighLevelOnlyGraph:
        def __init__(self):
            self.checkpointer = None
            self.store = None

        async def aget_state(self, read_config):
            graph.checkpointer = self.checkpointer
            graph.store = self.store
            return await graph.aget_state(read_config)

    result = await CheckpointStateAccessor.bind(HighLevelOnlyGraph(), saver).aget_with_pending_writes(config)

    assert result.snapshot.values["value"] == 1
    remaining = [interrupt.value for task in result.snapshot.tasks for interrupt in task.interrupts]
    assert remaining == ["B"]


@pytest.mark.anyio
async def test_strict_msgpack_uses_resolved_saver_for_pydantic_reducer(monkeypatch):
    monkeypatch.setenv("LANGGRAPH_STRICT_MSGPACK", "true")

    class CountState(TypedDict):
        count: Annotated[_Count, _add_counts]

    builder = StateGraph(CountState)
    builder.add_node("write", lambda state: {"count": _Count(value=1)})
    builder.add_node("pause", lambda state: {"answer": interrupt("choose")})
    builder.add_edge(START, "write")
    builder.add_edge(START, "pause")
    builder.set_finish_point("write")
    builder.set_finish_point("pause")
    saver = InMemorySaver()
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "strict-msgpack"}}
    await graph.ainvoke({"count": _Count()}, config)

    result = await CheckpointStateAccessor.bind(graph, saver).aget_with_pending_writes(config)

    assert result.snapshot.values["count"] == _Count(value=1)


@pytest.mark.anyio
async def test_pending_read_uses_legacy_allowlist_for_tuple_and_materializer():
    head = _tuple()
    raw_saver = _Saver(head)
    resolved_saver = _Saver(head)
    graph = _Graph()
    graph._apply_checkpointer_allowlist = lambda saver: resolved_saver

    result = await CheckpointStateAccessor.bind(graph, raw_saver).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert raw_saver.configs == []
    assert len(resolved_saver.configs) == 1
    assert graph.calls[0][2] is resolved_saver
    assert result.materialized is True


@pytest.mark.anyio
async def test_high_level_fallback_retries_when_writes_change_without_checkpoint_id_change():
    head = _tuple()

    class RacingSaver:
        def __init__(self):
            self.writes = [("task", INTERRUPT, Interrupt(id="choose", value="choose"))]

        async def aget_tuple(self, config):
            return CheckpointTuple(
                config=head.config,
                checkpoint=head.checkpoint,
                metadata=head.metadata,
                parent_config=head.parent_config,
                pending_writes=list(self.writes),
            )

    saver = RacingSaver()

    class HighLevelOnlyGraph:
        def __init__(self):
            self.checkpointer = None
            self.store = None
            self.calls = 0

        async def aget_state(self, config):
            self.calls += 1
            if self.calls == 1:
                saver.writes = [("task", RESUME, "yes")]
            return SimpleNamespace(
                values={"answer": "yes"},
                config=head.config,
                metadata=head.metadata,
                parent_config=head.parent_config,
                created_at=head.checkpoint["ts"],
                tasks=(),
                interrupts=(),
            )

    graph = HighLevelOnlyGraph()
    result = await CheckpointStateAccessor.bind(graph, saver).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert graph.calls == 2
    assert result.snapshot.values["answer"] == "yes"
    assert [channel for _, channel, _ in result.pending_writes] == [RESUME]
    assert result.task_statuses["task"].pending_interrupts == ()


@pytest.mark.anyio
async def test_high_level_fallback_accepts_independently_deserialized_error_writes():
    head = _tuple()

    class StableErrorSaver:
        serde = InMemorySaver().serde

        async def aget_tuple(self, config):
            return CheckpointTuple(
                config=head.config,
                checkpoint=head.checkpoint,
                metadata=head.metadata,
                parent_config=head.parent_config,
                pending_writes=[("task", ERROR, RuntimeError("failed"))],
            )

    class HighLevelOnlyGraph:
        def __init__(self):
            self.checkpointer = None
            self.store = None
            self.calls = 0

        async def aget_state(self, config):
            self.calls += 1
            return SimpleNamespace(
                values={"answer": None},
                config=head.config,
                metadata=head.metadata,
                parent_config=head.parent_config,
                created_at=head.checkpoint["ts"],
                tasks=(),
                interrupts=(),
            )

    graph = HighLevelOnlyGraph()
    result = await CheckpointStateAccessor.bind(graph, StableErrorSaver()).aget_with_pending_writes({"configurable": {"thread_id": "thread"}})

    assert graph.calls == 1
    assert isinstance(result.task_statuses["task"].error, RuntimeError)
