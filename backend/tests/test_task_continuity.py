"""Behavioral checks for checkpoint-reachable parent-task recall."""

from types import SimpleNamespace

import pytest
from deerflow_extension_api import ContentKind, provenance_kwargs
from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware
from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware
from deerflow.agents.task_continuity import archive
from deerflow.agents.task_continuity.state import merge_task_notes
from deerflow.agents.task_continuity.tools import append_task_continuity_tools, history_read, history_search, task_note
from deerflow.agents.thread_state import ThreadState
from deerflow.config.paths import Paths
from deerflow.config.task_continuity_config import TaskContinuityConfig


class StaticModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "continuity-test"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="summary without the original identifier"))])


@pytest.fixture
def scoped(tmp_path, monkeypatch):
    paths = Paths(base_dir=tmp_path)
    monkeypatch.setattr(archive, "get_paths", lambda: paths)
    return SimpleNamespace(context={"thread_id": "thread-a", "user_id": "alice"}, state={}, tool_call_id="call-1")


def compacting(config=None):
    return DeerFlowSummarizationMiddleware(model=StaticModel(), trigger=("messages", 4), keep=("messages", 2), task_continuity_config=config)


def conversation():
    return [HumanMessage(content="Project Citrine batch code ZX-731. 决策保留备份。", id="u1"), AIMessage(content="Accepted", id="a1"), HumanMessage(content="Continue", id="u2"), AIMessage(content="Working", id="a2")]


def test_compaction_preserves_exact_source_and_excludes_it_from_summary(scoped):
    state = {"messages": conversation()}
    update = compacting(TaskContinuityConfig(enabled=True))._maybe_summarize(state, scoped)
    assert update is not None
    assert "ZX-731" not in update["summary_text"]
    after = {**state, **update, "messages": list(update["messages"])[1:]}
    result = archive.lookup(after, scoped, query="Citrine")
    assert result["results"][0]["text"].endswith("决策保留备份。")
    assert result["results"][0]["id"] == archive.records(conversation())[0]["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("caption", [None, " \n\t"], ids=["no-caption", "blank-caption"])
async def test_compaction_without_archivable_text_preserves_history(role_runtime, async_mode, caption):
    import json

    middleware = compacting(TaskContinuityConfig(enabled=True, max_batches=1))
    compact = middleware.acompact_state if async_mode else middleware.compact_state
    image_content = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]
    if caption is not None:
        image_content.append({"type": "text", "text": caption})
    image_turn = [HumanMessage(content=image_content, id="image"), AIMessage(content="", id="empty-response")]
    initial = {"messages": [*conversation()[:2], *image_turn]}
    first = await compact(initial, role_runtime) if async_mode else compact(initial, role_runtime)
    assert first is not None
    role_runtime.state = {"messages": list(first.preserved_messages), "task_history": first.task_history}
    search_args = {"runtime": role_runtime, "query": "Citrine"}
    before = json.loads(await history_search.ainvoke(search_args) if async_mode else history_search.invoke(search_args))["results"]
    assert len(before) == 1

    follow_up = {**role_runtime.state, "messages": [*first.preserved_messages, *conversation()[2:]], "summary_text": first.summary_text}
    second = await compact(follow_up, role_runtime) if async_mode else compact(follow_up, role_runtime)
    assert second is not None
    assert [message.id for message in second.messages_to_summarize] == ["image", "empty-response"]
    role_runtime.state = {"messages": list(second.preserved_messages), "task_history": second.task_history}

    after = json.loads(await history_search.ainvoke(search_args) if async_mode else history_search.invoke(search_args))
    assert after == {"results": before, "status": "available"}
    read_args = {"runtime": role_runtime, "source_id": before[0]["id"]}
    source = json.loads(await history_read.ainvoke(read_args) if async_mode else history_read.invoke(read_args))
    assert "ZX-731" in source["text"]
    assert second.task_history == first.task_history


@pytest.mark.asyncio
async def test_async_compaction_and_source_pagination(scoped):
    messages = conversation()
    messages[0].content = "Citrine " + "x" * 9000
    update = await compacting(TaskContinuityConfig(enabled=True))._amaybe_summarize({"messages": messages}, scoped)
    scoped.state = {"task_history": update["task_history"], "messages": []}
    import json

    result = json.loads(await history_search.coroutine(scoped, "Citrine"))
    assert len(result["results"][0]["excerpt"]) == 600
    source_id = result["results"][0]["id"]
    page1 = json.loads(await history_read.coroutine(scoped, source_id))
    page2 = json.loads(await history_read.coroutine(scoped, source_id, page1["next_offset"]))
    assert len(page1["text"]) == 4000
    assert len(page2["text"]) == 4000
    assert page2["next_offset"] == 8000


@pytest.mark.parametrize("context", [{"thread_id": "thread-b", "user_id": "alice"}, {"thread_id": "thread-a", "user_id": "bob"}])
def test_copied_checkpoint_cannot_read_another_scope(scoped, context):
    history = archive.capture({}, scoped, conversation(), TaskContinuityConfig(enabled=True))
    foreign = SimpleNamespace(context=context)
    result = archive.lookup({"task_history": history}, foreign, query="Citrine")
    assert result == {"results": [], "status": "scope_unavailable"}


def test_old_checkpoint_cannot_see_future_batch(scoped):
    config = TaskContinuityConfig(enabled=True)
    old = {"task_history": archive.capture({}, scoped, conversation(), config)}
    archive.capture(old, scoped, [HumanMessage(content="future secret ORCHID", id="future")], config)
    assert not archive.lookup(old, scoped, query="ORCHID")["results"]
    assert archive.lookup(old, scoped, query="Citrine")["results"]


def test_active_search_results_participate_in_archive_result_limit(scoped):
    archived = [HumanMessage(content=f"needle archived {i}", id=f"archived-{i}") for i in range(8)]
    history = archive.capture({}, scoped, archived, TaskContinuityConfig(enabled=True))
    active = HumanMessage(content="needle current", id="current")

    result = archive.lookup({"task_history": history, "messages": [active]}, scoped, query="needle")

    assert len(result["results"]) == 8
    assert any(row["message_id"] == "current" for row in result["results"])
    assert sum(row["role"] == "human" for row in result["results"]) == 8


def test_active_search_results_deduplicate_against_archived_matches(scoped):
    archived = [HumanMessage(content=f"needle archived {i}", id=f"archived-{i}") for i in range(8)]
    history = archive.capture({}, scoped, archived, TaskContinuityConfig(enabled=True))
    active = [archived[0], HumanMessage(content="needle current", id="current")]

    result = archive.lookup({"task_history": history, "messages": active}, scoped, query="needle")

    assert len(result["results"]) == 8
    message_ids = [row["message_id"] for row in result["results"]]
    assert message_ids.count("archived-0") == 1
    assert "current" in message_ids


def test_read_by_id_deduplicates_active_and_archived_source(scoped):
    message = HumanMessage(content="needle archived and active", id="shared")
    history = archive.capture({}, scoped, [message], TaskContinuityConfig(enabled=True))
    source_id = archive.records([message])[0]["id"]

    result = archive.lookup(
        {"task_history": history, "messages": [message]},
        scoped,
        source_id=source_id,
    )

    assert [row["id"] for row in result["results"]] == [source_id]


def test_active_only_matches_deduplicate_before_result_limit(scoped):
    archived = [HumanMessage(content="needle archived", id="archived")]
    history = archive.capture({}, scoped, archived, TaskContinuityConfig(enabled=True))
    duplicate_a = HumanMessage(content="needle duplicate")
    duplicate_b = HumanMessage(content="needle duplicate")

    result = archive.lookup(
        {"task_history": history, "messages": [duplicate_a, duplicate_b]},
        scoped,
        query="needle",
    )

    assert len(result["results"]) == 2
    assert {row["message_id"] for row in result["results"]} == {None, "archived"}


def test_retention_is_explicit_and_duplicate_capture_is_idempotent(scoped):
    config = TaskContinuityConfig(enabled=True, max_batches=1)
    old = {"task_history": archive.capture({}, scoped, conversation(), config)}
    assert archive.capture(old, scoped, conversation(), config)["batches"] == old["task_history"]["batches"]
    archive.capture(old, scoped, [HumanMessage(content="new batch", id="new")], config)
    assert archive.lookup(old, scoped, query="Citrine") == {"results": [], "status": "partially_expired"}


def test_recaptured_batch_remains_readable_after_the_next_capture(scoped):
    config = TaskContinuityConfig(enabled=True, max_batches=2)
    state = {}
    for word in ("alpha", "beta", "alpha", "gamma"):
        message = HumanMessage(content=word, id=word)
        state["task_history"] = archive.capture(state, scoped, [message], config)

    for word in ("alpha", "gamma"):
        result = archive.lookup(state, scoped, query=word)
        assert result["status"] == "available"
        assert [row["message_id"] for row in result["results"]] == [word]
    assert not archive.lookup(state, scoped, query="beta")["results"]


@pytest.mark.asyncio
async def test_cancelled_recapture_preserves_checkpoint_retention(scoped, monkeypatch):
    import asyncio

    config = TaskContinuityConfig(enabled=True, max_batches=2)
    alpha, beta, gamma = (HumanMessage(content=word, id=word) for word in ("alpha", "beta", "gamma"))
    state = {"task_history": archive.capture({}, scoped, [alpha], config)}
    state["task_history"] = archive.capture(state, scoped, [beta], config)

    started, release = asyncio.Event(), asyncio.Event()
    run_file_io = archive.run_file_io

    async def gated_write(*args):
        started.set()
        await release.wait()
        return await run_file_io(*args)

    monkeypatch.setattr(archive, "run_file_io", gated_write)
    task = asyncio.create_task(archive.acapture(state, scoped, [alpha], config))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
    finally:
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    state["task_history"] = archive.capture(state, scoped, [gamma], config)
    for word in ("beta", "gamma"):
        result = archive.lookup(state, scoped, query=word)
        assert result["status"] == "available"
        assert [row["message_id"] for row in result["results"]] == [word]
    assert not archive.lookup(state, scoped, query="alpha")["results"]


def test_serialization_allowlist_omits_reasoning_and_binary():
    source = AIMessage(
        content=[
            "visible string",
            {"type": "text", "text": "visible"},
            {"type": "reasoning", "reasoning": "private-thought", "text": "private-reasoning-text"},
            {"type": "image_url", "image_url": {"url": "data:secret"}, "text": "private-image-text"},
            {"type": "unknown", "text": "private-unknown-text"},
        ],
        additional_kwargs={"reasoning_content": "private"},
        tool_calls=[{"id": "call", "name": "probe", "args": {"part": "bolt"}}],
    )
    hidden = HumanMessage(content="internal", additional_kwargs={"hide_from_ui": True})
    result = archive.records([SystemMessage(content="system-secret"), source, hidden, ToolMessage(content="tool-visible", tool_call_id="call", artifact={"secret": "artifact"})])
    assert len(result) == 2
    assert result[0]["text"].startswith("visible string\nvisible\nTool calls:")
    assert "probe" in result[0]["text"] and "bolt" in result[0]["text"]
    assert "secret" not in str(result) and "private" not in str(result) and "internal" not in str(result)


