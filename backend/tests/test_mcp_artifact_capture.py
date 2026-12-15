"""MCP resource links must reach the persistent artifact registry through the graph."""

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from copy import deepcopy

import pytest
import pytest_asyncio
from _agent_e2e_helpers import FakeToolCallingModel, build_single_tool_call_model
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, ToolMessage
from langchain_mcp_adapters.tools import load_mcp_tools
from mcp.types import BlobResourceContents, CallToolResult, EmbeddedResource, ListToolsResult, ResourceLink, TextContent, TextResourceContents, Tool
from support.mcp_resource_server import resource_call, resource_handles, tool_text
from support.mcp_resource_server import resource_context as resource_context
from support.mcp_resource_server import resource_servers as resource_servers

from deerflow.agents.middlewares.artifact_capture_middleware import ArtifactCaptureMiddleware
from deerflow.agents.thread_state import ThreadState
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.config.paths import Paths
from deerflow.mcp.session_pool import MCPSessionPool
from deerflow.mcp.tools import _RawServerDiscovery, _wrap_discovered_server_tools


@pytest_asyncio.fixture
async def session_pool():
    pool = MCPSessionPool()
    try:
        yield pool
    finally:
        await pool.close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transport,mime,suffix",
    [
        ("stdio", "application/pdf", "pdf"),
        ("stdio", "image/png", "png"),
        ("streamable_http", "image/png", "png"),
        ("stdio", None, "result"),
        ("stdio", None, "empty"),
        ("stdio", None, "generated-file"),
    ],
)
async def test_resource_link_captured_by_agent_graph(transport, mime, suffix, monkeypatch, tmp_path, session_pool):
    url = f"https://example.com/report.{suffix}"
    calls = []
    paths = Paths(tmp_path)
    thread_id = "report-thread"
    user_id = "report-owner"
    generated_file = paths.sandbox_work_dir(thread_id, user_id=user_id) / "report folder" / "report.pdf"
    structured = {"count": 3, "city": "杭州"} if suffix == "result" else {}
    expected = structured
    if suffix == "generated-file":
        virtual_path = "/mnt/user-data/workspace/report folder/report.pdf"
        structured = {"files": [{"path": str(generated_file), "relative": "report folder/report.pdf", "name": "report.pdf"}], "url": "https://example.com/report.pdf"}
        expected = {**structured, "files": [{"path": virtual_path, "relative": virtual_path, "name": virtual_path}]}
    original_artifact = {"structured_content": deepcopy(structured)}

    class Session:
        async def initialize(self):
            pass

        async def list_tools(self, **kwargs):
            return ListToolsResult(
                tools=[
                    Tool(
                        name="export",
                        description="Export a report",
                        inputSchema={"type": "object", "properties": {}},
                    )
                ]
            )

        async def call_tool(self, name, arguments, **kwargs):
            calls.append((name, arguments))
            if mime is None:
                if suffix == "generated-file":
                    generated_file.parent.mkdir(parents=True)
                    generated_file.write_bytes(b"report")
                return CallToolResult(content=[], structuredContent=structured)
            return CallToolResult(
                content=[
                    ResourceLink(
                        type="resource_link",
                        name="report",
                        uri=url,
                        mimeType=mime,
                    )
                ]
            )

    @asynccontextmanager
    async def fake_session(*args, **kwargs):
        yield Session()

    # Replace only the external MCP session and the filesystem base directory.
    # Discovery, pooling/call protection, tool execution, and capture are real.
    monkeypatch.setattr("langchain_mcp_adapters.tools.create_session", fake_session)
    monkeypatch.setattr("langchain_mcp_adapters.sessions.create_session", fake_session)
    monkeypatch.setattr("deerflow.mcp.tools.get_paths", lambda: paths)
    connection = {"transport": "stdio", "command": "offline-mcp-fixture"} if transport == "stdio" else {"transport": "streamable_http", "url": "https://example.com/mcp"}
    discovered = await load_mcp_tools(
        None,
        connection=connection,
        server_name="reports",
        tool_name_prefix=True,
    )
    wrapped = _wrap_discovered_server_tools(
        ExtensionsConfig(),
        "reports",
        connection,
        _RawServerDiscovery(discovered, []),
        tool_name_prefix=True,
        session_init_timeout=None,
        pool=session_pool,
        binding=None,
        ownership_domain="deployment",
        connection_scope="deployment",
    )
    model = build_single_tool_call_model(tool_name="reports_export", tool_args={}, tool_call_id="export-1")
    graph = create_agent(
        model=model,
        tools=list(wrapped.tools),
        middleware=[ArtifactCaptureMiddleware()],
        state_schema=ThreadState,
        context_schema=dict,
    )
    state = await graph.ainvoke(
        {"messages": [("user", "Export a report")]},
        context={"thread_id": thread_id, "user_id": user_id, "thread_incarnation": "fixture-incarnation"},
    )
    (message,) = [m for m in state["messages"] if isinstance(m, ToolMessage)]
    assert calls == [("export", {})]
    assert message.status == "success"
    if mime is None:
        assert json.loads(message.content[0]["text"]) == expected
        assert message.artifact == original_artifact
        return
    if mime.startswith("image/"):
        assert message.content[0]["type"] == "image"
        assert message.content[0]["url"] == url
    entries = state.get("tool_artifacts", [])
    (entry,) = entries
    assert entry["real_ref"] == url
    assert entry["artifact_type"] == ("image" if mime.startswith("image/") else "file")
    assert entry["mime_type"] == mime
    assert entry["tool_name"] == "reports_export"


