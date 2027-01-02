"""Tests for SubagentTokenCollector callback handler."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.tools import tool
from pydantic import TypeAdapter
from support.subagent_batches import batch_repository as batch_repository
from support.subagent_batches import create_batch, item_state

from deerflow.agents.middlewares.deferred_tool_filter_middleware import (
    DeferredToolFilterMiddleware,
)
from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
from deerflow.subagents.batch_service import _missing_usage_by_model, _usage
from deerflow.subagents.provider_failures import is_provider_outage
from deerflow.subagents.token_collector import SubagentTokenCollector


def _response(*messages: AIMessage) -> LLMResult:
    return LLMResult(generations=[[ChatGeneration(message=msg) for msg in messages]])


def _make_llm_response(content="Hello", usage=None, response_metadata=None):
    """Create a mock LLM response with a message."""
    msg = MagicMock()
    msg.content = content
    msg.usage_metadata = usage
    msg.response_metadata = response_metadata or {}

    gen = MagicMock()
    gen.message = msg

    response = MagicMock()
    response.generations = [[gen]]
    return response


def _make_llm_response_from_usages(usages):
    """Create a mock LLM response with one generation per usage entry."""
    generations = []
    for usage in usages:
        msg = MagicMock()
        msg.content = "chunk"
        msg.usage_metadata = usage

        gen = MagicMock()
        gen.message = msg
        generations.append([gen])

    response = MagicMock()
    response.generations = generations
    return response


class TestSubagentTokenCollector:
    def test_collects_usage_from_response(self):
        collector = SubagentTokenCollector(caller="subagent:test")
        usage = {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
        collector.on_llm_end(_make_llm_response("Hi", usage=usage), run_id=uuid4())
        records = collector.snapshot_records()
        assert len(records) == 1
        assert records[0]["caller"] == "subagent:test"
        assert records[0]["count_call"] == 1
        assert records[0]["input_tokens"] == 100
        assert records[0]["output_tokens"] == 50
        assert records[0]["total_tokens"] == 150
        assert "source_run_id" in records[0]

    def test_collects_model_name_from_response_metadata(self):
        collector = SubagentTokenCollector(caller="subagent:test")
        usage = {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
        collector.on_llm_end(
            _make_llm_response("Hi", usage=usage, response_metadata={"model_name": "subagent-model"}),
            run_id=uuid4(),
        )

        records = collector.snapshot_records()

        assert len(records) == 1
        assert records[0]["model_name"] == "subagent-model"

    def test_collects_model_name_from_response_metadata_model_fallback(self):
        collector = SubagentTokenCollector(caller="subagent:test")
        usage = {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
        collector.on_llm_end(
            _make_llm_response("Hi", usage=usage, response_metadata={"model": "provider-model"}),
            run_id=uuid4(),
        )

        records = collector.snapshot_records()

        assert len(records) == 1
        assert records[0]["model_name"] == "provider-model"

    def test_total_tokens_zero_uses_input_plus_output(self):
        collector = SubagentTokenCollector(caller="subagent:test")
        usage = {"input_tokens": 200, "output_tokens": 100, "total_tokens": 0}
        collector.on_llm_end(_make_llm_response("Hi", usage=usage), run_id=uuid4())
        records = collector.snapshot_records()
        assert len(records) == 1
        assert records[0]["total_tokens"] == 300

    def test_total_tokens_missing_uses_input_plus_output(self):
        collector = SubagentTokenCollector(caller="subagent:test")
        usage = {"input_tokens": 30, "output_tokens": 20}
        collector.on_llm_end(_make_llm_response("Hi", usage=usage), run_id=uuid4())
        records = collector.snapshot_records()
        assert len(records) == 1
        assert records[0]["total_tokens"] == 50

    def test_dedup_same_run_id(self):
        collector = SubagentTokenCollector(caller="subagent:test")
        run_id = uuid4()
        usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        collector.on_llm_end(_make_llm_response("A", usage=usage), run_id=run_id)
        collector.on_llm_end(_make_llm_response("A", usage=usage), run_id=run_id)
        records = collector.snapshot_records()
        assert len(records) == 1

    def test_missing_usage_counts_once_without_inventing_tokens(self):
        collector = SubagentTokenCollector(caller="subagent:test")
        run_id = uuid4()
        response = _response(AIMessage(content="answer", response_metadata={"model_name": "worker"}))
        collector.on_llm_end(response, run_id=run_id)
        collector.on_llm_end(response, run_id=run_id)
        [record] = collector.snapshot_records()
        assert record["source_run_id"] == str(run_id)
        assert record["model_name"] == "worker"
        assert _missing_usage_by_model([record], "configured") == {"worker": 1}
        assert record["count_call"] == record["usage_missing"] == 1
        assert record["input_tokens"] == record["output_tokens"] == record["total_tokens"] == 0

    def test_reported_zero_counts_without_marking_usage_missing(self):
        collector = SubagentTokenCollector(caller="subagent:test")
        usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        collector.on_llm_end(_make_llm_response_from_usages([None, usage, None]), run_id=uuid4())
        [record] = collector.snapshot_records()
        assert record["count_call"] == 1
        assert record["total_tokens"] == 0
        assert not record.get("usage_missing")

    @pytest.mark.parametrize(
        ("message", "tokens", "missing"),
        [
            (AIMessage(content=" ", response_metadata={"finish_reason": "stop"}), 0, False),
            (AIMessage(content="Unavailable", additional_kwargs={"deerflow_error_fallback": True}), 0, False),
            (AIMessage(content="Unavailable", additional_kwargs={"deerflow_error_fallback": True}, usage_metadata={"input_tokens": 12, "output_tokens": 0, "total_tokens": 12}), 12, False),
            (AIMessage(content="", usage_metadata={"input_tokens": 12, "output_tokens": 0, "total_tokens": 12}), 12, False),
            (AIMessage(content="", tool_calls=[{"name": "search", "args": {}, "id": "1"}]), 0, True),
        ],
        ids=["empty-stop", "fallback", "paid-fallback", "paid-empty", "tool-only"],
    )
    def test_batch_pricing_keeps_parent_accounting(self, message, tokens, missing):
        collector = SubagentTokenCollector(caller="subagent:test")
        collector.on_llm_end(_response(message), run_id=uuid4())
        collector.on_llm_end(_make_llm_response(usage={"input_tokens": 12, "output_tokens": 1, "total_tokens": 13}), run_id=uuid4())
        records = collector.snapshot_records()
        assert [(r["count_call"], r["total_tokens"]) for r in records] == [(1, tokens), (1, 13)]
        assert _usage(records)["total_tokens"] == tokens + 13
        assert _missing_usage_by_model(records, "worker") == ({"worker": 1} if missing else {})

    def test_tool_only_reply_after_paid_empty_reply(self):
        collector = SubagentTokenCollector(caller="subagent:test")
        collector.on_llm_end(_make_llm_response("", usage={"input_tokens": 12, "output_tokens": 0, "total_tokens": 12}), run_id=uuid4())
        collector.on_llm_end(_response(AIMessage(content="", tool_calls=[{"name": "search", "args": {}, "id": "1"}])), run_id=uuid4())
        assert _missing_usage_by_model(collector.snapshot_records(), "worker") == {"worker": 1}

    @pytest.mark.parametrize("replay", [False, True], ids=["generations", "callbacks"])
    @pytest.mark.parametrize("named_first", [False, True], ids=["model-last", "model-first"])
    @pytest.mark.parametrize("reported_zero", [False, True], ids=["missing", "zero"])
    def test_batch_pricing_with_separate_model_metadata(self, reported_zero, named_first, replay):
        collector = SubagentTokenCollector(caller="subagent:test")
        run_id = uuid4()
        usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0} if reported_zero else None
        named = AIMessage(content="", usage_metadata=usage, response_metadata={"model": "actual"})
        answer = AIMessage(content="answer")
        first, second = (named, answer) if named_first else (answer, named)
        if replay:
            collector.on_llm_end(_response(first), run_id=run_id)
            collector.on_llm_end(_response(second), run_id=run_id)
        else:
            collector.on_llm_end(_response(first, second), run_id=run_id)
        [record] = collector.snapshot_records()
        assert record["count_call"] == 1
        assert record["model_name"] == ("actual" if named_first or reported_zero else None)
        assert record.get("usage_missing") == (None if reported_zero else 1)
        assert _missing_usage_by_model([record], "worker") == ({} if reported_zero else {"actual": 1})

        usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        collector.on_llm_end(_response(AIMessage(content="", usage_metadata=usage)), run_id=run_id)
        assert _usage(collector.snapshot_records(), "worker")["by_model"] == {"actual": usage}

    @pytest.mark.parametrize("zero_first, zero_metadata", [(False, {}), (False, {"model": "alias"}), (True, {})])
    def test_usage_after_separate_answer_and_zero_report(self, zero_first, zero_metadata):
        collector = SubagentTokenCollector(caller="subagent:test")
        zero = AIMessage(content="", usage_metadata={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}, response_metadata=zero_metadata)
        answer = AIMessage(content="answer", response_metadata={"model_name": "actual"})
        first, second = (zero, answer) if zero_first else (answer, zero)
        report = AIMessage(content="", usage_metadata={"input_tokens": 20, "output_tokens": 10, "total_tokens": 30})
        response = LLMResult(generations=[[ChatGeneration(message=msg)] for msg in (first, second, report)])

        collector.on_llm_end(response, run_id=uuid4())

        records = collector.snapshot_records()
        assert len(records) == 1
        assert records[0]["total_tokens"] == 30
        assert records[0]["model_name"] == "actual"
        assert not records[0].get("usage_missing")

    def test_snapshot_returns_copy(self):
        collector = SubagentTokenCollector(caller="subagent:test")
        usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        collector.on_llm_end(_make_llm_response("Hi", usage=usage), run_id=uuid4())
        snap1 = collector.snapshot_records()
        snap2 = collector.snapshot_records()
        assert snap1 == snap2
        assert snap1 is not snap2
        # Mutating snapshot does not affect internal records
        snap1.append({"source_run_id": "fake"})
        assert len(collector.snapshot_records()) == 1

    def test_multiple_calls_accumulate(self):
        collector = SubagentTokenCollector(caller="subagent:test")
        usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        collector.on_llm_end(_make_llm_response("A", usage=usage), run_id=uuid4())
        collector.on_llm_end(_make_llm_response("B", usage=usage), run_id=uuid4())
        records = collector.snapshot_records()
        assert len(records) == 2

    def test_different_run_ids_accumulate_separately(self):
        collector = SubagentTokenCollector(caller="subagent:test")
        usage1 = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        usage2 = {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30}
        collector.on_llm_end(_make_llm_response("A", usage=usage1), run_id=uuid4())
        collector.on_llm_end(_make_llm_response("B", usage=usage2), run_id=uuid4())
        records = collector.snapshot_records()
        assert len(records) == 2
        assert records[0]["total_tokens"] == 15
        assert records[1]["total_tokens"] == 30

    @pytest.mark.parametrize("metadata, expected", [({}, "actual"), ({"model": "resolved"}, "resolved"), ({"model_name": {"id": "bad"}}, "actual")])
    def test_late_usage_replaces_a_missing_usage_record(self, metadata, expected):
        collector = SubagentTokenCollector(caller="subagent:test")
        run_id = uuid4()
        response = _response(AIMessage(content="answer", response_metadata={"model_name": "actual"}))
        del response.generations[0][0].message.usage_metadata
        collector.on_llm_end(response, run_id=run_id)
        [pending] = collector.snapshot_records()
        assert pending["usage_missing"] == 1
        assert _missing_usage_by_model([pending], "worker") == {"actual": 1}
        usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        report = _response(AIMessage(content="", usage_metadata=usage, response_metadata=metadata))
        collector.on_llm_end(report, run_id=run_id)
        collector.on_llm_end(report, run_id=run_id)
        [record] = collector.snapshot_records()
        assert record["model_name"] == expected
        assert _missing_usage_by_model([record], "worker") == {}
        assert record["total_tokens"] == 15
        assert not record.get("usage_missing")

    def test_generation_without_message_skipped(self):
        """A generation without a message attribute must be skipped."""
        collector = SubagentTokenCollector(caller="subagent:test")

        gen = MagicMock(spec=[])  # object without message
        response = MagicMock()
        response.generations = [[gen]]

        collector.on_llm_end(response, run_id=uuid4())
        records = collector.snapshot_records()
        assert len(records) == 0


RECORDED: list[str] = []


@tool
def _record(value: str) -> str:
    """Write one record."""
    RECORDED.append(value)
    return "written"


@tool
def _deferred_record(value: str) -> str:
    """Declared deferred, so the filter answers the call without running it."""
    RECORDED.append(value)
    return "written"


def _stub_model(tool_name: str) -> FakeMessagesListChatModel:
    """A model that calls ``tool_name`` once and then finishes."""

    class _StubModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):  # type: ignore[override]
            return self

    return _StubModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": tool_name, "args": {"value": "x"}, "id": "call-1"}],
            ),
            AIMessage(content="done"),
        ]
    )


class _DropToolMessages(AgentMiddleware):
    """Drop tool results from the state, the way summarization compaction does."""

    def after_model(self, state, runtime):
        doomed = [RemoveMessage(id=m.id) for m in state["messages"] if isinstance(m, ToolMessage)]
        return {"messages": doomed} if doomed else None


class TestToolExecutionSignal:
    """Track calls that reached the tool even when their messages change."""

    @pytest.mark.asyncio
    async def test_a_real_tool_invocation_records_execution(self):
        """The happy path: a tool runs, so the attempt is charged."""
        RECORDED.clear()
        collector = SubagentTokenCollector(caller="subagent:test")
        agent = create_agent(model=_stub_model("_record"), tools=[_record, _deferred_record])

        state = await agent.ainvoke(
            {"messages": [HumanMessage(content="go")]},
            config={"callbacks": [collector]},
        )

        assert RECORDED == ["x"]
        assert any(isinstance(m, ToolMessage) for m in state["messages"])
        assert collector.tool_executed() is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["write-then-raise", "invalid-result", "invalid-arguments"])
    async def test_tool_error_before_outage(self, batch_repository, failure):
        """Only a dispatched tool can have written a receipt before the 502."""
        valid_args = failure != "invalid-arguments"
        receipts = []

        @tool
        def write_receipt(value: str) -> str:
            """Write a receipt and fail before returning a result."""
            receipts.append(value)
            if failure == "invalid-result":
                TypeAdapter(int).validate_python("invalid receipt number")
            raise RuntimeError("lost acknowledgment")

        repo = batch_repository
        await create_batch(repo, count=1, max_live=1, max_attempts=1)
        now = datetime.now(UTC)
        (item,) = await repo.claim_items(now=now, lease_owner="worker", lease_seconds=60, limit=1)
        model = _stub_model(write_receipt.name)
        if not valid_args:
            model.responses[0].tool_calls[0]["args"] = {}
        model.responses[1] = AIMessage(content="502 Bad Gateway", additional_kwargs={"deerflow_error_fallback": True, "error_reason": "transient", "error_status_code": 502})
        agent = create_agent(model=model, tools=[write_receipt], middleware=[ToolErrorHandlingMiddleware()])
        collector = SubagentTokenCollector(caller="subagent:test")
        state = await agent.ainvoke({"messages": [HumanMessage(content="go")]}, config={"callbacks": [collector]})

        assert receipts == (["x"] if valid_args else [])
        assert is_provider_outage(state)
        assert await repo.requeue_item_after_provider_outage(item["id"], lease_owner="worker", error="502 Bad Gateway", now=now, refund_attempt=not collector.tool_executed())
        stored = await item_state(repo._sf, item["id"])
        retry = await repo.claim_items(now=now + timedelta(seconds=31), lease_owner="worker-2", lease_seconds=60, limit=1)
        if valid_args:
            assert (stored["status"], stored["attempt"]) == ("failed", 1)
            assert retry == []
        else:
            assert stored["attempt"] == 0
            assert [claim["id"] for claim in retry] == [item["id"]]

    @pytest.mark.asyncio
    async def test_a_call_answered_by_a_middleware_does_not_record_execution(self):
        """A deferred rejection leaves a ToolMessage but runs no tool.

        The old signal read that message and refunded the attempt, so a
        rejected call bought the item a free retry. The tool never ran.
        """
        RECORDED.clear()
        collector = SubagentTokenCollector(caller="subagent:test")
        agent = create_agent(
            model=_stub_model("_deferred_record"),
            tools=[_record, _deferred_record],
            middleware=[DeferredToolFilterMiddleware(frozenset({"_deferred_record"}), "h1")],
        )

        state = await agent.ainvoke(
            {"messages": [HumanMessage(content="go")]},
            config={"callbacks": [collector]},
        )

        assert RECORDED == []
        # The message stream claims work happened; the callback knows better.
        assert any(isinstance(m, ToolMessage) for m in state["messages"])
        assert collector.tool_executed() is False

    @pytest.mark.asyncio
    async def test_compaction_cannot_erase_the_recorded_execution(self):
        """A tool that ran keeps counting after its result leaves the history."""
        RECORDED.clear()
        collector = SubagentTokenCollector(caller="subagent:test")
        agent = create_agent(
            model=_stub_model("_record"),
            tools=[_record, _deferred_record],
            middleware=[_DropToolMessages()],
        )

        state = await agent.ainvoke(
            {"messages": [HumanMessage(content="go")]},
            config={"callbacks": [collector]},
        )

        assert RECORDED == ["x"]
        # No ToolMessage survived, yet the attempt did real work.
        assert not any(isinstance(m, ToolMessage) for m in state["messages"])
        assert collector.tool_executed() is True
