"""Delegations stay distinct when a provider reuses a tool-call id in a later response.

Tool-call ids are unique per response, not per conversation: some providers
number every response's calls from ``call_0``. Each ``task`` call is still its
own delegation, for the per-run delegation cap and for the durable ledger.
"""

import asyncio
from types import SimpleNamespace
from typing import Annotated
from unittest.mock import patch

import pytest
from langchain.agents import create_agent
from langchain.tools import ToolRuntime
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.message import add_messages

from deerflow.agents.middlewares.delegation_ledger import extract_delegations
from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware
from deerflow.agents.middlewares.run_input_middleware import RunInputAdmissionMiddleware, RunInputMiddleware
from deerflow.agents.middlewares.subagent_limit_middleware import SubagentLimitMiddleware
from deerflow.agents.thread_state import ThreadState, merge_delegations
from deerflow.runtime.runs.input_control import RunInputControl
from deerflow.runtime.runs.inputs import INPUT_CONTEXT_KEY, RunInputs
from deerflow.runtime.runs.store.memory import MemoryRunStore
from deerflow.subagents.status_contract import make_subagent_additional_kwargs


class ScriptedModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def _task_call(job: int, call_id: str = "call_0") -> dict:
    return {"name": "task", "id": call_id, "args": {"description": f"job {job}", "prompt": f"do job {job}", "subagent_type": "general-purpose"}}


def _dispatch(job: int, call_id: str = "call_0") -> AIMessage:
    return AIMessage(content="", id=f"ai-{job}", tool_calls=[_task_call(job, call_id)])


def _result(job: int, call_id: str = "call_0") -> ToolMessage:
    return ToolMessage(
        f"done job {job}",
        id=f"result-{job}",
        tool_call_id=call_id,
        name="task",
        additional_kwargs=make_subagent_additional_kwargs("completed", result=f"result of job {job}"),
    )


def _ledger_view(delegations: list[dict]) -> list[tuple]:
    return [(entry["id"], entry["description"], entry["status"], entry.get("result_brief")) for entry in delegations]


def test_per_run_delegation_cap_holds_when_every_response_reuses_call_0():
    executed: list[str] = []

    @tool("task")
    def task(description: str, prompt: str, subagent_type: str, tool_call_id: Annotated[str, InjectedToolCallId]) -> ToolMessage:
        """Delegate one job."""
        executed.append(description)
        job = int(description.split()[-1])
        return ToolMessage(
            f"done {description}",
            tool_call_id=tool_call_id,
            name="task",
            additional_kwargs=make_subagent_additional_kwargs("completed", result=f"result of job {job}"),
        )

    model = ScriptedModel(messages=iter([_dispatch(1), _dispatch(2), _dispatch(3), _dispatch(4), AIMessage(content="final", id="ai-final")]))
    graph = create_agent(
        model=model,
        tools=[task],
        middleware=[DurableContextMiddleware(), SubagentLimitMiddleware(max_concurrent=1, max_total=2)],
        state_schema=ThreadState,
    )

    state = graph.invoke({"messages": [HumanMessage("go", id="human-1")]}, context={"run_id": "run-1", "thread_id": "thread-1"})

    assert executed == ["job 1", "job 2"]
    assert _ledger_view(state["delegations"]) == [
        ("call_0", "job 1", "completed", "result of job 1"),
        ("call_0", "job 2", "completed", "result of job 2"),
    ]
    assert [entry["dispatch_message_id"] for entry in state["delegations"]] == ["ai-1", "ai-2"]


def test_a_reused_call_id_in_flight_never_takes_the_earlier_result():
    messages = [HumanMessage("go", id="human-1"), _dispatch(1), _result(1), _dispatch(2)]

    assert _ledger_view(extract_delegations(messages)) == [
        ("call_0", "job 1", "completed", "result of job 1"),
        ("call_0", "job 2", "in_progress", None),
    ]


