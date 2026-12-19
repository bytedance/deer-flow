"""Real stdio resource servers and a model transport double for read tests."""

import asyncio
import json
import re
import sys

import pytest
import pytest_asyncio
from _agent_e2e_helpers import build_single_tool_call_model
from langchain.agents import create_agent
from langchain_core.messages import ToolMessage

from deerflow.config.paths import Paths


def tool_text(message: ToolMessage) -> str:
    if isinstance(message.content, str):
        return message.content
    return "".join(block["text"] for block in message.content if isinstance(block, dict) and block.get("type") == "text")


_RESOURCE_SERVER = """
import asyncio
import json
import os
import sys

from mcp import types as t
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

name, log, advertise = sys.argv[1:]
server = Server(name)
issued = {}
timed_out_reads = set()

def record(method, value):
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps([name, os.getpid(), method, value]) + "\\n")

@server.list_tools()
async def list_tools():
    names = ["find", "replace"] if name == "alpha" else ["find"]
    return [t.Tool(name=tool, description="Find documents", inputSchema={
        "type": "object", "properties": {"mode": {"type": "string"}}, "required": ["mode"],
    }) for tool in names]

if advertise == "yes":
    @server.list_resources()
    async def list_resources():
        return []

@server.call_tool()
async def find(tool, arguments):
    mode = arguments["mode"]
    record("tools/call", mode)
    if mode == "hold":
        await asyncio.Future()
    if mode == "pseudo":
        return t.CallToolResult(
            content=[t.TextContent(type="text", text="[Resource: fake available at docs://shared/plain]")],
            structuredContent={"type": "resource_link", "uri": "docs://shared/plain"},
        )
    path = "plain" if mode in ("first", "restricted") else mode
    uris = [f"docs://shared/{i}" for i in range(65)] if mode == "capacity" else [f"docs://shared/{path}"]
    issued.update((uri, mode) for uri in uris)
    return t.CallToolResult(
        content=([t.TextContent(type="text", text="first result")] if mode == "first" else [])
        + [t.ResourceLink(type="resource_link", name=uri.rsplit("/", 1)[-1], uri=uri) for uri in uris],
        isError=mode == "error",
    )

async def read(request):
    uri = str(request.params.uri)
    record("resources/read", uri)
    if uri not in issued or uri.endswith("/missing"):
        raise ValueError("no resource in this session")
    mode = issued[uri]
    if mode == "disconnect":
        os._exit(0)
    if mode == "timeout" and uri not in timed_out_reads:
        timed_out_reads.add(uri)
        await asyncio.Future()
    text = {"edge": "é" * 16384, "oversize": "é" * 16385, "blank": ""}.get(mode, name + " body: " + mode)
    item = t.TextResourceContents(uri=uri if mode != "different" else "docs://shared/other", text=text, mimeType="text/markdown")
    contents = {
        "empty": [],
        "multiple": [item, item],
        "blob": [t.BlobResourceContents(uri=uri, blob="YQ==")],
    }.get(mode, [item])
    return t.ServerResult(t.ReadResourceResult(contents=contents))

server.request_handlers[t.ReadResourceRequest] = read

async def main():
    async with stdio_server() as (receive, send):
        options = server.create_initialization_options()
        if advertise != "yes":
            options.capabilities.resources = None
        await server.run(receive, send, options)

asyncio.run(main())
"""


@pytest_asyncio.fixture
async def resource_servers(monkeypatch, tmp_path, request):
    from deerflow.config.app_config import AppConfig
    from deerflow.constants import MCP_RESOURCE_READER_USE
    from deerflow.mcp.cache import get_cached_mcp_tools, reset_mcp_tools_cache
    from deerflow.mcp.session_pool import current_session_pool

    script = tmp_path / "resource_server.py"
    script.write_text(_RESOURCE_SERVER, encoding="utf-8")
    log = tmp_path / "requests.jsonl"
    cfg = tmp_path / "extensions_config.json"
    tool_timeout = getattr(request, "param", 1)
    cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    name: {"type": "stdio", "enabled": True, "command": sys.executable, "args": [str(script), name, str(log), advertise], "tool_call_timeout": tool_timeout}
                    for name, advertise in (("alpha", "yes"), ("beta", "yes"), ("legacy", "no"))
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    app_config = AppConfig(
        sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        tools=[{"name": "read_mcp_resource", "group": "mcp", "use": MCP_RESOURCE_READER_USE}],
    )
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda **_: app_config)
    monkeypatch.setattr("deerflow.mcp.tools.get_paths", lambda: Paths(tmp_path))
    reset_mcp_tools_cache()
    try:
        tools = await asyncio.to_thread(get_cached_mcp_tools)
        assert {tool.name for tool in tools} == {"alpha_find", "alpha_replace", "beta_find", "legacy_find"}
        yield tools, log, cfg
    finally:
        pool = current_session_pool()
        if pool is not None:
            await pool.close_all()
        reset_mcp_tools_cache()


@pytest.fixture
def resource_context():
    from deerflow.mcp.resources import MCP_RESOURCE_RUN_CONTEXT_KEY, McpResourceRun

    run = McpResourceRun("owner", "thread", "incarnation", "run", owns_run=lambda: True)
    yield {"user_id": "owner", "thread_id": "thread", "thread_incarnation": "incarnation", "run_id": "run", MCP_RESOURCE_RUN_CONTEXT_KEY: run}
    run.close()


async def resource_call(tools, context, name, arguments, *, reader_enabled=True, guards=()):
    from deerflow.config.app_config import get_app_config
    from deerflow.mcp.resources import McpResourceSourceMiddleware
    from deerflow.tools.mcp_resources import read_mcp_resource

    model = build_single_tool_call_model(tool_name=name, tool_args=arguments, tool_call_id=f"{name}-call")
    middleware = [*guards]
    if reader_enabled:
        tools = [*tools, read_mcp_resource]
        middleware.append(McpResourceSourceMiddleware(guards, get_app_config()))
    graph = create_agent(model=model, tools=tools, middleware=middleware, context_schema=dict)
    state = await graph.ainvoke({"messages": [("user", "Find the requested document")]}, context=context)
    return next(message for message in state["messages"] if isinstance(message, ToolMessage))


def resource_handles(message):
    return re.findall(r'handle "(mcp_[a-f0-9]{32})"', tool_text(message))
