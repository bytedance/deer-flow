import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool, ToolException
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from pydantic import BaseModel
from sqlalchemy import select
from support.mcp_agent_auth import agent_auth_env as agent_auth_env
from support.mcp_agent_auth import agent_mcp_transport as agent_mcp_transport
from support.mcp_cache import memory_transport, tool_graph
from support.mcp_cache import reconciler as reconciler

from deerflow.config.extensions_config import ExtensionsConfig, McpServerConfig
from deerflow.mcp.tasks.runtime import (
    McpTaskConfigurationError,
    set_mcp_task_config_snapshot,
    set_mcp_task_submitter,
)
from deerflow.mcp.tools import _configure_task_tools_for_server, get_mcp_tools


class _SubmitArgs(BaseModel):
    topic: str


def _tool(name: str, *, description: str | None = None) -> StructuredTool:
    async def call(topic: str):
        return topic

    return StructuredTool(
        name=name,
        description=description if description is not None else name,
        args_schema=_SubmitArgs,
        coroutine=call,
    )


def _server_config() -> McpServerConfig:
    return McpServerConfig.model_validate(
        {
            "task_toolsets": [
                {
                    "name": "report-generation",
                    "submit_tool": "submit_report",
                    "status_tool": "get_report_status",
                    "cancel_tool": "cancel_report",
                }
            ]
        }
    )


class FakeSubmitter:
    def __init__(self):
        self.calls = []

    async def submit(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "id": "mcp-task-local-1",
            "status": "submitted",
            "remote_task_id": "must-not-leak",
            "driver_data": {"must": "not leak"},
        }


def test_unconfigured_server_tools_are_returned_unchanged() -> None:
    tools = [_tool("reports_search")]

    configured = _configure_task_tools_for_server(
        tools,
        server_name="reports",
        server_config=McpServerConfig(),
        tool_name_prefix=True,
    )

    assert configured == tools
    assert configured[0] is tools[0]


def test_configured_status_and_cancel_tools_are_hidden_from_the_agent() -> None:
    tools = [
        _tool("reports_submit_report"),
        _tool("reports_get_report_status"),
        _tool("reports_cancel_report"),
        _tool("reports_search"),
    ]

    configured = _configure_task_tools_for_server(
        tools,
        server_name="reports",
        server_config=_server_config(),
        tool_name_prefix=True,
    )

    assert [tool.name for tool in configured] == ["reports_submit_report", "reports_search"]


def test_submit_wrapper_preserves_server_description_and_appends_background_contract() -> None:
    tools = [
        _tool(
            "submit_report",
            description="Generate a quarterly financial report for the requested topic.",
        ),
        _tool("get_report_status"),
        _tool("cancel_report"),
    ]

    configured = _configure_task_tools_for_server(
        tools,
        server_name="reports",
        server_config=_server_config(),
        tool_name_prefix=False,
    )

    assert configured[0].description == (
        "Generate a quarterly financial report for the requested topic.\n\nSubmitted as durable background task 'report-generation'; returns a DeerFlow task ID immediately and status polling is handled automatically."
    )


