"""Contract for read-only thread state and the Gateway's saver boundary."""

import ast
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _router_auth_helpers import call_unwrapped
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import MessagesState, StateGraph
from langgraph.types import interrupt

from app.gateway.deps import get_thread_state_store
from app.gateway.hitl_approval import find_pending_interrupts, worker_approval_checkpoint
from app.gateway.routers.threads import get_thread_goal
from app.gateway.share_fork import _imported_message_ids
from app.subagent_batches.continuation import BatchContinuations
from deerflow.runtime import CheckpointStateRead, CheckpointStateUnavailable, LangGraphThreadStateStore, ThreadCheckpointRecord, ThreadStateRead, ThreadStateSnapshot, ThreadStateStore, build_state_mutation_graph
from deerflow.runtime.checkpoint_mode import CHECKPOINT_MODE_METADATA_KEY, CheckpointModeMismatchError
from deerflow.runtime.goal import build_goal_state, write_thread_goal


def _config(checkpoint_id=None):
    selector = {"thread_id": "thread", "checkpoint_ns": ""}
    if checkpoint_id:
        selector["checkpoint_id"] = checkpoint_id
    return {"configurable": selector}


@pytest.mark.asyncio
async def test_snapshot_and_pending_read_preserve_the_same_pause():
    def ask(state):
        interrupt({"question": "Continue?"})
        return {}

    saver = InMemorySaver()
    builder = StateGraph(MessagesState)
    builder.add_node("ask", ask)
    builder.set_entry_point("ask")
    builder.set_finish_point("ask")
    graph = builder.compile(checkpointer=saver)
    store = LangGraphThreadStateStore(saver, graph=graph)
    assert isinstance(store, ThreadStateStore)
    assert not (await store.aget(_config("missing"))).checkpoint_exists
    await graph.ainvoke({"messages": [HumanMessage(content="go")]}, _config())

    snapshot = await store.aget(_config())
    read = await store.aget_with_pending_writes(_config())
    assert isinstance(snapshot, ThreadStateSnapshot)
    assert isinstance(read, ThreadStateRead)
    assert isinstance(read, CheckpointStateRead)
    assert read.snapshot == snapshot
    assert read.materialized and read.tasks_known and read.pending_writes_known
    assert read.checkpoint_id == snapshot.config["configurable"]["checkpoint_id"]
    assert snapshot.checkpoint_exists and snapshot.parent_config and snapshot.created_at
    assert snapshot.metadata["source"] == "loop"
    assert snapshot.values["messages"][0].content == "go"
    assert snapshot.next == ("ask",)
    assert snapshot.tasks_known and snapshot.tasks[0].interrupts == snapshot.interrupts
    assert snapshot.interrupts[0].value == {"question": "Continue?"}
    assert read.pending_writes == await store.apending_writes(snapshot.config)

    pause = await worker_approval_checkpoint(store, "thread", read.checkpoint_id)
    assert isinstance(pause, ThreadCheckpointRecord)
    assert pause.checkpoint_id == read.checkpoint_id
    assert pause.pending_writes == read.pending_writes
    assert await worker_approval_checkpoint(store, "thread", "unrelated") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("degraded", [False, True])
async def test_history_includes_anchor_and_respects_limit(degraded):
    saver = InMemorySaver()
    graph = build_state_mutation_graph("seed", "full")
    graph.checkpointer = saver
    for title in ("first", "anchor", "latest"):
        await graph.aupdate_state(_config(), {"title": title}, as_node="seed")
    store = LangGraphThreadStateStore(saver, graph=None if degraded else graph)
    anchor = (await store.ahistory(_config()))[1]
    assert await store.ahistory(anchor.config, limit=0) == []
    assert await store.ahistory(anchor.config, limit=1) == [anchor]
    page = await store.ahistory(anchor.config, limit=2)
    assert [item.values["title"] for item in page] == ["anchor", "first"]
    assert all(isinstance(item, ThreadStateSnapshot) for item in page)
    latest = (await store.ahistory(_config(), limit=1))[0]
    filtered = [record async for record in store.acheckpoint_history(_config(), metadata_filter={"source": "update"}, limit=1)]
    assert len(filtered) == 1 and filtered[0].checkpoint_id == latest.config["configurable"]["checkpoint_id"]
    filtered_branch = [record async for record in store.acheckpoint_history(_config(), start_config=latest.config, metadata_filter={"source": "update"}, limit=2)]
    assert [record.title for record in filtered_branch] == ["latest", "anchor"]
    if degraded:
        read = await store.aget_with_pending_writes(anchor.config)
        assert read.snapshot == anchor
        assert not read.tasks_known and not read.materialized
        assert not anchor.tasks_known and anchor.tasks == anchor.next == anchor.interrupts == ()
        assert anchor.channel_versions["title"]
        assert anchor.created_at and anchor.checkpoint_exists
        assert not (await store.aget(_config("missing"))).checkpoint_exists


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["aget", "aget_with_pending_writes", "ahistory"])
async def test_degraded_state_rejects_delta(operation):
    saver = InMemorySaver()
    graph = build_state_mutation_graph("seed", "full")
    graph.checkpointer = saver
    config = {**_config(), "metadata": {CHECKPOINT_MODE_METADATA_KEY: "delta"}}
    await graph.aupdate_state(config, {"title": "partial"}, as_node="seed")
    with pytest.raises(CheckpointModeMismatchError):
        await getattr(LangGraphThreadStateStore(saver), operation)(_config())
    with pytest.raises(CheckpointStateUnavailable):
        await getattr(LangGraphThreadStateStore(saver, "delta"), operation)(_config())