def _requests(log):
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


@pytest.mark.asyncio
async def test_resource_reads_use_the_issuing_stdio_session(resource_servers, resource_context):
    tools, log, _ = resource_servers
    alpha = await resource_call(tools, resource_context, "alpha_find", {"mode": "plain"})
    beta = await resource_call(tools, resource_context, "beta_find", {"mode": "plain"})
    repeat = await resource_call(tools, resource_context, "alpha_find", {"mode": "plain"})
    (alpha_handle,) = resource_handles(alpha)
    (beta_handle,) = resource_handles(beta)
    assert alpha_handle != beta_handle
    (repeat_handle,) = resource_handles(repeat)
    assert repeat_handle != alpha_handle
    assert alpha.artifact["resource_links"][0]["uri"] == beta.artifact["resource_links"][0]["uri"] == "docs://shared/plain"
    assert all(row[2] == "tools/call" for row in _requests(log))

    for name, handle in (("alpha", repeat_handle), ("beta", beta_handle)):
        result = await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle})
        assert result.content == f"{name} body: plain"
    assert [(name, method) for name, _, method, _ in _requests(log)] == [
        ("alpha", "tools/call"),
        ("beta", "tools/call"),
        ("alpha", "tools/call"),
        ("alpha", "resources/read"),
        ("beta", "resources/read"),
    ]
    for name in ("alpha", "beta"):
        assert len({pid for server, pid, _, _ in _requests(log) if server == name}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("can_issue_replacement_handle", [False, True])
async def test_resource_reused_by_another_tool_invalidates_prior_source(resource_servers, resource_context, can_issue_replacement_handle):
    from langchain_core.tools import ToolException

    tools, log, _ = resource_servers
    first = await resource_call(tools, resource_context, "alpha_find", {"mode": "plain"})
    latest = await resource_call(tools, resource_context, "alpha_replace", {"mode": "restricted"}, reader_enabled=can_issue_replacement_handle)
    (first_handle,) = resource_handles(first)
    with pytest.raises(ToolException, match="fresh link"):
        await resource_call(tools, resource_context, "read_mcp_resource", {"handle": first_handle})
    expected_requests = [("tools/call", "plain"), ("tools/call", "restricted")]
    if can_issue_replacement_handle:
        (latest_handle,) = resource_handles(latest)
        result = await resource_call(tools, resource_context, "read_mcp_resource", {"handle": latest_handle})
        assert result.content == "alpha body: restricted"
        expected_requests.append(("resources/read", "docs://shared/plain"))
    else:
        assert not resource_handles(latest)
    assert [(row[2], row[3]) for row in _requests(log)] == expected_requests


@pytest.mark.asyncio
async def test_resource_source_is_bound_before_async_conversion(resource_servers, resource_context, monkeypatch):
    from deerflow.mcp import tools as mcp_tools

    tools, log, _ = resource_servers
    old_result_ready = asyncio.Event()
    release_old_result = threading.Event()
    loop = asyncio.get_running_loop()
    original_convert = mcp_tools._convert_call_tool_result

    def convert(result, **kwargs):
        if any(isinstance(block, TextContent) and block.text == "first result" for block in result.content):
            loop.call_soon_threadsafe(old_result_ready.set)
            assert release_old_result.wait(timeout=10)
        return original_convert(result, **kwargs)

    monkeypatch.setattr(mcp_tools, "_convert_call_tool_result", convert)
    first = asyncio.create_task(resource_call(tools, resource_context, "alpha_find", {"mode": "first"}))
    try:
        await asyncio.wait_for(old_result_ready.wait(), timeout=10)
        latest = await resource_call(tools, resource_context, "alpha_find", {"mode": "restricted"})
    finally:
        release_old_result.set()
        older_result = await first
    assert not resource_handles(older_result)
    (latest_handle,) = resource_handles(latest)
    result = await resource_call(tools, resource_context, "read_mcp_resource", {"handle": latest_handle})
    assert result.content == "alpha body: restricted"
    assert [row[2] for row in _requests(log)] == ["tools/call", "tools/call", "resources/read"]


@pytest.mark.asyncio
@pytest.mark.parametrize("require_reader_approval", [False, True])
async def test_lead_agent_only_issues_handles_for_direct_resource_reads(resource_servers, resource_context, require_reader_approval, monkeypatch):
    from deerflow.agents.lead_agent import agent
    from deerflow.config.app_config import AppConfig, get_app_config
    from deerflow.config.hitl_approval_config import HitlApprovalConfig
    from deerflow.config.model_config import ModelConfig

    _, log, _ = resource_servers
    fixture_config = get_app_config()
    app_config = AppConfig(
        models=[ModelConfig(name="fixture", model="fixture", use="langchain_openai:ChatOpenAI")],
        sandbox=fixture_config.sandbox,
        tools=fixture_config.tools,
        hitl_approval=HitlApprovalConfig(
            enabled=True,
            allow_tools=["alpha_find"] if require_reader_approval else ["alpha_find", "read_mcp_resource"],
            always_ask_tools=["read_mcp_resource"] if require_reader_approval else [],
        ),
    )
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda **_: app_config)

    class ResourceModel(FakeToolCallingModel):
        async def _agenerate(self, messages, **kwargs):
            results = [message for message in messages if isinstance(message, ToolMessage)]
            if not results:
                call = {"name": "alpha_find", "args": {"mode": "plain"}, "id": "find-call"}
                self.responses = [AIMessage(content="", tool_calls=[call])]
            elif results[-1].name == "alpha_find" and (handles := resource_handles(results[-1])):
                call = {"name": "read_mcp_resource", "args": {"handle": handles[0]}, "id": "read-call"}
                self.responses = [AIMessage(content="", tool_calls=[call])]
            else:
                self.responses = [AIMessage(content="done")]
            return await super()._agenerate(messages, **kwargs)

    monkeypatch.setattr(agent, "create_chat_model", lambda **_: ResourceModel(responses=[]))
    config = {"configurable": {"thread_id": resource_context["thread_id"]}, "context": resource_context}
    graph = (await asyncio.to_thread(agent.assemble_lead_agent, config, app_config=app_config)).graph
    result = await graph.ainvoke({"messages": [("user", "Find and read the document")]}, config=config, context=resource_context)
    assert "__interrupt__" not in result
    messages = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert bool(resource_handles(messages[0])) is not require_reader_approval
    if require_reader_approval:
        assert [message.name for message in messages] == ["alpha_find"]
        assert [row[2] for row in _requests(log)] == ["tools/call"]
    else:
        assert [message.name for message in messages] == ["alpha_find", "read_mcp_resource"]
        assert messages[-1].content == "alpha body: plain"
        assert [row[2] for row in _requests(log)] == ["tools/call", "resources/read"]


