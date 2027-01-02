"""Tests for SubagentLimitMiddleware."""

import logging
from unittest.mock import MagicMock

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelRetryMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_openai import ChatOpenAI

from deerflow.agents.factory import create_deerflow_agent
from deerflow.agents.features import Next, RuntimeFeatures
from deerflow.agents.middlewares.clarification_middleware import ClarificationMiddleware
from deerflow.agents.middlewares.subagent_limit_middleware import (
    DEFAULT_MAX_TOTAL_SUBAGENTS,
    MAX_CONCURRENT_SUBAGENTS,
    MAX_SUBAGENT_LIMIT,
    MIN_SUBAGENT_LIMIT,
    SubagentLimitMiddleware,
    SubagentLimitWrapUpMiddleware,
    _clamp_subagent_limit,
)
from deerflow.agents.middlewares.token_budget_middleware import TokenBudgetMiddleware
from deerflow.agents.thread_state import DelegationEntry, ThreadState
from deerflow.config.token_budget_config import TokenBudgetConfig


class _WrapUpModel(BaseChatModel):
    """Delegates until it is told that the limit is reached, then answers."""

    calls: int = 0

    @property
    def _llm_type(self):
        return "wrap-up"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        if messages[-1].name == "subagent_limit_notice":
            message = AIMessage(content="final report")
        else:
            message = AIMessage(content="", tool_calls=[_task_call(f"t{self.calls}")])
        return ChatResult(generations=[ChatGeneration(message=message)])


def _used_up(run_id: str) -> list[DelegationEntry]:
    return [_delegation(f"done-{index}", run_id=run_id) for index in range(DEFAULT_MAX_TOTAL_SUBAGENTS)]


def _make_runtime(run_id: str = "run-1"):
    runtime = MagicMock()
    runtime.context = {"thread_id": "test-thread", "run_id": run_id}
    return runtime


def _task_call(task_id="call_1"):
    return {"name": "task", "id": task_id, "args": {"prompt": "do something"}}


def _other_call(name="bash", call_id="call_other"):
    return {"name": name, "id": call_id, "args": {}}


def _delegation(entry_id: str, *, run_id: str | None = None) -> DelegationEntry:
    entry: DelegationEntry = {
        "id": entry_id,
        "description": "prior work",
        "subagent_type": "general-purpose",
        "status": "completed",
        "created_at": "2026-07-11T00:00:00Z",
    }
    if run_id is not None:
        entry["run_id"] = run_id
    return entry


def _raw_tool_call(call_id: str, name: str = "task") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": "{}"},
    }


class TestClampSubagentLimit:
    def test_min_limit_is_one(self):
        # MIN lowered from 2 to 1 so a user asking for a single subagent gets 1.
        # Both consumers (SubagentLimitMiddleware.__init__ and the prompt path)
        # share this floor via clamp_subagent_concurrency in subagents_config.py.
        assert MIN_SUBAGENT_LIMIT == 1
        assert MAX_SUBAGENT_LIMIT == 64

    def test_below_min_clamped_to_one(self):
        assert _clamp_subagent_limit(0) == 1
        assert _clamp_subagent_limit(-5) == 1

    def test_one_is_allowed_not_bumped_to_two(self):
        # Previously 1 clamped up to 2; it must now pass through as 1.
        assert _clamp_subagent_limit(1) == 1

    def test_above_hard_max_clamped(self):
        assert _clamp_subagent_limit(5) == 5
        assert _clamp_subagent_limit(10) == 10
        assert _clamp_subagent_limit(65) == MAX_SUBAGENT_LIMIT
        assert _clamp_subagent_limit(100) == MAX_SUBAGENT_LIMIT

    def test_within_range_unchanged(self):
        assert _clamp_subagent_limit(2) == 2
        assert _clamp_subagent_limit(3) == 3
        assert _clamp_subagent_limit(4) == 4