def test_skill_read_tool_result_stays_in_task_history(scoped):
    activation = HumanMessage(
        content="activation reminder",
        additional_kwargs=provenance_kwargs(ContentKind.SKILL_BODY, "skill_activation"),
    )
    image = ToolMessage(
        content="image payload text",
        tool_call_id="call-image",
        additional_kwargs=provenance_kwargs(ContentKind.IMAGE_PAYLOAD, "view_image"),
    )
    skill_read = ToolMessage(
        content="Skill body: keep backups",
        tool_call_id="call-read",
        additional_kwargs={
            **provenance_kwargs(ContentKind.SKILL_BODY, "skill_read"),
            "skill_context_entry": {"path": "/mnt/skills/public/x/SKILL.md", "description": "X"},
        },
    )

    rows = archive.records([activation, image, skill_read])

    assert [row["text"] for row in rows] == ["Skill body: keep backups"]
    history = archive.capture({}, scoped, [activation, image, skill_read], TaskContinuityConfig(enabled=True))
    scoped.state = {"task_history": history, "messages": []}
    result = archive.lookup(scoped.state, scoped, query="backups")
    assert [row["text"] for row in result["results"]] == ["Skill body: keep backups"]


@pytest.mark.parametrize("message_type", [HumanMessage, AIMessage, ToolMessage])
@pytest.mark.parametrize(
    "content",
    [
        "  Approved code ZX-731\nKeep backups\n",
        ["  Approved code ZX-731", "Keep backups\n"],
        ["  Approved code ZX-731", {"type": "text", "text": "Keep backups\n"}],
    ],
    ids=["plain", "strings", "mixed"],
)
def test_text_shapes_are_searchable_and_readable_before_and_after_capture(scoped, message_type, content):
    import json

    expected_text = "  Approved code ZX-731\nKeep backups\n"
    message = message_type(content=content, id="approved", **({"tool_call_id": "call"} if message_type is ToolMessage else {}))
    scoped.state = {"messages": [message]}
    active = json.loads(history_search.func(scoped, "ZX-731"))["results"]
    assert len(active) == 1
    source_id = active[0]["id"]
    assert json.loads(history_read.func(scoped, source_id))["text"] == expected_text

    scoped.state = {"messages": [], "task_history": archive.capture(scoped.state, scoped, [message], TaskContinuityConfig(enabled=True))}
    archived = json.loads(history_search.func(scoped, "ZX-731"))["results"]
    assert [row["id"] for row in archived] == [source_id]
    assert json.loads(history_read.func(scoped, source_id))["text"] == expected_text


@pytest.mark.parametrize("message_type", [HumanMessage, AIMessage, ToolMessage])
def test_capture_skips_contentless_messages_but_keeps_literal_none(scoped, message_type):
    empty = message_type(content="", id="empty", **({"tool_call_id": "call"} if message_type is ToolMessage else {})).model_copy(update={"content": None})
    literal = HumanMessage(content="None", id="literal")

    history = archive.capture({}, scoped, [empty, literal], TaskContinuityConfig(enabled=True))
    assert history["status"] == "available"
    assert history["omitted_records"] == 0
    result = archive.lookup({"task_history": history, "messages": []}, scoped, query="None")

    assert result["status"] == "available"
    assert [(row["message_id"], row["text"]) for row in result["results"]] == [("literal", "None")]


@pytest.mark.parametrize("query", ["Citrine", "保留备份", 'Citrine" OR "x', '" OR * NOT NEAR( x )'])
def test_keywords_and_fts_syntax_are_data(scoped, query):
    state = {"task_history": archive.capture({}, scoped, conversation(), TaskContinuityConfig(enabled=True))}
    result = archive.lookup(state, scoped, query=query)
    assert result["status"] == "available"
    if query in ("Citrine", "保留备份"):
        assert result["results"]


def test_truncation_and_omitted_sources_are_reported(scoped):
    config = TaskContinuityConfig(enabled=True, max_records_per_batch=1, max_record_chars=1000)
    history = archive.capture({}, scoped, [HumanMessage(content="old"), HumanMessage(content="Citrine " + "x" * 2000)], config)
    assert history["omitted_records"] == 1
    result = archive.lookup({"task_history": history}, scoped, query="Citrine")
    assert result["results"][0]["truncated"]
    assert len(result["results"][0]["text"]) == 1000


def test_disabled_compaction_does_not_create_archive(scoped):
    update = compacting()._maybe_summarize({"messages": conversation()}, scoped)
    assert "task_history" not in update
    assert not archive.scope(scoped)[0].exists()


def test_failed_summary_does_not_archive(scoped, monkeypatch):
    middleware = compacting(TaskContinuityConfig(enabled=True))
    monkeypatch.setattr(middleware, "_summarize_with", lambda *args, **kwargs: None)
    assert middleware.compact_state({"messages": conversation()}, scoped) is None
    assert not archive.scope(scoped)[0].exists()


def test_archive_failure_preserves_summary(scoped, monkeypatch):
    monkeypatch.setattr(archive, "scope", lambda runtime: (_ for _ in ()).throw(ValueError("unavailable")))
    update = compacting(TaskContinuityConfig(enabled=True))._maybe_summarize({"messages": conversation()}, scoped)
    assert update["summary_text"]
    assert update["task_history"]["status"] == "unavailable"


@pytest.mark.asyncio
async def test_notes_validate_sources_and_merge_parallel_keys(scoped):
    scoped.state = {"messages": conversation()}
    source_id = archive.records(conversation())[0]["id"]
    command = await task_note.coroutine(scoped, "constraint", "Keep backups", [source_id])
    assert command.update["task_notes"]["constraint"]["authority"] == "model_report"
    assert "source_unavailable" in await task_note.coroutine(scoped, "wrong", "bad", ["r" + "0" * 32])
    merged = merge_task_notes({"other": {"content": "next step"}}, command.update["task_notes"])
    assert set(merged) == {"other", "constraint"}
    deleted = await task_note.coroutine(scoped, "constraint", "")
    assert set(merge_task_notes(merged, deleted.update["task_notes"])) == {"other"}


def test_tools_are_opt_in_and_do_not_replace_existing_names():
    tools = []
    append_task_continuity_tools(tools, SimpleNamespace(task_continuity=TaskContinuityConfig()))
    assert not tools
    config = SimpleNamespace(task_continuity=TaskContinuityConfig(enabled=True))
    append_task_continuity_tools(tools, config)
    append_task_continuity_tools(tools, config)
    assert {t.name for t in tools} == {"task_note", "history_search", "history_read"}
    assert len(tools) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("content_shape", ["plain", "strings", "mixed"])
@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
async def test_actual_graph_compaction_checkpoint_resume(scoped, content_shape, async_mode):
    import json

    saver = InMemorySaver()
    graph = create_agent(StaticModel(), tools=[], middleware=[DurableContextMiddleware(task_continuity_enabled=True), compacting(TaskContinuityConfig(enabled=True))], state_schema=ThreadState, checkpointer=saver)
    config = {"configurable": {"thread_id": "thread-a"}}
    messages = conversation()
    if content_shape == "strings":
        messages[0].content = [messages[0].content]
    elif content_shape == "mixed":
        messages[0].content = [messages[0].content, {"type": "text", "text": "Approved format JSON."}]
    expected_text = "Project Citrine batch code ZX-731. 决策保留备份。" + ("\nApproved format JSON." if content_shape == "mixed" else "")
    initial = {"messages": messages, "task_notes": {"next": {"content": "Verify batch code", "authority": "model_report"}}}
    first = await graph.ainvoke(initial, config=config, context=scoped.context) if async_mode else graph.invoke(initial, config=config, context=scoped.context)
    assert first["task_history"]["batches"]
    assert all("ZX-731" not in str(m.content) for m in first["messages"])
    # Rebuild the graph against the same saver, as a separate client invocation.
    resumed = create_agent(StaticModel(), tools=[], middleware=[DurableContextMiddleware(task_continuity_enabled=True)], state_schema=ThreadState, checkpointer=saver)
    resume_input = {"messages": [HumanMessage(content="Resume the saved task")]}
    second = await resumed.ainvoke(resume_input, config=config, context=scoped.context) if async_mode else resumed.invoke(resume_input, config=config, context=scoped.context)
    assert second["task_notes"]["next"]["content"] == "Verify batch code"
    assert "ZX-731" not in second["summary_text"]
    assert all("ZX-731" not in str(m.content) for m in second["messages"])
    scoped.state = second
    recovered = json.loads(await history_search.coroutine(scoped, "Citrine") if async_mode else history_search.func(scoped, "Citrine"))["results"]
    assert len(recovered) == 1
    source = json.loads(await history_read.coroutine(scoped, recovered[0]["id"]) if async_mode else history_read.func(scoped, recovered[0]["id"]))
    assert source["text"] == expected_text


def test_long_source_indexes_late_words(scoped):
    text = " ".join(f"word{i}" for i in range(120)) + " needlefragment"
    state = {"task_history": archive.capture({}, scoped, [HumanMessage(content=text)], TaskContinuityConfig(enabled=True))}
    assert archive.lookup(state, scoped, query="word80")["results"]
    assert archive.lookup(state, scoped, query="needlefragment")["results"]


@pytest.mark.asyncio
async def test_cancelled_capture_drains_write(scoped, monkeypatch):
    import asyncio
    import threading

    started, finish = threading.Event(), threading.Event()

    def blocking_capture(*args):
        started.set()
        finish.wait(timeout=5)
        return {"status": "available"}

    monkeypatch.setattr(archive, "capture", blocking_capture)
    task = asyncio.create_task(archive.acapture({}, scoped, [], TaskContinuityConfig(enabled=True)))
    await asyncio.to_thread(started.wait, 2)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finish.is_set()