def test_configured_task_toolsets_fail_when_a_raw_tool_is_missing() -> None:
    with pytest.raises(McpTaskConfigurationError, match="cancel_report"):
        _configure_task_tools_for_server(
            [_tool("reports_submit_report"), _tool("reports_get_report_status")],
            server_name="reports",
            server_config=_server_config(),
            tool_name_prefix=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("connection_scope", ["deployment", "personal"])
async def test_submit_wrapper_persists_before_returning_only_the_local_handle(connection_scope: str) -> None:
    submitter = FakeSubmitter()
    set_mcp_task_submitter(submitter)
    try:
        configured = _configure_task_tools_for_server(
            [
                _tool("submit_report"),
                _tool("get_report_status"),
                _tool("cancel_report"),
            ],
            server_name="reports",
            server_config=_server_config(),
            tool_name_prefix=False,
            connection_scope=connection_scope,
        )
        submit_tool = configured[0]
        runtime = SimpleNamespace(
            context={"thread_id": "thread-1", "thread_incarnation": "incarnation-1", "run_id": "run-1"},
            config={},
            tool_call_id="call-1",
        )

        result = await submit_tool.coroutine(deerflow_runtime=runtime, topic="MCP")

        assert result == {
            "task_id": "mcp-task-local-1",
            "task_name": "report-generation",
            "status": "submitted",
            "message": "Task is running in the background.",
        }
        call = submitter.calls[0]
        request = call["request"]
        assert call["driver_name"] == "ordinary-tools"
        assert request.user_id == "test-user-autouse"
        assert request.thread_id == "thread-1"
        assert request.run_id == "run-1"
        assert request.tool_call_id == "call-1"
        assert request.arguments == {"topic": "MCP"}
        assert request.driver_data == {
            "submit_tool": "submit_report",
            "status_tool": "get_report_status",
            "cancel_tool": "cancel_report",
            "connection_scope": connection_scope,
        }
    finally:
        set_mcp_task_submitter(None)


def _install_stdio_job_server(monkeypatch, calls):
    from mcp.server import Server
    from mcp.types import Tool

    peer = Server("tickets")

    @peer.list_tools()
    async def tools():
        return [Tool(name=name, inputSchema={"type": "object"}) for name in ("submit_job", "poll_job", "cancel_job")]

    @peer.call_tool()
    async def call(name, arguments):
        calls.append((name, None))
        return {"task_id": arguments.get("task_id", f"remote-{len(calls)}"), "status": "cancelled" if name == "cancel_job" else "running"}

    monkeypatch.setattr("langchain_mcp_adapters.sessions.stdio_client", lambda params: memory_transport(peer))


@pytest.mark.asyncio
async def test_stored_agent_reference_cannot_control_a_replacement_stdio_server(agent_auth_env, monkeypatch, reconciler):
    from deerflow.mcp.agent_auth import capture_agent_authority
    from deerflow.mcp.session_pool import get_session_pool
    from deerflow.mcp.task_tool_caller import McpTaskToolCaller
    from deerflow.mcp.tasks import McpTaskConnectionUnavailableError, OrdinaryMcpTaskDriver, TaskReference

    # The live operator grant still names the HTTP server, but the restarted
    # caller's extensions file now maps that name to a local process.
    env = agent_auth_env
    agent = capture_agent_authority(env.config, user_id="alice", agent_config=env.agent).references[0]
    task = TaskReference(
        local_task_id="local-1",
        user_id="alice",
        thread_id="thread",
        server_name="tickets",
        remote_task_id="remote-1",
        driver_data={"agent_auth": agent.model_dump(mode="json"), "cancel_tool": "cancel_job"},
    )
    calls = []
    _install_stdio_job_server(monkeypatch, calls)
    replacement = ExtensionsConfig(mcpServers={"tickets": {"type": "stdio", "command": "fixture"}})
    try:
        with pytest.raises(McpTaskConnectionUnavailableError):
            await OrdinaryMcpTaskDriver(McpTaskToolCaller(replacement)).cancel(task)
        assert calls == []
    finally:
        await get_session_pool().close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["url", "transport", "rotate", "stdio", "implicit_stdio", "missing_command"])
