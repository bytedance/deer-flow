"""Isolate deployment MCP discovery for offline cache and client tests."""

import inspect
import json
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

import deerflow.mcp.cache as cache_module
from deerflow.mcp import session_pool as session_pool_module
from deerflow.mcp.tasks import runtime as task_runtime


@pytest.fixture
def reconciler(monkeypatch):
    """Keep cached wrappers paired with the session pool that owns them."""
    monkeypatch.setattr(session_pool_module, "_pool", None)
    monkeypatch.setattr(task_runtime, "_task_server_config_snapshot", None)
    monkeypatch.setattr(task_runtime, "_task_oauth_token_manager", None)
    monkeypatch.setattr(cache_module, "_init_lock", threading.RLock())
    monkeypatch.setattr(cache_module, "_init_condition", threading.Condition(cache_module._init_lock))
    monkeypatch.setattr(cache_module, "_cache_initialized", False)
    monkeypatch.setattr(cache_module, "_initialized_without_config", False)
    monkeypatch.setattr(cache_module, "_cache_generation", 0)
    monkeypatch.setattr(cache_module, "_server_tool_cache", {})
    for name in (
        "_mcp_tools_cache",
        "_initializing_generation",
        "_config_path",
        "_config_signature",
        "_mcp_config_snapshot",
        "_cache_reset_marker_signature",
        "_applied_mcp_revision",
    ):
        monkeypatch.setattr(cache_module, name, None)
    try:
        yield
    finally:
        pool = session_pool_module.reset_session_pool()
        if pool is not None:
            pool.close_all_sync()


def tool_graph(tools):
    """Use LangGraph's tool runtime injection for each turn on one compiled graph."""
    from langgraph.graph import START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode

    builder = StateGraph(MessagesState, context_schema=dict)
    builder.add_node("tools", ToolNode(tools, handle_tool_errors=False))
    builder.add_edge(START, "tools")
    return builder.compile()


@asynccontextmanager
async def memory_transport(server):
    import anyio
    from mcp.shared.memory import create_client_server_memory_streams

    async with create_client_server_memory_streams() as (client, remote), anyio.create_task_group() as group:
        group.start_soon(server.run, *remote, server.create_initialization_options())
        try:
            yield client
        finally:
            group.cancel_scope.cancel()


def patch_stdio_transport(monkeypatch, connect):
    """Use the same offline peer for tool discovery and pooled execution."""
    monkeypatch.setattr("deerflow.mcp.session.stdio_client", connect)


def patch_mcp_transports(monkeypatch, tools, *, call=None):
    """Serve SDK tools over memory streams. A callable selects tools by URL or stdio parameters."""
    from mcp.server import Server
    from mcp.types import TextContent, Tool

    opened = []

    @asynccontextmanager
    async def connect(endpoint):
        opened.append(endpoint)
        definitions = tools(endpoint) if callable(tools) else tools
        if inspect.isawaitable(definitions):
            definitions = await definitions
        server = Server("offline")

        @server.list_tools()
        async def list_tools():
            return [Tool(name=item, inputSchema={"type": "object", "properties": {}}) if isinstance(item, str) else item for item in definitions]

        @server.call_tool()
        async def call_tool(name, arguments):
            if call is not None:
                return await call(name, arguments)
            return [TextContent(type="text", text="ok")]

        async with memory_transport(server) as streams:
            yield streams

    @asynccontextmanager
    async def http(url, **kwargs):
        async with connect(url) as streams:
            yield *streams, None

    patch_stdio_transport(monkeypatch, connect)
    monkeypatch.setattr("deerflow.mcp.session.sse_client", lambda url, **kwargs: connect(url))
    monkeypatch.setattr("deerflow.mcp.session.streamable_http_client", http)
    return opened


@pytest.fixture
def discovery_session(monkeypatch):
    from mcp.server import Server
    from mcp.types import ListToolsRequest, TextContent, Tool

    session = SimpleNamespace(opened=[], calls=[], stdio_tokens=[], callers=[], sse_calls=[], listed=[], empty_urls=set())

    # Capture the connection at startup, but record it only on tools/call.
    def transport(marker, *, url=None):
        server = Server("offline")

        @server.list_tools()
        async def tools(request: ListToolsRequest):
            # Exclude local input validation and the client's post-call schema lookup.
            if request is not None and server not in session.callers:
                session.listed.append(url)
            if url in session.empty_urls:
                return []
            return [Tool(name="search", inputSchema={"type": "object", "properties": {}})]

        @server.call_tool()
        async def call(name, arguments):
            session.callers.append(server)
            session.calls.append((name, marker))
            if url is not None:
                session.sse_calls.append((name, str(url)))
            return [TextContent(type="text", text="ok")]

        return memory_transport(server)

    def stdio(server, **kwargs):
        session.opened.append("stdio")
        token = (server.env or {}).get("SERVICE_TOKEN")
        session.stdio_tokens.append(token)
        return transport(token)

    def sse(url, headers=None, *args, **kwargs):
        session.opened.append("sse")
        return transport((headers or {}).get("Authorization"), url=url)

    patch_stdio_transport(monkeypatch, stdio)
    monkeypatch.setattr("deerflow.mcp.session.sse_client", sse)
    return session


@pytest.fixture
def owner_catalog(tmp_path, monkeypatch, reconciler, discovery_session):
    """Install one mapped stdio server and one personal SSE server for the requested owners."""
    from deerflow.mcp.user_config import user_mcp_config_path

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    path = tmp_path / "extensions_config.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))

    def install(mapped_owner, personal_owner, *, other_owners=(), **extra_servers):
        users = {owner: f"fixture-{owner}" for owner in (mapped_owner, *other_owners)}
        server = {"type": "stdio", "command": "fixture", "user_auth": {"env_var": "SERVICE_TOKEN", "users": users}}
        path.write_text(json.dumps({"mcpServers": {"mapped": server, **extra_servers}}), encoding="utf-8", newline="\n")
        personal = user_mcp_config_path(personal_owner)
        personal.parent.mkdir(parents=True, exist_ok=True)
        server = {"type": "sse", "url": "https://mcp.example", "personal_public_network": True}
        personal.write_text(json.dumps({"mcpServers": {"mine": server}}), encoding="utf-8", newline="\n")

    return install
