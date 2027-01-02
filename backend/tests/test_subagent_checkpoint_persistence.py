"""Native subagent checkpoint history across the real isolated-loop boundary.

The model is deterministic and local. The executor, graph builder, middleware,
SQLite saver, context propagation and background execution are production code.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import shutil
import sqlite3
import subprocess
import sys
import threading
from collections import defaultdict
from contextlib import asynccontextmanager, closing
from contextvars import copy_context
from pathlib import Path
from uuid import uuid4

import pytest
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import var_child_runnable_config
from langchain_core.tools import tool
from langgraph._internal._constants import CONFIG_KEY_CHECKPOINTER
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, MessagesState, StateGraph

from deerflow.config.app_config import AppConfig, reset_app_config
from deerflow.config.paths import Paths
from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
from deerflow.runtime.checkpointer.async_provider import make_checkpointer
from scripts.subagent_history_inventory import inspect_thread


class _OfflineModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "offline-subagent-checkpoints"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if any(isinstance(message, ToolMessage) for message in messages):
            answer = AIMessage(content="CHILD_FINAL")
        else:
            answer = AIMessage(content="", tool_calls=[{"name": "echo", "args": {"text": "child evidence"}, "id": "child-call", "type": "tool_call"}])
        return ChatResult(generations=[ChatGeneration(message=answer)])


@tool
async def echo(text: str) -> str:
    """Return deterministic evidence without external side effects."""
    return text


@tool
async def forbidden() -> str:
    """A declaration that the test policy must remove before model binding."""
    pytest.fail("A denied middleware tool executed")


class _CopyingToolMiddleware(AgentMiddleware):
    """Exercise state-preserving and constructor-rebuilding extension copies."""

    def __init__(self, *, rebuild_on_copy: bool = False):
        self.rebuild_on_copy = rebuild_on_copy
        self.tools = [echo, forbidden]

    def __copy__(self):
        clone = type(self)(rebuild_on_copy=self.rebuild_on_copy)
        if not self.rebuild_on_copy:
            clone.__dict__.update(self.__dict__)
        return clone


@pytest.fixture
def native_executor(monkeypatch, tmp_path):
    # conftest supplies an executor stub for collection-time cycles. Import
    # its real dependencies before loading the actual executor for this test.
    import deerflow.agents.thread_state  # noqa: F401
    import deerflow.subagents as package

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("deerflow.config.paths._paths", Paths(str(tmp_path / "home")))
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    monkeypatch.delattr(package, "executor", raising=False)
    module = importlib.import_module("deerflow.subagents.executor")
    monkeypatch.setattr(module, "create_chat_model", lambda **kwargs: _OfflineModel())
    monkeypatch.setattr(module, "build_tracing_callbacks", lambda: [])
    yield module
    module._shutdown_isolated_subagent_loop()
    # importlib installed this attribute outside monkeypatch's tracked writes.
    if getattr(package, "executor", None) is module:
        delattr(package, "executor")


@pytest.fixture
def native_task_tool(native_executor, monkeypatch, isolated_extensions_config):
    import deerflow.subagents as package

    # The package export also comes from conftest's executor stub. Restore the
    # real class before loading task_tool with its real polling/cleanup helpers.
    # A separate module avoids changing cached tool references in other suites.
    monkeypatch.setattr(package, "SubagentExecutor", native_executor.SubagentExecutor)
    path = Path(native_executor.__file__).parents[1] / "tools/builtins/task_tool.py"
    spec = importlib.util.spec_from_file_location("_checkpoint_task_tool", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    # The offline child finishes at once; do not wait out the 5s poll cadence.
    monkeypatch.setattr(module, "_SUBAGENT_POLL_INTERVAL_SECONDS", 0.01)
    # The child can cache the temporary YAML process-wide. Standalone MCP
    # callers use the presence of that cache to decide whether to load YAML.
    reset_app_config()
    try:
        yield module.task_tool
    finally:
        reset_app_config()


def _config(tmp_path, *, enabled=True, mode="full"):
    config = AppConfig.model_validate(
        {
            "models": [{"name": "offline", "use": "langchain_openai:ChatOpenAI", "model": "offline", "api_key": "unused"}],
            "database": {"backend": "sqlite", "sqlite_dir": str(tmp_path / "db"), "checkpoint_channel_mode": mode},
            "subagent_runtime": {"checkpoint_enabled": enabled},
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "memory": {"enabled": False},
            "summarization": {"enabled": False},
            "title": {"enabled": False},
        }
    )
    return config


def test_checkpoint_persistence_is_opt_in():
    assert SubagentRuntimeConfig().checkpoint_enabled is False
    assert SubagentRuntimeConfig(checkpoint_enabled=True).checkpoint_enabled is True


@pytest.mark.asyncio
async def test_peer_factory_recovers_after_import_under_temporary_gateway_patch(tmp_path, monkeypatch):
    from deerflow.runtime.checkpointer import async_provider

    @asynccontextmanager
    async def temporary_factory(_config):
        yield object()

    # Load an isolated copy of the production module while the Gateway's
    # resource factory is patched, without replacing its live registry.
    path = Path(__file__).parents[1] / "packages/harness/deerflow/subagents/checkpoints.py"
    spec = importlib.util.spec_from_file_location("_checkpoint_factory_import_probe", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    with monkeypatch.context() as importing:
        importing.setattr(async_provider, "make_checkpointer", temporary_factory)
        spec.loader.exec_module(module)

    config = _config(tmp_path)
    invocation = {"configurable": {"thread_id": "restored-factory-thread"}}
    async with make_checkpointer(config) as parent_saver:
        runtime = module.SubagentCheckpointRuntime(config, parent_saver)
        try:
            await runtime.start()
            builder = StateGraph(MessagesState)
            builder.add_node("reply", lambda _state: {"messages": [AIMessage(content="RESTORED_FACTORY")]})
            builder.add_edge(START, "reply")
            builder.add_edge("reply", END)
            graph = builder.compile(checkpointer=runtime.saver)
            state = await graph.ainvoke({"messages": [HumanMessage(content="Record evidence")]}, invocation)
            assert state["messages"][-1].content == "RESTORED_FACTORY"
        finally:
            await runtime.stop()

    # A fresh reader must find real SQLite history after both writers close.
    async with make_checkpointer(config) as reader:
        saved = await reader.aget_tuple(invocation)
        assert saved is not None
        assert saved.checkpoint["channel_values"]["messages"][-1].content == "RESTORED_FACTORY"


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True], ids=["disabled", "enabled"])
@pytest.mark.parametrize("mode", ["full", "delta"])
async def test_task_tool_checkpoint_history_reopens_with_delegation_identity(native_task_tool, tmp_path, monkeypatch, enabled, mode):
    from langchain.agents import create_agent

    from deerflow.agents.thread_state import get_thread_state_schema
    from deerflow.runtime.checkpoint_mode import freeze_checkpoint_channel_mode
    from deerflow.subagents.checkpoints import subagent_checkpoint_runtime

    app_config = _config(tmp_path, enabled=enabled, mode=mode)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(app_config.model_dump_json(), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(config_path))
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **kwargs: [echo])
    freeze_checkpoint_channel_mode(mode)

    class ParentModel(_OfflineModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if any(isinstance(message, ToolMessage) for message in messages):
                answer = AIMessage(content="PARENT_FINAL")
            else:
                answer = AIMessage(
                    content="",
                    tool_calls=[{"id": "outer-call", "name": "task", "args": {"subagent_type": "general-purpose", "prompt": "Use echo once, then report the result", "description": "Offline checkpoint integration"}}],
                )
            return ChatResult(generations=[ChatGeneration(message=answer)])

    async with make_checkpointer(app_config) as saver:
        async with subagent_checkpoint_runtime(app_config, saver):
            parent = create_agent(model=ParentModel(), tools=[native_task_tool], checkpointer=saver, context_schema=dict, state_schema=get_thread_state_schema(mode))
            state = await asyncio.wait_for(
                parent.ainvoke(
                    {"messages": [HumanMessage(content="Delegate the offline work")]},
                    config={"configurable": {"thread_id": "task-history-thread"}, "metadata": {"model_name": "offline", "run_id": "task-parent-run"}},
                    context={"app_config": app_config, "thread_id": "task-history-thread", "run_id": "task-parent-run", "user_id": "task-user", "user_role": "admin"},
                ),
                timeout=25,
            )
            outer_result = next(message for message in state["messages"] if isinstance(message, ToolMessage) and message.tool_call_id == "outer-call")
            assert outer_result.additional_kwargs["subagent_status"] == "completed"
            assert "CHILD_FINAL" in outer_result.content
            assert state["messages"][-1].content == "PARENT_FINAL"
            assert not any(isinstance(message, ToolMessage) and message.tool_call_id == "child-call" for message in state["messages"])

    # Both writer lifetimes have ended: read from a new connection, just as
    # a history consumer does after a Gateway restart.
    async with make_checkpointer(app_config) as reader:
        history = [entry async for entry in reader.alist({"configurable": {"thread_id": "task-history-thread"}})]
        roots = [entry for entry in history if not entry.config["configurable"].get("checkpoint_ns")]
        children = [entry for entry in history if entry.config["configurable"].get("checkpoint_ns")]
        assert roots
        if not enabled:
            assert not children
            return
        assert children
        namespaces = {entry.config["configurable"]["checkpoint_ns"] for entry in children}
        execution_ids = {entry.metadata["deerflow_subagent_execution_id"] for entry in children}
        assert len(namespaces) == len(execution_ids) == 1
        execution_id = next(iter(execution_ids))
        namespace = next(iter(namespaces))
        assert execution_id != "outer-call"
        assert namespace.endswith(f"|deerflow_subagent:{execution_id}")
        assert all(entry.metadata["deerflow_subagent_name"] == "general-purpose" for entry in children)
        assert all(entry.metadata["deerflow_parent_run_id"] == "task-parent-run" for entry in children)
        assert all(entry.metadata["deerflow_subagent_tool_call_id"] == "outer-call" for entry in children)
        root_ids = {entry.checkpoint["id"] for entry in roots}
        assert all(entry.metadata["parents"][""] in root_ids for entry in children)

        child = create_agent(model=_OfflineModel(), tools=[echo], state_schema=get_thread_state_schema(mode), checkpointer=reader)
        restored = await child.aget_state({"configurable": {"thread_id": "task-history-thread", "checkpoint_ns": namespace, "__pregel_checkpointer": reader}})
        messages = restored.values["messages"]
        calls = [call for message in messages if isinstance(message, AIMessage) for call in message.tool_calls]
        assert any(call["id"] == "child-call" and call["name"] == "echo" and call["args"] == {"text": "child evidence"} for call in calls)
        assert any(isinstance(message, ToolMessage) and message.tool_call_id == "child-call" and message.content == "child evidence" for message in messages)
        assert messages[-1].content == "CHILD_FINAL"
        assert all(message.content not in {"Delegate the offline work", "PARENT_FINAL"} for message in messages if isinstance(message.content, str))


@pytest.mark.asyncio
@pytest.mark.parametrize("restriction", ["global", "subagent"])
@pytest.mark.parametrize("rebuild_on_copy", [False, True], ids=["preserving-copy", "rebuilding-copy"])
async def test_delta_middleware_copies_preserve_tool_restrictions(native_executor, tmp_path, monkeypatch, restriction, rebuild_on_copy):
    from deerflow.config.authorization_config import AuthorizationConfig
    from deerflow.config.extensions_config import ConfiguredMiddlewareSpec
    from deerflow.runtime.checkpoint_mode import freeze_checkpoint_channel_mode
    from deerflow.subagents.checkpoints import subagent_checkpoint_runtime
    from deerflow.subagents.config import SubagentConfig

    app_config = _config(tmp_path, mode="delta")
    app_config.extensions.middlewares = [ConfiguredMiddlewareSpec(class_path=f"{__name__}:_CopyingToolMiddleware", kwargs={"rebuild_on_copy": rebuild_on_copy}, apply_to="subagent")]
    if restriction == "global":
        app_config.authorization = AuthorizationConfig.model_validate({"enabled": True, "provider": {"use": "deerflow.authz.rbac:RbacAuthorizationProvider", "config": {"roles": {"user": {"tools": {"allow": "*", "deny": ["forbidden"]}}}}}})
    freeze_checkpoint_channel_mode("delta")
    bound_names = []

    class RecordingModel(_OfflineModel):
        def bind_tools(self, tools, **kwargs):
            bound_names.append([tool.name for tool in tools])
            return self

    monkeypatch.setattr(native_executor, "create_chat_model", lambda **kwargs: RecordingModel())

    async def delegate(_state):
        executor = native_executor.SubagentExecutor(
            config=SubagentConfig(name="copy-policy", description="Check extension copies", skills=[], disallowed_tools=["forbidden"] if restriction == "subagent" else []),
            tools=[echo],
            parent_model="offline",
            thread_id="copy-thread",
            user_id="copy-user",
            user_role="user",
            app_config=app_config,
        )
        execution_id = executor.execute_async("Use echo to return child evidence")
        result = native_executor.get_background_task_result(execution_id)
        try:
            assert await asyncio.to_thread(result.execution_done_event.wait, 15)
            if rebuild_on_copy:
                assert result.status is native_executor.SubagentStatus.FAILED
                assert "forbidden" in result.error
                assert ("not authorized" if restriction == "global" else "final tool set") in result.error
                assert not bound_names
            else:
                assert result.status is native_executor.SubagentStatus.COMPLETED, result.error
                assert bound_names
                assert all("echo" in names and "forbidden" not in names for names in bound_names)
        finally:
            native_executor.cleanup_background_task(result.task_id)
        return {}

    builder = StateGraph(MessagesState)
    builder.add_node("delegate", delegate)
    builder.add_edge(START, "delegate")
    builder.add_edge("delegate", END)
    async with make_checkpointer(app_config) as saver:
        async with subagent_checkpoint_runtime(app_config, saver):
            parent = builder.compile(checkpointer=saver)
            await parent.ainvoke({"messages": [HumanMessage(content="Check tool restrictions")]}, {"configurable": {"thread_id": "copy-thread"}})


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("clone_parent", [False, True])
async def test_parallel_children_reopen_with_execution_identity(native_executor, tmp_path, enabled, mode, clone_parent):
    from deerflow.runtime.checkpoint_mode import freeze_checkpoint_channel_mode
    from deerflow.subagents.checkpoints import subagent_checkpoint_runtime
    from deerflow.subagents.config import SubagentConfig

    app_config = _config(tmp_path, enabled=enabled, mode=mode)
    freeze_checkpoint_channel_mode(mode)
    completed = []
    parent_loop = asyncio.get_running_loop()

    async with make_checkpointer(app_config) as parent_saver:
        async with subagent_checkpoint_runtime(app_config, parent_saver) as runtime:

            async def delegate(_state, config: RunnableConfig):
                # Bind the real SQLite lock to the parent loop through actual
                # contention, and keep it held until both children complete.
                # This stabilizes the original cross-loop failure without
                # injecting an exception or holding a database transaction.
                raw = getattr(parent_saver, "source_saver", parent_saver)
                await raw.lock.acquire()
                waiter = asyncio.create_task(raw.setup())
                await asyncio.sleep(0)
                assert raw.lock._loop is parent_loop
                parent_context = var_child_runnable_config.get()
                parent_namespace = parent_context["configurable"]["checkpoint_ns"]
                inherited_saver = parent_context["configurable"]["__pregel_checkpointer"]
                try:
                    results = []
                    for _ in range(2):
                        executor = native_executor.SubagentExecutor(
                            config=SubagentConfig(name="checkpoint-test", description="Offline checkpoint regression", system_prompt="Use echo once, then answer.", timeout_seconds=30),
                            tools=[echo],
                            parent_model="offline",
                            thread_id="history-thread",
                            run_id=config["metadata"]["run_id"],
                            app_config=app_config,
                        )
                        # Intentionally reused across children and parent runs.
                        execution_id = executor.execute_async("Return evidence", task_id="reused-provider-call")
                        results.append(native_executor.get_background_task_result(execution_id))
                    await asyncio.wait_for(asyncio.gather(*(asyncio.to_thread(result.execution_done_event.wait) for result in results)), timeout=20)
                    for result in results:
                        assert result.status.value == "completed", result.error
                        completed.append((config["metadata"]["run_id"], result.task_id))
                finally:
                    raw.lock.release()
                    await waiter
                    for result in results:
                        native_executor.cleanup_background_task(result.task_id)
                assert var_child_runnable_config.get() is parent_context
                assert parent_context["configurable"]["checkpoint_ns"] == parent_namespace
                assert parent_context["configurable"]["__pregel_checkpointer"] is inherited_saver
                assert "deerflow_subagent_execution_id" not in parent_context["metadata"]
                return {"messages": [AIMessage(content="PARENT_FINAL")]}

            builder = StateGraph(MessagesState)
            builder.add_node("delegate", delegate)
            builder.add_edge(START, "delegate")
            builder.add_edge("delegate", END)
            # Same connection, different saver identity: mirrors the strict
            # serializer allowlist clones used by newer LangGraph releases.
            graph_saver = parent_saver.with_allowlist({("builtins", "dict")}) if clone_parent else parent_saver
            parent = builder.compile(checkpointer=graph_saver)
            for run_id in ("parent-run-1", "parent-run-2"):
                streamed = [
                    message
                    async for message, _ in parent.astream(
                        {"messages": [HumanMessage(content="Delegate")]},
                        config={"configurable": {"thread_id": "history-thread"}, "metadata": {"run_id": run_id}},
                        stream_mode="messages",
                    )
                ]
                assert any(message.content == "PARENT_FINAL" for message in streamed)
                assert all(message.content != "CHILD_FINAL" and not isinstance(message, ToolMessage) for message in streamed)
            if enabled:
                assert runtime.saver is not parent_saver
                assert runtime.loop is not parent_loop
        if enabled:
            assert runtime.closed

    # Fresh resources materialize evidence after both writer lifetimes end.
    async with make_checkpointer(app_config) as reader:
        history = [entry async for entry in reader.alist({"configurable": {"thread_id": "history-thread"}})]
        root = [entry for entry in history if not entry.config["configurable"].get("checkpoint_ns")]
        assert root
        root_ids = {entry.checkpoint["id"] for entry in root}
        assert all(message.content != "CHILD_FINAL" for entry in root for message in entry.checkpoint["channel_values"].get("messages", []))
        children = [entry for entry in history if entry.config["configurable"].get("checkpoint_ns")]
        if not enabled:
            assert not children
            return
        groups = defaultdict(list)
        for entry in children:
            groups[entry.metadata["deerflow_subagent_execution_id"]].append(entry)
        assert set(groups) == {execution_id for _, execution_id in completed}
        namespaces = set()
        for parent_run_id, execution_id in completed:
            entries = groups[execution_id]
            own_namespaces = {entry.config["configurable"]["checkpoint_ns"] for entry in entries}
            assert len(own_namespaces) == 1
            assert not own_namespaces & namespaces
            namespaces.update(own_namespaces)
            assert all(entry.metadata["deerflow_parent_run_id"] == parent_run_id for entry in entries)
            assert all(entry.metadata["deerflow_subagent_tool_call_id"] == "reused-provider-call" for entry in entries)
            assert all(entry.metadata["parents"][""] in root_ids for entry in entries)
            # Use the actual child graph schema to reconstruct full and delta
            # states, rather than expecting raw delta channel blobs to be text.
            from deerflow.agents.thread_state import get_thread_state_schema

            accessor_builder = StateGraph(get_thread_state_schema(mode))
            accessor_builder.add_node("unused", lambda state: {})
            accessor_builder.add_edge(START, "unused")
            accessor_builder.add_edge("unused", END)
            accessor = accessor_builder.compile(checkpointer=reader)
            snapshot = await accessor.aget_state({"configurable": {"thread_id": "history-thread", "checkpoint_ns": next(iter(own_namespaces)), "__pregel_checkpointer": reader}})
            messages = snapshot.values["messages"]
            assert any(isinstance(message, ToolMessage) and "child evidence" in message.content for message in messages)
            assert any(message.content == "CHILD_FINAL" for message in messages)
            assert all(message.content not in {"Delegate", "PARENT_FINAL"} for message in messages if isinstance(message.content, str))

    # Inspect the closed database through the operator entry point. LangGraph
    # can append a numeric segment to a second invocation's raw namespace.
    db_path = Path(app_config.database.sqlite_path)
    rows = inspect_thread(db_path, "history-thread")
    assert len(rows) == len(completed)
    assert {row["checkpoint_ns"] for row in rows} == namespaces
    assert {(row["parent_run_id"], row["execution_id"]) for row in rows} == set(completed)
    for row in rows:
        entries = groups[row["execution_id"]]
        assert row["checkpoint_ns"] == entries[0].config["configurable"]["checkpoint_ns"]
        assert row["checkpoint_rows"] == len(entries)
        assert row["write_rows"] == sum(len(entry.pending_writes) for entry in entries)
        assert row["status"] == "unknown / retained"
        assert row["reason"]
    assert inspect_thread(db_path, "another-thread") == []


def test_inventory_uses_one_wal_snapshot(tmp_path, monkeypatch):
    db_path = tmp_path / "live.sqlite"
    execution_id = str(uuid4())
    namespace = f"delegate:parent|deerflow_subagent:{execution_id}"
    metadata = json.dumps({"deerflow_subagent_execution_id": execution_id}).encode()
    connect = sqlite3.connect

    with closing(connect(db_path)) as writer:
        SqliteSaver(writer).setup()
        assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)

        def append_checkpoint(checkpoint_id):
            with writer:
                writer.execute(
                    "INSERT INTO checkpoints(thread_id, checkpoint_ns, checkpoint_id, metadata) VALUES ('live', ?, ?, ?)",
                    (namespace, checkpoint_id, metadata),
                )
                writer.executemany(
                    "INSERT INTO writes(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel) VALUES ('live', ?, ?, 'task', ?, ?)",
                    [(namespace, checkpoint_id, 0, "messages"), (namespace, checkpoint_id, 1, "state")],
                )

        append_checkpoint("one")
        committed = False

        def on_row_read():
            nonlocal committed
            if not committed:
                append_checkpoint("two")
                committed = True
            return 1

        def connect_reader(*args, **kwargs):
            reader = connect(*args, **kwargs)
            reader.create_function("on_row_read", 0, on_row_read)
            # The function fires during a real SQLite read, after its snapshot
            # exists. The separate writer can commit immediately in WAL mode.
            for table in ("checkpoints", "writes"):
                reader.execute(f"CREATE TEMP VIEW {table} AS SELECT * FROM main.{table} WHERE on_row_read()")
            return reader

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", connect_reader)
            [before] = inspect_thread(db_path, "live")

        assert committed
        assert before["parent_run_id"] is None
        assert (before["checkpoint_rows"], before["write_rows"]) == (1, 2)
        [after] = inspect_thread(db_path, "live")
        assert (after["checkpoint_rows"], after["write_rows"]) == (2, 4)


def test_inventory_cli_reads_database_and_rejects_missing_path(tmp_path):
    script = shutil.copy(Path(__file__).resolve().parents[1] / "scripts" / "subagent_history_inventory.py", tmp_path)
    db_path = tmp_path / "existing #.sqlite"
    with closing(sqlite3.connect(db_path)) as db:
        SqliteSaver(db).setup()

    def run_cli(path):
        return subprocess.run([sys.executable, script, "--db", path, "--thread-id", "thread-1"], cwd=tmp_path, capture_output=True, text=True)

    ok = run_cli(db_path)
    assert ok.returncode == 0, ok.stderr
    assert json.loads(ok.stdout) == {"thread_id": "thread-1", "histories": []}

    missing = tmp_path / "missing.sqlite"
    failed = run_cli(missing)
    assert failed.returncode != 0
    assert failed.stderr and not failed.stdout
    assert not missing.exists()


def test_inventory_keeps_unverified_namespaces_separate(tmp_path):
    db_path = tmp_path / "partial.sqlite"
    execution_id = str(uuid4())
    valid = {"deerflow_subagent_execution_id": execution_id, "deerflow_parent_run_id": "parent"}
    # An exact namespace still identifies evidence when its metadata cannot
    # substantiate the execution. Preserve the counts without guessing its owner.
    conflict_ns = f"delegate:conflict|deerflow_subagent:{execution_id}"
    malformed_ns = f"delegate:malformed|deerflow_subagent:{uuid4()}"
    intact_ns = "delegate:intact|deerflow_subagent:intact"
    writes_only_ns = f"delegate:attempt|deerflow_subagent:{uuid4()}"
    with closing(sqlite3.connect(db_path)) as db:
        SqliteSaver(db).setup()
        db.executemany(
            "INSERT INTO checkpoints(thread_id, checkpoint_ns, checkpoint_id, metadata) VALUES (?, ?, ?, ?)",
            [
                ("target", conflict_ns, "1", json.dumps(valid).encode()),
                ("target", conflict_ns, "2", json.dumps({**valid, "deerflow_subagent_execution_id": str(uuid4())}).encode()),
                ("target", malformed_ns, "3", b"{bad-json"),
                ("target", malformed_ns, "4", b'{"deerflow_subagent_execution_id":"\xff"}'),
                ("target", intact_ns, "5", rb'{"deerflow_subagent_execution_id":"intact","deerflow_parent_run_id":"\ud800"}'),
                ("target", "", "root", b"{}"),
                ("target", "ordinary-subgraph", "subgraph", b"{}"),
                ("target", f"{conflict_ns}|unrelated-node:next", "descendant", json.dumps(valid).encode()),
                ("other", conflict_ns, "1", json.dumps(valid).encode()),
            ],
        )
        db.executemany(
            "INSERT INTO writes(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel) VALUES (?, ?, '1', 'task', 0, 'messages')",
            [("target", writes_only_ns), ("other", conflict_ns)],
        )
        db.commit()

    rows = inspect_thread(db_path, "target")
    assert {(r["checkpoint_ns"], r["checkpoint_rows"], r["write_rows"]) for r in rows} == {
        (conflict_ns, 2, 0),
        (malformed_ns, 2, 0),
        (intact_ns, 1, 0),
        (writes_only_ns, 0, 1),
    }
    for row in rows:
        assert row["execution_id"] == ("intact" if row["checkpoint_ns"] == intact_ns else None)
        assert row["parent_run_id"] is None
        assert row["status"] == "unknown / retained" and row["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
async def test_checkpoint_history_only_accepts_sqlite(native_executor, tmp_path, legacy, enabled):
    from deerflow.config.checkpointer_config import CheckpointerConfig
    from deerflow.subagents.checkpoints import subagent_checkpoint_runtime

    config = _config(tmp_path, enabled=enabled)
    async with make_checkpointer(config) as saver:
        # Only exercise admission here: no PostgreSQL driver or server is used.
        # A legacy section must take precedence over the unified SQLite config.
        if legacy:
            config.checkpointer = CheckpointerConfig(type="postgres")
        else:
            config.database.backend = "postgres"
        if enabled:
            with pytest.raises(ValueError, match="only supports file-backed SQLite"):
                async with subagent_checkpoint_runtime(config, saver):
                    pytest.fail("Unsupported checkpoint backend was accepted")
        else:
            async with subagent_checkpoint_runtime(config, saver) as runtime:
                assert runtime is None


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_memory_checkpoint_history_is_rejected(native_executor, tmp_path, legacy):
    from deerflow.subagents.checkpoints import subagent_checkpoint_runtime

    config = _config(tmp_path)
    if legacy:
        from deerflow.config.checkpointer_config import CheckpointerConfig

        config.checkpointer = CheckpointerConfig(type="sqlite", connection_string=":memory:")
    else:
        config.database.backend = "memory"
    async with make_checkpointer(config) as saver:
        with pytest.raises(ValueError, match="persistent|file-backed"):
            async with subagent_checkpoint_runtime(config, saver):
                pytest.fail("Non-persistent checkpoint storage was accepted")


@pytest.mark.asyncio
async def test_partial_host_startup_closes_peer_before_parent(native_executor, tmp_path):
    from deerflow.subagents.checkpoints import _runtimes, subagent_checkpoint_runtime

    config = _config(tmp_path)
    async with make_checkpointer(config) as saver:
        with pytest.raises(RuntimeError, match="later startup failure"):
            async with subagent_checkpoint_runtime(config, saver) as runtime:
                raise RuntimeError("later startup failure")
        assert runtime.closed
        assert id(saver) not in _runtimes
        # Parent resource remains usable after the peer's teardown.
        await saver.setup()


@pytest.mark.asyncio
@pytest.mark.parametrize("schema", ["0069_batch_recovery", "0070_group_shared_agents", "0071_batch_claim_order_index", "0072_scheduled_cron_cursor", "0073_run_final_output", "current", "guarded"])
async def test_embedded_history_does_not_require_or_install_closure_guards(native_executor, tmp_path, schema):
    from alembic import command
    from sqlalchemy.ext.asyncio import create_async_engine

    from deerflow.persistence.bootstrap import _get_alembic_config, bootstrap_schema
    from deerflow.subagents.checkpoints import subagent_checkpoint_runtime

    config = _config(tmp_path)
    async with make_checkpointer(config) as parent:
        engine = create_async_engine(config.database.app_sqlalchemy_url)
        try:
            if schema in {"current", "guarded"}:
                await bootstrap_schema(engine, backend="sqlite")
            else:
                await asyncio.to_thread(command.upgrade, _get_alembic_config(engine), schema)
        finally:
            await engine.dispose()
        if schema == "guarded":
            async with subagent_checkpoint_runtime(config, parent, allow_closure=True) as gateway:
                assert gateway.closure_store is not None
        async with subagent_checkpoint_runtime(config, parent) as runtime:
            assert runtime.saver is not None and runtime.closure_store is None
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            guards = db.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger' AND name GLOB 'df_dcr_v1_*'").fetchone()[0]
            assert guards == (4 if schema == "guarded" else 0)


@pytest.mark.asyncio
async def test_gateway_runtime_installs_and_closes_peer(native_executor, tmp_path):
    from fastapi import FastAPI

    from app.gateway.deps import langgraph_runtime
    from deerflow.subagents.checkpoints import _runtimes

    config = _config(tmp_path)
    # Child checkpoints must persist even when the operator opts out of event persistence.
    config.run_events.backend = "memory"
    app = FastAPI()
    async with langgraph_runtime(app, config):
        saver = app.state.checkpointer
        runtime = _runtimes[id(saver)]
        assert runtime.saver is not saver
        assert runtime.closure_store is not None
        with closing(sqlite3.connect(config.database.sqlite_path)) as reader:
            assert reader.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger' AND name GLOB 'df_dcr_v1_*'").fetchone() == (4,)
            assert reader.execute("SELECT count(*) FROM subagent_checkpoint_writers").fetchone() == (0,)
        assert runtime.loop is not asyncio.get_running_loop()
        assert config.run_events.backend == "memory"
        await saver.setup()
    assert runtime.closed
    assert id(saver) not in _runtimes


@pytest.mark.asyncio
async def test_startup_cancellation_closes_created_peer(native_executor, tmp_path, monkeypatch):
    from deerflow.subagents.checkpoints import SubagentCheckpointRuntime, _runtimes, subagent_checkpoint_runtime

    config = _config(tmp_path)
    started = threading.Event()
    release = threading.Event()
    opened = []
    original_start = SubagentCheckpointRuntime.start

    async def paused_start(runtime):
        await original_start(runtime)
        opened.append(runtime)
        started.set()
        await asyncio.to_thread(release.wait)

    monkeypatch.setattr(SubagentCheckpointRuntime, "start", paused_start)
    async with make_checkpointer(config) as saver:
        manager = subagent_checkpoint_runtime(config, saver)
        startup = asyncio.create_task(manager.__aenter__())
        try:
            assert await asyncio.to_thread(started.wait, 10)
            startup.cancel()
            await asyncio.sleep(0)
            startup.cancel()
            await asyncio.sleep(0)
            assert not startup.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(startup, 10)
        assert opened[0].closed
        assert id(saver) not in _runtimes
        await saver.setup()


@pytest.mark.asyncio
async def test_loop_shutdown_closes_peer_on_owner_loop(native_executor, tmp_path):
    from deerflow.subagents.checkpoints import subagent_checkpoint_runtime

    config = _config(tmp_path)
    async with make_checkpointer(config) as saver:
        async with subagent_checkpoint_runtime(config, saver) as runtime:
            owner = runtime.loop
            await asyncio.to_thread(native_executor._shutdown_isolated_subagent_loop)
            assert runtime.closed
            assert owner.is_closed()
            await saver.setup()


def test_default_sync_parent_keeps_async_child_isolated(native_executor, tmp_path):
    from langgraph.checkpoint.sqlite import SqliteSaver

    from deerflow.subagents.config import SubagentConfig

    config = _config(tmp_path, enabled=False)

    def delegate(_state):
        executor = native_executor.SubagentExecutor(
            config=SubagentConfig(name="checkpoint-test", description="Sync parent regression", system_prompt="Use echo.", timeout_seconds=30),
            tools=[echo],
            parent_model="offline",
            thread_id="sync-thread",
            app_config=config,
        )
        result = executor.execute("Return evidence")
        assert result.status.value == "completed", result.error
        return {"messages": [AIMessage(content="PARENT_DONE")]}

    with SqliteSaver.from_conn_string(str(tmp_path / "sync.sqlite")) as saver:
        builder = StateGraph(MessagesState)
        builder.add_node("delegate", delegate)
        builder.add_edge(START, "delegate")
        builder.add_edge("delegate", END)
        parent = builder.compile(checkpointer=saver)
        state = parent.invoke({"messages": [HumanMessage(content="Delegate")]}, {"configurable": {"thread_id": "sync-thread"}})
        assert state["messages"][-1].content == "PARENT_DONE"


@pytest.mark.asyncio
async def test_shutdown_drains_cancelled_child_and_fences_late_dispatch(native_executor, tmp_path):
    from deerflow.subagents.checkpoints import _runtimes, subagent_checkpoint_runtime
    from deerflow.subagents.config import SubagentConfig

    config = _config(tmp_path)
    entered = threading.Event()
    cleanup_entered = threading.Event()
    release_cleanup = threading.Event()
    results = []
    captured_contexts = []

    @tool("echo")
    async def blocking_echo(text: str) -> str:
        """Pause a deterministic child until shutdown cancels it."""
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup_entered.set()
            await asyncio.to_thread(release_cleanup.wait)
        return text

    def executor():
        return native_executor.SubagentExecutor(
            config=SubagentConfig(name="checkpoint-test", description="Shutdown regression", system_prompt="Use echo.", timeout_seconds=30),
            tools=[blocking_echo],
            parent_model="offline",
            thread_id="shutdown-thread",
            run_id="shutdown-parent-run",
            app_config=config,
        )

    async def delegate(_state):
        captured_contexts.append(native_executor._copy_isolated_subagent_context())
        execution_id = executor().execute_async("Pause")
        result = native_executor.get_background_task_result(execution_id)
        results.append(result)
        await asyncio.to_thread(result.execution_done_event.wait)
        return {"messages": [AIMessage(content="PARENT_DONE")]}

    async with make_checkpointer(config) as saver:
        manager = subagent_checkpoint_runtime(config, saver)
        runtime = await manager.__aenter__()
        builder = StateGraph(MessagesState)
        builder.add_node("delegate", delegate)
        builder.add_edge(START, "delegate")
        builder.add_edge("delegate", END)
        parent = builder.compile(checkpointer=saver)
        parent_task = asyncio.create_task(parent.ainvoke({"messages": [HumanMessage(content="Pause")]}, {"configurable": {"thread_id": "shutdown-thread"}}))
        stop = None
        late_result = None
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            stop = asyncio.create_task(manager.__aexit__(None, None, None))
            assert await asyncio.to_thread(cleanup_entered.wait, 10)
            stop.cancel()
            await asyncio.sleep(0)
            stop.cancel()
            await asyncio.sleep(0)
            assert not stop.done()
            assert not runtime.closed
            assert runtime.closing
            await saver.setup()

            late_id = captured_contexts[0].run(executor().execute_async, "Late task")
            late_result = native_executor.get_background_task_result(late_id)
            assert await asyncio.to_thread(late_result.execution_done_event.wait, 10)
            assert late_result.status.value == "failed"
            assert "shutting down" in late_result.error
        finally:
            release_cleanup.set()
            if stop is not None:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(stop, 10)
            else:
                await manager.__aexit__(None, None, None)
            await asyncio.wait_for(parent_task, 10)
            for result in [*results, *([late_result] if late_result is not None else [])]:
                native_executor.cleanup_background_task(result.task_id)
        assert runtime.closed
        assert id(saver) not in _runtimes
        assert results[0].status.value == "cancelled"
        assert results[0].execution_done_event.is_set()
        await saver.setup()
        # A dispatch context captured before shutdown must remain fenced even
        # after the runtime has been removed from the process registry.
        after_close_id = captured_contexts[0].run(executor().execute_async, "After close")
        after_close = native_executor.get_background_task_result(after_close_id)
        try:
            assert await asyncio.to_thread(after_close.execution_done_event.wait, 10)
            assert after_close.status.value == "failed"
            assert "shutting down" in after_close.error
        finally:
            native_executor.cleanup_background_task(after_close_id)


class _DelegatingModel(_OfflineModel):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if isinstance(messages[-1], ToolMessage):
            answer = AIMessage(content="PARENT_FINAL")
        else:
            # Reuse both provider IDs on the second turn.
            args = {"subagent_type": "general-purpose", "prompt": "Use echo once", "description": "Checkpoint siblings"}
            answer = AIMessage(content="", tool_calls=[{"id": f"outer-{i}", "name": "task", "args": args} for i in range(2)])
        return ChatResult(generations=[ChatGeneration(message=answer)])


def _same_node_parent(task, schema, saver):
    """Two graph invocations share one real node's LangGraph subgraph counter."""
    from langchain.tools import ToolRuntime
    from langgraph.runtime import Runtime

    async def delegate(state, config: RunnableConfig, runtime: Runtime):
        async def call(tool_id):
            tool_runtime = ToolRuntime(state=state, context=runtime.context, config=config, stream_writer=runtime.stream_writer, store=runtime.store, tool_call_id=tool_id)
            await task.coroutine(runtime=tool_runtime, tool_call_id=tool_id, prompt="Use echo once", description="Checkpoint siblings", subagent_type="general-purpose")

        await asyncio.gather(call("outer-0"), call("outer-1"))
        return {"messages": [AIMessage(content="PARENT_FINAL")]}

    graph = StateGraph(schema, context_schema=dict)
    graph.add_node("delegate", delegate)
    graph.add_edge(START, "delegate")
    graph.add_edge("delegate", END)
    return graph.compile(checkpointer=saver)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("same_node", [False, True], ids=["tool_nodes", "shared_counter"])