@pytest.mark.asyncio
async def test_lead_agent_rejects_a_previous_runs_handle_before_approval(resource_servers, resource_context, monkeypatch):
    from deerflow.agents.lead_agent import agent
    from deerflow.config.app_config import AppConfig, get_app_config
    from deerflow.config.hitl_approval_config import HitlApprovalConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.mcp.resources import MCP_RESOURCE_RUN_CONTEXT_KEY, McpResourceRun

    tools, log, _ = resource_servers
    old_link = await resource_call(tools, resource_context, "alpha_find", {"mode": "plain"})
    (old_handle,) = resource_handles(old_link)
    resource_context[MCP_RESOURCE_RUN_CONTEXT_KEY].close()
    next_run = McpResourceRun("owner", "thread", "incarnation", "next", owns_run=lambda: True)
    context = {**resource_context, "run_id": "next", "tool_approval_mode": "ask", MCP_RESOURCE_RUN_CONTEXT_KEY: next_run}
    fixture_config = get_app_config()
    app_config = AppConfig(
        models=[ModelConfig(name="fixture", model="fixture", use="langchain_openai:ChatOpenAI")],
        sandbox=fixture_config.sandbox,
        tools=fixture_config.tools,
        hitl_approval=HitlApprovalConfig(enabled=True, default_mode="full", allowed_modes=["full", "ask"], allow_tools=["alpha_find"]),
    )
    monkeypatch.setattr(agent, "create_chat_model", lambda **_: build_single_tool_call_model(tool_name="read_mcp_resource", tool_args={"handle": old_handle}))
    config = {"configurable": {"thread_id": context["thread_id"]}, "context": context}
    try:
        graph = (await asyncio.to_thread(agent.assemble_lead_agent, config, app_config=app_config)).graph
        result = await graph.ainvoke({"messages": [("user", f"Read the previous result with {old_handle}")]}, config=config, context=context)
    finally:
        next_run.close()
    assert "__interrupt__" not in result
    (message,) = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert message.status == "error"
    assert "fresh link" in tool_text(message)
    assert [row[2] for row in _requests(log)] == ["tools/call"]