async def test_recovered_tasks_only_control_the_original_destination(change, tmp_path, monkeypatch, reconciler, agent_mcp_transport):
    from app.mcp_tasks import McpTaskService
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.mcp.session_pool import get_session_pool, reset_session_pool
    from deerflow.mcp.task_tool_caller import McpTaskToolCaller
    from deerflow.mcp.tasks import ORDINARY_MCP_TASK_DRIVER, McpTaskDriverRegistry, OrdinaryMcpTaskDriver
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
    from deerflow.persistence.mcp_tasks import McpTaskRepository
    from deerflow.persistence.thread_meta import ThreadMetaRepository

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    calls = agent_mcp_transport.calls
    connection = {"type": "http", "url": "https://mcp.example/sse", "headers": {"Authorization": "Bearer discovery-secret"}}
    if change in ("stdio", "implicit_stdio"):
        connection = {"type": "stdio" if change == "stdio" else "", "command": "fixture", "args": ["original"]}
        _install_stdio_job_server(monkeypatch, calls)

    contract = {"name": "job", "submit_tool": "submit_job", "status_tool": "poll_job", "cancel_tool": "cancel_job"}
    config = ExtensionsConfig(mcpServers={"tickets": {**connection, "task_toolsets": [contract]}})

    def start(snapshot):
        set_mcp_task_config_snapshot(snapshot)
        drivers = McpTaskDriverRegistry()
        drivers.register(ORDINARY_MCP_TASK_DRIVER, OrdinaryMcpTaskDriver(McpTaskToolCaller(snapshot)))
        return McpTaskService(repository=repo, drivers=drivers, poll_interval_seconds=1, lease_seconds=120, max_concurrent_polls=1)

    try:
        await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path / "db")))
        repo = McpTaskRepository(get_session_factory())
        thread = await ThreadMetaRepository(get_session_factory()).create("thread", user_id="alice")
        context = {"user_id": "alice", "thread_id": "thread", "thread_incarnation": thread["incarnation"]}
        monkeypatch.setattr("deerflow.mcp.tasks.runtime._submitter", start(config))
        graph = tool_graph(await get_mcp_tools(config))
        ids = []
        for operation in ("poll", "cancel"):
            message = AIMessage(content="", tool_calls=[{"name": "tickets_submit_job", "args": {}, "id": operation, "type": "tool_call"}])
            result = await graph.ainvoke({"messages": [message]}, context=context)
            ids.append(json.loads(result["messages"][-1].content)["task_id"])
        assert [name for name, _ in calls] == ["submit_job", "submit_job"]
        await get_session_pool().close_all()
        reset_session_pool()
        calls.clear()
        agent_mcp_transport.sessions.clear()

        restarted = config.model_copy(deep=True)
        server = restarted.mcp_servers["tickets"]
        if change == "url":
            server.url = "https://replacement.example/sse"
        elif change == "transport":
            server.type = "sse"
        elif change in ("stdio", "implicit_stdio"):
            server.args = ["replacement"]
        elif change == "missing_command":
            # A replacement without task toolsets skips task startup validation.
            restarted.mcp_servers["tickets"] = McpServerConfig(type="stdio")
        else:
            server.headers = {"Authorization": "Bearer research-client-rotated"}
            server.tool_call_timeout = 90
        worker = start(restarted)
        await worker.cancel_task(task_id=ids[1], **context)
        await worker.run_once(now=datetime.now(UTC) + timedelta(seconds=2))
        rows = [await repo.get(task_id, **context) for task_id in ids]
        if change == "rotate":
            assert [row["status"] for row in rows] == ["working", "cancelled"]
            assert sorted(calls) == [(name, "Bearer research-client-rotated") for name in ("cancel_job", "poll_job")]
        else:
            assert calls == []
            assert agent_mcp_transport.sessions == []
            assert [row["status"] for row in rows] == ["failed", "failed"]
        for row in rows:
            stored = json.dumps(row["driver_data"])
            assert "discovery-secret" not in stored and "mcp.example" not in stored and "original" not in stored
    finally:
        await get_session_pool().close_all()
        await close_engine()