async def test_gateway_task_closes_siblings_independently_and_reopens(native_executor, native_task_tool, tmp_path, monkeypatch, mode, same_node):
    from fastapi import FastAPI
    from langchain.agents import create_agent

    from app.gateway.deps import langgraph_runtime
    from deerflow.agents.thread_state import get_thread_state_schema
    from deerflow.runtime.checkpointer.subagent_closure import SubagentClosureStore
    from deerflow.runtime.runs.worker import _build_runtime_context

    config = _config(tmp_path, mode=mode)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(config.model_dump_json(), encoding="utf-8", newline="\n")
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(config_path))
    thread_id = "gateway-closure"
    app = FastAPI()
    results = []
    dispatch = native_executor.SubagentExecutor.execute_async
    close = SubagentClosureStore.close_writer
    observed = []

    def capture(self, *args, **kwargs):
        execution_id = dispatch(self, *args, **kwargs)
        results.append(native_executor.get_background_task_result(execution_id))
        return execution_id

    @tool("echo")
    async def gated_echo(text: str) -> str:
        """Hold the first sibling to enter the tool until the other closes."""
        if not arrived.is_set():
            arrived.set()
            await asyncio.wait_for(first_commit.wait(), 10)
        return text

    def count_writers():
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            return db.execute("SELECT count(*), count(closure_seq) FROM subagent_checkpoint_writers").fetchone()

    async def observe_commit(self, owner, **kwargs):
        record = await close(self, owner, **kwargs)
        if not first_commit.is_set():
            try:
                observed.append(await asyncio.to_thread(count_writers))
            finally:
                first_commit.set()
        return record

    monkeypatch.setattr(native_executor.SubagentExecutor, "execute_async", capture)
    monkeypatch.setattr(SubagentClosureStore, "close_writer", observe_commit)
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **kwargs: [gated_echo])
    async with langgraph_runtime(app, config):
        thread = await app.state.thread_store.create(thread_id, user_id=None)
        schema = get_thread_state_schema(mode)
        if same_node:
            parent = _same_node_parent(native_task_tool, schema, app.state.checkpointer)
        else:
            parent = create_agent(model=_DelegatingModel(), tools=[native_task_tool], checkpointer=app.state.checkpointer, context_schema=dict, state_schema=schema)
        for turn in range(2):
            arrived = asyncio.Event()
            first_commit = asyncio.Event()
            run_id = f"parent-{turn}"
            context = _build_runtime_context(thread_id, run_id, {"thread_incarnation": "untrusted", "user_id": "task-user", "user_role": "admin"}, config, thread_incarnation=thread["incarnation"])
            state = await asyncio.wait_for(
                parent.ainvoke(
                    {"messages": [HumanMessage(content=f"Delegate {turn}")]},
                    config={"configurable": {"thread_id": thread_id}, "metadata": {"model_name": "offline", "run_id": run_id}},
                    context=context,
                ),
                timeout=30,
            )
            assert state["messages"][-1].content == "PARENT_FINAL"
            assert len(results) == (turn + 1) * 2
            for result in results[-2:]:
                assert await asyncio.to_thread(result.execution_done_event.wait, 10)
                assert result.status.value == "completed", result.error
            assert observed and observed[-1] == (2 * (turn + 1), 2 * turn + 1)

    with closing(sqlite3.connect(config.database.sqlite_path)) as db:
        rows = db.execute("SELECT checkpoint_ns, execution_id, parent_run_id, closure_seq, thread_incarnation FROM subagent_checkpoint_writers ORDER BY closure_seq").fetchall()
    assert [row[3] for row in rows] == [1, 2, 3, 4]
    assert {row[4] for row in rows} == {thread["incarnation"]}
    assert {row[1] for row in rows} == {result.task_id for result in results}
    assert [row[2] for row in rows] == ["parent-0", "parent-0", "parent-1", "parent-1"]
    if same_node:
        assert sorted(row[2] for row in rows if row[0].endswith("|1")) == ["parent-0", "parent-1"]
    # Isolated Python with no site packages or repository on sys.path.
    script = shutil.copy(Path(__file__).resolve().parents[1] / "scripts" / "subagent_history_inventory.py", tmp_path)
    cli = await asyncio.to_thread(subprocess.run, [sys.executable, "-I", "-S", script, "--db", config.database.sqlite_path, "--thread-id", thread_id], cwd=tmp_path, capture_output=True, text=True, check=True, timeout=30)
    report = json.loads(cli.stdout)["histories"]
    assert {item["checkpoint_ns"] for item in report} == {row[0] for row in rows}
    assert sorted(item["closure_seq"] for item in report) == [1, 2, 3, 4]
    assert all(item["status"] == "closed / retained" and item["closed_at_ms"] > 0 for item in report)
    async with make_checkpointer(config) as reader:
        child = create_agent(model=_OfflineModel(), tools=[echo], state_schema=schema, checkpointer=reader)
        entries = [entry async for entry in reader.alist({"configurable": {"thread_id": thread_id}})]
        root_ids = {entry.checkpoint["id"] for entry in entries if not entry.config["configurable"].get("checkpoint_ns")}
        assert root_ids
        for ns, execution_id, run_id, *_ in rows:
            assert f"|deerflow_subagent:{execution_id}" in ns
            history = [entry for entry in entries if entry.config["configurable"].get("checkpoint_ns") == ns]
            assert history and all(entry.metadata["parents"][""] in root_ids for entry in history)
            assert all(entry.metadata["deerflow_parent_run_id"] == run_id for entry in history)
            restored = await child.aget_state({"configurable": {"thread_id": thread_id, "checkpoint_ns": ns, "__pregel_checkpointer": reader}})
            messages = restored.values["messages"]
            assert any(isinstance(message, ToolMessage) and message.content == "child evidence" for message in messages)
            assert messages[-1].content == "CHILD_FINAL"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "terminal", "finished"),
    [
        ("normal", "completed", True),
        ("business_failure", "failed", True),
        ("interrupt", "completed", False),
        ("recursion", "completed", False),
        ("close_failure", "failed", False),
        ("stream_failure", "failed", False),
        ("cancel", "cancelled", False),
    ],
)
async def test_executor_certifies_only_natural_exhaustion_and_acknowledged_close(native_executor, tmp_path, monkeypatch, outcome, terminal, finished):
    from langgraph.errors import GraphRecursionError

    from deerflow.subagents import checkpoints
    from deerflow.subagents.config import SubagentConfig

    events = []
    executor = native_executor.SubagentExecutor(
        config=SubagentConfig(name="test", description="Closure", system_prompt="Test"),
        tools=[],
        app_config=_config(tmp_path),
        thread_id="thread",
        parent_model="offline",
    )
    result = native_executor.SubagentResult(task_id=str(uuid4()), trace_id="test", status=native_executor.SubagentStatus.PENDING)

    class Writer:
        def producer_finished(self):
            events.append("finished")

    @asynccontextmanager
    async def scope(**kwargs):
        yield Writer()
        assert not result.execution_done_event.is_set()
        events.append("exit")

    class Agent:
        async def astream(self, *args, **kwargs):
            message = AIMessage(content="partial", additional_kwargs={"deerflow_error_fallback": outcome == "business_failure"})
            chunk = {"messages": [message]}
            if outcome == "interrupt":
                chunk["__interrupt__"] = ("resume",)
            if outcome == "cancel":
                result.cancel_event.set()
            yield chunk
            if outcome == "recursion":
                raise GraphRecursionError("limit")
            if outcome == "stream_failure":
                raise RuntimeError("stream failed")

    async def close(stream):
        await stream.aclose()
        events.append("close")
        if outcome == "close_failure":
            raise RuntimeError("close failed")

    async def create(*args, **kwargs):
        return Agent()

    monkeypatch.setattr(checkpoints, "subagent_checkpoint_scope", scope)
    monkeypatch.setattr(executor, "_create_agent", create)
    monkeypatch.setattr(native_executor, "close_agent_stream", close)
    await executor._aexecute("Task", result)
    assert result.status.value == terminal, result.error
    assert result.execution_done_event.is_set()
    assert events == (["close", "finished", "exit"] if finished else ["close", "exit"])


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["timeout", "shutdown", "close_failure", "capacity", "direct", "legacy"])
async def test_gateway_execution_lifecycle_keeps_closure_separate_from_result(native_executor, tmp_path, monkeypatch, caplog, case):
    from fastapi import FastAPI

    from app.gateway.deps import langgraph_runtime
    from deerflow.subagents.capacity import SubagentCapacityRejected
    from deerflow.subagents.checkpoints import _on_isolated_loop, _runtimes
    from deerflow.subagents.config import SubagentConfig

    config = _config(tmp_path)
    app = FastAPI()
    thread_id = "closure-lifecycle"
    entered = threading.Event()
    parked = threading.Event()
    release = threading.Event()
    results = []

    @tool("echo")
    async def controlled_echo(text: str) -> str:
        """Hold the tool open through timeout and pause its cancellation cleanup."""
        if case == "timeout":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                parked.set()
                await asyncio.to_thread(release.wait, 15)
        return text

    def state():
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            return db.execute("SELECT closure_seq FROM subagent_checkpoint_writers").fetchall()

    async with langgraph_runtime(app, config):
        saver = app.state.checkpointer
        runtime = _runtimes[id(saver)]
        thread = await app.state.thread_store.create(thread_id, user_id=None)
        executor = native_executor.SubagentExecutor(
            config=SubagentConfig(name="test", description="Closure boundaries", system_prompt="Use echo.", timeout_seconds=30),
            tools=[controlled_echo],
            parent_model="offline",
            thread_id=thread_id,
            thread_incarnation=None if case == "legacy" else thread["incarnation"],
            from_task_tool=case != "direct",
            run_id="parent",
            app_config=config,
        )
        if case == "timeout":
            wait = executor._await_admitted_execution
            register = runtime.closure_store.register
            registered = threading.Event()

            async def observe_registration(owner):
                await register(owner)
                registered.set()

            async def expire(task, result, timeout, **kwargs):
                # LangGraph may enter a tool before its asynchronous checkpoint
                # writes start. This case specifically observes an OPEN row.
                assert await asyncio.to_thread(entered.wait, 10)
                assert await asyncio.to_thread(registered.wait, 10)
                timeout.deadline = 0
                return await wait(task, result, timeout, **kwargs)

            monkeypatch.setattr(runtime.closure_store, "register", observe_registration)
            monkeypatch.setattr(executor, "_await_admitted_execution", expire)
        if case == "capacity":

            class Rejected:
                @asynccontextmanager
                async def slot(self):
                    raise SubagentCapacityRejected("no slot")
                    yield

            executor.execution_capacity = Rejected()
        if case == "close_failure":
            with closing(sqlite3.connect(config.database.sqlite_path)) as db, db:
                db.execute(
                    """CREATE TRIGGER fail_close BEFORE UPDATE OF closure_seq ON subagent_checkpoint_writers
                       BEGIN SELECT RAISE(ABORT, 'closure fault'); END"""
                )
        if case == "shutdown":
            close = runtime.closure_store.close_writer

            async def hold_commit(*args, **kwargs):
                parked.set()
                assert await asyncio.to_thread(release.wait, 15)
                return await close(*args, **kwargs)

            monkeypatch.setattr(runtime.closure_store, "close_writer", hold_commit)

        async def delegate(_state):
            execution_id = executor.execute_async("Use echo")
            result = native_executor.get_background_task_result(execution_id)
            results.append(result)
            stop = None
            try:
                if case in {"shutdown", "timeout"}:
                    assert await asyncio.to_thread(parked.wait, 12)
                    assert result.status.value == ("completed" if case == "shutdown" else "timed_out")
                    assert not result.execution_done_event.is_set()
                    assert state() == [(None,)]
                    if case == "shutdown":

                        async def stop_peer():
                            pending = asyncio.create_task(runtime.stop())
                            try:
                                await asyncio.sleep(0)
                                assert runtime.closing and not runtime.closed
                                assert runtime._executions
                            finally:
                                release.set()
                                await pending

                        stop = asyncio.create_task(_on_isolated_loop(stop_peer, loop=runtime.loop))
                        await stop
                        assert runtime.closed
            finally:
                release.set()
                assert await asyncio.to_thread(result.execution_done_event.wait, 15)
                native_executor.cleanup_background_task(execution_id)
            return {"messages": [AIMessage(content="parent continues")]}

        graph = StateGraph(MessagesState)
        graph.add_node("delegate", delegate)
        graph.add_edge(START, "delegate")
        graph.add_edge("delegate", END)
        parent = graph.compile(checkpointer=saver)
        await asyncio.wait_for(parent.ainvoke({"messages": [HumanMessage(content="Delegate")]}, {"configurable": {"thread_id": thread_id}}), 40)
        [result] = results
        assert result.status.value == {"timeout": "timed_out", "capacity": "failed"}.get(case, "completed"), result.error
        assert result.admission_failure == (case == "capacity")
        if case == "close_failure":
            assert any("closure unverified" in record.message and "IntegrityError" in record.message for record in caplog.records)
            assert result.result == "CHILD_FINAL"
        expected = {"shutdown": [(1,)], "timeout": [(None,)], "close_failure": [(None,)]}
        assert state() == expected.get(case, [])
    histories = inspect_thread(Path(config.database.sqlite_path), thread_id)
    if case == "capacity":
        assert not histories
    else:
        [history] = histories
        assert history["status"] == ("closed / retained" if case == "shutdown" else "unknown / retained")