class TestSubagentLimitMiddlewareInit:
    def test_default_max_concurrent(self):
        mw = SubagentLimitMiddleware()
        assert mw.max_concurrent == MAX_CONCURRENT_SUBAGENTS
        assert mw.max_total == DEFAULT_MAX_TOTAL_SUBAGENTS

    def test_custom_max_concurrent_clamped(self):
        mw = SubagentLimitMiddleware(max_concurrent=1)
        assert mw.max_concurrent == MIN_SUBAGENT_LIMIT

        mw = SubagentLimitMiddleware(max_concurrent=100)
        assert mw.max_concurrent == MAX_SUBAGENT_LIMIT


class TestTruncateTaskCalls:
    def test_no_messages_returns_none(self):
        mw = SubagentLimitMiddleware()
        assert mw._truncate_task_calls({"messages": []}) is None

    def test_missing_messages_returns_none(self):
        mw = SubagentLimitMiddleware()
        assert mw._truncate_task_calls({}) is None

    def test_last_message_not_ai_returns_none(self):
        mw = SubagentLimitMiddleware()
        state = {"messages": [HumanMessage(content="hello")]}
        assert mw._truncate_task_calls(state) is None

    def test_ai_no_tool_calls_returns_none(self):
        mw = SubagentLimitMiddleware()
        state = {"messages": [AIMessage(content="thinking...")]}
        assert mw._truncate_task_calls(state) is None

    def test_task_calls_within_limit_returns_none(self):
        mw = SubagentLimitMiddleware(max_concurrent=3)
        msg = AIMessage(
            content="",
            tool_calls=[_task_call("t1"), _task_call("t2"), _task_call("t3")],
        )
        assert mw._truncate_task_calls({"messages": [msg]}) is None

    def test_task_calls_exceeding_limit_truncated(self):
        mw = SubagentLimitMiddleware(max_concurrent=2)
        msg = AIMessage(
            content="",
            tool_calls=[_task_call("t1"), _task_call("t2"), _task_call("t3"), _task_call("t4")],
        )
        result = mw._truncate_task_calls({"messages": [msg]})
        assert result is not None
        updated_msg = result["messages"][0]
        task_calls = [tc for tc in updated_msg.tool_calls if tc["name"] == "task"]
        assert len(task_calls) == 2
        assert task_calls[0]["id"] == "t1"
        assert task_calls[1]["id"] == "t2"

    def test_non_task_calls_preserved(self):
        mw = SubagentLimitMiddleware(max_concurrent=2)
        msg = AIMessage(
            content="",
            tool_calls=[
                _other_call("bash", "b1"),
                _task_call("t1"),
                _task_call("t2"),
                _task_call("t3"),
                _other_call("read", "r1"),
            ],
        )
        result = mw._truncate_task_calls({"messages": [msg]})
        assert result is not None
        updated_msg = result["messages"][0]
        names = [tc["name"] for tc in updated_msg.tool_calls]
        assert "bash" in names
        assert "read" in names
        task_calls = [tc for tc in updated_msg.tool_calls if tc["name"] == "task"]
        assert len(task_calls) == 2

    def test_truncation_syncs_raw_provider_tool_calls(self):
        mw = SubagentLimitMiddleware(max_concurrent=2)
        msg = AIMessage(
            content="",
            tool_calls=[_task_call("t1"), _task_call("t2"), _task_call("t3"), _task_call("t4")],
            additional_kwargs={"tool_calls": [_raw_tool_call("t1"), _raw_tool_call("t2"), _raw_tool_call("t3"), _raw_tool_call("t4")]},
            response_metadata={"finish_reason": "tool_calls"},
        )

        result = mw._truncate_task_calls({"messages": [msg]})

        assert result is not None
        updated_msg = result["messages"][0]
        assert [tc["id"] for tc in updated_msg.tool_calls] == ["t1", "t2"]
        assert [tc["id"] for tc in updated_msg.additional_kwargs["tool_calls"]] == ["t1", "t2"]
        assert updated_msg.response_metadata["finish_reason"] == "tool_calls"

    def test_truncation_syncs_provider_tool_use_content_blocks(self):
        # The tools node answers only the kept calls, so a dropped call's
        # Anthropic tool_use block would reach the next model request unpaired.
        mw = SubagentLimitMiddleware(max_concurrent=2)
        msg = AIMessage(
            content=[{"type": "tool_use", "id": call_id, "name": "task", "input": {"prompt": "p"}} for call_id in ("t1", "t2", "t3")],
            tool_calls=[_task_call("t1"), _task_call("t2"), _task_call("t3")],
        )

        result = mw.after_model({"messages": [msg]}, _make_runtime())

        updated_msg = result["messages"][0]
        assert [block["id"] for block in updated_msg.content] == ["t1", "t2"]

    def test_total_limit_reached_drops_provider_tool_use_content_blocks(self):
        mw = SubagentLimitMiddleware(max_concurrent=3, max_total=1)
        msg = AIMessage(
            content=[{"type": "tool_use", "id": "t2", "name": "task", "input": {"prompt": "p"}}],
            tool_calls=[_task_call("t2")],
        )
        state = {"messages": [msg], "delegations": [_delegation("t1", run_id="run-1")]}

        result = mw.after_model(state, _make_runtime())

        updated_msg = result["messages"][0]
        assert updated_msg.tool_calls == []
        assert [block["type"] for block in updated_msg.content] == ["text"]
        assert "subagent delegation limit" in updated_msg.content[0]["text"]

    def test_total_limit_counts_prior_delegations(self):
        mw = SubagentLimitMiddleware(max_concurrent=3, max_total=4)
        msg = AIMessage(
            content="",
            tool_calls=[_task_call("t4"), _task_call("t5"), _task_call("t6")],
            additional_kwargs={"tool_calls": [_raw_tool_call("t4"), _raw_tool_call("t5"), _raw_tool_call("t6")]},
            response_metadata={"finish_reason": "tool_calls"},
        )
        state = {
            "messages": [msg],
            "delegations": [_delegation("t1"), _delegation("t2"), _delegation("t3")],
        }

        result = mw._truncate_task_calls(state)

        assert result is not None
        updated_msg = result["messages"][0]
        assert [tc["id"] for tc in updated_msg.tool_calls] == ["t4"]
        assert [tc["id"] for tc in updated_msg.additional_kwargs["tool_calls"]] == ["t4"]
        assert "subagent delegation limit" not in updated_msg.content

    def test_missing_run_id_logs_fail_restrictive_fallback(self, caplog):
        mw = SubagentLimitMiddleware(max_concurrent=3, max_total=1)
        msg = AIMessage(content="", tool_calls=[_task_call("t2")])
        state = {"messages": [msg], "delegations": [_delegation("t1")]}

        with caplog.at_level(logging.WARNING, logger="deerflow.agents.middlewares.subagent_limit_middleware"):
            result = mw._truncate_task_calls(state)

        assert result is not None
        assert result["messages"][0].tool_calls == []
        assert "received no run_id" in caplog.text
        assert "counting all thread delegations" in caplog.text

    def test_total_limit_reached_forces_terminal_message(self):
        mw = SubagentLimitMiddleware(max_concurrent=3, max_total=3)
        msg = AIMessage(
            content="",
            tool_calls=[_task_call("t4")],
            additional_kwargs={"tool_calls": [_raw_tool_call("t4")]},
            response_metadata={"finish_reason": "tool_calls"},
        )
        state = {
            "messages": [msg],
            "delegations": [_delegation("t1"), _delegation("t2"), _delegation("t3")],
        }

        result = mw._truncate_task_calls(state)

        assert result is not None
        updated_msg = result["messages"][0]
        assert updated_msg.tool_calls == []
        assert "tool_calls" not in updated_msg.additional_kwargs
        assert updated_msg.response_metadata["finish_reason"] == "stop"
        assert "subagent delegation limit" in updated_msg.content

    @pytest.mark.parametrize("stubborn", [False, True], ids=["wraps-up", "keeps-delegating"])
    def test_exhausted_total_limit_leaves_one_call_for_the_final_answer(self, stubborn):
        requests = []

        class ScriptedModel(BaseChatModel):
            @property
            def _llm_type(self):
                return "scripted"

            def bind_tools(self, tools, **kwargs):
                return self

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                requests.append(messages)
                if len(requests) == 1 or stubborn:
                    message = AIMessage(content="", tool_calls=[_task_call(f"t{len(requests)}")])
                else:
                    message = AIMessage(content="final report")
                return ChatResult(generations=[ChatGeneration(message=message)])

        agent = create_agent(ScriptedModel(), tools=[], middleware=[SubagentLimitMiddleware(max_total=1), SubagentLimitWrapUpMiddleware()], state_schema=ThreadState, context_schema=dict)
        context = {"run_id": "run-2"}

        result = agent.invoke(
            {"messages": [HumanMessage("go")], "delegations": [_delegation("t0", run_id="run-2")]},
            context=context,
        )

        assert len(requests) == 2
        assert [message.name for message in requests[0]] == [None]
        assert requests[1][-1].name == "subagent_limit_notice"
        assert not any(message.name == "subagent_limit_notice" for message in result["messages"])
        assert context["stop_reason"] == "subagent_limit_capped"
        assert result["messages"][-1].tool_calls == []
        assert ("subagent delegation limit" in result["messages"][-1].content) is stubborn
        assert (result["messages"][-1].content == "final report") is not stubborn

    @pytest.mark.parametrize("budget", [False, True], ids=["no-budget", "over-token-budget"])
    def test_wrap_up_ends_after_one_reply_when_the_provider_reuses_message_ids(self, budget):
        usage = {"input_tokens": 1_100, "output_tokens": 0, "total_tokens": 1_100}
        replies = [
            AIMessage(content="", id="msg_1", tool_calls=[_task_call("t1")]),
            AIMessage(content="final report", id="msg_1", usage_metadata=usage if budget else None),
        ]
        requests = []

        class ReusedIdModel(BaseChatModel):
            @property
            def _llm_type(self):
                return "reused-id"

            def bind_tools(self, tools, **kwargs):
                return self

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                requests.append(messages)
                return ChatResult(generations=[ChatGeneration(message=replies[min(len(requests), 2) - 1].model_copy())])

        middleware = [SubagentLimitMiddleware(max_total=1), SubagentLimitWrapUpMiddleware()]
        if budget:
            middleware.insert(1, TokenBudgetMiddleware.from_config(TokenBudgetConfig(enabled=True, max_tokens=1_000)))
        agent = create_agent(ReusedIdModel(), tools=[], middleware=middleware, state_schema=ThreadState, context_schema=dict)
        context = {"run_id": "run-2"}

        result = agent.invoke(
            {"messages": [HumanMessage("go")], "delegations": [_delegation("t0", run_id="run-2")]},
            {"recursion_limit": 30},
            context=context,
        )

        assert len(requests) == 2
        assert result["messages"][-1].content.startswith("final report")
        assert context["stop_reason"] == ("token_capped" if budget else "subagent_limit_capped")

    def test_wrap_up_request_and_its_retry_do_not_continue_the_stored_response(self):
        """The provider's stored response still holds the dropped call, which has no output."""
        requests = []

        class ResponsesModel(BaseChatModel):
            @property
            def _llm_type(self):
                return "responses"

            def bind_tools(self, tools, **kwargs):
                return self

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                requests.append(messages)
                if len(requests) == 1:
                    message = AIMessage(content="", tool_calls=[_task_call("dropped")], response_metadata={"id": "resp_1"})
                elif len(requests) == 2:
                    raise ConnectionError("try again")
                else:
                    message = AIMessage(content="final report", response_metadata={"id": "resp_2"})
                return ChatResult(generations=[ChatGeneration(message=message)])

        agent = create_agent(
            ResponsesModel(),
            tools=[],
            middleware=[ModelRetryMiddleware(max_retries=1, initial_delay=0, jitter=False), SubagentLimitMiddleware(max_total=1), SubagentLimitWrapUpMiddleware()],
            state_schema=ThreadState,
            context_schema=dict,
        )
        result = agent.invoke(
            {
                "messages": [
                    HumanMessage("go"),
                    AIMessage(content="", tool_calls=[_task_call("t0")], response_metadata={"id": "resp_0"}),
                    ToolMessage("finding", tool_call_id="t0"),
                ],
                "delegations": [_delegation("t0", run_id="run-2")],
            },
            context={"run_id": "run-2"},
        )

        assert len(requests) == 3
        adapter = ChatOpenAI(model="gpt-4.1", api_key="test-key", use_responses_api=True, use_previous_response_id=True)
        for request in requests[1:]:
            assert request[-1].name == "subagent_limit_notice"
            payload = adapter._get_request_payload(request)
            assert "previous_response_id" not in payload
            assert [item["call_id"] for item in payload["input"] if item["type"] == "function_call"] == ["t0"]
            assert [item["call_id"] for item in payload["input"] if item["type"] == "function_call_output"] == ["t0"]
        # Only the request copies change; the saved history keeps the provider ids.
        assert [message.response_metadata["id"] for message in result["messages"] if message.type == "ai"] == ["resp_0", "resp_1", "resp_2"]

    def test_wrap_up_call_is_granted_once_even_if_history_is_compacted(self):
        limit, wrap_up = SubagentLimitMiddleware(max_total=1), SubagentLimitWrapUpMiddleware()
        runtime = _make_runtime()
        jumps = []
        for index in range(2):
            # Each response is the only message left, as after compaction.
            response = AIMessage(content="", id=f"m{index}", tool_calls=[_task_call(f"t{index}")])
            update = limit.after_model({"messages": [response], "delegations": [_delegation("t", run_id="run-1")]}, runtime)
            jumps.append(wrap_up.after_agent(update, runtime))

        assert jumps == [{"jump_to": "model"}, None]

    @pytest.mark.parametrize("subagent", [True, SubagentLimitMiddleware(max_total=6)], ids=["built-in", "custom-limits"])
    @pytest.mark.parametrize("anchored", [False, True], ids=["plain", "next-to-clarification"])
    def test_wrap_up_runs_before_extra_middleware_cleans_up(self, subagent, anchored):
        finals = []

        class Audit(AgentMiddleware):
            def wrap_model_call(self, request, handler):
                assert not finals, "model called after cleanup"
                return handler(request)

            def after_agent(self, state, runtime):
                finals.append(state["messages"][-1].content)

        audit = Next(ClarificationMiddleware)(Audit) if anchored else Audit
        model = _WrapUpModel()
        agent = create_deerflow_agent(model, features=RuntimeFeatures(sandbox=False, subagent=subagent), extra_middleware=[audit()])

        agent.invoke({"messages": [HumanMessage("go")], "delegations": _used_up("run-1")}, context={"run_id": "run-1"})

        assert model.calls == 2
        assert finals == ["final report"]

    @pytest.mark.parametrize(
        ("run_ids", "calls"),
        [(("run-1", "run-2"), [2, 2]), ((None, None), [2, 2]), (("run-1", "run-1"), [2, 1])],
        ids=["next-run", "no-run-id", "same-run-continues"],
    )
    def test_wrap_up_call_is_granted_once_per_run_when_the_context_is_reused(self, run_ids, calls):
        context = {"user_id": "user"}
        actual = []
        for run_id in run_ids:
            if run_id is not None:
                context["run_id"] = run_id
            model = _WrapUpModel()
            agent = create_deerflow_agent(model, features=RuntimeFeatures(sandbox=False, subagent=True))
            agent.invoke({"messages": [HumanMessage("go")], "delegations": _used_up(run_id or "earlier")}, context=context)
            actual.append(model.calls)

        assert actual == calls

    def test_total_limit_ignores_previous_thread_delegations_for_new_run(self):
        mw = SubagentLimitMiddleware(max_concurrent=3, max_total=3)
        msg = AIMessage(
            content="",
            tool_calls=[_task_call("new-run-task")],
            additional_kwargs={"tool_calls": [_raw_tool_call("new-run-task")]},
            response_metadata={"finish_reason": "tool_calls"},
        )
        state = {
            "messages": [HumanMessage(content="new request"), msg],
            "delegations": [_delegation("old-1"), _delegation("old-2"), _delegation("old-3")],
        }

        assert mw.after_model(state, _make_runtime(run_id="run-2")) is None

    def test_total_limit_counts_only_current_run_delegations(self):
        mw = SubagentLimitMiddleware(max_concurrent=3, max_total=3)
        msg = AIMessage(
            content="",
            tool_calls=[_task_call("current-t3"), _task_call("current-t4")],
            additional_kwargs={"tool_calls": [_raw_tool_call("current-t3"), _raw_tool_call("current-t4")]},
            response_metadata={"finish_reason": "tool_calls"},
        )
        state = {
            "messages": [HumanMessage(content="continue"), msg],
            "delegations": [
                _delegation("old-t1", run_id="run-old"),
                _delegation("current-t1", run_id="run-current"),
                _delegation("current-t2", run_id="run-current"),
            ],
        }

        result = mw.after_model(state, _make_runtime(run_id="run-current"))

        assert result is not None
        updated_msg = result["messages"][0]
        assert [tc["id"] for tc in updated_msg.tool_calls] == ["current-t3"]
        assert [tc["id"] for tc in updated_msg.additional_kwargs["tool_calls"]] == ["current-t3"]

    def test_total_limit_reached_with_non_task_calls_still_adds_visible_notice(self):
        mw = SubagentLimitMiddleware(max_concurrent=3, max_total=1)
        msg = AIMessage(
            content="",
            tool_calls=[_task_call("blocked-task"), _other_call("bash", "allowed-bash")],
            additional_kwargs={"tool_calls": [_raw_tool_call("blocked-task"), _raw_tool_call("allowed-bash", name="bash")]},
            response_metadata={"finish_reason": "tool_calls"},
        )
        state = {
            "messages": [msg],
            "delegations": [_delegation("already-used", run_id="run-1")],
        }

        result = mw.after_model(state, _make_runtime(run_id="run-1"))

        assert result is not None
        updated_msg = result["messages"][0]
        assert [tc["id"] for tc in updated_msg.tool_calls] == ["allowed-bash"]
        assert [tc["id"] for tc in updated_msg.additional_kwargs["tool_calls"]] == ["allowed-bash"]
        assert "subagent delegation limit" in updated_msg.content

    def test_only_non_task_calls_returns_none(self):
        mw = SubagentLimitMiddleware()
        msg = AIMessage(
            content="",
            tool_calls=[_other_call("bash", "b1"), _other_call("read", "r1")],
        )
        assert mw._truncate_task_calls({"messages": [msg]}) is None