def test_an_unanswered_call_keeps_its_own_entry_when_a_later_response_reuses_its_id():
    messages = [HumanMessage("go", id="human-1"), _dispatch(1), _dispatch(2), _result(2)]

    assert _ledger_view(extract_delegations(messages)) == [
        ("call_0", "job 1", "in_progress", None),
        ("call_0", "job 2", "completed", "result of job 2"),
    ]


def test_a_dispatch_scoped_entry_upgrades_a_ledger_entry_written_before_the_field_existed():
    legacy = {"id": "call_0", "run_id": "run-1", "description": "job 1", "subagent_type": "general-purpose", "status": "in_progress", "created_at": "2026-11-08T00:00:00Z"}
    first, second = ({**entry, "run_id": "run-1"} for entry in extract_delegations([_dispatch(1), _result(1), _dispatch(2)]))

    upgraded = merge_delegations([legacy], [first])
    assert _ledger_view(upgraded) == [("call_0", "job 1", "completed", "result of job 1")]
    assert upgraded[0]["created_at"] == legacy["created_at"]

    merged = merge_delegations(upgraded, [second])
    assert _ledger_view(merged) == [
        ("call_0", "job 1", "completed", "result of job 1"),
        ("call_0", "job 2", "in_progress", None),
    ]


def test_cap_counts_dispatches_not_call_ids():
    ledger = [{**entry, "run_id": "run-1"} for entry in extract_delegations([_dispatch(1), _result(1), _dispatch(2), _result(2)])]
    runtime = SimpleNamespace(context={"run_id": "run-1"})
    next_call = _dispatch(3)

    blocked = SubagentLimitMiddleware(max_concurrent=1, max_total=2).after_model({"messages": [next_call], "delegations": ledger}, runtime)

    assert blocked is not None
    assert blocked["messages"][0].tool_calls == []


@pytest.mark.asyncio
async def test_steered_result_records_the_same_delegation_the_graph_captured():
    store = MemoryRunStore()
    await store.put("run", thread_id="thread", user_id="owner", status="running", owner_worker_id="worker")
    inputs = RunInputs(store, "run", "owner", "worker")
    await inputs.submit("update", "Handle this first", "steer")
    control = RunInputControl(inputs, agent_runs=None, thread_id="thread", checkpointer=None)
    release = asyncio.Event()
    history = [HumanMessage("go", id="human-1"), _dispatch(1), _result(1), _dispatch(2)]

    async def handler(request):
        await release.wait()
        return _result(2)

    try:
        pending = await control.wait_tool(SimpleNamespace(tool_call=_task_call(2), state={"messages": history}), handler)
        assert pending.additional_kwargs["subagent_pending"]
        release.set()
        await asyncio.gather(*control.tasks)
    finally:
        release.set()
        await control.close()

    captured = [{**entry, "run_id": "run"} for entry in extract_delegations([*history, pending])]
    merged = merge_delegations(merge_delegations([], captured), control.delegations)
    assert _ledger_view(merged) == [
        ("call_0", "job 1", "completed", "result of job 1"),
        ("call_0", "job 2", "completed", "result of job 2"),
    ]
    assert [entry.get("dispatch_message_id") for entry in control.delegations] == ["ai-2"]