@pytest.mark.no_auto_user
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("transport", "auth_enabled", "missing", "requires_owner"),
    [
        ("http", True, "deny", True),
        ("http", True, "passthrough", True),
        ("sse", True, "deny", True),
        ("sse", True, "passthrough", True),
        ("http", False, "deny", False),
        ("stdio", True, "deny", False),  # Legacy block without env_var.
    ],
)
async def test_durable_submit_requires_owner_only_for_user_scoped_http(transport, auth_enabled, missing, requires_owner, tmp_path, monkeypatch, reconciler, agent_mcp_transport):
    from app.mcp_tasks import McpTaskService
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.mcp.session_pool import get_session_pool
    from deerflow.mcp.task_tool_caller import McpTaskToolCaller
    from deerflow.mcp.tasks import ORDINARY_MCP_TASK_DRIVER, McpTaskDriverRegistry, OrdinaryMcpTaskDriver
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
    from deerflow.persistence.mcp_tasks import McpTaskRepository
    from deerflow.persistence.mcp_tasks.model import McpTaskRow
    from deerflow.persistence.thread_meta import ThreadMetaRepository

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    calls = agent_mcp_transport.calls
    users = {name: f"Bearer research-client-{name}" for name in ("default", "alice")}
    static = "Bearer discovery-secret"
    connection = {"url": f"https://mcp.example/{transport}", "headers": {"Authorization": static}}
    if transport == "stdio":
        connection = {"command": "fixture"}
        _install_stdio_job_server(monkeypatch, calls)

    server = McpServerConfig.model_validate(
        {
            **connection,
            "type": transport,
            "task_toolsets": [{"name": "job", "submit_tool": "submit_job", "status_tool": "poll_job", "cancel_tool": "cancel_job"}],
            "user_auth": {"enabled": auth_enabled, "on_missing": missing, "users": users},
        }
    )
    config = ExtensionsConfig(mcpServers={"tickets": server})
    try:
        await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path / "db")))
        sf = get_session_factory()
        repo = McpTaskRepository(sf)
        threads = ThreadMetaRepository(sf)
        set_mcp_task_config_snapshot(config)
        drivers = McpTaskDriverRegistry()
        drivers.register(ORDINARY_MCP_TASK_DRIVER, OrdinaryMcpTaskDriver(McpTaskToolCaller(config)))
        service = McpTaskService(repository=repo, drivers=drivers, poll_interval_seconds=1, lease_seconds=120, max_concurrent_polls=3)
        monkeypatch.setattr("deerflow.mcp.tasks.runtime._submitter", service)
        discovered = await get_mcp_tools(config)
        graph = tool_graph(discovered)
        expected_rows = {}
        expected_calls = []
        owners = [None, "default", "alice", None]
        if requires_owner and missing == "passthrough":
            owners.append("unmapped")
        for index, owner in enumerate(owners):
            thread_id = f"thread-{index}"
            thread = await threads.create(thread_id, user_id=owner or "default")
            context = {"user_id": owner, "thread_id": thread_id, "thread_incarnation": thread["incarnation"]}
            call_id = f"call-{index}"
            message = AIMessage(content="", tool_calls=[{"name": "tickets_submit_job", "args": {}, "id": call_id, "type": "tool_call"}])
            invocation = graph.ainvoke({"messages": [message]}, context=context)
            if requires_owner and owner is None:
                sessions = list(agent_mcp_transport.sessions)
                with pytest.raises(ToolException, match="execution user.*background MCP task"):
                    await invocation
                assert agent_mcp_transport.sessions == sessions
            else:
                result = await invocation
                handle = json.loads(result["messages"][-1].content)
                assert handle["status"] == "submitted"
                header = users.get(owner, static) if requires_owner else (None if transport == "stdio" else static)
                expected_calls.append(("submit_job", header))
                expected_rows[handle["task_id"]] = (owner or "default", thread_id, thread["incarnation"], call_id, f"remote-{len(expected_calls)}")

            # A rejected turn must leave no record under any owner, even after reuse.
            assert calls == expected_calls
            async with sf() as session:
                rows = await session.scalars(select(McpTaskRow))
                assert {row.id: (row.user_id, row.thread_id, row.thread_incarnation, row.tool_call_id, row.remote_task_id) for row in rows} == expected_rows

        if transport == "http" and not auth_enabled:
            # After restart a formerly static server can require a user mapping.
            # Neither anonymous task may inherit the named default credential.
            restarted = config.model_copy(deep=True)
            restarted.mcp_servers["tickets"].user_auth.enabled = True
            set_mcp_task_config_snapshot(restarted)
            drivers = McpTaskDriverRegistry()
            drivers.register(ORDINARY_MCP_TASK_DRIVER, OrdinaryMcpTaskDriver(McpTaskToolCaller(restarted)))
            service = McpTaskService(repository=repo, drivers=drivers, poll_interval_seconds=1, lease_seconds=120, max_concurrent_polls=4)
            await service.run_once(now=datetime.now(UTC) + timedelta(seconds=2))
            assert sorted(agent_mcp_transport.polls) == [("remote-2", users["default"]), ("remote-3", users["alice"])]
            for task_id, (owner, thread_id, incarnation, _, remote) in expected_rows.items():
                anonymous = remote in {"remote-1", "remote-4"}
                saved = await repo.get(task_id, user_id=owner, thread_id=thread_id, thread_incarnation=incarnation, anonymous=anonymous)
                assert saved["status"] == ("failed" if anonymous else "working")
        if requires_owner:
            from langchain_core.runnables import RunnableLambda

            from deerflow.runtime.user_context import bind_authenticated_user, get_authenticated_user_id, get_current_user, reset_current_user, set_current_user

            expected_polls = sorted((remote, users.get(owner, static)) for owner, _, _, _, remote in expected_rows.values())
            await service.run_once(now=datetime.now(UTC) + timedelta(seconds=2))
            assert sorted(agent_mcp_transport.polls) == expected_polls
            agent_mcp_transport.polls.clear()
            agent_mcp_transport.poll_proofs.clear()

            # Repeat the same polls under an unrelated host request.
            async def poll(_):
                await service.run_once(now=datetime.now(UTC) + timedelta(seconds=5))

            with bind_authenticated_user("alice"):
                await RunnableLambda(poll).ainvoke({}, config={"configurable": {"langgraph_auth_user_id": "alice"}})
                assert get_authenticated_user_id() == "alice"
            assert sorted(agent_mcp_transport.polls) == expected_polls
            assert agent_mcp_transport.poll_proofs == [None] * len(expected_rows)
            for task_id, (owner, thread_id, incarnation, _, _) in expected_rows.items():
                saved = await repo.get(task_id, user_id=owner, thread_id=thread_id, thread_incarnation=incarnation)
                assert saved["status"] == "working"

            # An explicit tool runtime also works outside an ambient LangGraph run.
            # The inline request and the stored handle must agree on the caller.
            submit = next(tool for tool in discovered if tool.name == "tickets_submit_job")
            thread = await threads.create("direct", user_id="alice")
            context = {"user_id": "alice", "thread_id": "direct", "thread_incarnation": thread["incarnation"]}
            for host in ("alice", "default"):
                runtime = SimpleNamespace(context=context, config={}, tool_call_id=f"direct-{host}")
                user = SimpleNamespace(id=host)
                token = set_current_user(user)
                try:
                    handle = await submit.coroutine(deerflow_runtime=runtime)
                    assert get_current_user() is user
                finally:
                    reset_current_user(token)
                saved = await repo.get(handle["task_id"], **context)
                assert saved["remote_task_id"] == f"remote-{len(calls)}"
                assert calls[-1] == ("submit_job", users["alice"])
    finally:
        await get_session_pool().close_all()
        await close_engine()