class TestAfterModel:
    def test_delegates_to_truncate(self):
        mw = SubagentLimitMiddleware(max_concurrent=2)
        runtime = _make_runtime()
        msg = AIMessage(
            content="",
            tool_calls=[_task_call("t1"), _task_call("t2"), _task_call("t3")],
        )
        result = mw.after_model({"messages": [msg]}, runtime)
        assert result is not None
        task_calls = [tc for tc in result["messages"][0].tool_calls if tc["name"] == "task"]
        assert len(task_calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["standard", "tool_visible"])
async def test_late_steer_releases_delegation_quota_after_extension_before_dispatch(tmp_path, monkeypatch, placement):
    import asyncio
    from typing import Annotated

    from deerflow_extension_api import MiddlewarePlacement, Placement
    from langchain.agents import create_agent
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_core.tools import InjectedToolCallId, tool
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command
    from pydantic import ConfigDict

    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.thread_state import ThreadState
    from deerflow.config.app_config import AppConfig
    from deerflow.config.paths import Paths
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.extensions.registry import ExtensionRegistry
    from deerflow.runtime.runs.input_control import RunInputControl
    from deerflow.runtime.runs.inputs import INPUT_CONTEXT_KEY, RunInputs
    from deerflow.runtime.runs.store import MemoryRunStore
    from deerflow.subagents.status_contract import make_subagent_additional_kwargs
    from deerflow.utils.messages import message_content_to_text

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", Paths(str(tmp_path)))

    store = MemoryRunStore()
    await store.put("run", thread_id="thread", user_id="owner", status="running", owner_worker_id="worker")
    inputs = RunInputs(store, "run", "owner", "worker")
    saver = InMemorySaver()
    control = RunInputControl(inputs, agent_runs=None, thread_id="thread", checkpointer=saver)
    entered, release = asyncio.Event(), asyncio.Event()
    executed: list[str] = []

    class PauseBeforeDispatch(AgentMiddleware):
        async def aafter_model(self, state, runtime):
            last = state["messages"][-1]
            if isinstance(last, AIMessage) and any(tc.get("id") == "old-task" for tc in (last.tool_calls or ())):
                entered.set()
                await release.wait()

    class Contributor:
        def contribute_middlewares(self, app_store, ctx):
            return [MiddlewarePlacement(PauseBeforeDispatch(), Placement(placement))]

    @tool
    async def task(tool_call_id: Annotated[str, InjectedToolCallId], description: str, prompt: str = "", subagent_type: str = "general-purpose"):
        """Execute a delegated task."""
        executed.append(description)
        return Command(
            update={
                "messages": [
                    ToolMessage(
                        content=f"done:{description}",
                        tool_call_id=tool_call_id,
                        name="task",
                        additional_kwargs=make_subagent_additional_kwargs("completed", result=f"done:{description}"),
                    )
                ]
            }
        )

    class LateSteerTaskModel(BaseChatModel):
        model_config = ConfigDict(arbitrary_types_allowed=True)
        observed: list

        @property
        def _llm_type(self):
            return "late-steer-task-model"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.observed.append(list(messages))
            if any(isinstance(msg, ToolMessage) and msg.tool_call_id == "new-task" for msg in messages):
                output = AIMessage(id="ai-final", content="Revised task done")
            elif any(msg.additional_kwargs.get("run_input_id") == "update" for msg in messages):
                output = AIMessage(
                    id="ai-revised",
                    content="",
                    tool_calls=[{"name": "task", "args": {"description": "revised task", "prompt": "p2", "subagent_type": "general-purpose"}, "id": "new-task"}],
                )
            else:
                output = AIMessage(
                    id="ai-obsolete",
                    content="",
                    tool_calls=[{"name": "task", "args": {"description": "obsolete task", "prompt": "p1", "subagent_type": "general-purpose"}, "id": "old-task"}],
                )
            return ChatResult(generations=[ChatGeneration(message=output)])

    registry = ExtensionRegistry()
    with registry.attributed_to("test:steer-delegation"):
        registry.middlewares(Contributor())
    app_config = AppConfig(sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"))
    app_config.title.enabled = False
    app_config.memory.enabled = False
    app_config.summarization.enabled = False
    context = {INPUT_CONTEXT_KEY: control, "thread_id": "thread", "run_id": "run"}
    stack = build_middlewares(
        config={"configurable": {"subagent_enabled": True, "max_total_subagents": 1}, "context": context},
        model_name="offline",
        app_config=app_config,
        extensions=registry.build(),
        memory_enabled=False,
        owns_agent_skill_projection=False,
    )
    model = LateSteerTaskModel(observed=[])
    graph = create_agent(model, tools=[task], middleware=stack, state_schema=ThreadState, context_schema=dict, checkpointer=saver)
    run = asyncio.create_task(
        graph.ainvoke(
            {"messages": [HumanMessage(id="h1", content="Delegate original task", additional_kwargs={"run_id": "run"})]},
            {"configurable": {"thread_id": "thread"}},
            context=context,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await inputs.submit("update", "Delegate revised task instead", "steer")
        release.set()
        result = await asyncio.wait_for(run, 10)
        assert executed == ["revised task"]
        assert context.get("stop_reason") is None
        assert [(d.get("id"), d.get("description"), d.get("status")) for d in (result.get("delegations") or [])] == [
            ("new-task", "revised task", "completed"),
        ]
        turn2_text = "\n".join(message_content_to_text(m.content) for m in model.observed[1])
        assert "already delegated" not in turn2_text
        assert "obsolete task" not in turn2_text
        assert result["messages"][-1].content == "Revised task done"
        assert (await inputs.read())["items"][0]["status"] == "applied"
    finally:
        release.set()
        if not run.done():
            run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        await control.close()


@pytest.mark.asyncio
async def test_run_still_accepts_steer_during_the_wrap_up_call(tmp_path, monkeypatch):
    """The lead chain asks for the wrap-up call before it stops accepting input."""
    from langgraph.checkpoint.memory import InMemorySaver

    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.config.app_config import AppConfig
    from deerflow.config.paths import Paths
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.runtime.runs.input_control import RunInputControl
    from deerflow.runtime.runs.inputs import INPUT_CONTEXT_KEY, RunInputs
    from deerflow.runtime.runs.store import MemoryRunStore

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", Paths(str(tmp_path)))
    store = MemoryRunStore()
    await store.put("run", thread_id="thread", user_id="owner", status="running", owner_worker_id="worker")
    inputs = RunInputs(store, "run", "owner", "worker")
    saver = InMemorySaver()
    control = RunInputControl(inputs, agent_runs=None, thread_id="thread", checkpointer=saver)
    last_messages = []

    class SteeredModel(BaseChatModel):
        @property
        def _llm_type(self):
            return "steered"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            raise NotImplementedError

        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            last_messages.append(messages[-1])
            if len(last_messages) == 1:
                message = AIMessage(content="", tool_calls=[_task_call("t1")])
            else:
                if len(last_messages) == 2:
                    await inputs.submit("update", "Keep it short", "steer")
                message = AIMessage(content=f"report {len(last_messages) - 1}")
            return ChatResult(generations=[ChatGeneration(message=message)])

    app_config = AppConfig(sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"))
    app_config.title.enabled = False
    app_config.memory.enabled = False
    app_config.summarization.enabled = False
    context = {INPUT_CONTEXT_KEY: control, "thread_id": "thread", "run_id": "run"}
    stack = build_middlewares(
        config={"configurable": {"subagent_enabled": True, "max_total_subagents": 1}, "context": context},
        model_name="offline",
        app_config=app_config,
        memory_enabled=False,
        owns_agent_skill_projection=False,
    )
    graph = create_agent(SteeredModel(), tools=[], middleware=stack, state_schema=ThreadState, context_schema=dict, checkpointer=saver)
    try:
        result = await graph.ainvoke(
            {"messages": [HumanMessage("go")], "delegations": [_delegation("t0", run_id="run")]},
            {"configurable": {"thread_id": "thread"}},
            context=context,
        )
    finally:
        await control.close()

    assert last_messages[1].name == "subagent_limit_notice"
    assert "Keep it short" in last_messages[2].content
    assert result["messages"][-1].content == "report 2"