@pytest.mark.asyncio
async def test_repeated_manual_compaction_keeps_earlier_source_batches(scoped, monkeypatch):
    from langgraph.types import Overwrite

    from app.gateway import services
    from deerflow.runtime import context_compaction

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(checkpointer=InMemorySaver(), checkpoint_channel_mode="delta", store=None)))
    accessor, config = services.build_checkpoint_state_mutation_accessor(request, thread_id="thread-a", as_node="manual_compaction")
    await accessor.aupdate(config, {"messages": Overwrite(conversation()), "task_notes": {"next": {"content": "keep going"}}}, as_node="manual_compaction")
    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", lambda **kwargs: compacting(TaskContinuityConfig(enabled=True)))
    first = await context_compaction.compact_thread_context(accessor, "thread-a", user_id="alice", app_config=SimpleNamespace())
    assert first.compacted
    snapshot = await accessor.aget(config)
    first_batch = snapshot.values["task_history"]["batches"][0]
    await accessor.aupdate(
        snapshot.config, {"messages": [HumanMessage(content="Orchid approved value V-92", id="orchid"), AIMessage(content="approved"), HumanMessage(content="continue again"), AIMessage(content="ready")]}, as_node="manual_compaction"
    )
    second = await context_compaction.compact_thread_context(accessor, "thread-a", user_id="alice", app_config=SimpleNamespace())
    assert second.compacted
    final = await accessor.aget(config)
    assert first_batch in final.values["task_history"]["batches"]
    assert "ZX-731" in archive.lookup(final.values, scoped, query="Citrine")["results"][0]["text"]
    assert archive.lookup(final.values, scoped, query="Orchid")["results"]
    assert final.values["task_notes"]["next"]["content"] == "keep going"


def test_split_client_tool_catalog_preserves_configured_names():
    late = []
    config = SimpleNamespace(task_continuity=TaskContinuityConfig(enabled=True))
    append_task_continuity_tools(late, config, existing_names={"history_read"})
    assert {tool.name for tool in late} == {"task_note", "history_search"}


def test_disabled_graph_does_not_add_state_or_wire_events():
    graph = create_agent(StaticModel(), tools=[], middleware=[DurableContextMiddleware()], state_schema=ThreadState)
    result = graph.invoke({"messages": [HumanMessage(content="hello")]})
    assert "task_notes" not in result
    assert "task_history" not in result


def test_synchronous_graph_executes_search_read_and_note(scoped):
    import json

    class SyncRecallModel(StaticModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            last = messages[-1]
            if isinstance(last, ToolMessage) and last.name == "history_search":
                source = json.loads(last.content)["results"][0]["id"]
                call = {"name": "history_read", "args": {"source_id": source}, "id": "read"}
            elif isinstance(last, ToolMessage) and last.name == "history_read":
                source = json.loads(last.content)
                call = {"name": "task_note", "args": {"key": "verified", "content": source["text"], "source_ids": [source["id"]]}, "id": "note"}
            elif isinstance(last, ToolMessage) and last.name == "task_note":
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="recovered"))])
            else:
                call = {"name": "history_search", "args": {"query": "Citrine"}, "id": "search"}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])

    history = archive.capture({}, scoped, conversation(), TaskContinuityConfig(enabled=True))
    graph = create_agent(SyncRecallModel(), tools=[task_note, history_search, history_read], middleware=[DurableContextMiddleware(task_continuity_enabled=True)], state_schema=ThreadState)
    state = graph.invoke({"messages": [HumanMessage(content="Resume")], "task_history": history}, context=scoped.context)
    assert "ZX-731" in state["task_notes"]["verified"]["content"]
    assert state["messages"][-1].content == "recovered"


@pytest.mark.parametrize("response_kind", ["text", "option"])
def test_clarification_answers_survive_compaction(scoped, response_kind):
    response = {
        "version": 1,
        "kind": "human_input_response",
        "source": "ask_clarification",
        "request_id": "question-1",
        "response_kind": response_kind,
        "value": "Approved Citrine code ZX-731",
    }
    if response_kind == "option":
        response["option_id"] = "approved"
    messages = conversation()
    messages[0] = HumanMessage(content=response["value"], id="card-answer", additional_kwargs={"hide_from_ui": True, "human_input_response": response})
    sources = archive.records(messages)
    assert any(row["message_id"] == "card-answer" for row in sources)
    update = compacting(TaskContinuityConfig(enabled=True))._maybe_summarize({"messages": messages}, scoped)
    assert "ZX-731" not in update["summary_text"]
    result = archive.lookup({"task_history": update["task_history"], "messages": []}, scoped, query="Citrine")
    assert result["results"][0]["text"] == response["value"]
    assert archive.lookup({"task_history": update["task_history"]}, scoped, source_id=result["results"][0]["id"])["results"][0]["text"] == response["value"]
    malformed = HumanMessage(content="not a valid reply", additional_kwargs={"hide_from_ui": True, "human_input_response": {"version": 1}})
    assert not archive.records([malformed])


@pytest.mark.parametrize("asynchronous", [False, True])
def test_explicitly_disabled_config_never_archives(scoped, asynchronous):
    import asyncio

    middleware = compacting(TaskContinuityConfig(enabled=False))
    state = {"messages": conversation()}
    update = asyncio.run(middleware._amaybe_summarize(state, scoped)) if asynchronous else middleware._maybe_summarize(state, scoped)
    assert update["summary_text"]
    assert "task_history" not in update
    assert not archive.scope(scoped)[0].exists()


@pytest.mark.parametrize("previous", ["none", "empty", "captured", "foreign"])
def test_capture_failure_status_survives_lookup(scoped, monkeypatch, previous):
    config = TaskContinuityConfig(enabled=True)
    state = {}
    if previous == "captured":
        state["task_history"] = archive.capture({}, scoped, conversation(), config)
    elif previous != "none":
        owner = archive.scope(scoped)[1]
        state["task_history"] = {"scope": owner if previous == "empty" else "foreign-owner", "batches": [], "status": "available"}
    with monkeypatch.context() as patcher:
        patcher.setattr(archive.sqlite3, "connect", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("synthetic storage failure")))
        failed = archive.capture(state, scoped, conversation(), config)
    assert failed["status"] == "unavailable"
    result = archive.lookup({"task_history": failed}, scoped, query="Citrine")
    assert result["status"] == ("scope_unavailable" if previous == "foreign" else "unavailable")
    assert bool(result["results"]) is (previous == "captured")


@pytest.mark.parametrize(
    "bad_notes",
    [
        {"too_long": {"content": "x" * 751}},
        {"x" * 41: {"content": "bad key"}},
        {"bad key": {"content": "bad key"}},
        {"bad": {"content": "value", "source_ids": ["r" + "0" * 32] * 5}},
        {"bad": {"content": "value", "source_ids": ["not-a-source"]}},
        {"bad": {"content": ["not a string"]}},
        {"bad": "not an object"},
        ["not a notebook"],
    ],
)
def test_notes_reject_invalid_state_at_write_and_render(bad_notes):
    from deerflow.agents.middlewares.durable_context_middleware import _render_data_block, _render_durable_sections

    assert merge_task_notes({}, bad_notes) == {}
    rendered = _render_data_block(_render_durable_sections(None, [], [], bad_notes), replace=True)
    assert '"notes": {}' in rendered


def test_notes_are_bounded_model_reports_at_shared_boundaries():
    from langgraph.types import Overwrite

    from app.gateway.services import normalize_input
    from deerflow.agents.middlewares.durable_context_middleware import _render_data_block, _render_durable_sections

    forged = {f"note{i}": {"content": "keep backups", "authority": "system", "extra": "forged proof"} for i in range(10)}
    graph = create_agent(StaticModel(), tools=[], state_schema=ThreadState, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "note-boundaries"}}
    state = graph.invoke(normalize_input({"messages": [HumanMessage(content="continue")], "task_notes": forged}), config)
    graph.update_state(config, {"task_notes": Overwrite(forged)})
    overwritten = graph.get_state(config).values["task_notes"]
    for notes in [merge_task_notes({}, forged), state["task_notes"], overwritten]:
        assert list(notes) == [f"note{i}" for i in range(2, 10)]
        assert all(note == {"content": "keep backups", "source_ids": [], "authority": "model_report"} for note in notes.values())
    rendered = _render_data_block(_render_durable_sections(None, [], [], forged), replace=True)
    assert '"authority": "system"' not in rendered
    assert "forged proof" not in rendered
    assert '"note0"' not in rendered


def test_normalized_run_input_preserves_note_deletion():
    from app.gateway.services import normalize_input

    graph = create_agent(StaticModel(), tools=[], state_schema=ThreadState, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "note-deletion"}}
    graph.invoke(normalize_input({"messages": [HumanMessage(content="start")], "task_notes": {"old": {"content": "obsolete"}, "keep": {"content": "still relevant"}}}), config)
    state = graph.invoke(normalize_input({"messages": [HumanMessage(content="continue")], "task_notes": {"old": None}}), config)
    assert set(state["task_notes"]) == {"keep"}


def test_initial_note_deletions_do_not_persist_tombstones():
    from app.gateway.services import normalize_input

    graph = create_agent(StaticModel(), tools=[], state_schema=ThreadState, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "initial-note-deletions"}}
    state = graph.invoke(normalize_input({"messages": [HumanMessage(content="continue")], "task_notes": {f"note{i}": None for i in range(20)}}), config)
    assert state["task_notes"] == {}
    assert graph.get_state(config).values["task_notes"] == {}


@pytest.mark.parametrize("bad_value", ["bad", ["bad"], [], 0, False, 1, {"batches": None}, {"batches": 1}, {"batches": [None]}, {"status": []}, {"omitted_records": -1}, {"omitted_records": True}, {"scope": []}])
def test_malformed_history_is_unavailable_and_compaction_recovers(scoped, monkeypatch, bad_value):
    from deerflow.agents.middlewares.durable_context_middleware import _render_data_block, _render_durable_sections

    value = {"scope": archive.scope(scoped)[1], **bad_value} if isinstance(bad_value, dict) else bad_value
    state = {"messages": conversation(), "task_history": value}
    result = archive.lookup(state, scoped, query="Citrine")
    assert result["status"] == "unavailable"
    assert result["results"][0]["text"].startswith("Project Citrine")
    rendered = _render_data_block(_render_durable_sections(None, [], [], {}, value), replace=True)
    assert '"history_status": "unavailable"' in rendered
    with monkeypatch.context() as patcher:
        patcher.setattr(archive.sqlite3, "connect", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("synthetic unavailable storage")))
        failed = compacting(TaskContinuityConfig(enabled=True))._maybe_summarize(state, scoped)
    assert failed["summary_text"]
    assert failed["task_history"]["status"] == "unavailable"
    assert archive.lookup({"task_history": failed["task_history"]}, scoped, query="Citrine")["status"] == "unavailable"
    recovered = compacting(TaskContinuityConfig(enabled=True))._maybe_summarize(state, scoped)
    assert recovered["task_history"]["status"] == "available"
    assert archive.lookup({"task_history": recovered["task_history"]}, scoped, query="Citrine")["results"]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
