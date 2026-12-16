"""Isolate deployment MCP discovery for offline cache and client tests."""

import json
import threading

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
        "_applied_marker_path",
        "_applied_mcp_revision",
    ):
        monkeypatch.setattr(cache_module, name, None)
    try:
        yield
    finally:
        pool = session_pool_module.reset_session_pool()
        if pool is not None:
            pool.close_all_sync()


@pytest.fixture
def discovery_session(monkeypatch):
    from contextlib import asynccontextmanager

    import anyio
    from mcp.server import Server
    from mcp.shared.memory import create_client_server_memory_streams
    from mcp.types import TextContent, Tool

    calls = []

    @asynccontextmanager
    async def transport(*args, **kwargs):
        server = Server("offline")

        @server.list_tools()
        async def tools():
            return [Tool(name="search", inputSchema={"type": "object", "properties": {}})]

        @server.call_tool()
        async def call(name, arguments):
            calls.append(name)
            return [TextContent(type="text", text="ok")]

        async with create_client_server_memory_streams() as (client, remote), anyio.create_task_group() as group:
            group.start_soon(server.run, *remote, server.create_initialization_options())
            try:
                yield client
            finally:
                group.cancel_scope.cancel()

    monkeypatch.setattr("langchain_mcp_adapters.sessions.stdio_client", transport)
    monkeypatch.setattr("langchain_mcp_adapters.sessions.sse_client", transport)
    return calls


@pytest.fixture
def owner_catalog(tmp_path, monkeypatch, reconciler, discovery_session):
    """Install one mapped stdio server and one personal SSE server for the requested owners."""
    from deerflow.mcp.user_config import user_mcp_config_path

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    path = tmp_path / "extensions_config.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))

    def install(mapped_owner, personal_owner, **extra_servers):
        server = {"type": "stdio", "command": "fixture", "user_auth": {"env_var": "SERVICE_TOKEN", "users": {mapped_owner: "fixture"}}}
        path.write_text(json.dumps({"mcpServers": {"mapped": server, **extra_servers}}), encoding="utf-8", newline="\n")
        personal = user_mcp_config_path(personal_owner)
        personal.parent.mkdir(parents=True, exist_ok=True)
        server = {"type": "sse", "url": "https://mcp.example", "personal_public_network": True}
        personal.write_text(json.dumps({"mcpServers": {"mine": server}}), encoding="utf-8", newline="\n")

    return install