@pytest.mark.asyncio
async def test_a_steered_call_keeps_its_dispatch_when_a_later_response_reuses_its_id_in_flight():
    store = MemoryRunStore()
    await store.put("run", thread_id="thread", user_id="owner", status="running", owner_worker_id="worker")
    inputs = RunInputs(store, "run", "owner", "worker")
    await inputs.submit("update", "Handle this first", "steer")
    control = RunInputControl(inputs, agent_runs=None, thread_id="thread", checkpointer=None)
    releases = {2: asyncio.Event(), 3: asyncio.Event()}
    first_history = [HumanMessage("go", id="human-1"), _dispatch(1), _result(1), _dispatch(2)]

    def handler_for(job):
        async def handler(request):
            await releases[job].wait()
            return _result(job)

        return handler

    try:
        # job 2 is steer-paused and still running when the next response reuses call_0.
        pending = await control.wait_tool(SimpleNamespace(tool_call=_task_call(2), state={"messages": first_history}), handler_for(2))
        assert pending.additional_kwargs["subagent_pending"]
        second_history = [*first_history, pending, _dispatch(3)]
        second = asyncio.create_task(control.wait_tool(SimpleNamespace(tool_call=_task_call(3), state={"messages": second_history}), handler_for(3)))
        await asyncio.sleep(0)
        releases[3].set()
        await second
        releases[2].set()
        await asyncio.gather(*control.tasks)
    finally:
        for release in releases.values():
            release.set()
        await control.close()

    by_dispatch = {entry["dispatch_message_id"]: (entry["description"], entry["result_brief"]) for entry in control.delegations}
    assert by_dispatch["ai-2"] == ("job 2", "result of job 2")
    assert by_dispatch.get("ai-3", ("job 3", "result of job 3")) == ("job 3", "result of job 3")