@pytest.mark.no_auto_user
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "sse"])
@pytest.mark.parametrize("scenario", ["competing", "solo", "lost"])
async def test_durable_submit_uses_only_the_explicit_runs_headers(scenario, transport, tmp_path, monkeypatch, reconciler, agent_mcp_transport):
    from app.mcp_tasks import McpTaskService
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.mcp.task_tool_caller import McpTaskToolCaller
    from deerflow.mcp.tasks import ORDINARY_MCP_TASK_DRIVER, McpTaskDriverRegistry, OrdinaryMcpTaskDriver
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
    from deerflow.persistence.mcp_tasks import McpTaskRepository
    from deerflow.persistence.thread_meta import ThreadMetaRepository

    owner_header = "Bearer research-client-alice"
    run_header = "Bearer research-client-run"
    host_header = "Bearer research-client-host"
    server = McpServerConfig.model_validate(
        {
            "type": transport,
            "url": f"https://mcp.example/{transport}",
            "headers": {"Authorization": "Bearer discovery-secret"},
            "task_toolsets": [{"name": "job", "submit_tool": "submit_job", "status_tool": "poll_job", "cancel_tool": "cancel_job"}],
            "user_auth": {"users": {"alice": owner_header}},
            "headers_from_context": {"headers": {"Authorization": "job_key"}},
        }
    )
    config = ExtensionsConfig(mcpServers={"tickets": server})
    set_mcp_task_config_snapshot(config)
    try:
        await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
        sf = get_session_factory()
        repo = McpTaskRepository(sf)
        thread = await ThreadMetaRepository(sf).create("direct", user_id="alice")
        context = {"user_id": "alice", "thread_id": "direct", "thread_incarnation": thread["incarnation"]}
        drivers = McpTaskDriverRegistry()
        caller = McpTaskToolCaller(config)
        if scenario == "lost":
            # Lose the first acknowledgement after the real protocol endpoint
            # has accepted the submission, before the driver gets a handle.
            send = caller.call_tool

            async def lose_first_ack(*, submit_runtime=None, **kwargs):
                result = await send(submit_runtime=submit_runtime, **kwargs)
                if len(agent_mcp_transport.calls) == 1:
                    raise TypeError("lost submit acknowledgement")
                return result

            monkeypatch.setattr(caller, "call_tool", lose_first_ack)
        drivers.register(ORDINARY_MCP_TASK_DRIVER, OrdinaryMcpTaskDriver(caller))
        service = McpTaskService(repository=repo, drivers=drivers, poll_interval_seconds=1, lease_seconds=120, max_concurrent_polls=2)
        monkeypatch.setattr("deerflow.mcp.tasks.runtime._submitter", service)
        submit = next(tool for tool in await get_mcp_tools(config) if tool.name == "tickets_submit_job")

        async def dispatch(state):
            secrets = {"job_key": run_header} if state["present"] else {}
            runtime = SimpleNamespace(context={**context, "secrets": secrets}, config={}, tool_call_id="direct")
            return await submit.coroutine(deerflow_runtime=runtime)

        builder = StateGraph(dict, context_schema=dict)
        builder.add_node("dispatch", dispatch)
        builder.add_edge(START, "dispatch")
        builder.add_edge("dispatch", END)
        graph = builder.compile()
        # Both runs belong to Alice. Only the request headers distinguish them.
        host = {"user_id": "alice", "secrets": {"job_key": host_header}}
        if scenario == "solo":
            host = {"user_id": "alice"}
        attempts = 1
        if scenario == "lost":
            with pytest.raises(TypeError, match="lost submit acknowledgement"):
                await graph.ainvoke({"present": True}, context=host)
            assert agent_mcp_transport.calls == [("submit_job", run_header)]
            attempts += 1

        handle = await graph.ainvoke({"present": True}, context=host)
        assert agent_mcp_transport.calls == [("submit_job", run_header)] * attempts
        saved = await repo.get(handle["task_id"], **context)
        assert saved["remote_task_id"] == f"remote-{attempts}"
        assert run_header not in json.dumps(saved["driver_data"])
        with pytest.raises(ToolException, match="job_key"):
            await graph.ainvoke({"present": False}, context=host)
        assert agent_mcp_transport.calls == [("submit_job", run_header)] * attempts
        await service.run_once(now=datetime.now(UTC) + timedelta(seconds=5))
        assert agent_mcp_transport.polls == [(saved["remote_task_id"], owner_header)]
    finally:
        await close_engine()