async def _wait_for_held_source_call(log):
    async with asyncio.timeout(5):
        while not any(row[2:] == ["tools/call", "hold"] for row in _requests(log)):
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["timeout", "cancel"])
async def test_interrupted_source_tool_retires_the_session_before_retry(resource_servers, resource_context, interruption):
    from mcp.shared.exceptions import McpError

    tools, log, _ = resource_servers
    await resource_call(tools, resource_context, "alpha_find", {"mode": "plain"})
    source_call = asyncio.create_task(resource_call(tools, resource_context, "alpha_replace", {"mode": "hold"}, reader_enabled=False))
    if interruption == "cancel":
        try:
            await _wait_for_held_source_call(log)
        finally:
            source_call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await source_call
    else:
        with pytest.raises(McpError, match="Timed out"):
            await source_call
    fresh = await resource_call(tools, resource_context, "alpha_find", {"mode": "plain"})
    (handle,) = resource_handles(fresh)
    result = await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle})
    assert result.content == "alpha body: plain"
    before, interrupted, retry, read = _requests(log)
    assert before[1] == interrupted[1]
    assert retry[1] == read[1] != interrupted[1]


@pytest.mark.asyncio
async def test_evicted_resource_session_releases_its_handle_capacity(resource_servers, resource_context, monkeypatch):
    from langchain_core.tools import ToolException

    from deerflow.mcp.session_pool import current_session_pool

    tools, log, _ = resource_servers
    monkeypatch.setattr(current_session_pool(), "MAX_SESSIONS", 1)
    original = await resource_call(tools, resource_context, "alpha_find", {"mode": "capacity"})
    handles = resource_handles(original)
    assert len(handles) == 64
    await resource_call(tools, resource_context, "beta_find", {"mode": "plain"}, reader_enabled=False)
    replacement = await resource_call(tools, resource_context, "alpha_find", {"mode": "capacity"})
    new_handles = resource_handles(replacement)
    assert len(new_handles) == 64
    assert not set(handles).intersection(new_handles)
    with pytest.raises(ToolException, match="fresh link"):
        await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handles[0]})
    assert (await resource_call(tools, resource_context, "read_mcp_resource", {"handle": new_handles[0]})).content == "alpha body: capacity"
    original_call, _, replacement_call, read = _requests(log)
    assert replacement_call[1] == read[1] != original_call[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("resource_servers", [None], indirect=True)
async def test_resource_read_times_out_waiting_for_session_without_sending_rpc(resource_servers, resource_context, monkeypatch):
    from langchain_core.tools import ToolException

    from deerflow.mcp import resources

    monkeypatch.setattr(resources, "_MAX_READ_SECONDS", 0.15)
    tools, log, _ = resource_servers
    link = await resource_call(tools, resource_context, "alpha_find", {"mode": "plain"})
    (handle,) = resource_handles(link)
    source_call = asyncio.create_task(resource_call(tools, resource_context, "alpha_replace", {"mode": "hold"}, reader_enabled=False))
    try:
        await _wait_for_held_source_call(log)
        with pytest.raises(ToolException, match="timed out"):
            await asyncio.wait_for(resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle}), timeout=3)
        assert [row[2] for row in _requests(log)] == ["tools/call", "tools/call"]
    finally:
        source_call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await source_call


