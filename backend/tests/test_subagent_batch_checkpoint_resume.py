"""Tests for opt-in durable batch subagent checkpoint resume ("Way A").

Uses deterministic local models, real SQLite checkpoint storage, and the real
isolated-loop execution path. PostgreSQL tests cover runtime admission and
ownership without requiring a live Postgres server or psycopg package.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import threading
from types import SimpleNamespace

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables.config import var_child_runnable_config
from langchain_core.tools import tool
from langgraph._internal._constants import CONFIG_KEY_CHECKPOINTER
from sqlalchemy.ext.asyncio import async_sessionmaker

from deerflow.config.app_config import AppConfig
from deerflow.config.checkpointer_config import CheckpointerConfig
from deerflow.config.database_config import DatabaseConfig
from deerflow.config.paths import Paths
from deerflow.config.subagent_batches_config import SubagentBatchesConfig
from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
from deerflow.persistence.engine import close_engine, get_engine, init_engine_from_config
from deerflow.persistence.subagent_batches import SubagentBatchRepository
from deerflow.runtime.checkpoint_mode import freeze_checkpoint_channel_mode
from deerflow.runtime.checkpointer.async_provider import make_checkpointer
from deerflow.subagents.batch_service import SubagentBatchService
from deerflow.subagents.checkpoints import (
    BatchResumeKey,
    SubagentCheckpointError,
    SubagentCheckpointRuntime,
    _runtimes,
    batch_checkpoint_namespace,
    capture_batch_checkpoint_runtime,
    checkpoint_has_tool_activity,
    prepare_batch_resume_input,
    repair_dangling_tool_calls,
    subagent_batch_checkpoint_scope,
    subagent_checkpoint_runtime,
)
from deerflow.subagents.config import SubagentConfig
from scripts.subagent_history_inventory import inspect_thread


def _config(tmp_path, *, checkpoint_enabled: bool = False, batch_resume_enabled: bool = True, mode: str = "full") -> AppConfig:
    return AppConfig.model_validate(
        {
            "models": [{"name": "offline", "use": "langchain_openai:ChatOpenAI", "model": "offline", "api_key": "unused"}],
            "database": {"backend": "sqlite", "sqlite_dir": str(tmp_path / "db"), "checkpoint_channel_mode": mode},
            "subagent_runtime": {
                "checkpoint_enabled": checkpoint_enabled,
                "batch_resume_enabled": batch_resume_enabled,
            },
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "memory": {"enabled": False},
            "summarization": {"enabled": False},
            "title": {"enabled": False},
        }
    )


class _ScriptedModel(BaseChatModel):
    handler: object

    @property
    def _llm_type(self) -> str:
        return "offline-batch-resume"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        answer = self.handler(messages)
        return ChatResult(generations=[ChatGeneration(message=answer)])


@pytest.fixture
def native_executor(monkeypatch, tmp_path):
    import deerflow.agents.thread_state
    import deerflow.subagents as package

    _ = deerflow.agents.thread_state
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("deerflow.config.paths._paths", Paths(str(tmp_path / "home")))
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    monkeypatch.delattr(package, "executor", raising=False)
    module = importlib.import_module("deerflow.subagents.executor")
    monkeypatch.setattr(module, "build_tracing_callbacks", lambda: [])
    yield module
    module._shutdown_isolated_subagent_loop()
    if getattr(package, "executor", None) is module:
        delattr(package, "executor")


def test_batch_resume_is_opt_in_default_false() -> None:
    assert SubagentRuntimeConfig().batch_resume_enabled is False
    assert SubagentRuntimeConfig(batch_resume_enabled=True).batch_resume_enabled is True


def test_batch_checkpoint_namespace_and_key_validation() -> None:
    ns0 = batch_checkpoint_namespace(batch_id="batch-1", item_id="item-1", retry_generation=0)
    ns1 = batch_checkpoint_namespace(batch_id="batch-1", item_id="item-1", retry_generation=1)
    assert ns0 == "deerflow_batch:batch-1:item-1:g0"
    assert ns1 == "deerflow_batch:batch-1:item-1:g1"
    assert ns0 != ns1
    key = BatchResumeKey(thread_id="t1", batch_id="batch-1", item_id="item-1", retry_generation=2)
    assert key.checkpoint_ns == "deerflow_batch:batch-1:item-1:g2"

    for bad_kwargs in (
        {"batch_id": "", "item_id": "item-1", "retry_generation": 0},
        {"batch_id": "batch-1", "item_id": "", "retry_generation": 0},
        {"batch_id": "batch-1", "item_id": "item-1", "retry_generation": -1},
        {"batch_id": "batch-1", "item_id": "item-1", "retry_generation": True},
        {"batch_id": "b:1", "item_id": "item-1", "retry_generation": 0},
        {"batch_id": "batch-1", "item_id": "i|1", "retry_generation": 0},
    ):
        with pytest.raises(ValueError):
            batch_checkpoint_namespace(**bad_kwargs)

    with pytest.raises(ValueError, match="thread_id"):
        BatchResumeKey(thread_id="", batch_id="batch-1", item_id="item-1")


def test_repair_dangling_tool_calls_handles_partial_and_reused_ids() -> None:
    partial = [
        HumanMessage(content="Run both"),
        AIMessage(
            content="",
            tool_calls=[
                {"id": "c1", "name": "step_one", "args": {}},
                {"id": "c2", "name": "step_two", "args": {}},
            ],
        ),
        ToolMessage(content="ok", tool_call_id="c1", name="step_one"),
    ]
    repairs = repair_dangling_tool_calls(partial)
    assert [msg.tool_call_id for msg in repairs] == ["c2"]
    assert repairs[0].name == "step_two"
    assert repairs[0].status == "error"
    assert repairs[0].additional_kwargs["deerflow_interrupted_tool_call"] is True

    reused = [
        HumanMessage(content="Turn 1"),
        AIMessage(content="", tool_calls=[{"id": "dup", "name": "step_one", "args": {}}]),
        ToolMessage(content="done", tool_call_id="dup", name="step_one"),
        AIMessage(content="", tool_calls=[{"id": "dup", "name": "step_two", "args": {}}]),
    ]
    reused_repairs = repair_dangling_tool_calls(reused)
    assert [msg.tool_call_id for msg in reused_repairs] == ["dup"]
    assert reused_repairs[0].name == "step_two"

    answered = [*partial, ToolMessage(content="ok2", tool_call_id="c2", name="step_two")]
    assert repair_dangling_tool_calls(answered) == []


def test_prepare_batch_resume_input_cases() -> None:
    empty = prepare_batch_resume_input([])
    assert empty.mode == "fresh"
    assert empty.input_payload is None
    assert empty.tool_executed is False

    pending = prepare_batch_resume_input([SystemMessage(content="sys"), HumanMessage(content="task")])
    assert pending.mode == "continue_pending"
    assert pending.input_payload is None
    assert pending.tool_executed is False

    early_fallback = prepare_batch_resume_input(
        [
            SystemMessage(content="sys", id="s1"),
            HumanMessage(content="task", id="h1"),
            AIMessage(content="Provider unavailable", id="fb1", additional_kwargs={"deerflow_error_fallback": True}),
        ]
    )
    assert early_fallback.mode == "resume"
    assert early_fallback.tool_executed is False
    assert early_fallback.input_payload is not None
    assert [m.id for m in early_fallback.input_payload["messages"]] == ["fb1"]

    with_dangling_and_fallback = prepare_batch_resume_input(
        [
            SystemMessage(content="sys", id="s1"),
            HumanMessage(content="task", id="h1"),
            AIMessage(content="", id="a1", tool_calls=[{"id": "c9", "name": "write_file", "args": {"path": "x"}}]),
            AIMessage(content="502", id="fb2", additional_kwargs={"deerflow_error_fallback": True}),
        ]
    )
    assert with_dangling_and_fallback.mode == "resume"
    assert with_dangling_and_fallback.tool_executed is True
    assert with_dangling_and_fallback.repaired_tool_call_ids == ("c9",)
    payload_msgs = with_dangling_and_fallback.input_payload["messages"]
    assert payload_msgs[0].id == "fb2"
    assert isinstance(payload_msgs[1], ToolMessage) and payload_msgs[1].tool_call_id == "c9"
    assert isinstance(payload_msgs[2], HumanMessage)
    assert payload_msgs[2].additional_kwargs["deerflow_resumed"] is True
    assert payload_msgs[2].additional_kwargs["hide_from_ui"] is True
    assert checkpoint_has_tool_activity([AIMessage(content="", tool_calls=[{"id": "x", "name": "t", "args": {}}])]) is True
    assert checkpoint_has_tool_activity([AIMessage(content="plain")]) is False


@pytest.mark.asyncio
async def test_postgres_backend_accepted_only_when_batch_resume_enabled(native_executor, tmp_path, monkeypatch) -> None:
    pool = object()

    class _FakePostgresSaver:
        def __init__(self, conn):
            self.conn = conn

    class _FakeWrappedSaver:
        def __init__(self, inner):
            self.source_saver = inner

    parent_pg = _FakePostgresSaver(pool)
    clone_pg = _FakePostgresSaver(pool)
    wrapped_pg = _FakeWrappedSaver(clone_pg)
    other_pg = _FakePostgresSaver(object())

    # Ownership holds across raw, cloned, and wrapped Postgres savers sharing a pool.
    cfg_pg = _config(tmp_path, checkpoint_enabled=False, batch_resume_enabled=True)
    cfg_pg.database.backend = "postgres"
    cfg_pg.database.postgres_url = "postgresql://user:pass@localhost/deerflow"
    rt = SubagentCheckpointRuntime(cfg_pg, parent_pg, history_enabled=False, batch_resume_enabled=True)
    assert rt.owns_parent_saver(parent_pg) is True
    assert rt.owns_parent_saver(clone_pg) is True
    assert rt.owns_parent_saver(wrapped_pg) is True
    assert rt.owns_parent_saver(other_pg) is False

    # Stub make_checkpointer so we verify runtime admission without a live Postgres server.
    from contextlib import asynccontextmanager

    from deerflow.runtime.checkpointer import async_provider

    @asynccontextmanager
    async def _fake_make_checkpointer(_cfg):
        yield _FakePostgresSaver(pool)

    monkeypatch.setattr(async_provider, "make_checkpointer", _fake_make_checkpointer)

    async with subagent_checkpoint_runtime(cfg_pg, parent_pg) as runtime:
        assert runtime is not None
        assert runtime.batch_resume_enabled is True
        assert runtime.history_enabled is False
        assert isinstance(runtime.saver, _FakePostgresSaver)
    assert runtime.closed is True

    # Legacy postgres checkpointer section is also accepted when batch_resume_enabled=True.
    cfg_legacy_pg = _config(tmp_path, checkpoint_enabled=False, batch_resume_enabled=True)
    cfg_legacy_pg.checkpointer = CheckpointerConfig(type="postgres", connection_string="postgresql://user:pass@localhost/deerflow")
    async with subagent_checkpoint_runtime(cfg_legacy_pg, parent_pg) as runtime:
        assert runtime is not None
        assert runtime.batch_resume_enabled is True

    # When batch_resume_enabled=False, checkpoint_enabled=True still rejects Postgres.
    cfg_history_only_pg = _config(tmp_path, checkpoint_enabled=True, batch_resume_enabled=False)
    cfg_history_only_pg.database.backend = "postgres"
    with pytest.raises(ValueError, match="only supports file-backed SQLite"):
        async with subagent_checkpoint_runtime(cfg_history_only_pg, parent_pg):
            pytest.fail("History-only checkpoint runtime must still reject Postgres")

    # Disabled flags yield None cleanly.
    cfg_disabled = _config(tmp_path, checkpoint_enabled=False, batch_resume_enabled=False)
    async with subagent_checkpoint_runtime(cfg_disabled, parent_pg) as runtime:
        assert runtime is None

    # InMemorySaver and :memory: SQLite remain rejected even with batch_resume_enabled=True.
    from langgraph.checkpoint.memory import InMemorySaver

    cfg_mem = _config(tmp_path, checkpoint_enabled=False, batch_resume_enabled=True)
    cfg_mem.database.backend = "memory"
    with pytest.raises(ValueError, match="persistent"):
        async with subagent_checkpoint_runtime(cfg_mem, InMemorySaver()):
            pytest.fail("InMemorySaver must be rejected")

    cfg_sqlite_mem = _config(tmp_path, checkpoint_enabled=False, batch_resume_enabled=True)
    cfg_sqlite_mem.checkpointer = CheckpointerConfig(type="sqlite", connection_string=":memory:")
    with pytest.raises(ValueError, match="file-backed"):
        async with subagent_checkpoint_runtime(cfg_sqlite_mem, parent_pg):
            pytest.fail(":memory: SQLite must be rejected")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["full", "delta"])
async def test_batch_resume_recovers_after_restart_and_repairs_dangling_tool_call(native_executor, tmp_path, monkeypatch, mode) -> None:
    app_config = _config(tmp_path, checkpoint_enabled=False, batch_resume_enabled=True, mode=mode)
    freeze_checkpoint_channel_mode(mode)

    step_one_calls: list[str] = []
    attempt2_seen_messages: list[list[object]] = []
    hanging_entered = threading.Event()
    phase = {"attempt": 1}

    @tool
    async def step_one(value: str) -> str:
        """Idempotent first step that completes before crash."""
        step_one_calls.append(value)
        return f"STEP1:{value}"

    @tool
    async def hanging_step(value: str) -> str:
        """Blocks on attempt 1 so cancellation simulates a mid-tool crash."""
        if phase["attempt"] == 1:
            hanging_entered.set()
            await asyncio.Event().wait()
        return f"STEP2:{value}"

    def _model_handler(messages):
        if phase["attempt"] == 1:
            if any(isinstance(m, ToolMessage) and m.tool_call_id == "call-step1" for m in messages):
                return AIMessage(content="", tool_calls=[{"id": "call-hang", "name": "hanging_step", "args": {"value": "v1"}}])
            return AIMessage(content="", tool_calls=[{"id": "call-step1", "name": "step_one", "args": {"value": "v1"}}])
        attempt2_seen_messages.append(list(messages))
        return AIMessage(content="RESUMED_OK")

    monkeypatch.setattr(native_executor, "create_chat_model", lambda **kwargs: _ScriptedModel(handler=_model_handler))
    key = BatchResumeKey(thread_id="batch-thread-1", batch_id="batch-1", item_id="item-1", retry_generation=0)

    def _make_executor(resume_key: BatchResumeKey) -> object:
        return native_executor.SubagentExecutor(
            config=SubagentConfig(name="batch-worker", description="Resume test", system_prompt="Execute steps.", timeout_seconds=30),
            tools=[step_one, hanging_step],
            parent_model="offline",
            thread_id="batch-thread-1",
            run_id="batch-run-1",
            app_config=app_config,
            batch_resume=resume_key,
        )

    # Attempt 1: runs step_one, persists checkpoint, hangs inside hanging_step, gets cancelled by shutdown.
    async with make_checkpointer(app_config) as saver1:
        async with subagent_checkpoint_runtime(app_config, saver1):
            exec1 = _make_executor(key)
            exec_id_1 = exec1.execute_async("Initial task prompt")
            assert await asyncio.to_thread(hanging_entered.wait, 10)
        # Runtime exit cancelled and drained attempt 1 before closing saver1.
        result1 = native_executor.get_background_task_result(exec_id_1)
        assert await asyncio.to_thread(result1.execution_done_event.wait, 10)
        assert result1.status.value == "cancelled"
        native_executor.cleanup_background_task(exec_id_1)

    assert step_one_calls == ["v1"]

    # Attempt 2: brand-new saver, runtime, and executor instance (simulated Gateway restart).
    phase["attempt"] = 2
    async with make_checkpointer(app_config) as saver2:
        async with subagent_checkpoint_runtime(app_config, saver2):
            exec2 = _make_executor(key)
            exec_id_2 = exec2.execute_async("Initial task prompt")
            result2 = native_executor.get_background_task_result(exec_id_2)
            assert await asyncio.to_thread(result2.execution_done_event.wait, 10)
            try:
                assert result2.status.value == "completed", result2.error
                assert result2.result == "RESUMED_OK"
                assert result2.tool_executed is True
            finally:
                native_executor.cleanup_background_task(exec_id_2)

    # step_one was NOT re-executed on resume.
    assert step_one_calls == ["v1"]
    assert len(attempt2_seen_messages) == 1
    seen = attempt2_seen_messages[0]
    # Original task prompt was NOT duplicated.
    human_msgs = [m for m in seen if isinstance(m, HumanMessage)]
    assert sum("Initial task prompt" in str(m.content) for m in human_msgs) == 1
    assert any(m.additional_kwargs.get("deerflow_resumed") is True for m in human_msgs)
    # Dangling tool call received a matching synthetic interrupted ToolMessage.
    repaired = [m for m in seen if isinstance(m, ToolMessage) and m.tool_call_id == "call-hang"]
    assert len(repaired) == 1
    assert repaired[0].status == "error"
    assert repaired[0].additional_kwargs["deerflow_interrupted_tool_call"] is True
    # Ordinary task history inventory ignores deerflow_batch namespaces.
    db_file = next((tmp_path / "db").glob("*.db"))
    assert inspect_thread(db_file, "batch-thread-1") == []

    # Incrementing retry_generation starts a clean, fresh checkpoint namespace.
    seen_gen1: list[list[object]] = []

    def _gen1_handler(messages):
        seen_gen1.append(list(messages))
        return AIMessage(content="FRESH_GEN1")

    monkeypatch.setattr(native_executor, "create_chat_model", lambda **kwargs: _ScriptedModel(handler=_gen1_handler))
    key_gen1 = BatchResumeKey(thread_id="batch-thread-1", batch_id="batch-1", item_id="item-1", retry_generation=1)
    async with make_checkpointer(app_config) as saver3:
        async with subagent_checkpoint_runtime(app_config, saver3):
            exec3 = _make_executor(key_gen1)
            exec_id_3 = exec3.execute_async("Fresh gen1 prompt")
            result3 = native_executor.get_background_task_result(exec_id_3)
            assert await asyncio.to_thread(result3.execution_done_event.wait, 10)
            try:
                assert result3.status.value == "completed", result3.error
                assert result3.result == "FRESH_GEN1"
                assert result3.tool_executed is False
            finally:
                native_executor.cleanup_background_task(exec_id_3)

    assert len(seen_gen1) == 1
    assert not any(isinstance(m, ToolMessage) for m in seen_gen1[0])
    assert not any(isinstance(m, HumanMessage) and m.additional_kwargs.get("deerflow_resumed") for m in seen_gen1[0])

    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(db_file)) as conn:
        namespaces = {row[0] for row in conn.execute("SELECT DISTINCT checkpoint_ns FROM checkpoints WHERE thread_id = ?", ("batch-thread-1",))}
    assert namespaces == {key.checkpoint_ns, key_gen1.checkpoint_ns}
    assert "" not in namespaces


@pytest.mark.asyncio
async def test_resumed_provider_outage_keeps_tool_executed_true(native_executor, tmp_path, monkeypatch) -> None:
    app_config = _config(tmp_path, checkpoint_enabled=False, batch_resume_enabled=True, mode="full")
    freeze_checkpoint_channel_mode("full")

    @tool
    async def side_effect(text: str) -> str:
        """Simulated external write."""
        return f"wrote:{text}"

    phase = {"attempt": 1}
    hanging_entered = threading.Event()

    @tool
    async def pause_here() -> str:
        """Interrupt after the first tool executed."""
        hanging_entered.set()
        await asyncio.Event().wait()
        return "never"

    def _model_handler(messages):
        if phase["attempt"] == 1:
            if any(isinstance(m, ToolMessage) and m.tool_call_id == "call-write" for m in messages):
                return AIMessage(content="", tool_calls=[{"id": "call-pause", "name": "pause_here", "args": {}}])
            return AIMessage(content="", tool_calls=[{"id": "call-write", "name": "side_effect", "args": {"text": "abc"}}])
        return AIMessage(
            content="Provider temporarily unavailable",
            additional_kwargs={"deerflow_error_fallback": True, "error_reason": "transient", "error_status_code": 503},
        )

    monkeypatch.setattr(native_executor, "create_chat_model", lambda **kwargs: _ScriptedModel(handler=_model_handler))
    key = BatchResumeKey(thread_id="outage-thread", batch_id="batch-outage", item_id="item-outage", retry_generation=0)

    def _make_exec():
        return native_executor.SubagentExecutor(
            config=SubagentConfig(name="batch-worker", description="Outage safety", system_prompt="Work.", timeout_seconds=30),
            tools=[side_effect, pause_here],
            parent_model="offline",
            thread_id="outage-thread",
            app_config=app_config,
            batch_resume=key,
        )

    async with make_checkpointer(app_config) as saver1:
        async with subagent_checkpoint_runtime(app_config, saver1):
            exec_id_1 = _make_exec().execute_async("Write data")
            assert await asyncio.to_thread(hanging_entered.wait, 10)
        res1 = native_executor.get_background_task_result(exec_id_1)
        assert await asyncio.to_thread(res1.execution_done_event.wait, 10)
        native_executor.cleanup_background_task(exec_id_1)

    phase["attempt"] = 2
    async with make_checkpointer(app_config) as saver2:
        async with subagent_checkpoint_runtime(app_config, saver2):
            exec_id_2 = _make_exec().execute_async("Write data")
            res2 = native_executor.get_background_task_result(exec_id_2)
            assert await asyncio.to_thread(res2.execution_done_event.wait, 10)
            try:
                assert res2.status.value == "failed"
                assert res2.provider_outage is True
                # No new tool ran on attempt 2, yet tool_executed MUST stay True so
                # batch_service does not refund the attempt.
                assert res2.tool_executed is True
            finally:
                native_executor.cleanup_background_task(exec_id_2)


@pytest.mark.asyncio
async def test_resume_strips_trailing_error_fallback_before_reinvoking_model(native_executor, tmp_path, monkeypatch) -> None:
    app_config = _config(tmp_path, checkpoint_enabled=False, batch_resume_enabled=True, mode="full")
    freeze_checkpoint_channel_mode("full")

    @tool
    async def echo(text: str) -> str:
        """Echo deterministic text."""
        return text

    phase = {"attempt": 1}
    seen_on_resume: list[list[object]] = []

    def _model_handler(messages):
        if phase["attempt"] == 1:
            if any(isinstance(m, ToolMessage) and m.tool_call_id == "c1" for m in messages):
                return AIMessage(
                    content="Transient outage",
                    additional_kwargs={"deerflow_error_fallback": True, "error_reason": "transient", "error_status_code": 503},
                )
            return AIMessage(content="", tool_calls=[{"id": "c1", "name": "echo", "args": {"text": "saved"}}])
        seen_on_resume.append(list(messages))
        return AIMessage(content="RECOVERED_AFTER_FALLBACK")

    monkeypatch.setattr(native_executor, "create_chat_model", lambda **kwargs: _ScriptedModel(handler=_model_handler))
    key = BatchResumeKey(thread_id="fb-thread", batch_id="batch-fb", item_id="item-fb", retry_generation=0)

    def _make_exec():
        return native_executor.SubagentExecutor(
            config=SubagentConfig(name="batch-worker", description="Fallback cleanup", system_prompt="Work.", timeout_seconds=30),
            tools=[echo],
            parent_model="offline",
            thread_id="fb-thread",
            app_config=app_config,
            batch_resume=key,
        )

    async with make_checkpointer(app_config) as saver1:
        async with subagent_checkpoint_runtime(app_config, saver1):
            exec_id_1 = _make_exec().execute_async("Do work")
            res1 = native_executor.get_background_task_result(exec_id_1)
            assert await asyncio.to_thread(res1.execution_done_event.wait, 10)
            assert res1.status.value == "failed"
            native_executor.cleanup_background_task(exec_id_1)

    phase["attempt"] = 2
    async with make_checkpointer(app_config) as saver2:
        async with subagent_checkpoint_runtime(app_config, saver2):
            exec_id_2 = _make_exec().execute_async("Do work")
            res2 = native_executor.get_background_task_result(exec_id_2)
            assert await asyncio.to_thread(res2.execution_done_event.wait, 10)
            try:
                assert res2.status.value == "completed", res2.error
                assert res2.result == "RECOVERED_AFTER_FALLBACK"
                assert res2.tool_executed is True
            finally:
                native_executor.cleanup_background_task(exec_id_2)

    assert len(seen_on_resume) == 1
    assert not any(isinstance(m, AIMessage) and m.additional_kwargs.get("deerflow_error_fallback") for m in seen_on_resume[0])
    assert any(isinstance(m, ToolMessage) and m.tool_call_id == "c1" for m in seen_on_resume[0])


@pytest.mark.asyncio
async def test_conservative_policy_refuses_automatic_checkpoint_resume(native_executor, tmp_path, monkeypatch) -> None:
    app_config = _config(tmp_path, checkpoint_enabled=False, batch_resume_enabled=True, mode="full")
    freeze_checkpoint_channel_mode("full")
    model_called = False

    def _model_handler(_messages):
        nonlocal model_called
        model_called = True
        return AIMessage(content="MUST_NOT_RUN")

    monkeypatch.setattr(native_executor, "create_chat_model", lambda **kwargs: _ScriptedModel(handler=_model_handler))
    conservative_key = BatchResumeKey(
        thread_id="cons-thread",
        batch_id="batch-cons",
        item_id="item-cons",
        retry_generation=0,
        recovery_policy="conservative",
    )

    async with make_checkpointer(app_config) as saver:
        async with subagent_checkpoint_runtime(app_config, saver):
            executor = native_executor.SubagentExecutor(
                config=SubagentConfig(name="batch-worker", description="Conservative guard", system_prompt="Work.", timeout_seconds=30),
                tools=[],
                parent_model="offline",
                thread_id="cons-thread",
                app_config=app_config,
                batch_resume=conservative_key,
            )
            exec_id = executor.execute_async("Do not resume")
            res = native_executor.get_background_task_result(exec_id)
            assert await asyncio.to_thread(res.execution_done_event.wait, 10)
            try:
                assert res.status.value == "failed"
                assert res.admission_failure is True
                assert "only permitted for retry-policy" in (res.error or "")
                assert model_called is False
            finally:
                native_executor.cleanup_background_task(exec_id)


@pytest.mark.asyncio
async def test_batch_service_passes_batch_resume_only_for_retry_when_enabled(tmp_path, monkeypatch) -> None:
    from deerflow.subagents import batch_service as service_module

    captured: list[dict[str, object]] = []

    class _FakeStatus:
        is_terminal = True
        value = "completed"

    class _FakeExecutor:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        def execute_async(self, prompt, task_id=None):
            return "exec-1"

    fake_result = SimpleNamespace(
        status=_FakeStatus(),
        result="done",
        error=None,
        stop_reason=None,
        admission_failure=False,
        provider_outage=False,
        tool_executed=False,
        ai_messages=[],
        token_usage_records=[],
        execution_done_event=threading.Event(),
    )
    fake_result.execution_done_event.set()
    monkeypatch.setattr(service_module, "SubagentExecutor", _FakeExecutor)
    monkeypatch.setattr(service_module, "get_background_task_result", lambda _id: fake_result)
    monkeypatch.setattr(service_module, "cleanup_background_task", lambda _id: None)
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **kwargs: [])

    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = async_sessionmaker(get_engine(), expire_on_commit=False)
        repo = SubagentBatchRepository(sf)
        from datetime import UTC, datetime

        now = datetime.now(UTC)

        async def _create_repo_batch(batch_id: str, recovery_policy: str) -> None:
            await repo.create_batch(
                batch_id=batch_id,
                user_id="user-1",
                thread_id="thread-1",
                run_id="run-1",
                tool_call_id=f"call-{batch_id}",
                submission_key=f"run-1:call-{batch_id}",
                title="Resume test",
                subagent_type="general-purpose",
                items=[{"key": f"{batch_id}-item-0", "prompt": "Process 0"}],
                max_live_items=2,
                max_running_items=1,
                max_attempts=2,
                recovery_policy=recovery_policy,
                execution_spec={
                    "subagent_config": {"name": "general-purpose", "description": "test", "system_prompt": "Work."},
                },
            )

        # 1. Default batch_resume_enabled=False -> batch_resume omitted even on retry policy.
        await _create_repo_batch("b-default", "retry")
        svc_default = SubagentBatchService(
            repository=repo,
            config=SubagentBatchesConfig(enabled=True, recovery_policy="retry"),
            runtime_config=SubagentRuntimeConfig(batch_resume_enabled=False),
            app_config=_config(tmp_path, batch_resume_enabled=False),
        )
        await svc_default.run_once(now=now)
        await asyncio.gather(*list(svc_default._executions.values()))
        assert "batch_resume" not in captured[-1]

        # 2. batch_resume_enabled=True + conservative -> batch_resume omitted.
        await _create_repo_batch("b-cons", "conservative")
        svc_cons = SubagentBatchService(
            repository=repo,
            config=SubagentBatchesConfig(enabled=True, recovery_policy="conservative"),
            runtime_config=SubagentRuntimeConfig(batch_resume_enabled=True),
            app_config=_config(tmp_path, batch_resume_enabled=True),
        )
        await svc_cons.run_once(now=now)
        await asyncio.gather(*list(svc_cons._executions.values()))
        assert "batch_resume" not in captured[-1]

        # 3. batch_resume_enabled=True + retry -> batch_resume populated with retry_generation=0.
        await _create_repo_batch("b-retry", "retry")
        svc_retry = SubagentBatchService(
            repository=repo,
            config=SubagentBatchesConfig(enabled=True, recovery_policy="retry"),
            runtime_config=SubagentRuntimeConfig(batch_resume_enabled=True),
            app_config=_config(tmp_path, batch_resume_enabled=True),
        )
        await svc_retry.run_once(now=now)
        await asyncio.gather(*list(svc_retry._executions.values()))
        key0 = captured[-1]["batch_resume"]
        assert isinstance(key0, BatchResumeKey)
        assert key0.batch_id == "b-retry"
        assert key0.retry_generation == 0
        assert key0.recovery_policy == "retry"

        # Verify real SQLite retry_item() advances retry_generation returned by claim_items().
        items = await repo.list_items("b-retry", user_id="user-1")
        item_id = items[0]["id"]
        # Mark failed so retry_item() accepts it.
        from sqlalchemy import update

        from deerflow.persistence.subagent_batches.model import SubagentBatchItemRow

        async with sf() as session:
            await session.execute(update(SubagentBatchItemRow).where(SubagentBatchItemRow.id == item_id).values(status="failed"))
            await session.commit()
        retried = await repo.retry_item("b-retry", item_id, user_id="user-1")
        assert retried is not None
        claimed = await repo.claim_items(now=now, lease_owner="w2", lease_seconds=60, limit=1)
        assert len(claimed) == 1
        assert claimed[0]["id"] == item_id
        assert claimed[0]["retry_generation"] == 1
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_batch_checkpoint_shutdown_drains_and_preserves_state(native_executor, tmp_path, monkeypatch) -> None:
    app_config = _config(tmp_path, checkpoint_enabled=False, batch_resume_enabled=True, mode="full")
    freeze_checkpoint_channel_mode("full")
    entered = threading.Event()
    cleanup_entered = threading.Event()
    release_cleanup = threading.Event()
    captured_contexts = []

    @tool
    async def blocking_step() -> str:
        """Wait until shutdown cancels execution."""
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup_entered.set()
            await asyncio.to_thread(release_cleanup.wait)
        return "done"

    def _model_handler(_messages):
        return AIMessage(content="", tool_calls=[{"id": "c-drain", "name": "blocking_step", "args": {}}])

    monkeypatch.setattr(native_executor, "create_chat_model", lambda **kwargs: _ScriptedModel(handler=_model_handler))
    key = BatchResumeKey(thread_id="drain-thread", batch_id="batch-drain", item_id="item-drain", retry_generation=0)

    def _make_exec():
        return native_executor.SubagentExecutor(
            config=SubagentConfig(name="batch-worker", description="Drain test", system_prompt="Work.", timeout_seconds=30),
            tools=[blocking_step],
            parent_model="offline",
            thread_id="drain-thread",
            app_config=app_config,
            batch_resume=key,
        )

    async with make_checkpointer(app_config) as saver:
        manager = subagent_checkpoint_runtime(app_config, saver)
        runtime = await manager.__aenter__()
        ctx = native_executor._copy_isolated_subagent_context()
        capture_batch_checkpoint_runtime(ctx)
        captured_contexts.append(ctx)
        exec_id = ctx.run(_make_exec().execute_async, "Drain me")
        res = native_executor.get_background_task_result(exec_id)
        stop_task = None
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            stop_task = asyncio.create_task(manager.__aexit__(None, None, None))
            assert await asyncio.to_thread(cleanup_entered.wait, 10)
            stop_task.cancel()
            await asyncio.sleep(0)
            assert not stop_task.done()
            assert runtime.closing is True
            assert runtime.closed is False
        finally:
            release_cleanup.set()
            if stop_task is not None:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(stop_task, 10)
            else:
                await manager.__aexit__(None, None, None)
        assert await asyncio.to_thread(res.execution_done_event.wait, 10)
        assert res.status.value == "cancelled"
        assert runtime.closed is True
        assert id(saver) not in _runtimes
        native_executor.cleanup_background_task(exec_id)

        # Pre-captured context remains fenced after runtime shutdown.
        late_id = captured_contexts[0].run(_make_exec().execute_async, "Late dispatch")
        late_res = native_executor.get_background_task_result(late_id)
        try:
            assert await asyncio.to_thread(late_res.execution_done_event.wait, 10)
            assert late_res.status.value == "failed"
            assert "shutting down" in (late_res.error or "")
        finally:
            native_executor.cleanup_background_task(late_id)

    # Checkpoint persisted cleanly and is readable from a fresh connection.
    async with make_checkpointer(app_config) as reader:
        saved = await reader.aget_tuple({"configurable": {"thread_id": "drain-thread", "checkpoint_ns": key.checkpoint_ns}})
        assert saved is not None
        messages = saved.checkpoint["channel_values"]["messages"]
        assert any(isinstance(m, AIMessage) and any(c["id"] == "c-drain" for c in m.tool_calls) for m in messages)


@pytest.mark.asyncio
async def test_multiple_active_batch_runtimes_fail_closed_unless_bound(native_executor, tmp_path) -> None:
    cfg1 = _config(tmp_path / "r1", batch_resume_enabled=True)
    cfg2 = _config(tmp_path / "r2", batch_resume_enabled=True)
    key = BatchResumeKey(thread_id="t-multi", batch_id="b-multi", item_id="i-multi", retry_generation=0)
    async with make_checkpointer(cfg1) as saver1, make_checkpointer(cfg2) as saver2:
        async with subagent_checkpoint_runtime(cfg1, saver1), subagent_checkpoint_runtime(cfg2, saver2) as rt2:
            ctx = native_executor._copy_isolated_subagent_context()
            capture_batch_checkpoint_runtime(ctx)
            with pytest.raises(SubagentCheckpointError, match="Multiple subagent batch checkpoint runtimes"):

                async def _enter():
                    async with subagent_batch_checkpoint_scope(batch_resume=key, run_id=None, agent_name="worker"):
                        pass

                await asyncio.create_task(_enter(), context=ctx)

            # Binding explicitly succeeds and selects rt2.saver on rt2.loop.
            ctx_bound = native_executor._copy_isolated_subagent_context()
            capture_batch_checkpoint_runtime(ctx_bound, explicit_runtime=rt2)

            async def _check_bound() -> tuple[object, str]:
                async with subagent_batch_checkpoint_scope(batch_resume=key, run_id=None, agent_name="worker"):
                    cfg = var_child_runnable_config.get() or {}
                    configurable = cfg.get("configurable", {})
                    return configurable.get(CONFIG_KEY_CHECKPOINTER), configurable.get("checkpoint_ns", "")

            saver_seen, ns_seen = await asyncio.wrap_future(ctx_bound.run(asyncio.run_coroutine_threadsafe, _check_bound(), rt2.loop))
            assert saver_seen is rt2.saver
            assert ns_seen == key.checkpoint_ns