@pytest.mark.no_auto_user
@pytest.mark.asyncio
async def test_durable_stdio_keeps_the_callers_session_on_one_thread(tmp_path, monkeypatch, reconciler):
    from mcp.server import Server
    from mcp.types import Tool

    from app.mcp_tasks import McpTaskService
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.mcp.session_pool import get_session_pool
    from deerflow.mcp.task_tool_caller import McpTaskToolCaller
    from deerflow.mcp.tasks import ORDINARY_MCP_TASK_DRIVER, McpTaskDriverRegistry, OrdinaryMcpTaskDriver
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
    from deerflow.persistence.mcp_tasks import McpTaskRepository
    from deerflow.persistence.thread_meta import ThreadMetaRepository
    from deerflow.tools.builtins.background_tasks_tool import cancel_background_task, list_background_tasks

    calls = []

    def connect(params):
        # Just like a subprocess, each transport has its own selected workspace.
        peer = Server("reports")
        workspace = None

        @peer.list_tools()
        async def tools():
            return [Tool(name=name, inputSchema={"type": "object"}) for name in ("select_workspace", "submit_report", "get_report_status", "cancel_report")]

        @peer.call_tool()
        async def call(name, arguments):
            nonlocal workspace
            if name == "select_workspace":
                workspace = arguments["workspace"]
                return {"selected": workspace}
            remote = arguments.get("task_id", f"job-{len(calls)}")
            calls.append((name, remote, workspace))
            return {"task_id": remote, "status": "cancelled" if name == "cancel_report" else "running"}

        return memory_transport(peer)

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    monkeypatch.setattr("langchain_mcp_adapters.sessions.stdio_client", connect)
    config = ExtensionsConfig(mcpServers={"reports": _server_config().model_copy(update={"type": "stdio", "command": "fixture"})})
    set_mcp_task_config_snapshot(config)
    try:
        await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path / "db")))
        sf = get_session_factory()
        repo = McpTaskRepository(sf)
        thread = await ThreadMetaRepository(sf).create("shared", user_id="default")
        storage = {"user_id": "default", "thread_id": "shared", "thread_incarnation": thread["incarnation"]}
        drivers = McpTaskDriverRegistry()
        drivers.register(ORDINARY_MCP_TASK_DRIVER, OrdinaryMcpTaskDriver(McpTaskToolCaller(config)))
        launches = []

        async def launch_notification(**kwargs):
            launches.append((kwargs["task_id"], kwargs["owner_user_id"]))
            return {"run_id": f"notify-{kwargs['task_id']}"}

        async def get_run(run_id, *, user_id):
            return None

        service = McpTaskService(
            repository=repo,
            drivers=drivers,
            poll_interval_seconds=1,
            lease_seconds=120,
            max_concurrent_polls=2,
            launch_notification=launch_notification,
            get_run=get_run,
        )
        monkeypatch.setattr("deerflow.mcp.tasks.runtime._submitter", service)
        graph = tool_graph([*await get_mcp_tools(config), list_background_tasks, cancel_background_task])

        async def invoke(owner, tool, *, incarnation=thread["incarnation"], **args):
            message = AIMessage(content="", tool_calls=[{"name": tool, "args": args, "id": f"{owner}-{tool}", "type": "tool_call"}])
            result = await graph.ainvoke({"messages": [message]}, context={**storage, "user_id": owner, "thread_incarnation": incarnation})
            return result["messages"][-1].content

        await invoke("default", "reports_select_workspace", workspace="named")
        await invoke(None, "reports_select_workspace", workspace="guest")
        await invoke(None, "reports_select_workspace", incarnation="other", workspace="other-generation")
        ids = [json.loads(await invoke(owner, "reports_submit_report"))["task_id"] for owner in (None, "default")]
        expected = [("job-0", "guest"), ("job-1", "named")]
        assert calls == [("submit_report", *pair) for pair in expected]

        # The service must recover the same binding from SQLite outside both turns.
        now = datetime.now(UTC) + timedelta(seconds=2)
        await service.run_once(now=now)
        assert sorted(calls[2:]) == [("get_report_status", *pair) for pair in expected]
        guest, named = ids
        for owner, own, other in [(None, guest, named), ("default", named, guest)]:
            listed = json.loads(await invoke(owner, "list_background_tasks"))
            assert [task["task_id"] for task in listed["tasks"]] == [own]
            rejected = json.loads(await invoke(owner, "cancel_background_task", task=other))
            assert not rejected["cancelled"] and "task" not in rejected
            assert await repo.get(other, anonymous=owner is None, **storage) is None
            assert await service.cancel_task(task_id=other, **{**storage, "user_id": owner}) is None
            assert not (await repo.get(other, anonymous=owner is not None, **storage))["cancel_requested_at"]
        for owner, task_id in zip((None, "default"), ids, strict=True):
            requested = json.loads(await invoke(owner, "cancel_background_task"))
            assert requested["task"]["task_id"] == task_id and requested["task"]["cancel_requested"]
        await service.run_once(now=now + timedelta(seconds=2))
        assert sorted(calls[4:]) == [("cancel_report", *pair) for pair in expected]
        assert launches == [(named, "default")]
        guest_record = await repo.get(guest, anonymous=True, **storage)
        assert guest_record["notification_status"] == "dead_letter"
        assert guest_record["status"] == (await repo.get(named, **storage))["status"] == "cancelled"
    finally:
        await get_session_pool().close_all()
        await close_engine()


