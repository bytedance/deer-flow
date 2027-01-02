import asyncio
import contextvars
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
from support.mcp_cache import patch_mcp_transports

from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp.tools import get_mcp_tools
from deerflow.tools.sync import make_sync_tool_wrapper


class MockArgs(BaseModel):
    x: int = Field(..., description="test param")


def test_mcp_tool_sync_wrapper_generation(monkeypatch):
    from mcp.types import TextContent, Tool

    async def call(name, arguments):
        return [TextContent(type="text", text=f"result: {arguments['x']}")]

    patch_mcp_transports(monkeypatch, [Tool(name="tool", inputSchema=MockArgs.model_json_schema())], call=call)
    config = ExtensionsConfig.model_validate({"mcpServers": {"test-server": {"type": "http", "url": "https://example.test/mcp"}}})
    (tool,) = asyncio.run(get_mcp_tools(config))
    assert tool.func is not None
    content, artifact = tool.func(x=42)
    assert content[0]["text"] == "result: 42"
    assert artifact is None


def test_mcp_tool_loading_skips_failed_server(monkeypatch):
    """A broken MCP server should not drop tools from healthy servers."""

    def catalog(url):
        if url == "https://bad.example/mcp":
            raise RuntimeError("SSE endpoint returned text/html")
        return ["search"]

    patch_mcp_transports(monkeypatch, catalog)
    config = ExtensionsConfig.model_validate(
        {
            "mcpServers": {
                "good-server": {"type": "http", "url": "https://good.example/mcp"},
                "bad-server": {"type": "http", "url": "https://bad.example/mcp"},
            }
        }
    )
    with patch("deerflow.mcp.tools.logger.warning") as mock_warning:
        tools = asyncio.run(get_mcp_tools(config))

    assert [tool.name for tool in tools] == ["good-server_search"]
    assert tools[0].func is not None
    mock_warning.assert_called_once()
    args, kwargs = mock_warning.call_args
    assert args[1] == "bad-server"
    assert args[2] == "RuntimeError"
    assert "server 'bad-server'" in args[0] % args[1:]
    assert kwargs.get("exc_info") is None


def test_mcp_tool_sync_wrapper_in_running_loop():
    """Test the shared sync wrapper from production code."""

    async def mock_coro(x: int):
        await asyncio.sleep(0.01)
        return f"async_result: {x}"

    sync_func = make_sync_tool_wrapper(mock_coro, "test_tool")

    async def run_in_loop():
        # This call should succeed due to ThreadPoolExecutor in the real helper
        return sync_func(x=100)

    # We run the async function that calls the sync func
    result = asyncio.run(run_in_loop())
    assert result == "async_result: 100"


def test_sync_wrapper_preserves_contextvars_in_running_loop():
    """The executor branch preserves LangGraph-style contextvars."""
    current_value: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_value", default=None)

    async def mock_coro() -> str | None:
        return current_value.get()

    sync_func = make_sync_tool_wrapper(mock_coro, "test_tool")

    async def run_in_loop() -> str | None:
        token = current_value.set("from-parent-context")
        try:
            return sync_func()
        finally:
            current_value.reset(token)

    assert asyncio.run(run_in_loop()) == "from-parent-context"


def test_sync_wrapper_preserves_runnable_config_injection():
    """LangChain can still inject RunnableConfig after an async tool is wrapped."""
    captured: dict[str, object] = {}

    async def mock_coro(x: int, config: RunnableConfig = None):
        captured["thread_id"] = ((config or {}).get("configurable") or {}).get("thread_id")
        return f"result: {x}"

    mock_tool = StructuredTool(
        name="test_tool",
        description="test description",
        args_schema=MockArgs,
        func=make_sync_tool_wrapper(mock_coro, "test_tool"),
        coroutine=mock_coro,
    )

    result = mock_tool.invoke({"x": 42}, config={"configurable": {"thread_id": "thread-123"}})

    assert result == "result: 42"
    assert captured["thread_id"] == "thread-123"


def test_sync_wrapper_preserves_regular_config_argument():
    """Only RunnableConfig-annotated coroutine params get special config injection."""

    async def mock_coro(config: str):
        return config

    sync_func = make_sync_tool_wrapper(mock_coro, "test_tool")

    assert sync_func(config="user-config") == "user-config"


def test_mcp_tool_sync_wrapper_exception_logging():
    """Test the shared sync wrapper's error logging."""

    async def error_coro():
        raise ValueError("Tool failure")

    sync_func = make_sync_tool_wrapper(error_coro, "error_tool")

    with patch("deerflow.tools.sync.logger.error") as mock_log_error:
        with pytest.raises(ValueError, match="Tool failure"):
            sync_func()
        mock_log_error.assert_called_once()
        # Verify the tool name is in the log message
        assert mock_log_error.call_args[0][1] == "error_tool"