@pytest.mark.asyncio
async def test_reused_call_id_after_steer_keeps_distinct_gates_executions_messages_and_usage():
    from deerflow.tools.builtins.task_tool import task_tool

    store = MemoryRunStore()
    await store.put("run", thread_id="thread", user_id="owner", status="running", owner_worker_id="worker")
    inputs = RunInputs(store, "run", "owner", "worker")
    await inputs.submit("steer-1", "Handle urgent task first", "steer")
    control = RunInputControl(inputs, agent_runs=None, thread_id="thread", checkpointer=None)

    first_started = asyncio.Event()
    first_release = asyncio.Event()
    ai1 = _dispatch(1, "call_0")
    messages = add_messages([], [HumanMessage("go", id="human-1"), ai1])
    gate_first = None

    async def handler_first(request):
        nonlocal gate_first
        gate_first = control.child("call_0", dispatch_message_id=ai1.id)
        control.bind_execution("call_0", "exec-turn-1", dispatch_message_id=ai1.id)
        first_started.set()
        await first_release.wait()
        return ToolMessage(
            "done job 1",
            id=gate_first.result_id,
            tool_call_id="call_0",
            name="task",
            additional_kwargs=make_subagent_additional_kwargs(
                "completed",
                result="result of job 1",
                token_usage={"input_tokens": 400, "output_tokens": 100, "total_tokens": 500},
            ),
        )

    try:
        # Turn 1 is steered while still running; its gate stays open in the background.
        pending_first = await control.wait_tool(SimpleNamespace(tool_call=_task_call(1, "call_0"), state={"messages": messages}), handler_first)
        await asyncio.wait_for(first_started.wait(), 2)
        assert pending_first.additional_kwargs["subagent_pending"]
        messages = add_messages(messages, [pending_first])
        deliver_steer = await control.deliver({"messages": messages})
        assert deliver_steer is not None
        messages = add_messages(messages, deliver_steer["messages"])

        # Turn 2 reuses call_0 through real task_tool while Turn 1 is still open.
        ai2 = _dispatch(2, "call_0")
        messages = add_messages(messages, [ai2])
        runtime2 = ToolRuntime(state={"messages": messages}, context={INPUT_CONTEXT_KEY: control}, config={}, stream_writer=lambda _: None, tools=[], tool_call_id="call_0", store=None)

        async def handler_second(request):
            control.bind_execution("call_0", "exec-turn-2", dispatch_message_id=ai2.id)
            return await task_tool.coroutine(runtime=runtime2, prompt="do job 2", subagent_type="unused", tool_call_id="call_0", context_mode="invalid")

        result_second = await control.wait_tool(SimpleNamespace(tool_call=_task_call(2, "call_0"), state={"messages": messages}), handler_second)
        msg_second = result_second.update["messages"][0]
        gate_second = control.children[(ai2.id, "call_0")][0]

        assert gate_second is not gate_first
        assert msg_second.id != pending_first.id
        assert not gate_first.closed
        assert gate_second.closed

        # LangGraph add_messages must preserve Turn 1's pending message and answer Turn 2.
        messages = add_messages(messages, [msg_second])
        ai2_index = next(idx for idx, msg in enumerate(messages) if msg.id == ai2.id)
        assert any(isinstance(msg, ToolMessage) and msg.id == pending_first.id and msg.additional_kwargs.get("subagent_pending") for msg in messages[:ai2_index])
        assert any(isinstance(msg, ToolMessage) and msg.id == msg_second.id and msg.tool_call_id == "call_0" for msg in messages[ai2_index + 1 :])

        # Stopping interrupted children cancels Turn 1 only; stopping all cancels both.
        cancelled_interrupted: list[str] = []
        cancelled_all: list[str] = []
        with (
            patch("deerflow.subagents.executor.request_cancel_background_task", side_effect=cancelled_interrupted.append),
            patch("deerflow.subagents.executor.get_background_task_result", return_value=None),
        ):
            await control.stop_children()
        assert cancelled_interrupted == ["exec-turn-1"]
        with (
            patch("deerflow.subagents.executor.request_cancel_background_task", side_effect=cancelled_all.append),
            patch("deerflow.subagents.executor.get_background_task_result", return_value=None),
        ):
            await control.stop_children(all_children=True)
        assert set(cancelled_all) == {"exec-turn-1", "exec-turn-2"}

        # Turn 1 finishes in background; its deferred usage must be attributed to ai-1, not ai-2.
        first_release.set()
        await asyncio.gather(*control.tasks)
        deliver_receipt = await control.deliver({"messages": messages})
        assert deliver_receipt is not None
        messages = add_messages(messages, deliver_receipt["messages"])
        by_id = {msg.id: msg for msg in messages if isinstance(msg, AIMessage)}
        assert by_id[ai1.id].usage_metadata == {"input_tokens": 400, "output_tokens": 100, "total_tokens": 500}
        assert not by_id[ai2.id].usage_metadata
    finally:
        first_release.set()
        await control.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_dispatch_id", "first_call_id", "second_dispatch_id", "second_call_id"),
    [
        ("ai-1", "call_0", "ai-2", "call_0"),
        ("ai:task", "1", "ai", "task:1"),
    ],
    ids=["reused-call-id", "colon-boundary-ambiguity"],
)
async def test_two_steered_turns_reusing_call_id_emit_distinct_receipt_ids(
    first_dispatch_id: str,
    first_call_id: str,
    second_dispatch_id: str,
    second_call_id: str,
):
    from deerflow.runtime.runs.input_control import _receipt_message_id

    assert _receipt_message_id("run", None, "ai:task") != _receipt_message_id("run", "ai", "task")

    store = MemoryRunStore()
    await store.put("run", thread_id="thread", user_id="owner", status="running", owner_worker_id="worker")
    inputs = RunInputs(store, "run", "owner", "worker")
    await inputs.submit("steer-1", "Steer 1", "steer")
    control = RunInputControl(inputs, agent_runs=None, thread_id="thread", checkpointer=None)

    releases = {1: asyncio.Event(), 2: asyncio.Event()}
    ai1 = AIMessage(content="", id=first_dispatch_id, tool_calls=[_task_call(1, first_call_id)])
    ai2 = AIMessage(content="", id=second_dispatch_id, tool_calls=[_task_call(2, second_call_id)])
    messages = add_messages([], [HumanMessage("go", id="human-1"), ai1])

    def handler_for(job: int, call_id: str):
        async def handler(request):
            await releases[job].wait()
            return _result(job, call_id)

        return handler

    try:
        pending1 = await control.wait_tool(SimpleNamespace(tool_call=_task_call(1, first_call_id), state={"messages": messages}), handler_for(1, first_call_id))
        messages = add_messages(messages, [pending1])
        deliver1 = await control.deliver({"messages": messages})
        assert deliver1 is not None
        messages = add_messages(messages, deliver1["messages"])

        await inputs.submit("steer-2", "Steer 2", "steer")
        messages = add_messages(messages, [ai2])
        pending2 = await control.wait_tool(SimpleNamespace(tool_call=_task_call(2, second_call_id), state={"messages": messages}), handler_for(2, second_call_id))
        assert pending2.id != pending1.id
        messages = add_messages(messages, [pending2])
        deliver2 = await control.deliver({"messages": messages})
        assert deliver2 is not None
        messages = add_messages(messages, deliver2["messages"])

        releases[1].set()
        releases[2].set()
        await asyncio.gather(*control.tasks)
        assert len(control.receipts) == 2
        assert control.receipts[0].id != control.receipts[1].id

        deliver_receipts = await control.deliver({"messages": messages})
        assert deliver_receipts is not None
        messages = add_messages(messages, deliver_receipts["messages"])
        receipts = [msg for msg in messages if msg.name == "subagent-result"]
        assert len(receipts) == 2
        assert any("done job 1" in msg.content for msg in receipts)
        assert any("done job 2" in msg.content for msg in receipts)
    finally:
        for release in releases.values():
            release.set()
        await control.close()