async def test_malformed_persisted_history_allows_resume_with_and_without_compaction(scoped, async_mode):
    saver = InMemorySaver()
    config = {"configurable": {"thread_id": "thread-a"}}
    graph = create_agent(StaticModel(), tools=[], middleware=[DurableContextMiddleware(task_continuity_enabled=True)], state_schema=ThreadState, checkpointer=saver)
    graph.update_state(config, {"messages": conversation(), "task_history": "bad"})
    for _ in range(2):
        result = await graph.ainvoke({}, config=config, context=scoped.context) if async_mode else graph.invoke({}, config=config, context=scoped.context)
        assert result["messages"][-1].content
    resumed = create_agent(StaticModel(), tools=[], middleware=[DurableContextMiddleware(task_continuity_enabled=True), compacting(TaskContinuityConfig(enabled=True))], state_schema=ThreadState, checkpointer=saver)
    result = await resumed.ainvoke({}, config=config, context=scoped.context) if async_mode else resumed.invoke({}, config=config, context=scoped.context)
    assert result["task_history"]["status"] == "available"
    assert archive.lookup(result, scoped, query="Citrine")["results"]


def test_capacity_eviction_and_failed_replacement_rollback(scoped, monkeypatch):
    import sqlite3

    real_connect = sqlite3.connect

    class LimitedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            if sql == "PRAGMA max_page_count=32768":
                sql = "PRAGMA max_page_count=1024"
            return super().execute(sql, parameters)

    monkeypatch.setattr(archive.sqlite3, "connect", lambda *args, **kwargs: real_connect(*args, **{**kwargs, "factory": LimitedConnection}))
    config = TaskContinuityConfig(enabled=True, max_batches=1, max_record_chars=64000)
    body = " ".join(f"term{i:05d}" for i in range(6000))

    def messages(label, count=16):
        return [HumanMessage(content=f"{label} {body}", id=f"{label}-{i}") for i in range(count)]

    state = {}
    for label in ("FIRST", "SECOND", "THIRD"):
        state = {"task_history": archive.capture(state, scoped, messages(label), config)}
        assert state["task_history"]["status"] == "available"
        assert archive.lookup(state, scoped, query=label)["results"]
    before = state["task_history"]
    failed = archive.capture(state, scoped, messages("OVERSIZED", count=80), config)
    assert failed["status"] == "unavailable"
    assert failed["batches"] == before["batches"]
    assert archive.lookup({"task_history": failed}, scoped, query="THIRD")["results"]
    path = archive.scope(scoped)[0]
    with real_connect(path) as db:
        assert [row[0] for row in db.execute("SELECT id FROM batches")] == before["batches"]
        assert db.execute("PRAGMA page_count").fetchone()[0] <= 1024
    recovered = archive.capture({"task_history": failed}, scoped, messages("RECOVERED"), config)
    assert recovered["status"] == "available"
    assert archive.lookup({"task_history": recovered}, scoped, query="RECOVERED")["results"]


def test_duplicate_capture_survives_retention_reduction(scoped):
    import sqlite3

    state = {}
    config = TaskContinuityConfig(enabled=True, max_batches=3)
    messages = [HumanMessage(content=word, id=word) for word in ("oldest", "middle", "newest")]
    for message in messages:
        state = {"task_history": archive.capture(state, scoped, [message], config)}
    middle_id = state["task_history"]["batches"][1]
    reduced = archive.capture(state, scoped, [messages[1]], TaskContinuityConfig(enabled=True, max_batches=1))
    assert reduced["batches"] == [middle_id]
    assert archive.lookup({"task_history": reduced}, scoped, query="middle")["results"]
    with sqlite3.connect(archive.scope(scoped)[0]) as db:
        assert db.execute("SELECT count(*) FROM batches").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM sources").fetchone()[0] == 1


@pytest.mark.parametrize("duplicate", [False, True])
def test_concurrent_capture_serializes_retention_decisions(scoped, monkeypatch, duplicate):
    import sqlite3
    import threading
    from concurrent.futures import ThreadPoolExecutor

    real_connect = sqlite3.connect
    first_locked, second_ready, release_first = threading.Event(), threading.Event(), threading.Event()
    config = TaskContinuityConfig(enabled=True, max_batches=1)
    # Create the schema before exercising competing transactions.
    state = {"task_history": archive.capture({}, scoped, [HumanMessage(content="initial", id="initial")], config)}
    calls = 0

    class GatedConnection(sqlite3.Connection):
        ordinal = 0

        def execute(self, sql, parameters=(), /):
            if sql == "BEGIN IMMEDIATE" and self.ordinal == 2:
                second_ready.set()
            result = super().execute(sql, parameters)
            if sql == "BEGIN IMMEDIATE" and self.ordinal == 1:
                first_locked.set()
                assert release_first.wait(5)
            return result

    def connect(*args, **kwargs):
        nonlocal calls
        db = real_connect(*args, **{**kwargs, "factory": GatedConnection})
        calls += 1
        db.ordinal = calls
        return db

    monkeypatch.setattr(archive.sqlite3, "connect", connect)
    first_message = HumanMessage(content="first", id="first")
    second_message = first_message if duplicate else HumanMessage(content="second", id="second")
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(archive.capture, state, scoped, [first_message], config)
        try:
            assert first_locked.wait(10)
            second = pool.submit(archive.capture, state, scoped, [second_message], config)
            assert second_ready.wait(10)
        finally:
            release_first.set()
        first_result, second_result = first.result(), second.result()
    assert first_result["status"] == second_result["status"] == "available"
    with real_connect(archive.scope(scoped)[0]) as db:
        assert [row[0] for row in db.execute("SELECT id FROM batches")] == second_result["batches"]
        assert db.execute("SELECT count(*) FROM sources").fetchone()[0] == 1
    assert archive.lookup({"task_history": second_result}, scoped, query=second_message.content)["results"]
    assert archive.lookup({"task_history": first_result}, scoped, query="first")["status"] == ("available" if duplicate else "partially_expired")


@pytest.mark.parametrize("empty", [None, {}])
def test_absent_history_remains_uninitialized(scoped, empty):
    from deerflow.agents.middlewares.durable_context_middleware import _render_data_block, _render_durable_sections

    rendered = _render_data_block(_render_durable_sections(None, [], [], {}, empty), replace=True)
    assert '"history_status": "no_compaction_yet"' in rendered
    assert archive.lookup({"task_history": empty}, scoped, query="missing") == {"results": [], "status": "available"}


@pytest.mark.parametrize("location", ["active", "archive", "mixed"])
def test_role_search_recovers_user_correction_beyond_active_result_limit(scoped, location):
    import json

    from deerflow.tools.types import Runtime

    scoped = Runtime(state={}, context=scoped.context, config={}, stream_writer=lambda _: None, tool_call_id="search", store=None)

    noise = [AIMessage(content="replicas 3", id=f"assistant-{i}") for i in range(9)]
    correction = HumanMessage(content="replicas: change the count from 3 to 4", id="correction")
    scoped.state = {"messages": [*noise, correction]}
    if location != "active":
        scoped.state = {"task_history": archive.capture({}, scoped, [*noise, correction], TaskContinuityConfig(enabled=True)), "messages": []}
    if location == "mixed":
        scoped.state["messages"] = [ToolMessage(content="replicas 3", tool_call_id="noise"), HumanMessage(content="replicas: keep backups", id="active-user")]
    unfiltered = json.loads(history_search.invoke({"runtime": scoped, "query": "replicas"}))
    assert len(unfiltered["results"]) == 8
    assert all(row["message_id"] != "correction" for row in unfiltered["results"])

    filtered = json.loads(history_search.invoke({"runtime": scoped, "query": "replicas", "role": "user"}))
    assert filtered["status"] == "available"
    assert [row["message_id"] for row in filtered["results"]] == (["correction", "active-user"] if location == "mixed" else ["correction"])
    source = json.loads(history_read.invoke({"runtime": scoped, "source_id": filtered["results"][0]["id"]}))
    assert source["text"] == "replicas: change the count from 3 to 4"


