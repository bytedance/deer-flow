"""An approval-gated ``task`` call reaches a terminal entry in the delegation ledger.

With ``task`` in ``hitl_approval.tools`` the dispatch and its result belong to
two Runs: the paused Run issues the call and records it ``in_progress``, and the
resume Run executes it. The resume Run opens with no HumanMessage, so its
capture window starts after the pre-existing messages and does not contain the
dispatching AIMessage. Its result must still settle that entry, or the ledger
reports the delegation as running forever and compaction loses its result.
A rejected or denied call never executes and must settle as cancelled.
"""

from importlib import import_module
from types import SimpleNamespace
from typing import Annotated
from unittest.mock import Mock

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, InjectedToolCallId, tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware
from deerflow.agents.thread_state import ThreadState
from deerflow.approvals.middleware import ToolApprovalMiddleware
from deerflow.config.app_config import AppConfig
from deerflow.config.hitl_approval_config import HitlApprovalConfig
from deerflow.runtime.context_keys import CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY
from deerflow.subagents.config import SubagentConfig
from deerflow.subagents.status_contract import make_subagent_additional_kwargs


class ScriptedModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def _dispatch(job: int, call_id: str = "call_0") -> AIMessage:
    args = {"description": f"job {job}", "prompt": f"do job {job}", "subagent_type": "general-purpose"}
    return AIMessage(content="", id=f"ai-{job}", tool_calls=[{"name": "task", "id": call_id, "args": args}])


def _build_graph(responses: list[AIMessage], executed: list[str], *, task_override: BaseTool | None = None):
    @tool("task")
    def task(description: str, prompt: str, subagent_type: str, tool_call_id: Annotated[str, InjectedToolCallId]) -> ToolMessage:
        """Delegate one job."""
        executed.append(description)
        return ToolMessage(
            f"Task Succeeded. Result: result of {description}",
            tool_call_id=tool_call_id,
            name="task",
            additional_kwargs=make_subagent_additional_kwargs("completed", result=f"result of {description}"),
        )

    # Production order: approval gates the tool call before execution, so the
    # ledger has already captured the dispatch by the time the interrupt lands.
    policy = HitlApprovalConfig(enabled=True, tools=["task"])
    app_config = AppConfig(sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"}, hitl_approval=policy)
    return create_agent(
        model=ScriptedModel(messages=iter(responses)),
        tools=[task_override or task],
        middleware=[ToolApprovalMiddleware(policy, app_config=app_config), DurableContextMiddleware()],
        state_schema=ThreadState,
        checkpointer=InMemorySaver(),
    )


def _ledger(state) -> list[tuple]:
    return [(entry.get("run_id"), entry["id"], entry.get("dispatch_message_id"), entry["status"], entry.get("result_brief")) for entry in state["delegations"]]


def _pause(graph, config) -> dict:
    opening = HumanMessage("delegate job 1", id="human-1", additional_kwargs={"run_id": "run-A"})
    out = graph.invoke({"messages": [opening]}, config, context={"run_id": "run-A", "thread_id": "thread-1"})
    assert "__interrupt__" in out
    assert _ledger(out) == [("run-A", "call_0", "ai-1", "in_progress", None)]
    return out


def _resume_input(graph, config, paused, option_id: str, **extra):
    action = paused["__interrupt__"][0].value["actions"][0]
    response = {"option_id": option_id, "tool_call_id": action["tool_call_id"], "request_id": action["request_id"], **extra}
    # The worker hands the resume Run the ids of the messages that predate it.
    pre_existing = frozenset(message.id for message in graph.get_state(config).values["messages"])
    context = {"run_id": "run-B", "thread_id": "thread-1", CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY: pre_existing}
    return Command(resume={"responses": [response]}), context


def _resume(graph, config, paused, option_id: str, **extra) -> dict:
    command, context = _resume_input(graph, config, paused, option_id, **extra)
    return graph.invoke(command, config, context=context)


@pytest.mark.anyio
async def test_approved_task_settles_the_paused_runs_delegation_and_stamps_its_events(monkeypatch):
    native_task = import_module("deerflow.tools.builtins.task_tool")
    executor = Mock()
    executor.execute_async.return_value = "execution-1"
    executor_factory = Mock(return_value=executor)
    completed = SimpleNamespace(value="completed")
    result = SimpleNamespace(
        status=completed,
        ai_messages=[{"type": "ai", "content": "checking job 1"}],
        result="result of job 1",
        stop_reason=None,
    )
    monkeypatch.setattr(native_task, "SubagentStatus", SimpleNamespace(COMPLETED=completed))
    monkeypatch.setattr(native_task, "SubagentExecutor", executor_factory)
    monkeypatch.setattr(native_task, "get_background_task_result", lambda _: result)
    monkeypatch.setattr(native_task, "cleanup_background_task", Mock())
    monkeypatch.setattr(native_task, "get_subagent_config", lambda *args, **kwargs: SubagentConfig(name="general-purpose", description="Helper", system_prompt="Help."))
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **kwargs: [])

    graph = _build_graph([_dispatch(1), AIMessage(content="final", id="ai-final")], [], task_override=native_task.task_tool)
    config = {"configurable": {"thread_id": "thread-1"}, "metadata": {"model_name": "test-model"}}
    command, context = _resume_input(graph, config, _pause(graph, config), "approve")
    executor_factory.assert_not_called()

    events = [event async for event in graph.astream(command, config, context=context, stream_mode="custom") if event.get("type", "").startswith("task_")]

    assert executor_factory.call_args.kwargs["run_id"] == "run-B"
    executor.execute_async.assert_called_once_with("do job 1", task_id="call_0")
    assert [(event["type"], event["task_id"], event.get("dispatch_message_id")) for event in events] == [
        ("task_started", "call_0", "ai-1"),
        ("task_running", "call_0", "ai-1"),
        ("task_completed", "call_0", "ai-1"),
    ]
    # The result settles the entry the paused Run recorded; it is not re-tagged
    # as a delegation of the resume Run.
    state = (await graph.aget_state(config)).values
    assert _ledger(state) == [("run-A", "call_0", "ai-1", "completed", "result of job 1")]


