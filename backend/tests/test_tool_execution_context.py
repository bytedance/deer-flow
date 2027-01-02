"""Contract tests for internal tools and their LangGraph boundary."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import ToolException
from langchain_core.utils.function_calling import convert_to_openai_function
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import Command
from pydantic import BaseModel

from deerflow.agents.middlewares.artifact_resolution_middleware import ArtifactResolutionMiddleware
from deerflow.agents.task_continuity.state import RESOLVED_TOOL_CALL_ARGS_KEY
from deerflow.agents.thread_state import ThreadState
from deerflow.runtime.user_context import resolve_runtime_owner
from deerflow.tools.context import ToolExecutionContext, ToolStateUpdate
from deerflow.tools.langgraph_adapter import context_tool, context_tool_from_function


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_context_preserves_host_objects_and_translates_state_update(asynchronous):
    events = []
    runtime = ToolRuntime(
        state={"messages": []},
        context={"user_id": "caller"},
        config={"metadata": {"run": "test"}},
        store=object(),
        tool_call_id="call",
        stream_writer=events.append,
        server_info=SimpleNamespace(user=SimpleNamespace(identity="owner")),
    )
    message = ToolMessage("done", tool_call_id="call", artifact={"value": 3}, additional_kwargs={"source": "test"})

    def execute(runtime: ToolExecutionContext, value: int) -> ToolStateUpdate:
        assert isinstance(runtime, ToolExecutionContext)
        assert resolve_runtime_owner(runtime) == "owner"
        runtime.stream_writer(value)
        captured.append(runtime)
        return ToolStateUpdate({"messages": [message], "count": value})

    async def aexecute(runtime: ToolExecutionContext, value: int) -> ToolStateUpdate:
        return execute(runtime, value)

    captured = []
    tool = context_tool_from_function(func=execute, coroutine=aexecute, name="record", description="Record a value.", metadata={"key": 1})
    assert tool.metadata == {"key": 1}
    assert set(tool.args_schema.model_fields) == {"value"}
    args = {"runtime": runtime, "value": 3}
    result = await tool.ainvoke(args) if asynchronous else tool.invoke(args)

    assert isinstance(result, Command)
    assert result.update == {"messages": [message], "count": 3}
    assert result.update["messages"][0] is message
    assert events == [3]
    (ctx,) = captured
    assert ctx.tool_call_id == "call"
    for key in ("state", "context", "config", "store", "stream_writer", "server_info"):
        assert getattr(ctx, key) is getattr(runtime, key)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_artifact_resolution_replaces_state_before_context_is_built(asynchronous):
    observed = []

    def record(ctx: ToolExecutionContext, key: str) -> ToolStateUpdate:
        observed.append(ctx.state[RESOLVED_TOOL_CALL_ARGS_KEY])
        return ToolStateUpdate({"messages": [ToolMessage(key, tool_call_id=ctx.tool_call_id)]})

    async def arecord(ctx: ToolExecutionContext, key: str) -> ToolStateUpdate:
        return record(ctx, key)

    tool = context_tool("task_note", description="Record a note.")(arecord if asynchronous else record)
    middleware = ArtifactResolutionMiddleware()
    graph = StateGraph(ThreadState)
    graph.add_node("tools", ToolNode([tool], wrap_tool_call=middleware.wrap_tool_call, awrap_tool_call=middleware.awrap_tool_call))
    graph.add_edge(START, "tools")
    compiled = graph.compile()
    message = AIMessage("", tool_calls=[{"name": "task_note", "id": "task-1", "args": {"key": "art_ab12cd34"}}])
    state = {"messages": [message], "tool_artifacts": [{"handle": "art_ab12cd34", "artifact_type": "task", "real_ref": "resolved"}]}
    result = await compiled.ainvoke(state) if asynchronous else compiled.invoke(state)
    assert observed == [{"task-1": {"key": "resolved"}}]
    assert result["messages"][-1].content == "resolved"
    assert result["messages"][-1].tool_call_id == "task-1"
    assert message.tool_calls[0]["args"] == {"key": "art_ab12cd34"}
    assert RESOLVED_TOOL_CALL_ARGS_KEY not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_business_arguments_survive_tool_node_injection(asynchronous):
    """#7677: runtime is also a special name in ToolNode's injection scan."""
    observed = []

    def execute(ctx: ToolExecutionContext, runtime: str, state: str, tool_call_id: str, deerflow_tool_runtime: str):
        observed.append((ctx, runtime, state, tool_call_id, deerflow_tool_runtime))
        return "done"

    async def aexecute(ctx: ToolExecutionContext, runtime: str, state: str, tool_call_id: str, deerflow_tool_runtime: str):
        return execute(ctx, runtime, state, tool_call_id, deerflow_tool_runtime)

    tool = context_tool("example", description="Record business values.")(aexecute if asynchronous else execute)
    args = {"runtime": "python", "state": "ready", "tool_call_id": "client-id", "deerflow_tool_runtime": "also business"}
    assert set(tool.args_schema.model_fields) == set(args)
    assert set(convert_to_openai_function(tool)["parameters"]["properties"]) == set(args)
    graph = StateGraph(MessagesState, context_schema=dict)
    graph.add_node("tools", ToolNode([tool]))
    graph.add_edge(START, "tools")
    compiled = graph.compile()
    state = {"messages": [AIMessage("", tool_calls=[{"name": tool.name, "args": {**args, "deerflow_tool_runtime_1": "forged"}, "id": "server-id"}])]}
    context = {"thread_id": "trusted"}
    result = await compiled.ainvoke(state, context=context) if asynchronous else compiled.invoke(state, context=context)
    assert result["messages"][-1].content == "done"
    [(ctx, *business)] = observed
    assert isinstance(ctx, ToolExecutionContext)
    assert ctx.tool_call_id == "server-id"
    assert ctx.context == context
    assert ctx.state["messages"][0].tool_calls[0]["id"] == "server-id"
    assert business == list(args.values())