@pytest.mark.asyncio
async def test_owner_loop_stop_releases_registry_entry(native_executor, tmp_path):
    """Teardown on a stopped owner loop must free the registry and fence dispatch."""
    from deerflow.subagents.checkpoints import _captured_runtime, _runtimes, capture_checkpoint_runtime, subagent_checkpoint_runtime

    config = _config(tmp_path)
    before_threads = set(threading.enumerate())
    async with make_checkpointer(config) as saver:
        manager = subagent_checkpoint_runtime(config, saver)
        runtime = await manager.__aenter__()
        owner = runtime.loop
        try:
            assert owner is not None
            assert _runtimes[id(saver)] is runtime

            # A dispatch captured while the runtime is live resolves it through
            # LangGraph's checkpointer config key.
            live_context = copy_context()
            live_context.run(var_child_runnable_config.set, {"configurable": {CONFIG_KEY_CHECKPOINTER: saver}})
            capture_checkpoint_runtime(live_context)
            assert live_context.get(_captured_runtime) is runtime

            # Stop the persistent owner loop before the context exits, as an
            # outer loop shutdown that could not drain its registered runtime.
            owner.call_soon_threadsafe(owner.stop)
            await asyncio.to_thread(native_executor._isolated_subagent_loop_thread.join, 10)
            assert not owner.is_running()

            with pytest.raises(RuntimeError, match="owner loop stopped"):
                await manager.__aexit__(None, None, None)

            assert runtime.closed is False
            assert runtime.closing is True
            assert id(saver) not in _runtimes

            # A later dispatch in a fresh context must not pick up the dead
            # runtime from the registry again.
            dispatch_context = copy_context()
            dispatch_context.run(var_child_runnable_config.set, {"configurable": {CONFIG_KEY_CHECKPOINTER: saver}})
            capture_checkpoint_runtime(dispatch_context)

            assert dispatch_context.get(_captured_runtime) is None
        finally:
            if owner is not None and not owner.is_closed():
                if owner.is_running():
                    await manager.__aexit__(None, None, None)
                else:
                    # Teardown could not drain the peer saver on the stopped
                    # owner loop. Run the stop on that loop before closing it so
                    # the peer SQLite connection and its worker thread exit.
                    await asyncio.to_thread(owner.run_until_complete, runtime.stop())
                    owner.close()
            _runtimes.pop(id(saver), None)
        assert runtime.closed
        await saver.setup()

    # Closing the loop above must not leave the drained peer's aiosqlite
    # connection worker thread behind.
    started = [thread for thread in threading.enumerate() if thread not in before_threads and "_connection_worker_thread" in thread.name]
    for thread in started:
        thread.join(timeout=10)
    assert not [thread for thread in started if thread.is_alive()]