@pytest.mark.asyncio
async def test_unscoped_reused_call_id_after_scoped_steer_keeps_distinct_pending_and_cancel_ids():
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.journal import RunJournal

    store = MemoryRunStore()
    await store.put("run", thread_id="thread", user_id="owner", status="running", owner_worker_id="worker")
    inputs = RunInputs(store, "run", "owner", "worker")
    saver = InMemorySaver()
    event_store = MemoryRunEventStore()
    journal = RunJournal("run", "thread", event_store)
    cancelled: list[ToolMessage] = []

    def on_result(message: ToolMessage) -> None:
        cancelled.append(message)
        journal.record_deferred_task_result(message)

    control = RunInputControl(inputs, agent_runs=SimpleNamespace(), thread_id="thread", checkpointer=saver, on_result=on_result)

    entered = {1: asyncio.Event(), 2: asyncio.Event()}
    release = asyncio.Event()
    started = 0

    @tool("task")
    async def task(description: str, prompt: str, subagent_type: str) -> str:
        """Long-running child kept open while both dispatches are steered."""
        nonlocal started
        started += 1
        entered[started].set()
        await release.wait()
        return f"done {description}"

    responses = [
        AIMessage(content="", id="ai1", tool_calls=[_task_call(1, "call_0")]),
        AIMessage(content="", id="", tool_calls=[_task_call(2, "call_0")]),
        AIMessage(content="Waiting for both", id="ai3"),
    ]
    model = ScriptedModel(messages=iter(responses))
    graph = create_agent(
        model=model,
        tools=[task],
        middleware=[RunInputAdmissionMiddleware(), RunInputMiddleware()],
        state_schema=ThreadState,
        context_schema=dict,
        checkpointer=saver,
    )
    config = {"configurable": {"thread_id": "thread"}, "callbacks": [journal]}
    run = asyncio.create_task(graph.ainvoke({"messages": [HumanMessage("go", id="human-1")]}, config, context={INPUT_CONTEXT_KEY: control}))
    try:
        await asyncio.wait_for(entered[1].wait(), 5)
        await inputs.submit("steer-1", "Start a second task", "steer")
        await asyncio.wait_for(entered[2].wait(), 5)
        await inputs.submit("steer-2", "Stop waiting on the second task too", "steer")

        async with asyncio.timeout(5):
            while True:
                snapshot = await graph.aget_state(config)
                if any(isinstance(msg, AIMessage) and msg.id == "ai3" for msg in snapshot.values.get("messages", [])):
                    break
                await asyncio.sleep(0.01)

        pending = [msg for msg in snapshot.values["messages"] if isinstance(msg, ToolMessage) and msg.additional_kwargs.get("subagent_pending")]
        assert len(pending) == 2
        assert all(msg.id for msg in pending)
        assert pending[0].id != pending[1].id

        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        await control.close()
        await journal.flush()

        assert len(cancelled) == 2
        assert all(msg.id for msg in cancelled)
        assert {msg.id for msg in cancelled} == {msg.id for msg in pending}

        persisted_tools = [row["content"] for row in await event_store.list_messages("thread") if row["content"].get("type") == "tool"]
        persisted_cancelled_ids = [msg["id"] for msg in persisted_tools if msg.get("additional_kwargs", {}).get("subagent_status") == "cancelled"]
        assert len(persisted_cancelled_ids) == 2
        assert set(persisted_cancelled_ids) == {msg.id for msg in pending}
    finally:
        release.set()
        if not run.done():
            run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        await control.close()
        await journal.close()