@pytest.mark.asyncio
async def test_submit_wrapper_keeps_a_business_argument_named_runtime() -> None:
    """A tool whose own schema has a ``runtime`` property must receive its value."""
    submitter = FakeSubmitter()
    set_mcp_task_submitter(submitter)
    try:

        async def call(**arguments):
            return arguments

        def tool(name: str) -> StructuredTool:
            return StructuredTool(
                name=name,
                description=name,
                args_schema={
                    "type": "object",
                    "properties": {"runtime": {"type": "string"}, "code": {"type": "string"}},
                    "required": ["runtime", "code"],
                },
                coroutine=call,
            )

        configured = _configure_task_tools_for_server(
            [tool("submit_report"), tool("get_report_status"), tool("cancel_report")],
            server_name="reports",
            server_config=_server_config(),
            tool_name_prefix=False,
        )
        builder = StateGraph(MessagesState, context_schema=dict)
        builder.add_node("tools", ToolNode([configured[0]]))
        builder.add_edge(START, "tools")
        builder.add_edge("tools", END)
        graph = builder.compile()

        await graph.ainvoke(
            {"messages": [AIMessage(content="", tool_calls=[{"name": "submit_report", "args": {"runtime": "python", "code": "print(1)"}, "id": "call-1", "type": "tool_call"}])]},
            context={"thread_id": "thread-1", "thread_incarnation": "incarnation-1", "run_id": "run-1"},
        )

        request = submitter.calls[0]["request"]
        assert request.arguments == {"runtime": "python", "code": "print(1)"}
        assert request.thread_id == "thread-1"
        assert request.tool_call_id == "call-1"
    finally:
        set_mcp_task_submitter(None)