@pytest.mark.asyncio
async def test_approval_history_keeps_the_selected_branch_and_stops_at_a_cycle():
    seen = []

    async def read(config):
        selector = config["configurable"]
        assert selector["thread_id"] == "thread" and selector["checkpoint_ns"] == ""
        key = selector["checkpoint_id"]
        seen.append(key)
        parent = "older" if key == "selected" else "selected"
        return SimpleNamespace(checkpoint={"id": key}, parent_config={"configurable": {"checkpoint_id": parent}})

    store = LangGraphThreadStateStore(SimpleNamespace(aget_tuple=read))
    records = [item async for item in store.acheckpoint_history(_config(), start_config=_config("selected"))]
    assert seen == [record.checkpoint_id for record in records] == ["selected", "older"]


@pytest.mark.asyncio
async def test_import_cannot_treat_a_head_only_history_fallback_as_the_root():
    class HeadOnly:
        def alist(self, *args, **kwargs):
            raise NotImplementedError

        async def aget_tuple(self, config):
            return SimpleNamespace(config=_config("head"), checkpoint={"id": "head", "channel_values": {"messages": [HumanMessage(id="own", content="my turn")]}})

    store = LangGraphThreadStateStore(HeadOnly())
    assert [record.checkpoint_id async for record in store.acheckpoint_history(_config())] == ["head"]
    assert await _imported_message_ids(store, _config()) is None


@pytest.mark.asyncio
async def test_resume_reads_only_the_selected_loop_head_off_loop():
    loop_thread = threading.get_ident()
    marker = object()

    class SyncHead:
        async def aget_tuple(self, config):
            raise NotImplementedError

        def get_tuple(self, config):
            assert threading.get_ident() != loop_thread
            assert config == _config("selected")
            return SimpleNamespace(pending_writes=[("task", "__interrupt__", [marker])])

    store = LangGraphThreadStateStore(SyncHead())
    snapshot = ThreadStateSnapshot(True, _config("selected"), {}, {"source": "loop"}, None, None)
    grouped = await find_pending_interrupts(SimpleNamespace(), "thread", accessor=store, read_config=_config(), snapshot=snapshot, for_resume=True)
    assert grouped == {"task": [marker]}


@pytest.mark.asyncio
async def test_goal_reads_and_continuation_share_the_active_saver():
    saver = InMemorySaver()
    goal = build_goal_state("Ship it")
    await write_thread_goal(saver, "thread", goal, create_if_missing=True)
    repo = SimpleNamespace(list_continuation_batches_for_run=AsyncMock(return_value=[]), suppress_thread_continuations=AsyncMock())
    state = SimpleNamespace(subagent_batch_repo=repo, checkpointer=saver, thread_state_store=LangGraphThreadStateStore(InMemorySaver()))
    app = SimpleNamespace(state=state)
    request = SimpleNamespace(app=app)
    store = get_thread_state_store(request)
    assert (await call_unwrapped(get_thread_goal, thread_id="thread", request=request)).goal == goal
    assert await store.aexists(_config())
    assert not await store.aexists(_config("missing"))
    loaded = await store.aread_goal("thread")
    assert loaded == goal
    loaded["objective"] = "Changed"
    assert await store.aread_goal("thread") == goal
    assert await store.aread_goal("missing") is None
    await BatchContinuations(app).source_finished(SimpleNamespace(run_id="run", thread_id="thread", status="interrupted", stop_reason=None))
    repo.suppress_thread_continuations.assert_awaited_once_with("thread", goal_created_at=goal["created_at"])


@pytest.mark.parametrize(
    "module",
    [
        "gateway/services.py",
        "gateway/routers/threads.py",
        "gateway/hitl_approval.py",
        "gateway/extension_agent_runs.py",
        "gateway/checkpoint_lineage.py",
        "gateway/share_fork.py",
        "subagent_batches/continuation.py",
    ],
)
def test_gateway_reads_go_through_thread_state_store(module):
    path = Path(__file__).parents[1] / "app" / module
    tree = ast.parse(path.read_text(encoding="utf-8"))
    calls = [(node.lineno, node.func.attr) for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"aget_tuple", "get_tuple", "alist"}]
    assert not calls
