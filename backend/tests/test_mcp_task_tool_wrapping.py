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
    from mcp.server import Server
    from mcp.types import Tool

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
        peer = Server("tickets")

        @peer.list_tools()
        async def tools():
            return [Tool(name=name, inputSchema={"type": "object"}) for name in ("submit_job", "poll_job", "cancel_job")]

        @peer.call_tool()
        async def call(name, arguments):
            calls.append((name, None))
            return {"task_id": f"remote-{len(calls)}", "status": "running"}

        monkeypatch.setattr("langchain_mcp_adapters.sessions.stdio_client", lambda params: memory_transport(peer))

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
        set_mcp_task_submitter(service)
        graph = tool_graph(await get_mcp_tools(config))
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

        if requires_owner:
            # Poll outside the originating graph. Only the stored owners remain.
            await service.run_once(now=datetime.now(UTC) + timedelta(seconds=2))
            assert sorted(agent_mcp_transport.polls) == sorted((remote, users.get(owner, static)) for owner, _, _, _, remote in expected_rows.values())
            for task_id, (owner, thread_id, incarnation, _, _) in expected_rows.items():
                saved = await repo.get(task_id, user_id=owner, thread_id=thread_id, thread_incarnation=incarnation)
                assert saved["status"] == "working"
    finally:
        set_mcp_task_submitter(None)
        set_mcp_task_config_snapshot(None)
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