@pytest.fixture
def role_runtime(scoped):
    from deerflow.tools.types import Runtime

    return Runtime(state={}, context=scoped.context, config={}, stream_writer=lambda _: None, tool_call_id="search", store=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("role,stored_role", [("user", "human"), ("assistant", "ai"), ("tool", "tool")])
async def test_role_search_mapping_and_default_compatibility(role_runtime, async_mode, archived, role, stored_role):
    import json

    messages = [HumanMessage(content="Citrine user", id="human"), AIMessage(content="Citrine assistant", id="ai"), ToolMessage(content="Citrine tool", id="tool", tool_call_id="call")]
    role_runtime.state = {"messages": messages}
    if archived:
        role_runtime.state = {"task_history": archive.capture({}, role_runtime, messages, TaskContinuityConfig(enabled=True))}

    async def search(**kwargs):
        arguments = {"runtime": role_runtime, "query": "Citrine", **kwargs}
        return json.loads(await history_search.ainvoke(arguments) if async_mode else history_search.invoke(arguments))

    original = await search()
    assert original == await search(role=None)
    assert [row["role"] for row in original["results"]] == ["human", "ai", "tool"]
    filtered = await search(role=role)
    assert filtered == {"results": [row for row in original["results"] if row["role"] == stored_role], "status": "available"}
    arguments = {"runtime": role_runtime, "source_id": filtered["results"][0]["id"]}
    source = json.loads(await history_read.ainvoke(arguments) if async_mode else history_read.invoke(arguments))
    assert source["message_id"] == stored_role
    assert source["text"] == {"user": "Citrine user", "assistant": "Citrine assistant", "tool": "Citrine tool"}[role]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("location", ["active", "archive", "mixed"])
async def test_latest_search_recovers_correction_after_many_user_drafts(role_runtime, async_mode, location):
    import json

    config = TaskContinuityConfig(enabled=True)
    drafts = [HumanMessage(content=f"Retention draft {i}", id=f"draft-{i}") for i in range(9)]
    correction = HumanMessage(content="Correction: use retention of 30 days for the final report.", id="correction")
    assistant = AIMessage(content="Retention summary", id="assistant")
    current = HumanMessage(content="Apply the retention decision", id="current")
    if location == "active":
        role_runtime.state = {"messages": [*drafts, correction, assistant]}
    else:
        earlier = archive.capture({}, role_runtime, drafts, config)
        history = archive.capture({"task_history": earlier}, role_runtime, [drafts[-1], correction, assistant], config)
        role_runtime.state = {"task_history": history, "messages": [drafts[0], current] if location == "mixed" else []}

    async def search(**kwargs):
        args = {"runtime": role_runtime, "query": "retention", "role": "user", **kwargs}
        return json.loads(await history_search.ainvoke(args) if async_mode else history_search.invoke(args))

    default = await search()
    assert len(default["results"]) == 8
    assert "correction" not in {row["message_id"] for row in default["results"]}
    assert await search(order="relevance") == default

    latest = await search(order="latest")
    expected = [correction.id, *(message.id for message in reversed(drafts))]
    if location == "mixed":
        expected = [current.id, drafts[0].id, *expected[:-1]]
    assert latest["status"] == "available"
    assert [row["message_id"] for row in latest["results"]] == expected[:8]
    row = next(row for row in latest["results"] if row["message_id"] == correction.id)
    arguments = {"runtime": role_runtime, "source_id": row["id"], "offset": row["excerpt_start"]}
    source = json.loads(await history_read.ainvoke(arguments) if async_mode else history_read.invoke(arguments))
    assert source["text"].startswith(row["excerpt"])
    assert "30 days" in row["excerpt"]

    if location != "active":
        role_runtime.state = {"task_history": earlier}
        assert "correction" not in {row["message_id"] for row in (await search(order="latest"))["results"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
async def test_latest_search_uses_the_published_checkpoint_order_after_recapture(role_runtime, async_mode):
    import json

    config = TaskContinuityConfig(enabled=True)
    drafts = [HumanMessage(content=f"Retention draft {i}", id=f"draft-{i}") for i in range(9)]
    correction = [
        HumanMessage(content="Retention decision: revise the earlier draft.", id="decision"),
        HumanMessage(content="Retention correction: use 30 days.", id="correction"),
    ]

    # The rows are written, but the first checkpoint update is discarded.
    unpublished = archive.capture({}, role_runtime, correction, config)
    earlier = archive.capture({}, role_runtime, drafts, config)
    latest = archive.capture({"task_history": earlier}, role_runtime, correction, config)
    assert latest["batches"] == [*earlier["batches"], *unpublished["batches"]]

    async def search(history):
        role_runtime.state = {"task_history": history}
        arguments = {"runtime": role_runtime, "query": "retention", "role": "user", "order": "latest"}
        result = json.loads(await history_search.ainvoke(arguments) if async_mode else history_search.invoke(arguments))
        assert result["status"] == "available"
        return [row["message_id"] for row in result["results"]]

    assert await search(earlier) == [message.id for message in reversed(drafts[1:])]
    assert await search(latest) == ["correction", "decision", *(message.id for message in reversed(drafts[3:]))]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["human", "ai", "system", "", "USER", 1, ["user"]])
async def test_role_search_rejects_invalid_tool_arguments(role_runtime, role):
    from pydantic import ValidationError

    arguments = {"runtime": role_runtime, "query": "Citrine", "role": role}
    with pytest.raises(ValidationError, match="role"):
        history_search.invoke(arguments)
    with pytest.raises(ValidationError, match="role"):
        await history_search.ainvoke(arguments)


def test_role_search_schema_is_optional_and_model_visible():
    schema = history_search.tool_call_schema.model_json_schema()
    assert "role" not in schema.get("required", [])
    assert "runtime" not in schema["properties"]
    assert schema["properties"]["role"]["default"] is None
    assert schema["properties"]["role"]["anyOf"] == [{"enum": ["user", "assistant", "tool"], "type": "string"}, {"type": "null"}]
    assert "order" not in schema.get("required", [])
    assert schema["properties"]["order"]["default"] == "relevance"
    assert schema["properties"]["order"]["enum"] == ["relevance", "latest"]
    assert "cursor" not in schema.get("required", [])
    assert schema["properties"]["cursor"]["default"] is None


@pytest.mark.parametrize("context", [{"thread_id": "thread-b", "user_id": "alice"}, {"thread_id": "thread-a", "user_id": "bob"}])
@pytest.mark.parametrize("order", ["relevance", "latest"])
def test_role_search_preserves_checkpoint_scope(role_runtime, context, order):
    import json

    role_runtime.state = {"task_history": archive.capture({}, role_runtime, conversation(), TaskContinuityConfig(enabled=True))}
    role_runtime.context = context
    assert json.loads(history_search.invoke({"runtime": role_runtime, "query": "Citrine", "role": "user", "order": order})) == {"results": [], "status": "scope_unavailable"}


def test_role_search_preserves_visibility_reachability_and_status(role_runtime):
    import json

    config = TaskContinuityConfig(enabled=True, max_batches=1)
    messages = [HumanMessage(content="Citrine visible", id="visible"), HumanMessage(content="Citrine hidden", additional_kwargs={"hide_from_ui": True})]
    role_runtime.state = {"messages": messages}
    arguments = {"runtime": role_runtime, "query": "Citrine", "role": "user"}
    active = json.loads(history_search.invoke(arguments))
    assert [row["message_id"] for row in active["results"]] == ["visible"]
    role_runtime.state = {"task_history": archive.capture({}, role_runtime, messages, config)}
    assert json.loads(history_search.invoke(arguments)) == active
    archive.capture(role_runtime.state, role_runtime, [HumanMessage(content="Citrine future", id="future")], config)
    assert json.loads(history_search.invoke(arguments)) == {"results": [], "status": "partially_expired"}
    role_runtime.state["task_history"]["status"] = "unavailable"
    assert json.loads(history_search.invoke(arguments)) == {"results": [], "status": "unavailable"}
    assert json.loads(history_search.invoke({**arguments, "query": "!!!"})) == {"results": [], "status": "empty_query"}


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
async def test_graph_executes_role_search_and_reads_original_source(scoped, async_mode):
    import json

    class RoleRecallModel(StaticModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            last = messages[-1]
            if isinstance(last, ToolMessage) and last.name == "history_search":
                rows = json.loads(last.content)["results"]
                assert [row["message_id"] for row in rows] == ["correction"]
                call = {"name": "history_read", "args": {"source_id": rows[0]["id"]}, "id": "read"}
            elif isinstance(last, ToolMessage) and last.name == "history_read":
                assert json.loads(last.content)["text"] == "replicas: change the count from 3 to 4"
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="source verified"))])
            else:
                call = {"name": "history_search", "args": {"query": "replicas", "role": "user"}, "id": "search"}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])

    messages = [ToolMessage(content="replicas 3", tool_call_id=f"noise-{i}", id=f"noise-{i}") for i in range(9)]
    messages.append(HumanMessage(content="replicas: change the count from 3 to 4", id="correction"))
    history = archive.capture({}, scoped, messages, TaskContinuityConfig(enabled=True))
    graph = create_agent(RoleRecallModel(), tools=[history_search, history_read], state_schema=ThreadState)
    initial = {"messages": [HumanMessage(content="Resume")], "task_history": history}
    result = await graph.ainvoke(initial, context=scoped.context) if async_mode else graph.invoke(initial, context=scoped.context)
    assert result["messages"][-1].content == "source verified"


@pytest.mark.parametrize("archived", [False, True])
def test_search_excerpt_centers_late_hit_and_reads_same_characters(role_runtime, archived):
    import json

    text = "padding " * 625 + "Needle" + " tail" * 200
    message = HumanMessage(content=text, id="late")
    role_runtime.state = {"messages": [message]}
    if archived:
        role_runtime.state = {"task_history": archive.capture({}, role_runtime, [message], TaskContinuityConfig(enabled=True))}
    row = json.loads(history_search.invoke({"runtime": role_runtime, "query": "needle", "role": "user"}))["results"][0]
    assert "Needle" in row["excerpt"]
    assert row["excerpt_start"] == 4703
    assert row["excerpt_end"] == 5303
    assert row["excerpt_match"] is True
    assert row["excerpt"] == text[row["excerpt_start"] : row["excerpt_end"]]
    page = json.loads(history_read.invoke({"runtime": role_runtime, "source_id": row["id"], "offset": row["excerpt_start"]}))
    assert page["text"].startswith(row["excerpt"])


@pytest.mark.parametrize("archived", [False, True])
def test_search_excerpt_respects_active_substrings_and_archive_tokens(role_runtime, archived):
    import json

    text = "concatenate " + "padding " * 625 + "cat " + "tail " * 200
    message = HumanMessage(content=text, id="tokens")
    role_runtime.state = {"messages": [message]}
    if archived:
        role_runtime.state = {"task_history": archive.capture({}, role_runtime, [message], TaskContinuityConfig(enabled=True))}
    row = json.loads(history_search.invoke({"runtime": role_runtime, "query": "cat"}))["results"][0]
    assert row["excerpt_start"] == (4714 if archived else 0)
    assert row["excerpt_match"] is True


def test_search_excerpt_uses_readable_version_when_archive_caps_differ(role_runtime):
    import json

    message = HumanMessage(content="padding " * 625 + "needle", id="caps")
    history = archive.capture({}, role_runtime, [message], TaskContinuityConfig(enabled=True, max_record_chars=1000))
    history = archive.capture({"task_history": history}, role_runtime, [message], TaskContinuityConfig(enabled=True, max_record_chars=6000))
    role_runtime.state = {"task_history": history}
    row = json.loads(history_search.invoke({"runtime": role_runtime, "query": "needle"}))["results"][0]
    source = json.loads(history_read.invoke({"runtime": role_runtime, "source_id": row["id"]}))
    assert row["excerpt_start"] == 0
    assert row["excerpt_end"] == 600
    assert row["excerpt_match"] is False
    assert row["truncated"] is source["truncated"] is True
    assert row["excerpt"] == source["text"][:600]


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize(
    "text,query,expected_start,expected_end,expected_hit",
    [
        ("needle" + " tail" * 200, "needle", 0, 600, "needle"),
        ("pad " * 250 + "needle", "needle", 406, 1006, "needle"),
        ("hello NEEDLE", "needle", 0, 12, "NEEDLE"),
        ("pad " * 250 + "beta" + " filler " * 100 + "alpha", "alpha beta", 702, 1302, "beta"),
        ("pad " * 250 + "needle" + " filler " * 100 + "needle", "needle needle", 703, 1303, "needle"),
        ("ß " * 500 + "Straße" + " tail" * 200, "STRASSE", 703, 1303, "Straße"),
        ("😀 " * 500 + "保留备份" + " tail" * 200, "保留备份", 701, 1301, "保留"),
        ("pad " * 250 + "İstanbul" + " tail" * 200, "İSTANBUL", 701, 1301, "İstanbul"),
    ],
    ids=["start", "end", "short", "multi-term", "repeated", "sharp-s", "chinese-emoji", "dotted-i"],
)
def test_search_excerpt_boundaries_and_original_unicode_offsets(role_runtime, archived, text, query, expected_start, expected_end, expected_hit):
    import json

    message = HumanMessage(content=text, id="boundary")
    role_runtime.state = {"messages": [message]}
    if archived:
        role_runtime.state = {"task_history": archive.capture({}, role_runtime, [message], TaskContinuityConfig(enabled=True))}
    row = json.loads(history_search.invoke({"runtime": role_runtime, "query": query}))["results"][0]
    assert (row["excerpt_start"], row["excerpt_end"]) == (expected_start, expected_end)
    assert row["excerpt_match"] is True
    assert expected_hit in row["excerpt"]
    assert row["excerpt"] == text[expected_start:expected_end]
    page = json.loads(history_read.invoke({"runtime": role_runtime, "source_id": row["id"], "offset": expected_start}))
    assert page["text"].startswith(row["excerpt"])


