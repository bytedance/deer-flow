"""MCP resource links must reach the persistent artifact registry through the graph."""

import json
from contextlib import asynccontextmanager
from copy import deepcopy

import pytest
import pytest_asyncio
from _agent_e2e_helpers import FakeToolCallingModel, build_single_tool_call_model
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, ToolMessage
from langchain_mcp_adapters.tools import load_mcp_tools
from mcp.types import BlobResourceContents, CallToolResult, EmbeddedResource, ListToolsResult, ResourceLink, TextContent, TextResourceContents, Tool

from deerflow.agents.middlewares.artifact_capture_middleware import ArtifactCaptureMiddleware
from deerflow.agents.thread_state import ThreadState
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.config.paths import Paths
from deerflow.mcp.session_pool import MCPSessionPool
from deerflow.mcp.tools import _RawServerDiscovery, _wrap_discovered_server_tools, get_mcp_tools
from deerflow.tools.builtins.list_tool_artifacts_tool import make_list_tool_artifacts_tool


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
        ("streamable_http", "application/pdf", "pdf"),
        ("sse", "application/pdf", "pdf"),
        ("stdio", None, "result"),
        ("stdio", None, "empty"),
        ("stdio", None, "generated-file"),
    ],
)
async def test_resource_link_captured_by_agent_graph(transport, mime, suffix, monkeypatch, tmp_path, session_pool):
    url = f"https://example.com/report.{suffix}"
    remote_pdfs = transport != "stdio" and mime == "application/pdf"
    pdf_urls = {name: f"https://example.com/download?id={name.removesuffix('.pdf')}#page" for name in ("alpha.pdf", "beta.pdf")}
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
            if remote_pdfs:
                return CallToolResult(content=[ResourceLink(type="resource_link", name=name, uri=uri, mimeType=mime) for name, uri in pdf_urls.items()])
            return CallToolResult(
                content=[
                    ResourceLink(
                        type="resource_link",
                        name=f"named-export.{suffix}",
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
    connection = {"transport": "stdio", "command": "offline-mcp-fixture"} if transport == "stdio" else {"transport": transport, "url": "https://example.com/mcp"}
    if transport == "stdio":
        discovered = await load_mcp_tools(None, connection=connection, server_name="reports", tool_name_prefix=True)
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
        tools = list(wrapped.tools)
    else:
        tools = await get_mcp_tools(
            ExtensionsConfig.model_validate({"mcpServers": {"reports": {"type": transport, "url": connection["url"]}}}),
            session_pool=session_pool,
        )
    model = build_single_tool_call_model(tool_name="reports_export", tool_args={}, tool_call_id="export-1")
    if remote_pdfs:
        tools = [*tools, make_list_tool_artifacts_tool()]
        model = FakeToolCallingModel(
            responses=[
                model.responses[0],
                AIMessage(content="", tool_calls=[{"name": "list_tool_artifacts", "args": {"type": "file"}, "id": "list-1"}]),
                AIMessage(content="Done"),
            ]
        )
    graph = create_agent(
        model=model,
        tools=tools,
        middleware=[ArtifactCaptureMiddleware()],
        state_schema=ThreadState,
        context_schema=dict,
    )
    state = await graph.ainvoke(
        {"messages": [("user", "Export a report")]},
        context={"thread_id": thread_id, "user_id": user_id, "thread_incarnation": "fixture-incarnation"},
    )
    if remote_pdfs:
        exported, listing = [m for m in state["messages"] if isinstance(m, ToolMessage)]
        assert exported.status == listing.status == "success"
        assert calls == [("export", {})]
        rows = json.loads(listing.content)["artifacts"]
        assert len(rows) == 2
        assert {row["display_name"] for row in rows} == pdf_urls.keys()
        assert "?id=" not in listing.content and "#page" not in listing.content
        refs = {entry["handle"]: entry["real_ref"] for entry in state["tool_artifacts"]}
        assert {row["display_name"]: refs[row["handle"]] for row in rows} == pdf_urls
        return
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
    assert entry["display_name"] == f"named-export.{suffix}"
    assert entry["display_name_explicit"] is True


def _tool_text(message: ToolMessage) -> str:
    if isinstance(message.content, str):
        return message.content
    return "".join(block["text"] for block in message.content if isinstance(block, dict) and block.get("type") == "text")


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
        texts[transport] = _tool_text(message)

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