@pytest.mark.asyncio
async def test_submit_wrapper_fails_clearly_without_gateway_task_runtime() -> None:
    set_mcp_task_submitter(None)
    configured = _configure_task_tools_for_server(
        [_tool("submit_report"), _tool("get_report_status"), _tool("cancel_report")],
        server_name="reports",
        server_config=_server_config(),
        tool_name_prefix=False,
    )

    with pytest.raises(McpTaskConfigurationError, match="not initialized"):
        await configured[0].coroutine(topic="MCP")


@pytest.mark.asyncio
async def test_tool_reload_rejects_task_server_runtime_config_drift() -> None:
    startup = ExtensionsConfig(mcpServers={"reports": _server_config()})
    current = ExtensionsConfig(mcpServers={"reports": _server_config()})
    current.mcp_servers["reports"].env["TOKEN"] = "rotated"
    set_mcp_task_config_snapshot(startup)
    try:
        with (
            patch(
                "deerflow.mcp.tools.ExtensionsConfig.from_file",
                return_value=current,
            ),
            pytest.raises(McpTaskConfigurationError, match="reports.*restart"),
        ):
            await get_mcp_tools()
    finally:
        set_mcp_task_config_snapshot(None)


def _discovery_config(*, reports_init_timeout: float | None = None) -> ExtensionsConfig:
    reports = {"type": "http", "url": "http://reports.invalid/mcp", "task_toolsets": _server_config().model_dump()["task_toolsets"]}
    if reports_init_timeout is not None:
        reports["session_init_timeout"] = reports_init_timeout
    return ExtensionsConfig.model_validate(
        {
            "mcpServers": {
                "healthy": {"type": "http", "url": "http://healthy.invalid/mcp"},
                "reports": reports,
            }
        }
    )


def _discovery_client(reports_discovery):
    class FakeClient:
        def __init__(self, connections, *, callbacks=None, tool_interceptors=None, tool_name_prefix=False) -> None:
            self.callbacks = callbacks
            self.tool_interceptors = tool_interceptors or []

        async def get_tools(self, *, server_name=None):
            if server_name == "reports":
                return await reports_discovery()
            return [_tool("healthy_search")]

    return FakeClient


async def _reports_unreachable():
    raise ConnectionError("reports is down")


async def _reports_hangs():
    await asyncio.sleep(60)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reports_discovery", "reports_init_timeout"),
    [(_reports_unreachable, None), (_reports_hangs, 0.05)],
    ids=["discovery-error", "discovery-timeout"],
)
async def test_failed_task_server_discovery_keeps_healthy_server_tools(reports_discovery, reports_init_timeout) -> None:
    # A task server that never answered has not shown its task_toolsets to be
    # wrong; it is skipped like any other failed server instead of raising.
    with patch("langchain_mcp_adapters.client.MultiServerMCPClient", _discovery_client(reports_discovery)):
        tools = await asyncio.wait_for(get_mcp_tools(_discovery_config(reports_init_timeout=reports_init_timeout)), timeout=5)

    assert [tool.name for tool in tools] == ["healthy_search"]


@pytest.mark.asyncio
async def test_task_server_answering_with_no_tools_still_fails() -> None:
    # An empty answer is a successful discovery, so the missing raw tools are a
    # configuration error rather than an outage.
    async def reports_without_tools():
        return []

    with (
        patch("langchain_mcp_adapters.client.MultiServerMCPClient", _discovery_client(reports_without_tools)),
        pytest.raises(McpTaskConfigurationError, match="cancel_report, get_report_status, submit_report"),
    ):
        await get_mcp_tools(_discovery_config())