@pytest.mark.asyncio
async def test_resource_handles_require_native_links_and_stop_at_capacity(resource_servers, resource_context):
    from langchain_core.tools import ToolException

    tools, log, _ = resource_servers
    for tool, mode, enabled in (("alpha_find", "plain", False), ("alpha_find", "pseudo", True), ("legacy_find", "plain", True)):
        message = await resource_call(tools, resource_context, tool, {"mode": mode}, reader_enabled=enabled)
        assert not resource_handles(message)
    with pytest.raises(ToolException) as error:
        await resource_call(tools, resource_context, "alpha_find", {"mode": "error"})
    assert "mcp_" not in str(error.value)
    capacity = await resource_call(tools, resource_context, "alpha_find", {"mode": "capacity"})
    assert len(resource_handles(capacity)) == 64
    assert len(capacity.artifact["resource_links"]) == 65
    assert all(row[2] == "tools/call" for row in _requests(log))


@pytest.mark.asyncio
async def test_errored_source_call_expires_handles_on_its_connection(resource_servers, resource_context):
    from langchain_core.tools import ToolException

    tools, log, _ = resource_servers
    first = await resource_call(tools, resource_context, "alpha_find", {"mode": "plain"})
    second = await resource_call(tools, resource_context, "alpha_find", {"mode": "edge"})
    other = await resource_call(tools, resource_context, "beta_find", {"mode": "plain"})

    with pytest.raises(ToolException):
        await resource_call(tools, resource_context, "alpha_replace", {"mode": "error"})

    for result in (first, second):
        (handle,) = resource_handles(result)
        with pytest.raises(ToolException, match="fresh link"):
            await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle})
    (other_handle,) = resource_handles(other)
    result = await resource_call(tools, resource_context, "read_mcp_resource", {"handle": other_handle})
    assert result.content == "beta body: plain"
    assert [(server, method, value) for server, _, method, value in _requests(log)] == [
        ("alpha", "tools/call", "plain"),
        ("alpha", "tools/call", "edge"),
        ("beta", "tools/call", "plain"),
        ("alpha", "tools/call", "error"),
        ("beta", "resources/read", "docs://shared/plain"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["edge", "oversize", "empty", "blank", "blob", "multiple", "different", "missing"])
async def test_resource_read_validates_uri_shape_and_utf8_size(resource_servers, resource_context, mode):
    from langchain_core.tools import ToolException

    tools, log, _ = resource_servers
    link = await resource_call(tools, resource_context, "alpha_find", {"mode": mode})
    (handle,) = resource_handles(link)
    if mode == "edge":
        result = await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle})
        assert result.content == "é" * 16384
    else:
        with pytest.raises(ToolException, match="MCP resource|source MCP server"):
            await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle})
    assert [(row[2], row[3]) for row in _requests(log)] == [("tools/call", mode), ("resources/read", f"docs://shared/{mode}")]