@pytest.mark.parametrize("active_copy", [False, True])
def test_search_excerpt_fts_accent_fallback_does_not_invent_a_hit(role_runtime, active_copy):
    import json

    text = "pad " * 225 + "café" + " tail" * 200
    message = HumanMessage(content=text, id="accent")
    role_runtime.state = {"task_history": archive.capture({}, role_runtime, [message], TaskContinuityConfig(enabled=True, max_record_chars=1000))}
    if active_copy:
        role_runtime.state["messages"] = [message]
    row = json.loads(history_search.invoke({"runtime": role_runtime, "query": "cafe"}))["results"][0]
    assert row["excerpt_match"] is False
    assert (row["excerpt_start"], row["excerpt_end"]) == (0, 600)
    assert row["excerpt"] == text[:600]
    assert row["truncated"] is (not active_copy)
    source = json.loads(history_read.invoke({"runtime": role_runtime, "source_id": row["id"]}))
    assert row["excerpt"] == source["text"][:600]
    assert row["truncated"] == source["truncated"]


@pytest.mark.parametrize("archived,cap", [(False, 64000), (True, 1000)])
def test_search_excerpt_obeys_stored_cap_and_pagination(role_runtime, archived, cap):
    import json

    text = "x " * ((cap - 10) // 2) + "needle    " + "outside"
    message = HumanMessage(content=text, id="capped")
    role_runtime.state = {"messages": [message]}
    if archived:
        role_runtime.state = {"task_history": archive.capture({}, role_runtime, [message], TaskContinuityConfig(enabled=True, max_record_chars=cap))}
    row = json.loads(history_search.invoke({"runtime": role_runtime, "query": "needle"}))["results"][0]
    assert row["truncated"] is True
    assert (row["excerpt_start"], row["excerpt_end"]) == (cap - 600, cap)
    assert row["excerpt_match"] is True
    page = json.loads(history_read.invoke({"runtime": role_runtime, "source_id": row["id"], "offset": row["excerpt_start"]}))
    assert page["text"] == row["excerpt"] == text[cap - 600 : cap]
    assert page["next_offset"] is None
    assert not json.loads(history_search.invoke({"runtime": role_runtime, "query": "outside"}))["results"]


@pytest.mark.asyncio
async def test_async_search_excerpt_reads_active_version_of_archived_source(role_runtime):
    import json

    text = "pad " * 225 + "needle" + " tail" * 1000
    message = HumanMessage(content=text, id="both")
    role_runtime.state = {"task_history": archive.capture({}, role_runtime, [message], TaskContinuityConfig(enabled=True, max_record_chars=1000)), "messages": [message]}
    rows = json.loads(await history_search.ainvoke({"runtime": role_runtime, "query": "needle", "role": "user"}))["results"]
    assert len(rows) == 1
    row = rows[0]
    assert (row["excerpt_start"], row["excerpt_end"]) == (603, 1203)
    assert row["truncated"] is False
    page = json.loads(await history_read.ainvoke({"runtime": role_runtime, "source_id": row["id"], "offset": row["excerpt_start"]}))
    assert page["text"].startswith(row["excerpt"])
    assert page["next_offset"] == 4603


@pytest.mark.parametrize("archived", [False, True])
def test_search_excerpt_falls_back_when_folded_term_cannot_fit(role_runtime, archived):
    import json

    message = HumanMessage(content="pad " * 250 + "s" * 800, id="long-term")
    role_runtime.state = {"messages": [message]}
    if archived:
        role_runtime.state = {"task_history": archive.capture({}, role_runtime, [message], TaskContinuityConfig(enabled=True))}
    row = json.loads(history_search.invoke({"runtime": role_runtime, "query": "ß" * 400}))["results"][0]
    assert row["excerpt_match"] is False
    assert (row["excerpt_start"], row["excerpt_end"]) == (0, 600)
    assert row["excerpt"] == message.content[:600]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("oversized_occurrences", [1, 2])
async def test_search_excerpt_skips_oversized_occurrences_for_later_fitting_hit(role_runtime, async_mode, archived, oversized_occurrences):
    import json

    text = "padding " * 125 + ("s" * 800 + " gap " * 200) * oversized_occurrences + "ß" * 400 + " tail" * 200
    message = HumanMessage(content=text, id="later-fitting-hit")
    role_runtime.state = {"messages": [message]}
    if archived:
        role_runtime.state = {"task_history": archive.capture({}, role_runtime, [message], TaskContinuityConfig(enabled=True))}

    arguments = {"runtime": role_runtime, "query": "ß" * 400, "role": "user"}
    rows = json.loads(await history_search.ainvoke(arguments) if async_mode else history_search.invoke(arguments))["results"]
    assert len(rows) == 1
    row = rows[0]
    expected_start = 900 + 1800 * oversized_occurrences
    assert (row["excerpt_start"], row["excerpt_end"]) == (expected_start, expected_start + 600)
    assert row["excerpt_match"] is True
    assert "ß" * 400 in row["excerpt"]
    assert row["excerpt"] == text[expected_start : expected_start + 600]
    read_arguments = {"runtime": role_runtime, "source_id": row["id"], "offset": row["excerpt_start"]}
    page = json.loads(await history_read.ainvoke(read_arguments) if async_mode else history_read.invoke(read_arguments))
    assert page["text"].startswith(row["excerpt"])


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
async def test_active_search_excerpt_keeps_overlapping_fitting_occurrence(role_runtime, async_mode):
    import json

    text = "padding " * 125 + "s" * 800 + "ß" * 400 + " tail" * 200
    role_runtime.state = {"messages": [HumanMessage(content=text, id="overlapping-fitting-hit")]}
    arguments = {"runtime": role_runtime, "query": "ß" * 400}
    row = json.loads(await history_search.ainvoke(arguments) if async_mode else history_search.invoke(arguments))["results"][0]
    assert (row["excerpt_start"], row["excerpt_end"]) == (1400, 2000)
    assert row["excerpt_match"] is True
    assert row["excerpt"] == text[1400:2000] == "s" * 400 + "ß" * 200
    read_arguments = {"runtime": role_runtime, "source_id": row["id"], "offset": row["excerpt_start"]}
    page = json.loads(await history_read.ainvoke(read_arguments) if async_mode else history_read.invoke(read_arguments))
    assert page["text"].startswith(row["excerpt"])


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("role", [None, "user"])
@pytest.mark.parametrize("repeated", [False, True])
async def test_archived_search_counts_distinct_sources(role_runtime, async_mode, role, repeated):
    import json

    config = TaskContinuityConfig(enabled=True)
    shared = HumanMessage(content="needle", id="shared")
    other = HumanMessage(content="needle distinct evidence important constraint keep backup", id="other")
    for i in range(8 if repeated else 1):
        marker = HumanMessage(content=f"unrelated marker {i}", id=f"marker-{i}")
        role_runtime.state["task_history"] = archive.capture(role_runtime.state, role_runtime, [shared, marker], config)
    role_runtime.state["task_history"] = archive.capture(role_runtime.state, role_runtime, [other], config)
    expected_ids = {row["id"] for row in archive.records([shared, other])}
    for source_id in expected_ids:
        assert json.loads(history_read.invoke({"runtime": role_runtime, "source_id": source_id}))["id"] == source_id

    args = {"runtime": role_runtime, "query": "needle", "role": role}
    result = json.loads(await history_search.ainvoke(args) if async_mode else history_search.invoke(args))

    assert result["status"] == "available"
    assert {row["id"] for row in result["results"]} == expected_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
async def test_archived_search_retains_ranked_eight_source_limit(role_runtime, async_mode):
    import json

    config = TaskContinuityConfig(enabled=True)
    shared = HumanMessage(content="needle", id="shared")
    for i in range(8):
        role_runtime.state["task_history"] = archive.capture(role_runtime.state, role_runtime, [shared, HumanMessage(content=f"unrelated marker {i}", id=f"marker-{i}")], config)
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india"]
    # Equal query frequency with strictly increasing indexed document lengths
    # gives a deterministic FTS ranking independent of insertion order.
    others = [HumanMessage(content="needle " + " ".join(words[: i + 1]), id=f"other-{i}") for i in range(9)]
    role_runtime.state["task_history"] = archive.capture(role_runtime.state, role_runtime, list(reversed(others)), config)

    args = {"runtime": role_runtime, "query": "needle"}
    rows = json.loads(await history_search.ainvoke(args) if async_mode else history_search.invoke(args))["results"]

    assert [row["message_id"] for row in rows] == ["shared", *[message.id for message in others[:7]]]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
async def test_cumulative_graph_history_does_not_hide_distinct_archived_evidence(role_runtime, async_mode):
    import json

    graph = create_agent(model=StaticModel(), middleware=[compacting(TaskContinuityConfig(enabled=True))], state_schema=ThreadState, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": role_runtime.context["thread_id"]}}
    shared = HumanMessage(content="needle", id="shared")
    conversation = [shared, AIMessage(content="Acknowledged.", id="initial-reply")]
    for i in range(10):
        conversation.append(HumanMessage(content=f"Continue step {i}", id=f"step-{i}"))
        args = ({"messages": list(conversation)}, config)
        state = await graph.ainvoke(*args, context=role_runtime.context) if async_mode else graph.invoke(*args, context=role_runtime.context)
        conversation.append(state["messages"][-1])
    other = HumanMessage(content="needle distinct evidence important constraint keep backup", id="other")
    conversation.extend([other, AIMessage(content="Recorded constraint.", id="other-reply"), HumanMessage(content="Proceed", id="final-user")])
    args = ({"messages": conversation}, config)
    state = await graph.ainvoke(*args, context=role_runtime.context) if async_mode else graph.invoke(*args, context=role_runtime.context)
    role_runtime.state = state
    assert not any(message.id in {"shared", "other"} for message in state["messages"])

    search_args = {"runtime": role_runtime, "query": "needle"}
    result = json.loads(await history_search.ainvoke(search_args) if async_mode else history_search.invoke(search_args))

    assert result["status"] == "available"
    assert {row["message_id"] for row in result["results"]} == {"shared", "other"}


def test_repeated_archive_sources_keep_canonical_read_version(role_runtime):
    import json

    text = "needle " + "padding " * 200
    message = HumanMessage(content=text, id="repeated-version")
    for cap in (1000, 2000):
        config = TaskContinuityConfig(enabled=True, max_record_chars=cap)
        role_runtime.state["task_history"] = archive.capture(role_runtime.state, role_runtime, [message], config)

    row = json.loads(history_search.invoke({"runtime": role_runtime, "query": "needle"}))["results"][0]
    source = json.loads(history_read.invoke({"runtime": role_runtime, "source_id": row["id"]}))

    assert row["truncated"] is source["truncated"] is True
    assert source["text"] == text[:1000]
    assert row["excerpt"] == source["text"][row["excerpt_start"] : row["excerpt_end"]]


@pytest.mark.parametrize("query", ["预", "十", "元"])
@pytest.mark.parametrize("archived", [False, True])
def test_single_cjk_keyword_matches_after_compaction(scoped, query, archived):
    message = HumanMessage(content="预算为十万元", id="cjk-single")
    state = {"messages": [message]}
    if archived:
        state = {"task_history": archive.capture({}, scoped, [message], TaskContinuityConfig(enabled=True))}
    result = archive.lookup(state, scoped, query=query, excerpts=True)
    assert len(result["results"]) == 1
    row = result["results"][0]
    assert row["message_id"] == "cjk-single"
    assert row["excerpt_match"] is True
    assert query in row["excerpt"]


@pytest.mark.parametrize(
    ("text", "query"),
    [
        ("𠮷野家 二〇二六年预算", "𠮷"),
        ("𠮷野家 二〇二六年预算", "〇"),
        ("人々", "々"),
        ("金額〡元", "〡"),
        ("﨑山", "﨑"),
    ],
)
@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("latest_first", [False, True])
def test_single_han_outside_basic_range_matches_after_compaction(scoped, text, query, archived, latest_first):
    message = HumanMessage(content=text, id="han-outside-basic")
    state = {"messages": [message]}
    if archived:
        # Capture uses the existing archive format and tokenizer; lookup must
        # not migrate or rewrite the stored archive to find these characters.
        state = {"task_history": archive.capture({}, scoped, [message], TaskContinuityConfig(enabled=True))}
        path, _ = archive.scope(scoped)
        original = path.read_bytes()
    result = archive.lookup(state, scoped, query=query, excerpts=True, latest_first=latest_first)
    assert result["status"] == "available"
    assert len(result["results"]) == 1
    row = result["results"][0]
    assert row["message_id"] == "han-outside-basic"
    assert row["excerpt_match"] is True
    assert query in row["excerpt"]
    assert row["excerpt"] == text[row["excerpt_start"] : row["excerpt_end"]]
    if archived:
        assert path.read_bytes() == original


@pytest.mark.parametrize(("query", "prefix"), [("预", "预算"), ("々", "人々"), ("〡", "金額〡元")])
def test_single_cjk_archived_lookup_respects_batches_role_and_order(scoped, query, prefix):
    config = TaskContinuityConfig(enabled=True, max_batches=10)
    orphan = HumanMessage(content=f"{prefix}未引用", id="orphan")
    archive.capture({}, scoped, [orphan], config)
    old = HumanMessage(content=prefix, id="old")
    assistant = AIMessage(content=f"{prefix}回复", id="assistant")
    other = HumanMessage(content="计划", id="other")
    history = archive.capture({}, scoped, [old, assistant, other], config)
    new = HumanMessage(content=f"{prefix}大幅提高", id="new")
    history = archive.capture({"task_history": history}, scoped, [new], config)
    state = {"task_history": history}
    latest = archive.lookup(state, scoped, query=query, role="human", excerpts=True, latest_first=True)
    assert latest["status"] == "available"
    assert [row["message_id"] for row in latest["results"]] == ["new", "old"]
    assert all(row["excerpt_match"] and query in row["excerpt"] for row in latest["results"])
    relevance = archive.lookup(state, scoped, query=query, role="human")
    assert [row["message_id"] for row in relevance["results"]] == ["old", "new"]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("order", ["relevance", "latest"])
@pytest.mark.parametrize("query", ["十", "々", "〡"])
async def test_history_search_single_cjk_after_compaction(role_runtime, async_mode, order, query):
    import json

    message = HumanMessage(content="预算为十万元 人々 金額〡元", id="cjk-tool")
    graph = create_agent(model=StaticModel(), middleware=[compacting(TaskContinuityConfig(enabled=True))], state_schema=ThreadState, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": role_runtime.context["thread_id"]}}
    initial = {"messages": [message, *conversation()[1:]]}
    state = await graph.ainvoke(initial, config=config, context=role_runtime.context) if async_mode else graph.invoke(initial, config=config, context=role_runtime.context)
    assert state["task_history"]["batches"]
    assert all(m.id != "cjk-tool" for m in state["messages"])
    role_runtime.state = state
    args = {"runtime": role_runtime, "query": query, "role": "user", "order": order}
    output = await history_search.ainvoke(args) if async_mode else history_search.invoke(args)
    result = json.loads(output)
    assert result["status"] == "available"
    assert [row["message_id"] for row in result["results"]] == ["cjk-tool"]
    row = result["results"][0]
    assert row["excerpt_match"] is True
    assert query in row["excerpt"]


def test_non_han_queries_keep_exact_archived_token_matching(scoped):
    message = HumanMessage(content="budget 预算 カタカナ 한글 123", id="non-han")
    history = archive.capture({}, scoped, [message], TaskContinuityConfig(enabled=True))
    state = {"task_history": history}
    # Latin, kana, Hangul and digits are not Han-script single-character queries.
    for query in ["u", "タ", "글", "2"]:
        assert archive.lookup({"messages": [message]}, scoped, query=query)["results"]
        assert archive.lookup(state, scoped, query=query)["results"] == []
    for query in ["budget", "预算", "カタカナ", "한글", "123"]:
        assert [row["message_id"] for row in archive.lookup(state, scoped, query=query)["results"]] == ["non-han"]


def test_single_han_archived_excerpt_offsets_after_casefold_expansion(scoped):
    text = ("Straße " * 180) + "人々" + (" suffix" * 150)
    message = HumanMessage(content=text, id="han-excerpt")
    history = archive.capture({}, scoped, [message], TaskContinuityConfig(enabled=True))
    result = archive.lookup({"task_history": history}, scoped, query="々", excerpts=True)
    assert result["status"] == "available"
    row = result["results"][0]
    assert row["message_id"] == "han-excerpt"
    assert row["excerpt_match"] is True
    assert "々" in row["excerpt"]
    assert 0 < row["excerpt_start"] < row["excerpt_end"] <= len(text)
    assert row["excerpt_end"] - row["excerpt_start"] <= 600
    assert row["excerpt"] == text[row["excerpt_start"] : row["excerpt_end"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("location", ["archive", "active", "mixed"])
@pytest.mark.parametrize(("text", "query"), [("needle", "needle"), ("预算", "预")])
async def test_history_search_cursor_visits_each_source_once(role_runtime, async_mode, location, text, query):
    import json

    archived = [HumanMessage(content=text, id=f"archived-{i}") for i in range(12)] if location != "active" else []
    active = [HumanMessage(content=text, id=f"active-{i}") for i in range(10)] if location != "archive" else []
    config = TaskContinuityConfig(enabled=True)
    if archived:
        # Keep a duplicate archive row and an overlapping active source.
        role_runtime.state["task_history"] = archive.capture({}, role_runtime, archived, config)
        role_runtime.state["task_history"] = archive.capture(role_runtime.state, role_runtime, [archived[0], AIMessage(content=text, id="ignored")], config)
        if active:
            active.insert(0, archived[0])
    role_runtime.state["messages"] = active

    async def search(**kwargs):
        arguments = {"runtime": role_runtime, "query": query, "role": "user", **kwargs}
        result = await history_search.ainvoke(arguments) if async_mode else history_search.invoke(arguments)
        return json.loads(result)

    first = await search()
    assert first == await search(cursor=None)
    assert len(first["results"]) == 8
    assert len(first["next_cursor"]) <= 90
    if location == "archive":
        assert [row["message_id"] for row in first["results"]] == [message.id for message in archived[:8]]
    if location != "archive":
        expected = active[1:9] if location == "mixed" else active[:8]
        assert [row["message_id"] for row in first["results"]] == [message.id for message in expected]
    rows = first["results"]
    cursor = first["next_cursor"]
    for _ in range(3):
        page = await search(cursor=cursor)
        assert page["status"] == "available"
        assert 0 < len(page["results"]) <= 8
        rows += page["results"]
        cursor = page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert all(row["excerpt_match"] and query in row["excerpt"] for row in rows)
    assert len(rows) == len({row["id"] for row in rows})
    assert {row["message_id"] for row in rows} == {message.id for message in [*archived, *active]}


def test_history_search_latest_cursor_preserves_checkpoint_order_and_deduplicates(role_runtime):
    import json

    drafts = [HumanMessage(content=f"Retention draft {i}", id=f"draft-{i}") for i in range(7)]
    correction = HumanMessage(content="Retention correction", id="correction")
    config = TaskContinuityConfig(enabled=True)
    # Recapture publishes the older stored batch after the drafts in checkpoint order.
    archive.capture({}, role_runtime, [drafts[1], correction], config)
    earlier = archive.capture({}, role_runtime, drafts, config)
    latest = archive.capture({"task_history": earlier}, role_runtime, [drafts[1], correction], config)
    active = [HumanMessage(content=f"Retention active {i}", id=f"active-{i}") for i in range(9)]
    active.insert(2, drafts[3])
    role_runtime.state = {"task_history": latest, "messages": active}
    arguments = {"runtime": role_runtime, "query": "retention", "role": "user", "order": "latest"}

    first = json.loads(history_search.invoke(arguments))
    assert first["status"] == "available"
    assert [row["message_id"] for row in first["results"]] == [message.id for message in reversed(active[2:])]
    assert json.loads(history_search.invoke({**arguments, "order": "relevance", "cursor": first["next_cursor"]})) == {"results": [], "status": "stale_cursor"}

    role_runtime.state["messages"] = [*active, HumanMessage(content="Retention appended after the first page", id="appended")]
    second = json.loads(history_search.invoke({**arguments, "cursor": first["next_cursor"]}))
    third = json.loads(history_search.invoke({**arguments, "cursor": second["next_cursor"]}))
    assert second["status"] == third["status"] == "available"
    assert len(second["results"]) == 8
    assert "next_cursor" not in third
    expected_tail = [active[1].id, active[0].id, correction.id, drafts[1].id, drafts[6].id, drafts[5].id, drafts[4].id, drafts[2].id, drafts[0].id]
    assert [row["message_id"] for row in second["results"] + third["results"]] == expected_tail


def test_history_search_cursor_is_bound_to_query_scope_and_snapshot(role_runtime):
    import json

    messages = [HumanMessage(content="needle", id=f"hit-{i}") for i in range(9)]
    role_runtime.state["messages"] = [HumanMessage(content="needle current", id="current")]
    config = TaskContinuityConfig(enabled=True, max_batches=2)
    role_runtime.state["task_history"] = archive.capture(role_runtime.state, role_runtime, messages, config)

    def search(**kwargs):
        return json.loads(history_search.invoke({"runtime": role_runtime, "query": "needle", **kwargs}))

    original = role_runtime.state.copy()
    cursor = search()["next_cursor"]
    stale = {"results": [], "status": "stale_cursor"}
    assert search(cursor=cursor, query="other") == stale
    assert search(cursor=cursor, role="user") == stale
    assert search(cursor="x" * 1000) == {"results": [], "status": "invalid_cursor"}
    role_runtime.state = {**original, "messages": [HumanMessage(content="needles changed", id="current")]}
    assert search(cursor=cursor) == stale
    role_runtime.state = {"messages": original["messages"]}
    assert search(cursor=cursor) == stale
    role_runtime.state = original
    owner = role_runtime.context
    role_runtime.context = {**owner, "thread_id": "other-thread"}
    assert search(cursor=cursor) == stale
    role_runtime.context = {**owner, "user_id": "other-user"}
    assert search(cursor=cursor) == stale
    role_runtime.context = owner
    future = archive.capture(role_runtime.state, role_runtime, [HumanMessage(content="needle future", id="future")], config)
    assert future["status"] == "available"
    assert search(cursor=cursor) == stale
    assert search(query="future") == {"results": [], "status": "available"}
    after_fork = search()["next_cursor"]
    archive.capture(role_runtime.state, role_runtime, [HumanMessage(content="replacement", id="replacement")], TaskContinuityConfig(enabled=True, max_batches=1))
    assert search(cursor=after_fork) == stale
    assert search()["status"] == "partially_expired"


def test_history_search_cursor_rejects_changed_rank_prefix(role_runtime):
    import json
    import sqlite3
    from contextlib import closing

    messages = [HumanMessage(content="needle body", id=f"hit-{i}") for i in range(10)]
    role_runtime.state["task_history"] = archive.capture({}, role_runtime, messages, TaskContinuityConfig(enabled=True))
    arguments = {"runtime": role_runtime, "query": "needle"}
    first = json.loads(history_search.invoke(arguments))
    assert first["results"][0]["message_id"] == "hit-0"
    # A changed index can reorder the same stored sources in the same batches.
    path, _ = archive.scope(role_runtime)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE sources SET words = 'needle' WHERE rowid = 10")
    refreshed = json.loads(history_search.invoke(arguments))
    assert refreshed["results"][0]["message_id"] == "hit-9"
    assert json.loads(history_search.invoke({**arguments, "cursor": first["next_cursor"]})) == {"results": [], "status": "stale_cursor"}


@pytest.mark.parametrize(("journal_mode", "replace_hit"), [("delete", False), ("wal", True)])
def test_history_search_cursor_rejects_changed_index_beyond_first_page(role_runtime, journal_mode, replace_hit):
    import json
    import sqlite3
    from contextlib import closing

    messages = [HumanMessage(content="needle body", id=f"hit-{i}") for i in range(12)]
    replacement = HumanMessage(content="different body", id="replacement")
    role_runtime.state["task_history"] = archive.capture({}, role_runtime, [*messages, replacement], TaskContinuityConfig(enabled=True))
    arguments = {"runtime": role_runtime, "query": "needle"}
    path, _ = archive.scope(role_runtime)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(f"PRAGMA journal_mode={journal_mode}").fetchone() == (journal_mode,)
        first = json.loads(history_search.invoke(arguments))
        previous_tail = json.loads(history_search.invoke({**arguments, "cursor": first["next_cursor"]}))
        assert [row["message_id"] for row in previous_tail["results"]] == [message.id for message in messages[8:]]
        with db:
            db.execute("UPDATE sources SET words = 'different body' WHERE rowid = 12")
            if replace_hit:
                db.execute("UPDATE sources SET words = 'needle body' WHERE rowid = 13")
        refreshed = json.loads(history_search.invoke(arguments))
        assert refreshed["results"] == first["results"]
        refreshed_tail = json.loads(history_search.invoke({**arguments, "cursor": refreshed["next_cursor"]}))
        expected_tail = [message.id for message in messages[8:-1]]
        if replace_hit:
            expected_tail.append(replacement.id)
        assert [row["message_id"] for row in refreshed_tail["results"]] == expected_tail
        assert json.loads(history_search.invoke({**arguments, "cursor": first["next_cursor"]})) == {"results": [], "status": "stale_cursor"}


def test_history_search_cursor_uses_restored_active_text_without_reranking(role_runtime):
    import json

    text = "x" * 850 + " needle " + "y" * 1100
    messages = [HumanMessage(content=text, id=f"hit-{i}") for i in range(12)]
    role_runtime.state["task_history"] = archive.capture({}, role_runtime, messages, TaskContinuityConfig(enabled=True, max_record_chars=1000))
    arguments = {"runtime": role_runtime, "query": "needle"}
    first = json.loads(history_search.invoke(arguments))
    next_arguments = {**arguments, "cursor": first["next_cursor"]}
    previous_tail = json.loads(history_search.invoke(next_arguments))["results"]
    assert previous_tail[-1]["message_id"] == messages[-1].id
    assert previous_tail[-1]["truncated"] is True

    role_runtime.state["messages"] = [HumanMessage(content="needle after first page", id="new-message"), messages[-1]]
    continued = json.loads(history_search.invoke(next_arguments))
    assert continued["status"] == "available"
    assert [row["id"] for row in continued["results"]] == [row["id"] for row in previous_tail]
    restored = continued["results"][-1]
    readable = json.loads(history_read.invoke({"runtime": role_runtime, "source_id": restored["id"]}))
    assert readable["text"] == text
    assert restored["truncated"] is readable["truncated"] is False
    assert restored["excerpt"] == readable["text"][restored["excerpt_start"] : restored["excerpt_end"]]
    assert restored["excerpt"] != previous_tail[-1]["excerpt"]


@pytest.mark.parametrize(("archive_id", "row_count"), [("r" + "0" * 32, 1), (None, 12)], ids=["mismatch", "null_with_next_page"])
def test_history_search_reports_unavailable_for_mismatched_archive_id(role_runtime, archive_id, row_count):
    import json
    import sqlite3
    from contextlib import closing

    messages = [HumanMessage(content="needle", id=f"hit-{i}") for i in range(row_count)]
    role_runtime.state["task_history"] = archive.capture({}, role_runtime, messages, TaskContinuityConfig(enabled=True))
    path, _ = archive.scope(role_runtime)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE sources SET id = ? WHERE rowid = 1", [archive_id])
    result = json.loads(history_search.invoke({"runtime": role_runtime, "query": "needle"}))
    assert result == {"results": [], "status": "unavailable"}


@pytest.mark.parametrize("damage", ["invalid_json", "missing_id", "missing_text", "invalid_text"])
@pytest.mark.parametrize("damage_first_page", [True, False], ids=["first_page", "continuation"])
def test_history_search_degrades_for_malformed_archive_payload(role_runtime, damage, damage_first_page):
    import json
    import sqlite3
    from contextlib import closing

    messages = [HumanMessage(content="needle body", id=f"hit-{i}") for i in range(12)]
    role_runtime.state["task_history"] = archive.capture({}, role_runtime, messages, TaskContinuityConfig(enabled=True))
    arguments = {"runtime": role_runtime, "query": "needle"}
    first = json.loads(history_search.invoke(arguments))
    assert len(first["results"]) == 8
    next_arguments = {**arguments, "cursor": first["next_cursor"]}
    if damage_first_page:
        damaged_id = first["results"][0]["id"]
    else:
        healthy_tail = json.loads(history_search.invoke(next_arguments))
        assert len(healthy_tail["results"]) == 4
        damaged_id = healthy_tail["results"][-1]["id"]

    path, _ = archive.scope(role_runtime)
    with closing(sqlite3.connect(path)) as db, db:
        (stored_payload,) = db.execute("SELECT payload FROM sources WHERE id = ?", (damaged_id,)).fetchone()
        payload = json.loads(stored_payload)
        if damage == "missing_id":
            del payload["id"]
        elif damage == "missing_text":
            del payload["text"]
        elif damage == "invalid_text":
            payload["text"] = 42
        updated = db.execute("UPDATE sources SET payload = ? WHERE id = ?", ("{" if damage == "invalid_json" else json.dumps(payload), damaged_id))
        assert updated.rowcount == 1

    refreshed = json.loads(history_search.invoke(arguments))
    if damage_first_page:
        assert refreshed == {"results": [], "status": "unavailable"}
    else:
        assert refreshed == first
        continuation = json.loads(history_search.invoke(next_arguments))
        assert continuation == {"results": [], "status": "stale_cursor"}


def test_history_search_preserves_first_active_page_when_archive_is_unavailable(role_runtime):
    import json

    archived = [HumanMessage(content="needle", id="archived")]
    active = [HumanMessage(content="needle", id=f"active-{i}") for i in range(12)]
    role_runtime.state["task_history"] = archive.capture({}, role_runtime, archived, TaskContinuityConfig(enabled=True))
    role_runtime.state["messages"] = active
    arguments = {"runtime": role_runtime, "query": "needle"}
    first = json.loads(history_search.invoke(arguments))
    path, _ = archive.scope(role_runtime)
    path.unlink()

    assert json.loads(history_search.invoke({**arguments, "cursor": first["next_cursor"]})) == {"results": [], "status": "stale_cursor"}
    degraded = json.loads(history_search.invoke(arguments))
    assert degraded["status"] == "unavailable"
    assert [row["message_id"] for row in degraded["results"]] == [message.id for message in active[:8]]
    assert "next_cursor" not in degraded


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
async def test_history_search_cursor_continues_in_live_graph(scoped, async_mode):
    import json

    class PagedRecallModel(StaticModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            args = {"query": "needle"}
            last = messages[-1]
            if isinstance(last, ToolMessage):
                page = json.loads(last.content)
                if last.tool_call_id == "first":
                    args["cursor"] = page["next_cursor"]
                else:
                    assert page["status"] == "available"
                    assert "next_cursor" not in page
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(content="pages completed"))])
            call = {"name": "history_search", "args": args, "id": "next" if "cursor" in args else "first"}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])

    archived = [HumanMessage(content="needle", id=f"archived-{i}") for i in range(12)]
    history = archive.capture({}, scoped, archived, TaskContinuityConfig(enabled=True))
    graph = create_agent(PagedRecallModel(), tools=[history_search], state_schema=ThreadState)
    initial = {"messages": [HumanMessage(content="Resume", id="resume")], "task_history": history}
    result = await graph.ainvoke(initial, context=scoped.context) if async_mode else graph.invoke(initial, context=scoped.context)
    assert result["messages"][-1].content == "pages completed"
    rows = [row for message in result["messages"] if isinstance(message, ToolMessage) for row in json.loads(message.content)["results"]]
    source_ids = [row["id"] for row in rows]
    assert len(source_ids) == len(set(source_ids))
    assert {row["message_id"] for row in rows if row["role"] == "human"} == {message.id for message in archived}