@pytest.mark.asyncio
async def test_deferred_usage_keeps_first_empty_id_dispatch_separate_from_later_scoped_dispatch():
    from langgraph.types import Command

    from deerflow.subagents.status_contract import SUBAGENT_TOKEN_USAGE_KEY

    store = MemoryRunStore()
    await store.put("run", thread_id="thread", user_id="owner", status="running", owner_worker_id="worker")
    inputs = RunInputs(store, "run", "owner", "worker")
    saver = InMemorySaver()
    control = RunInputControl(inputs, agent_runs=SimpleNamespace(), thread_id="thread", checkpointer=saver)

    entered = {1: asyncio.Event(), 2: asyncio.Event()}
    release = asyncio.Event()
    started = 0
    usages = {
        1: {"input_tokens": 100, "output_tokens": 5, "total_tokens": 105},
        2: {"input_tokens": 200, "output_tokens": 5, "total_tokens": 205},
    }

    @tool("task")
    async def task(description: str, prompt: str, subagent_type: str, tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
        """Steered child returning subagent token usage."""
        nonlocal started
        started += 1
        job = started
        entered[job].set()
        await release.wait()
        return Command(
            update={
                "messages": [
                    ToolMessage(
                        content=f"done {description}",
                        tool_call_id=tool_call_id,
                        name="task",
                        additional_kwargs={
                            **make_subagent_additional_kwargs("completed", result=f"result of job {job}"),
                            SUBAGENT_TOKEN_USAGE_KEY: usages[job],
                        },
                    )
                ]
            }
        )

    responses = [
        AIMessage(content="", id="", tool_calls=[_task_call(1, "call_0")]),
        AIMessage(content="", id="ai2", tool_calls=[_task_call(2, "call_0")]),
        AIMessage(content="Waiting", id="ai3"),
        AIMessage(content="All done", id="ai4"),
    ]
    model = ScriptedModel(messages=iter(responses))
    graph = create_agent(
        model=model,
        tools=[task],
        middleware=[RunInputAdmissionMiddleware(), RunInputMiddleware()],
        state_schema=ThreadState,
        context_schema=dict,
        checkpointer=saver,
    )
    config = {"configurable": {"thread_id": "thread"}}
    run = asyncio.create_task(graph.ainvoke({"messages": [HumanMessage("go", id="human-1")]}, config, context={INPUT_CONTEXT_KEY: control}))
    try:
        await asyncio.wait_for(entered[1].wait(), 5)
        await inputs.submit("steer-1", "Start a second task", "steer")
        await asyncio.wait_for(entered[2].wait(), 5)
        await inputs.submit("steer-2", "Wait for both", "steer")

        async with asyncio.timeout(5):
            while True:
                snapshot = await graph.aget_state(config)
                if any(isinstance(msg, AIMessage) and msg.id == "ai3" for msg in snapshot.values.get("messages", [])):
                    break
                await asyncio.sleep(0.01)

        release.set()
        result = await asyncio.wait_for(run, 10)
        dispatches = [msg for msg in result["messages"] if isinstance(msg, AIMessage) and msg.tool_calls]
        assert len(dispatches) == 2
        assert dispatches[0].id == ""
        assert dispatches[1].id == "ai2"
        assert dispatches[0].usage_metadata == usages[1]
        assert dispatches[1].usage_metadata == usages[2]
    finally:
        release.set()
        if not run.done():
            run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        await control.close()


@pytest.mark.asyncio
async def test_token_budget_counts_retroactive_usage_on_empty_id_dispatch_without_double_counting():
    from langgraph.types import Command

    from deerflow.agents.middlewares.token_budget_middleware import TokenBudgetMiddleware
    from deerflow.config.token_budget_config import TokenBudgetConfig
    from deerflow.subagents.status_contract import SUBAGENT_TOKEN_USAGE_KEY

    store = MemoryRunStore()
    await store.put("run", thread_id="thread", user_id="owner", status="running", owner_worker_id="worker")
    inputs = RunInputs(store, "run", "owner", "worker")
    saver = InMemorySaver()
    control = RunInputControl(inputs, agent_runs=SimpleNamespace(), thread_id="thread", checkpointer=saver)

    entered = {1: asyncio.Event(), 2: asyncio.Event()}
    release = asyncio.Event()
    started = 0
    followed_up: list[str] = []
    usages = {
        1: {"input_tokens": 100, "output_tokens": 5, "total_tokens": 105},
        2: {"input_tokens": 200, "output_tokens": 5, "total_tokens": 205},
    }

    @tool("task")
    async def task(description: str, prompt: str, subagent_type: str, tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
        """Steered child returning subagent token usage."""
        nonlocal started
        started += 1
        job = started
        entered[job].set()
        await release.wait()
        return Command(
            update={
                "messages": [
                    ToolMessage(
                        content=f"done {description}",
                        tool_call_id=tool_call_id,
                        name="task",
                        additional_kwargs={
                            **make_subagent_additional_kwargs("completed", result=f"result of job {job}"),
                            SUBAGENT_TOKEN_USAGE_KEY: usages[job],
                        },
                    )
                ]
            }
        )

    @tool("follow_up")
    async def follow_up() -> str:
        """Should be stripped by TokenBudgetMiddleware once combined input usage exceeds 250."""
        followed_up.append("ran")
        return "done"

    native = {"input_tokens": 10, "output_tokens": 1, "total_tokens": 11}
    responses = [
        AIMessage(content="", id="", tool_calls=[_task_call(1, "call_0")], usage_metadata=native),
        AIMessage(content="", id="ai2", tool_calls=[_task_call(2, "call_0")], usage_metadata=native),
        AIMessage(content="Waiting", id="ai3", usage_metadata=native),
        AIMessage(content="Next step", id="ai4", tool_calls=[{"name": "follow_up", "args": {}, "id": "call_next"}], usage_metadata=native),
        AIMessage(content="Should not reach", id="ai5", usage_metadata=native),
    ]
    budget = TokenBudgetMiddleware.from_config(TokenBudgetConfig(enabled=True, max_tokens=10_000, max_input_tokens=250))
    context = {INPUT_CONTEXT_KEY: control, "run_id": "run"}
    graph = create_agent(
        model=ScriptedModel(messages=iter(responses)),
        tools=[task, follow_up],
        middleware=[RunInputAdmissionMiddleware(), budget, RunInputMiddleware()],
        state_schema=ThreadState,
        context_schema=dict,
        checkpointer=saver,
    )
    config = {"configurable": {"thread_id": "thread"}}
    run = asyncio.create_task(graph.ainvoke({"messages": [HumanMessage("go", id="human-1")]}, config, context=context))
    try:
        await asyncio.wait_for(entered[1].wait(), 5)
        await inputs.submit("steer-1", "Start a second task", "steer")
        await asyncio.wait_for(entered[2].wait(), 5)
        await inputs.submit("steer-2", "Wait for both", "steer")

        async with asyncio.timeout(5):
            while True:
                snapshot = await graph.aget_state(config)
                if any(isinstance(msg, AIMessage) and msg.id == "ai3" for msg in snapshot.values.get("messages", [])):
                    break
                await asyncio.sleep(0.01)

        release.set()
        result = await asyncio.wait_for(run, 10)
        assert context.get("stop_reason") == "token_capped"
        assert followed_up == []
        assert result["messages"][-1].tool_calls == []
        # 4 native model calls (40 input, 4 output) + 2 steered children (300 input, 10 output).
        assert budget._cumulative_usage["run"].input == 340
        assert budget._cumulative_usage["run"].output == 14
        assert budget._cumulative_usage["run"].total == 354
    finally:
        release.set()
        if not run.done():
            run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        await control.close()


def test_a_new_turn_settles_a_reply_checkpointed_before_its_capture():
    # Run 1's worker crashed after the tools checkpoint stored job 1's reply but
    # before the next capture recorded it, so the entry is still in_progress.
    run_1 = [HumanMessage("go", id="human-1", additional_kwargs={"run_id": "run-1"}), _dispatch(1), _result(1)]
    ledger = merge_delegations([], [{**entry, "run_id": "run-1"} for entry in extract_delegations(run_1[:2])])
    messages = [*run_1, HumanMessage("next", id="human-2", additional_kwargs={"run_id": "run-2"})]

    update = DurableContextMiddleware().before_model({"messages": messages, "delegations": ledger}, SimpleNamespace(context={"run_id": "run-2"}))

    merged = merge_delegations(ledger, update["delegations"] if update else [])
    assert _ledger_view(merged) == [("call_0", "job 1", "completed", "result of job 1")]
    assert [(entry["run_id"], entry["dispatch_message_id"]) for entry in merged] == [("run-1", "ai-1")]


def test_a_new_turn_cancels_the_dangling_dispatch_of_a_reused_call_id():
    # Run 1 dispatched call_0 twice and stopped while the second subagent ran.
    run_1 = [HumanMessage("go", id="human-1", additional_kwargs={"run_id": "run-1"}), _dispatch(1), _result(1), _dispatch(2)]
    ledger = merge_delegations([], [{**entry, "run_id": "run-1"} for entry in extract_delegations(run_1)])
    messages = [*run_1, HumanMessage("next", id="human-2", additional_kwargs={"run_id": "run-2"})]

    update = DurableContextMiddleware().before_model({"messages": messages, "delegations": ledger}, SimpleNamespace(context={"run_id": "run-2"}))

    # job 1's reply answers its own response only; job 2 is closed, not left in_progress.
    merged = merge_delegations(ledger, update["delegations"] if update else [])
    assert _ledger_view(merged) == [
        ("call_0", "job 1", "completed", "result of job 1"),
        ("call_0", "job 2", "cancelled", None),
    ]


def test_runs_reusing_a_call_id_keep_separate_delegations():
    first = {"id": "call_0", "run_id": "run-1", "dispatch_message_id": "ai-1", "description": "job 1", "subagent_type": "general-purpose", "status": "completed", "created_at": "2026-11-08T00:00:00Z"}
    second = {**first, "run_id": "run-2", "dispatch_message_id": "ai-2", "description": "job 2", "status": "in_progress"}

    merged = merge_delegations([first], [second])

    assert [(entry["run_id"], entry["description"], entry["status"]) for entry in merged] == [("run-1", "job 1", "completed"), ("run-2", "job 2", "in_progress")]
