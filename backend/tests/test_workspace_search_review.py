"""Review regressions use real message stores and checkpoint history."""

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langgraph.store.memory import InMemoryStore
from test_workspace_search import manager, put

from app.gateway.search_corpus import GatewaySearchCorpus
from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore
from deerflow.runtime.events.store.memory import MemoryRunEventStore


@pytest.mark.anyio
async def test_latest_versions_cross_pages_and_single_thread_lookup(monkeypatch):
    from app.gateway.routers import search

    threads = MemoryThreadMetaStore(InMemoryStore())
    events = MemoryRunEventStore()
    await threads.create("t", user_id="alice")
    await put(events, "t", "same", "obsolete needle")
    for number in range(220):
        await put(events, "t", f"middle-{number}", "context")
    await put(events, "t", "same", "current answer")
    corpus = GatewaySearchCorpus(threads, events, manager(), "alice")
    thread = await corpus.thread("t")
    assert (await corpus.latest_message(thread, "same")).text == "current answer"
    assert await corpus.around("t", "same", seq=1) is None
    window = await corpus.around("t", "same", seq=222, limit=50)
    assert len({row["content"]["id"] for row in window["data"]}) == len(window["data"])
    assert "obsolete needle" not in str(window)
    threads.search = AsyncMock(side_effect=AssertionError("jump must not enumerate other threads"))
    monkeypatch.setattr(search, "_corpus", lambda request: corpus)
    result = await inspect.unwrap(search.message_context)("t", SimpleNamespace(), message_id="same", seq=222, limit=5)
    assert result["target_seq"] == 222
    threads.search.assert_not_called()


@pytest.mark.anyio
async def test_legacy_checkpoint_is_seeded_before_revision_completion(monkeypatch):
    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, MessagesState, StateGraph

    from app.gateway import services

    saver = InMemorySaver()
    builder = StateGraph(MessagesState)
    builder.add_edge(START, END)
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "legacy"}}
    await graph.ainvoke({"messages": [HumanMessage(content="legacy needle", id="old")]}, config)
    threads = MemoryThreadMetaStore(InMemoryStore())
    await threads.create("legacy", user_id="alice")
    events = MemoryRunEventStore()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(run_event_store=events, checkpointer=saver)))
    monkeypatch.setattr(services, "abuild_checkpoint_state_accessor", AsyncMock(return_value=(SimpleNamespace(aget=graph.aget_state), config)))
    corpus = GatewaySearchCorpus(threads, events, manager(), "alice", request=request)
    thread = await corpus.thread("legacy")
    assert await corpus.revision(thread)
    assert [message.text for message in (await corpus.messages(thread, before_seq=None)).items] == ["legacy needle"]
    assert (await corpus.around("legacy", "old"))["target_seq"] > 0