@pytest.mark.parametrize("transport", ["stdio", "http", "sse"])
@pytest.mark.parametrize(
    "arguments,injected",
    [
        ({"url": "x"}, "deerflow_runtime"),
        ({"runtime": "python", "deerflow_runtime": "node"}, "deerflow_runtime_1"),
    ],
)
def test_func_patched_mcp_tool_keeps_toolnode_runtime_injection(tmp_path, monkeypatch, transport, arguments, injected):
    """Only the injected runtime is private. All required inputs must reach the SDK server."""
    from inspect import signature

    from langgraph.prebuilt.tool_node import _get_all_injected_args
    from mcp.types import TextContent, Tool
    from support.mcp_cache import tool_graph

    from deerflow.config.paths import Paths
    from deerflow.mcp.session_pool import MCPSessionPool

    seen = []

    async def capture(request, handler):
        seen.append(request)
        return await handler(request)

    calls = []

    async def call(name, args):
        calls.append((name, args))
        return [TextContent(type="text", text="ok")]

    schema = {"type": "object", "properties": {key: {"type": "string"} for key in arguments}, "required": list(arguments)}
    patch_mcp_transports(monkeypatch, [Tool(name="navigate", inputSchema=schema)], call=call)
    monkeypatch.setattr("deerflow.mcp.tools.get_paths", lambda: Paths(tmp_path))
    monkeypatch.setattr("deerflow.mcp.tools.resolve_variable", lambda path: lambda: capture)
    server = {"type": "stdio", "command": "x"} if transport == "stdio" else {"type": transport, "url": "https://example.test/mcp"}
    cfg = ExtensionsConfig.model_validate({"mcpServers": {"mcp_server": server}, "mcpInterceptors": ["fixture:capture"]})

    async def invoke():
        pool = MCPSessionPool()
        try:
            (tool,) = await get_mcp_tools(cfg, session_pool=pool)
            assert tool.func is not None
            assert tool.tool_call_schema["properties"] == schema["properties"]
            ai = AIMessage(content="", tool_calls=[{"name": "mcp_server_navigate", "args": dict(arguments), "id": "c1", "type": "tool_call"}])
            await tool_graph([tool]).ainvoke({"messages": [ai]}, config={"configurable": {"thread_id": "T"}}, context={"thread_id": "T", "thread_incarnation": "incarnation-1", "run_id": "run-1", "user_id": "alice"})
            assert _get_all_injected_args(tool).runtime == injected
            assert injected in signature(tool.func).parameters
            assert signature(tool.func) == signature(tool.coroutine)
        finally:
            await pool.close_all()

    asyncio.run(invoke())
    (request,) = seen
    assert request.runtime is not None
    assert request.runtime.context["user_id"] == "alice"
    assert request.args == arguments
    assert calls == [("navigate", arguments)]


def test_sync_wrapped_builtin_tools_still_resolve_runtime():
    """Built-in tools expose ``runtime`` as a pydantic schema field, so
    ``_get_all_injected_args`` detects it from the input schema rather than
    from the wrapper's annotations. Wrapping their ``func`` with
    ``make_sync_tool_wrapper`` must keep ``runtime`` resolved, otherwise a
    sync-only caller would run them with ``runtime=None``.

    This pins the wrapper against the built-ins for the case that is easy to
    break: one of them later drops ``runtime`` from its schema *and* a wrapper
    refactor removes ``get_type_hints`` propagation. The MCP test above covers
    MCP tools, which carry no ``runtime`` schema field and therefore
    depend purely on the wrapped coroutine annotations.
    """
    import copy

    from langgraph.prebuilt.tool_node import _get_all_injected_args

    from deerflow.tools.builtins.background_tasks_tool import (
        cancel_background_task,
        list_background_tasks,
    )
    from deerflow.tools.builtins.batch_task_tool import batch_status, cancel_batch, read_batch_result

    for tool in (list_background_tasks, cancel_background_task, batch_status, cancel_batch, read_batch_result):
        patched = copy.copy(tool)
        # _ensure_sync_invocable_tool does exactly this to async-only tools.
        patched.func = make_sync_tool_wrapper(patched.coroutine, patched.name)
        assert _get_all_injected_args(patched).runtime == "runtime", f"sync wrapper dropped runtime resolution for built-in tool {patched.name}"