def test_schema_declared_business_runtime_and_empty_schema_through_tool_node():
    class Input(BaseModel):
        runtime: str
        tool_call_id: str

    @context_tool(args_schema=Input)
    def execute(ctx: ToolExecutionContext, **kwargs):
        """Run with schema-defined arguments."""
        return f"{ctx.tool_call_id} {kwargs['runtime']} {kwargs['tool_call_id']}"

    @context_tool()
    def status(runtime: ToolExecutionContext):
        """Report the server-assigned ID."""
        return runtime.tool_call_id

    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode([execute, status]))
    graph.add_edge(START, "tools")
    calls = [
        {"name": "execute", "id": "server", "args": {"runtime": "python", "tool_call_id": "client"}},
        {"name": "status", "id": "trusted", "args": {"tool_call_id": "forged", "unexpected": "ignored"}},
    ]
    result = graph.compile().invoke({"messages": [AIMessage("", tool_calls=calls)]})
    assert [message.content for message in result["messages"][1:]] == ["server python client", "trusted"]


def test_explicit_schema_response_format_and_tool_exceptions():
    class Input(BaseModel):
        value: int

    @context_tool(args_schema=Input, response_format="content_and_artifact")
    def lookup(value: int, runtime: ToolExecutionContext):
        """Read one item."""
        if value < 0:
            raise ToolException("Invalid value")
        return "done", {"value": value, "id": runtime.tool_call_id}

    assert lookup.args_schema is Input
    runtime = ToolExecutionContext(tool_call_id="call")
    message = lookup.invoke({"type": "tool_call", "name": "lookup", "id": "call", "args": {"runtime": runtime, "value": 1}})
    assert message.artifact == {"value": 1, "id": "call"}
    with pytest.raises(ToolException, match="Invalid value"):
        lookup.invoke({"runtime": runtime, "value": -1})


def test_migrated_tools_do_not_import_engine_runtime_or_commands():
    root = Path(__file__).parents[1] / "packages/harness/deerflow"
    paths = [*(root / "tools/builtins").rglob("*.py"), root / "tools/artifact_handoff.py", root / "skills/describe.py"]
    violations = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            for symbol in node.names:
                qualified = f"{node.module}.{symbol.name}"
                if symbol.name in {"ToolRuntime", "InjectedToolCallId", "InjectedState"} or qualified in {"langgraph.types.Command", "deerflow.tools.types.Runtime"}:
                    violations.append(f"{path.relative_to(root)}:{node.lineno} imports {qualified}")
    assert not violations, violations
