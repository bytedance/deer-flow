"""Real sandbox and scripted model shared by str_replace integration tests."""

from unittest.mock import AsyncMock, Mock

import pytest
from _agent_e2e_helpers import FakeToolCallingModel
from langchain_core.messages import AIMessage, HumanMessage

WORKSPACE = "/mnt/user-data/workspace"
TEST_PATH = f"{WORKSPACE}/test.txt"


@pytest.fixture
def batch_file(tmp_path, monkeypatch):
    from deerflow.sandbox import tools
    from deerflow.sandbox.local.local_sandbox import LocalSandbox

    sandbox = LocalSandbox("local:batch-test")
    sandbox.read_file = Mock(wraps=sandbox.read_file)
    sandbox.write_file = Mock(wraps=sandbox.write_file)
    monkeypatch.setattr(tools, "ensure_sandbox_initialized", lambda _: sandbox)
    monkeypatch.setattr(tools, "ensure_sandbox_initialized_async", AsyncMock(return_value=sandbox))
    state = {"sandbox": {"sandbox_id": sandbox.id}, "thread_data": {"workspace_path": str(tmp_path)}, "messages": [HumanMessage(content="Edit the file")]}
    return tmp_path / "test.txt", sandbox.read_file, sandbox.write_file, state


def read_then_replace(path, **args):
    return FakeToolCallingModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": path}, "id": "read"}]),
            AIMessage(content="", tool_calls=[{"name": "str_replace", "args": {"path": path, **args}, "id": "replace"}]),
            AIMessage(content="done"),
        ]
    )


def edit_agent(model, *middleware, replacement=None, checkpointer=None):
    from langchain.agents import create_agent

    from deerflow.agents.thread_state import ThreadState
    from deerflow.sandbox.tools import read_file_tool, str_replace_tool

    tools = [read_file_tool, replacement or str_replace_tool]
    return create_agent(model, tools=tools, middleware=list(middleware), state_schema=ThreadState, checkpointer=checkpointer)
