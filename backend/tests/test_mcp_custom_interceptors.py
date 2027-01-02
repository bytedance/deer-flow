"""Tests for custom MCP tool interceptors loaded via extensions_config.json."""

import asyncio
from unittest.mock import patch

import pytest

from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp.tools import get_mcp_tools


def _build(paths=None, *, resolver=None, oauth=None):
    from deerflow.mcp.interceptors import build_mcp_tool_interceptors

    payload = {"mcpServers": {"test-server": {"type": "http", "url": "https://example.test/mcp"}}}
    if paths is not None:
        payload["mcpInterceptors"] = paths
    return build_mcp_tool_interceptors(ExtensionsConfig.model_validate(payload), resolver=resolver, oauth_builder=lambda config: oauth)


def test_custom_interceptor_loaded_and_appended():
    """A valid interceptor builder path is resolved, called, and appended to tool_interceptors."""

    async def fake_interceptor(request, handler):
        return await handler(request)

    def fake_builder():
        return fake_interceptor

    interceptors = _build(["my_package.auth:build_interceptor"], resolver=lambda path: fake_builder)
    assert len(interceptors) == 2
    assert interceptors[0].__name__ == "agent_auth_interceptor"
    assert interceptors[1] is fake_interceptor


def test_multiple_custom_interceptors():
    async def interceptor_a(request, handler):
        return await handler(request)

    async def interceptor_b(request, handler):
        return await handler(request)

    builders = {"pkg.a:build_a": lambda: interceptor_a, "pkg.b:build_b": lambda: interceptor_b}
    interceptors = _build(list(builders), resolver=builders.__getitem__)
    assert len(interceptors) == 3
    assert interceptors[1] is interceptor_a
    assert interceptors[2] is interceptor_b


def test_custom_interceptor_builder_returning_none_is_skipped():
    assert [i.__name__ for i in _build(["pkg.noop:build_noop"], resolver=lambda path: lambda: None)] == ["agent_auth_interceptor"]


@pytest.mark.parametrize("path, failure", [("broken.path:does_not_exist", ImportError("no such module")), ("pkg.bad:exploding_builder", RuntimeError("builder exploded"))])
def test_custom_interceptor_failure_logs_warning_and_continues(monkeypatch, path, failure):
    from support.mcp_cache import patch_mcp_transports

    def resolve(name):
        assert name == path
        if isinstance(failure, ImportError):
            raise failure

        def build():
            raise failure

        return build

    opened = patch_mcp_transports(monkeypatch, [])
    config = ExtensionsConfig.model_validate({"mcpInterceptors": [path], "mcpServers": {"test-server": {"type": "http", "url": "https://example.test/mcp"}}})
    monkeypatch.setattr("deerflow.mcp.tools.resolve_variable", resolve)
    with patch("deerflow.mcp.tools.logger.warning") as mock_warn:
        assert asyncio.run(get_mcp_tools(config)) == []
    assert opened == ["https://example.test/mcp"]
    mock_warn.assert_called_once()
    assert path in mock_warn.call_args[0][0]


def test_no_mcp_interceptors_field_is_safe():
    assert [i.__name__ for i in _build()] == ["agent_auth_interceptor"]


def test_custom_interceptor_coexists_with_oauth_interceptor():
    async def oauth_fn(request, handler):
        return await handler(request)

    async def custom_fn(request, handler):
        return await handler(request)

    interceptors = _build(["pkg.custom:build_custom"], resolver=lambda path: lambda: custom_fn, oauth=oauth_fn)
    assert len(interceptors) == 3
    assert interceptors[0] is oauth_fn
    assert interceptors[2] is custom_fn


def test_mcp_interceptors_single_string_is_normalized():
    async def fake_interceptor(request, handler):
        return await handler(request)

    interceptors = _build("pkg.single:build_it", resolver=lambda path: lambda: fake_interceptor)
    assert len(interceptors) == 2
    assert interceptors[-1] is fake_interceptor


@pytest.mark.parametrize("paths, warning", [(42, "must be a list"), (["pkg.bad:returns_string"], "non-callable")])
def test_mcp_interceptors_invalid_type_logs_warning(paths, warning):
    with patch("deerflow.mcp.interceptors.logger.warning") as mock_warn:
        assert [i.__name__ for i in _build(paths, resolver=lambda path: lambda: "not_a_callable")] == ["agent_auth_interceptor"]
    mock_warn.assert_called_once()
    assert warning in mock_warn.call_args[0][0]


@pytest.mark.asyncio
async def test_custom_interceptor_builder_runs_once_per_enabled_server(monkeypatch):
    from support.mcp_cache import patch_mcp_transports

    built = []
    invoked = []

    def fake_builder():
        async def interceptor(request, handler):
            invoked.append((request.server_name, interceptor))
            return await handler(request)

        built.append(interceptor)
        return interceptor

    config = ExtensionsConfig.model_validate(
        {
            "mcpInterceptors": ["my_package.auth:build_interceptor"],
            "mcpServers": {name: {"type": "http", "url": f"https://{name}.example/mcp"} for name in ("alpha", "beta")},
        }
    )
    monkeypatch.setattr("deerflow.mcp.tools.resolve_variable", lambda path: fake_builder)
    opened = patch_mcp_transports(monkeypatch, ["probe"])
    tools = await get_mcp_tools(config)
    assert len(opened) == 2
    for tool in tools:
        await tool.ainvoke({})
    assert len(built) == 2
    assert invoked == [("alpha", built[0]), ("beta", built[1])]
    assert built[0] is not built[1]


@pytest.mark.asyncio
async def test_remote_interceptor_can_short_circuit_or_rewrite_a_call(monkeypatch):
    from langchain_core.messages import ToolMessage
    from langgraph.types import Command
    from mcp.types import CallToolResult, TextContent
    from pydantic import ConfigDict, validate_call
    from support.mcp_cache import patch_mcp_transports

    from deerflow.mcp.session import MCPToolCallRequest

    calls = []
    message = ToolMessage(content="offline", tool_call_id="cached")
    command = Command(update={"status": "cached"})

    @validate_call(config=ConfigDict(strict=True))
    async def intercept(request: MCPToolCallRequest, handler):
        assert request.name == "lookup"
        if request.args.get("cache") == "message":
            return message
        if request.args.get("cache") == "command":
            return command
        result = await handler(request.override(name="search", args={"term": request.args["q"]}))
        return result.model_copy(update={"content": [], "structuredContent": {"answer": "done"}})

    async def call(name, arguments):
        calls.append((name, arguments))
        return CallToolResult(content=[TextContent(type="text", text="raw")])

    monkeypatch.setattr("deerflow.mcp.tools.resolve_variable", lambda path: lambda: intercept)
    opened = patch_mcp_transports(monkeypatch, ["lookup", "search"], call=call)
    config = ExtensionsConfig.model_validate({"mcpServers": {"srv": {"type": "sse", "url": "https://example.test/mcp", "tool_name_prefix": False}}, "mcpInterceptors": ["fixture:build"]})
    lookup, _ = await get_mcp_tools(config)
    assert await lookup.coroutine(cache="message") == (message, None)
    assert await lookup.coroutine(cache="command") == (command, None)
    assert len(opened) == 1
    content, artifact = await lookup.coroutine(q="trees")
    assert calls == [("search", {"term": "trees"})]
    assert content[0]["text"] == '{"answer": "done"}'
    assert artifact == {"structured_content": {"answer": "done"}}