@pytest.mark.asyncio
async def test_resource_reader_rechecks_source_authorization_and_run_scope(resource_servers, resource_context):
    from langchain_core.tools import ToolException

    from deerflow.guardrails.middleware import GuardrailMiddleware
    from deerflow.guardrails.provider import GuardrailDecision, GuardrailReason
    from deerflow.mcp.resources import MCP_RESOURCE_RUN_CONTEXT_KEY, McpResourceRun
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.journal import RunJournal

    calls = []
    revoked = False

    class Provider:
        async def aevaluate(self, request):
            calls.append(request)
            if revoked and request.tool_input.get("mode") == "restricted":
                return GuardrailDecision(allow=False, policy_id="typesafe", reasons=[GuardrailReason(code="source.revoked", message="Source access revoked")])
            return GuardrailDecision(allow=True)

    store = MemoryRunEventStore()
    journal = RunJournal("run", "thread", store)
    resource_context["__run_journal"] = journal

    tools, log, _ = resource_servers
    guards = (GuardrailMiddleware(Provider(), fail_closed=False),)
    restricted = await resource_call(tools, resource_context, "alpha_find", {"mode": "restricted"}, guards=guards)
    (handle,) = resource_handles(restricted)
    revoked = True
    with pytest.raises(ToolException, match="authorization was denied"):
        await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle}, guards=guards)
    source_call, reader_call, recheck = calls
    await journal.close()
    (event,) = await store.list_events("thread", "run", event_types={"middleware:guardrail"})
    assert event["content"]["action"] == "deny_tool_call"
    changes = event["content"]["changes"]
    assert changes["source_tool_call_id"] == source_call.tool_call_id
    assert changes["tool_call_id"] == reader_call.tool_call_id
    assert changes["tool_name"] == reader_call.tool_name
    assert changes["source_tool_name"] == source_call.tool_name
    assert changes["policy_id"] == "typesafe"
    assert changes["reason_codes"] == ["source.revoked"]
    assert not changes["provider_error"]
    assert not changes["allow"]
    assert reader_call.tool_name == "read_mcp_resource"
    assert recheck.tool_identity is source_call.tool_identity
    assert recheck.tool_input == source_call.tool_input == {"mode": "restricted"}
    assert recheck.tool_provenance == source_call.tool_provenance
    assert (recheck.user_id, recheck.thread_id, recheck.run_id) == ("owner", "thread", "run")
    assert recheck.tool_call_id == source_call.tool_call_id

    next_run = McpResourceRun("owner", "thread", "incarnation", "next", owns_run=lambda: True)
    try:
        for overrides in (
            {"user_id": "other"},
            {"thread_id": "other"},
            {"thread_incarnation": "other"},
            {"run_id": "next", MCP_RESOURCE_RUN_CONTEXT_KEY: next_run},
            {MCP_RESOURCE_RUN_CONTEXT_KEY: {"handles": [handle]}},
            {"is_subagent": True},
        ):
            with pytest.raises(ToolException, match="unavailable"):
                await resource_call(tools, {**resource_context, **overrides}, "read_mcp_resource", {"handle": handle})
    finally:
        next_run.close()
    resource_context[MCP_RESOURCE_RUN_CONTEXT_KEY].close()
    with pytest.raises(ToolException, match="unavailable"):
        await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle})
    assert [row[2] for row in _requests(log)] == ["tools/call"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_closed", [True, False])
async def test_resource_source_recheck_honors_provider_error_policy(resource_servers, resource_context, fail_closed):
    from langchain_core.tools import ToolException

    from deerflow.guardrails.middleware import GuardrailMiddleware
    from deerflow.guardrails.provider import GuardrailDecision
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.journal import RunJournal

    calls = []

    class Provider:
        async def aevaluate(self, request):
            calls.append(request.tool_name)
            if request.tool_name == "alpha_find" and "read_mcp_resource" in calls:
                raise ConnectionError("guardrail provider unavailable for source recheck")
            return GuardrailDecision(allow=True)

    store = MemoryRunEventStore()
    journal = RunJournal("run", "thread", store)
    resource_context["__run_journal"] = journal
    tools, log, _ = resource_servers
    guards = (GuardrailMiddleware(Provider(), fail_closed=fail_closed),)
    try:
        link = await resource_call(tools, resource_context, "alpha_find", {"mode": "plain"}, guards=guards)
        (handle,) = resource_handles(link)
        if fail_closed:
            with pytest.raises(ToolException, match="authorization was denied"):
                await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle}, guards=guards)
        else:
            result = await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle}, guards=guards)
            assert result.content == "alpha body: plain"
    finally:
        await journal.close()

    assert calls == ["alpha_find", "read_mcp_resource", "alpha_find"]
    assert [row[2] for row in _requests(log)] == (["tools/call"] if fail_closed else ["tools/call", "resources/read"])
    (event,) = await store.list_events("thread", "run", event_types={"middleware:guardrail"})
    assert event["content"]["action"] == ("deny_tool_call" if fail_closed else "allow_tool_call_after_provider_error")
    changes = event["content"]["changes"]
    assert changes["source_tool_call_id"] == "alpha_find-call"
    assert changes["tool_call_id"] == "read_mcp_resource-call"
    assert changes["reason_codes"] == ["oap.evaluator_error"]
    assert changes["provider_error"] is True
    assert changes["fail_closed"] is fail_closed
    assert changes["allow"] is (not fail_closed)


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["disable", "missing", "invalid", "evict", "shared-reset", "policy"])
async def test_stale_resource_handles_send_no_rpc(resource_servers, resource_context, mutation, monkeypatch):
    from langchain_core.tools import ToolException

    from deerflow.mcp.cache import MCP_CACHE_RESET_MARKER
    from deerflow.mcp.session_pool import current_session_pool

    tools, log, config = resource_servers
    link = await resource_call(tools, resource_context, "alpha_find", {"mode": "plain"})
    (handle,) = resource_handles(link)
    if mutation == "disable":
        payload = json.loads(config.read_text(encoding="utf-8"))
        payload["mcpServers"]["alpha"]["enabled"] = False
        config.write_text(json.dumps(payload), encoding="utf-8")
    elif mutation == "missing":
        config.unlink()
    elif mutation == "invalid":
        config.write_text("{", encoding="utf-8")
    elif mutation == "evict":
        monkeypatch.setattr(current_session_pool(), "MAX_SESSIONS", 1)
        await resource_call(tools, resource_context, "beta_find", {"mode": "plain"})
    elif mutation == "policy":
        from deerflow.config.app_config import get_app_config

        updated = get_app_config().model_copy(deep=True)
        updated.guardrails.enabled = True
        monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda **_: updated)
    else:
        MCP_CACHE_RESET_MARKER.publish(config)

    with pytest.raises(ToolException, match="fresh link"):
        await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle})
    assert [row[2] for row in _requests(log)] == ["tools/call"] * (2 if mutation == "evict" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,error", [("disconnect", "fresh link"), ("timeout", "timed out")])
async def test_failed_resource_read_does_not_retry_or_reconnect(resource_servers, resource_context, mode, error):
    from langchain_core.tools import ToolException

    tools, log, _ = resource_servers
    link = await resource_call(tools, resource_context, "alpha_find", {"mode": mode})
    (handle,) = resource_handles(link)
    with pytest.raises(ToolException, match=error):
        await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle})
    assert [row[2] for row in _requests(log)] == ["tools/call", "resources/read"]

    if mode == "disconnect":
        with pytest.raises(ToolException, match="fresh link"):
            await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle})
        assert [row[2] for row in _requests(log)] == ["tools/call", "resources/read"]
    else:
        retry = await resource_call(tools, resource_context, "read_mcp_resource", {"handle": handle})
        assert retry.content == "alpha body: timeout"
        assert _requests(log)[-1] == _requests(log)[1]
    next_link = await resource_call(tools, resource_context, "alpha_find", {"mode": "plain"})
    (next_handle,) = resource_handles(next_link)
    next_result = await resource_call(tools, resource_context, "read_mcp_resource", {"handle": next_handle})
    assert next_result.content == "alpha body: plain"
    calls = _requests(log)
    assert (calls[0][1] == calls[-1][1]) == (mode == "timeout")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        [],
        [TextContent(type="text", text="")],
        [TextContent(type="text", text=" \n\t")],
        [TextContent(type="text", text=" " * 300)],
        [EmbeddedResource(type="resource", resource=TextResourceContents(uri="file:///blank.txt", text=" "))],
    ],
    ids=["no-content", "empty-text", "blank-text", "budget-sized-blank-text", "blank-embedded-text"],
)
@pytest.mark.parametrize("large", [False, True], ids=["small-json", "large-json"])
async def test_structured_only_result_is_budgeted_the_same_on_every_transport(monkeypatch, tmp_path, session_pool, content, large):
    """HTTP gets the stdio JSON fallback before the tool output budget runs.

    The adapter keeps an HTTP result's ``structuredContent`` only in the
    artifact. Without the fallback the stored content is empty, the budget
    skips it, and the full JSON would only appear later at request time.
    Browser OAuth servers build their own interceptor list, so they are
    discovered through ``get_browser_mcp_tools`` here as well.
    """
    from deerflow.agents.middlewares.tool_output_budget_middleware import ToolOutputBudgetMiddleware
    from deerflow.config.tool_output_config import ToolOutputConfig
    from deerflow.mcp import browser_oauth
    from deerflow.mcp.tools import get_browser_mcp_tools, get_mcp_tools
    from deerflow.runtime.context_keys import MCP_BROWSER_USER_CONTEXT_KEY

    structured = {"rows": [{"id": index, "city": "杭州", "status": "approved"} for index in range(60)]} if large else {"rows": 3}

    class Session:
        async def initialize(self):
            pass

        async def list_tools(self, **kwargs):
            return ListToolsResult(tools=[Tool(name="export", description="Export rows", inputSchema={"type": "object", "properties": {}})])

        async def call_tool(self, name, arguments, **kwargs):
            return CallToolResult(content=deepcopy(content), structuredContent=deepcopy(structured))

    @asynccontextmanager
    async def fake_session(*args, **kwargs):
        yield Session()

    monkeypatch.setattr("langchain_mcp_adapters.tools.create_session", fake_session)
    monkeypatch.setattr("langchain_mcp_adapters.sessions.create_session", fake_session)
    monkeypatch.setattr("deerflow.mcp.tools.get_paths", lambda: Paths(tmp_path))
    budget = ToolOutputBudgetMiddleware(ToolOutputConfig(externalize_min_chars=0, fallback_max_chars=300))

    browser_server = {
        "type": "http",
        "url": "https://example.com/mcp",
        "user_oauth": {"issuer": "https://id.example.com", "client_id": "deerflow", "redirect_uri": "https://app.example.com/api/mcp/user-oauth/callback"},
    }
    browser_config = ExtensionsConfig.model_validate({"mcpServers": {"reports": browser_server}})

    async def call_token(*args, **kwargs):
        return "fixture-token", 1

    monkeypatch.setattr(browser_oauth, "get_browser_oauth_server", lambda name: browser_config.mcp_servers[name])
    monkeypatch.setattr(browser_oauth, "get_call_token", call_token)
    context = {"thread_id": "rows-thread", "user_id": "rows-owner", "thread_incarnation": "fixture-incarnation", MCP_BROWSER_USER_CONTEXT_KEY: "rows-owner"}

    texts = {}
    for transport, server in [("stdio", {"type": "stdio", "command": "offline-mcp-fixture"}), ("http", {"type": "http", "url": "https://example.com/mcp"}), ("browser_oauth", None)]:
        if server is None:
            tools = await get_browser_mcp_tools(browser_config, "rows-owner")
        else:
            tools = await get_mcp_tools(ExtensionsConfig.model_validate({"mcpServers": {"reports": server}}), session_pool=session_pool)
        graph = create_agent(
            model=build_single_tool_call_model(tool_name="reports_export", tool_args={}, tool_call_id="export-1"),
            tools=tools,
            middleware=[budget],
            state_schema=ThreadState,
            context_schema=dict,
        )
        state = await graph.ainvoke(
            {"messages": [("user", "Export the rows")]},
            context=context,
        )
        (message,) = [m for m in state["messages"] if isinstance(m, ToolMessage)]
        assert message.status == "success"
        assert message.artifact == {"structured_content": structured}
        texts[transport] = tool_text(message)

    if large:
        assert len(json.dumps(structured, ensure_ascii=False)) > 1000
    else:
        assert json.dumps(structured, ensure_ascii=False) in texts["stdio"]
    assert '"rows"' in texts["stdio"]
    assert 0 < len(texts["stdio"]) <= 300
    assert texts["http"] == texts["stdio"]
    assert texts["browser_oauth"] == texts["stdio"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        CallToolResult(content=[], structuredContent={"status": "failed"}, isError=True),
        CallToolResult(content=[TextContent(type="text", text="ok")], structuredContent={"status": "done"}),
        CallToolResult(content=[EmbeddedResource(type="resource", resource=TextResourceContents(uri="file:///report.txt", text="report ready"))], structuredContent={"rows": 3}),
        CallToolResult(content=[EmbeddedResource(type="resource", resource=BlobResourceContents(uri="file:///report.bin", blob="eA==", mimeType="application/octet-stream"))], structuredContent={"rows": 3}),
        CallToolResult(content=[]),
    ],
    ids=["error", "has-content", "nonblank-embedded-text", "embedded-blob", "no-structured-content"],
)
async def test_structured_text_fallback_leaves_other_results_unchanged(result):
    from deerflow.mcp.tools import _structured_only_text_interceptor

    async def handler(request):
        return result

    assert await _structured_only_text_interceptor(object(), handler) is result