def test_rejected_task_settles_as_cancelled():
    executed: list[str] = []
    graph = _build_graph([_dispatch(1), AIMessage(content="final", id="ai-final")], executed)
    config = {"configurable": {"thread_id": "thread-1"}}

    state = _resume(graph, config, _pause(graph, config), "reject", value="not now")

    assert executed == []
    [(run_id, call_id, dispatch_id, status, _)] = _ledger(state)
    assert (run_id, call_id, dispatch_id, status) == ("run-A", "call_0", "ai-1", "cancelled")
    [rejection] = [message for message in state["messages"] if isinstance(message, ToolMessage)]
    assert "not now" in rejection.content


@pytest.mark.parametrize("context", [{"is_subagent": True}, {"non_interactive": True}], ids=["subagent", "non_interactive"])
def test_denied_task_settles_as_cancelled_in_the_same_run(context):
    executed: list[str] = []
    graph = _build_graph([_dispatch(1), AIMessage(content="final", id="ai-final")], executed)
    config = {"configurable": {"thread_id": "thread-1"}}
    opening = HumanMessage("delegate job 1", id="human-1", additional_kwargs={"run_id": "run-A"})

    state = graph.invoke({"messages": [opening]}, config, context={"run_id": "run-A", "thread_id": "thread-1", **context})

    assert "__interrupt__" not in state
    assert executed == []
    assert [(entry["id"], entry["status"]) for entry in state["delegations"]] == [("call_0", "cancelled")]


def test_resumed_result_leaves_other_dispatches_reusing_the_call_id_alone():
    """Only the response the resume Run answered is settled, even when an earlier one reused its id."""
    executed: list[str] = []
    graph = _build_graph([_dispatch(1), _dispatch(2), AIMessage(content="final", id="ai-final")], executed)
    config = {"configurable": {"thread_id": "thread-1"}}

    first = _resume(graph, config, _pause(graph, config), "approve")
    assert "__interrupt__" in first
    assert _ledger(first) == [
        ("run-A", "call_0", "ai-1", "completed", "result of job 1"),
        ("run-B", "call_0", "ai-2", "in_progress", None),
    ]

    action = first["__interrupt__"][0].value["actions"][0]
    response = {"option_id": "approve", "tool_call_id": action["tool_call_id"], "request_id": action["request_id"]}
    pre_existing = frozenset(message.id for message in graph.get_state(config).values["messages"])
    context = {"run_id": "run-C", "thread_id": "thread-1", CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY: pre_existing}
    state = graph.invoke(Command(resume={"responses": [response]}), config, context=context)

    assert executed == ["job 1", "job 2"]
    assert _ledger(state) == [
        ("run-A", "call_0", "ai-1", "completed", "result of job 1"),
        ("run-B", "call_0", "ai-2", "completed", "result of job 2"),
    ]
