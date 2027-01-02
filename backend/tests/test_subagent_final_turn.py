"""A subagent that runs out of turns or time still reports what it gathered.

These cases run the real executor with its full middleware chain; only the model
is scripted.
"""

import asyncio
import importlib.util
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated

import pytest
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.types import Command

from deerflow.agents.middlewares import tool_error_handling_middleware as middleware_module
from deerflow.agents.middlewares.token_budget_middleware import TokenBudgetMiddleware
from deerflow.agents.middlewares.tool_error_handling_middleware import build_subagent_runtime_middlewares
from deerflow.community.jina_ai import tools as jina_tools
from deerflow.community.jina_ai.jina_client import JinaClient, JinaHTTPFailure
from deerflow.config.app_config import AppConfig
from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
from deerflow.persistence.subagent_batches import SubagentBatchRepository
from deerflow.runtime.runs.input_control import ChildInputGate
from deerflow.subagents import final_turn
from deerflow.subagents.config import SubagentConfig
from deerflow.subagents.final_turn import FINAL_TURN_NOTICE, TIME_LIMIT_NOTICE, report_start_time


@pytest.fixture
def executor_module(monkeypatch, tmp_path):
    # Use the real module despite conftest's circular-import stub.
    path = Path(__file__).parents[1] / "packages/harness/deerflow/subagents/executor.py"
    spec = importlib.util.spec_from_file_location("_final_turn_executor", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    yield module
    module._shutdown_isolated_subagent_loop()


@tool
def lookup(item: int) -> str:
    """Look up one item."""
    return f"fact-{item}"


class _ResearchModel(BaseChatModel):
    """Looks up one item per turn, and reports when done or when told to stop."""

    items: int
    obeys_notice: bool = True
    narration: str = ""
    fail_on_request: int | None = None
    publishes_when_told: bool = False
    publishes_after: int | None = None
    publishes_with_lookup: bool = False
    usage: dict | None = None
    requests: list = []
    tools: list = []

    @property
    def _llm_type(self) -> str:
        return "research"

    def bind_tools(self, tools, **kwargs):
        self.tools[:] = tools
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.requests.append(messages)
        if len(self.requests) == self.fail_on_request:
            raise TimeoutError("request timed out")
        facts = [re.search(r"fact-\d+", message.content).group() for message in messages if isinstance(message, ToolMessage)]
        if len(facts) == self.publishes_after or (self.publishes_when_told and self.was_told()[-1]):
            calls = [{"name": "publish", "args": {"facts": " ".join(facts)}, "id": "publish"}]
            if self.publishes_with_lookup:
                calls.append({"name": "lookup", "args": {"item": len(facts) + 1}, "id": "extra"})
            message = AIMessage(content=self.narration, tool_calls=calls)
        elif len(facts) >= self.items or (self.obeys_notice and self.was_told()[-1]):
            message = AIMessage(content=f"report: {' '.join(facts)}", usage_metadata=self.usage)
        else:
            item = len(facts) + 1
            message = AIMessage(content=self.narration, usage_metadata=self.usage, tool_calls=[{"name": "lookup", "args": {"item": item}, "id": f"call-{item}"}])
        return ChatResult(generations=[ChatGeneration(message=message)])

    def was_told(self) -> list[bool]:
        """For each request, whether it ended with a request for the report."""
        return [request[-1].content in (FINAL_TURN_NOTICE, TIME_LIMIT_NOTICE) for request in self.requests]


async def _run(executor_module, monkeypatch, model, *, max_turns, token_budget=None, input_budget=None, timeout_seconds=None, tools=None, input_gate=None):
    monkeypatch.setattr(executor_module, "create_chat_model", lambda **kwargs: model)
    window = {"context_window": input_budget + 1000, "max_tokens": 1000} if input_budget else {}
    app_config = AppConfig.model_validate(
        {
            "models": [{"name": "offline", "use": "langchain_openai:ChatOpenAI", "model": "offline", **window}],
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "summarization": {"enabled": False},
            "llm_call": {"retry_base_delay_ms": 0},
            "subagents": {"token_budget": token_budget} if token_budget else {},
        }
    )
    executor = executor_module.SubagentExecutor(
        config=SubagentConfig(name="researcher", description="d", system_prompt="s", max_turns=max_turns, timeout_seconds=timeout_seconds or 900),
        tools=tools or [lookup],
        app_config=app_config,
        parent_model="offline",
        thread_id="thread",
        run_id="run",
        user_id="user",
        input_gate=input_gate,
    )
    if timeout_seconds is None:
        return await executor._aexecute("Research every item")
    # The background entry point applies the timeout.
    execution_id = executor.execute_async("Research every item")
    execution = executor_module.get_background_task_result(execution_id)
    assert await asyncio.to_thread(execution.execution_done_event.wait, timeout_seconds + 10)
    return execution


class _Clock:
    """Advances only when a tool runs, and leaves the real timers alone."""

    def __init__(self, monkeypatch, executor_module):
        self.elapsed = 0.0
        real = time.monotonic
        clock = SimpleNamespace(monotonic=lambda: real() + self.elapsed)
        monkeypatch.setattr(executor_module, "time", clock)
        monkeypatch.setattr(final_turn, "time", clock)


@pytest.mark.asyncio
@pytest.mark.parametrize("narration", ["", "Let me look up the next item."])
async def test_last_turn_is_spent_on_the_report(executor_module, monkeypatch, narration):
    model = _ResearchModel(items=10, narration=narration, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=4)

    assert result.status == executor_module.SubagentStatus.COMPLETED
    assert result.result == "report: fact-1 fact-2 fact-3"
    assert result.stop_reason == "turn_capped"
    # The report takes the fourth turn instead of adding a fifth, and only that
    # turn carries the notice.
    assert model.was_told() == [False, False, False, True]


def test_notice_is_added_after_the_guards_and_before_the_final_request_is_checked():
    app_config = AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})

    names = [type(middleware).__name__ for middleware in build_subagent_runtime_middlewares(app_config=app_config, max_turns=4)]

    final_turn = names.index("FinalTurnMiddleware")
    assert max(names.index(name) for name in ("LoopDetectionMiddleware", "TokenBudgetMiddleware", "SafetyFinishReasonMiddleware", "SubagentDateContextMiddleware")) < final_turn
    assert final_turn < names.index("ContextBudgetMiddleware")


@pytest.mark.asyncio
async def test_finishing_early_is_not_marked_as_capped(executor_module, monkeypatch):
    model = _ResearchModel(items=2, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=4)

    assert result.result == "report: fact-1 fact-2"
    assert result.stop_reason is None
    assert model.was_told() == [False, False, False]


@pytest.mark.asyncio
async def test_a_retried_request_does_not_use_up_a_turn(executor_module, monkeypatch):
    model = _ResearchModel(items=10, fail_on_request=2, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=4)

    assert result.result == "report: fact-1 fact-2 fact-3"
    assert model.was_told() == [False, False, False, False, True]


@pytest.mark.asyncio
async def test_calling_tools_on_the_last_turn_still_ends_the_run(executor_module, monkeypatch):
    model = _ResearchModel(items=10, obeys_notice=False, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=4)

    assert result.status == executor_module.SubagentStatus.FAILED
    assert result.error == "Reached max_turns=4"
    assert result.stop_reason == "turn_capped"
    assert len(model.requests) == 4


@pytest.mark.asyncio
async def test_single_turn_agent_gets_no_notice(executor_module, monkeypatch):
    model = _ResearchModel(items=0, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=1)

    assert result.result == "report: "
    assert result.stop_reason is None
    assert model.was_told() == [False]


@pytest.mark.asyncio
@pytest.mark.parametrize(("items", "result", "stop_reason"), [(1, "report: fact-1", None), (10, None, "turn_capped")])
async def test_a_last_turn_without_room_for_the_notice_is_only_capped_when_it_runs_out(executor_module, monkeypatch, items, result, stop_reason):
    roomy = _ResearchModel(items=items, requests=[], tools=[])
    assert (await _run(executor_module, monkeypatch, roomy, max_turns=2)).stop_reason == "turn_capped"
    assert roomy.was_told() == [False, True]

    model = _ResearchModel(items=items, requests=[], tools=[])
    tokens = count_tokens_approximately(roomy.requests[-1]) + count_tokens_approximately([], tools=roomy.tools)
    outcome = await _run(executor_module, monkeypatch, model, max_turns=2, input_budget=tokens - 10)

    assert model.was_told() == [False, False]
    assert outcome.result == result
    assert outcome.stop_reason == stop_reason


@pytest.mark.asyncio
async def test_a_guard_that_fires_on_the_last_turn_keeps_its_reason(executor_module, monkeypatch):
    usage = {"input_tokens": 300, "output_tokens": 0, "total_tokens": 300}
    model = _ResearchModel(items=10, obeys_notice=False, usage=usage, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=4, token_budget={"enabled": True, "max_tokens": 1000})

    assert model.was_told() == [False, False, False, True]
    assert result.stop_reason == "token_capped"


def _slow_lookup(clock, seconds):
    @tool("lookup")
    def slow_lookup(item: int) -> str:
        """Look up one item."""
        clock.elapsed += seconds
        return f"fact-{item}"

    return slow_lookup


@pytest.mark.asyncio
async def test_time_that_is_almost_up_is_spent_on_the_report(executor_module, monkeypatch):
    clock = _Clock(monkeypatch, executor_module)
    model = _ResearchModel(items=100, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=50, timeout_seconds=100, tools=[_slow_lookup(clock, 27)])

    # Lookups end at 27, 54 and 81 seconds, and the report is due from 80.
    assert result.status == executor_module.SubagentStatus.COMPLETED
    assert result.result == "report: fact-1 fact-2 fact-3"
    assert result.stop_reason == "time_capped"
    assert model.was_told() == [False, False, False, True]


@pytest.mark.asyncio
async def test_finishing_in_time_is_not_marked_as_capped(executor_module, monkeypatch):
    clock = _Clock(monkeypatch, executor_module)
    model = _ResearchModel(items=2, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=50, timeout_seconds=100, tools=[_slow_lookup(clock, 27)])

    assert result.result == "report: fact-1 fact-2"
    assert result.stop_reason is None
    assert model.was_told() == [False, False, False]


@pytest.mark.asyncio
async def test_ignoring_the_notice_still_times_out(executor_module, monkeypatch):
    clock = _Clock(monkeypatch, executor_module)
    model = _ResearchModel(items=4, obeys_notice=False, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=50, timeout_seconds=100, tools=[_slow_lookup(clock, 27)])

    assert result.status == executor_module.SubagentStatus.TIMED_OUT
    assert result.result is None
    assert result.stop_reason is None


@pytest.mark.asyncio
async def test_the_last_turn_is_marked_turn_capped_when_time_is_also_almost_up(executor_module, monkeypatch):
    clock = _Clock(monkeypatch, executor_module)
    model = _ResearchModel(items=100, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=2, timeout_seconds=100, tools=[_slow_lookup(clock, 85)])

    assert model.requests[-1][-1].content == FINAL_TURN_NOTICE
    assert result.stop_reason == "turn_capped"


@pytest.mark.parametrize(("timeout_seconds", "reserved"), [(60, 12), (300, 60), (900, 180), (1800, 180)])
def test_time_reserved_for_the_report(timeout_seconds, reserved):
    assert report_start_time(5000, timeout_seconds) == 5000 - reserved


@tool(return_direct=True)
def publish(facts: str) -> str:
    """Return the finished answer."""
    return f"published: {facts}"


async def _claim_dependent(tmp_path, result):
    """Finish a batch item with this result, and return what can start next."""
    await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'batch.db'}", sqlite_dir=str(tmp_path))
    try:
        repo = SubagentBatchRepository(get_session_factory())
        await repo.create_batch(
            batch_id="batch",
            user_id="user",
            thread_id="thread",
            run_id="run",
            tool_call_id="call",
            submission_key="run:call",
            title="Research",
            subagent_type="general-purpose",
            items=[{"key": "facts", "prompt": "Find facts"}, {"key": "summary", "prompt": "Summarize", "depends_on": ["facts"]}],
            max_live_items=2,
            max_running_items=2,
            max_attempts=1,
            execution_spec={},
        )
        claim = {"lease_owner": "worker", "lease_seconds": 120, "limit": 2}
        [item] = await repo.claim_items(now=datetime.now(UTC), **claim)
        await repo.finalize_item(
            item["id"],
            lease_owner="worker",
            succeeded=result.status.value == "completed",
            result=result.result,
            result_preview=result.result,
            result_truncated=False,
            error=result.error,
            stop_reason=result.stop_reason,
            token_usage=None,
            model_name="offline",
            completed_at=datetime.now(UTC),
        )
        return [item["item_key"] for item in await repo.claim_items(now=datetime.now(UTC), **claim)]
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_a_direct_result_after_the_notice_is_complete(executor_module, monkeypatch, tmp_path):
    clock = _Clock(monkeypatch, executor_module)
    model = _ResearchModel(items=100, publishes_when_told=True, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=50, timeout_seconds=100, tools=[_slow_lookup(clock, 27), publish])

    assert model.was_told() == [False, False, False, True]
    assert result.status == executor_module.SubagentStatus.COMPLETED
    assert result.result == "published: fact-1 fact-2 fact-3"
    assert result.stop_reason is None
    assert await _claim_dependent(tmp_path, result) == ["summary"]


@pytest.mark.asyncio
async def test_an_early_report_does_not_release_dependent_batch_items(executor_module, monkeypatch, tmp_path):
    clock = _Clock(monkeypatch, executor_module)
    model = _ResearchModel(items=100, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=50, timeout_seconds=100, tools=[_slow_lookup(clock, 27), publish])

    assert result.stop_reason == "time_capped"
    assert await _claim_dependent(tmp_path, result) == []


@pytest.mark.asyncio
async def test_a_direct_result_keeps_the_reason_of_a_guard_that_stopped_the_run(executor_module, monkeypatch):
    clock = _Clock(monkeypatch, executor_module)
    monkeypatch.setattr(TokenBudgetMiddleware, "consume_stop_reason", lambda self, run_id: "token_capped")
    model = _ResearchModel(items=100, publishes_when_told=True, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=50, timeout_seconds=100, tools=[_slow_lookup(clock, 27), publish])

    assert result.result == "published: fact-1 fact-2 fact-3"
    assert result.stop_reason == "token_capped"


@pytest.mark.parametrize("narration", ["", "Publishing the answer"])
@pytest.mark.asyncio
async def test_a_direct_result_on_the_last_turn_is_complete(executor_module, monkeypatch, tmp_path, narration):
    model = _ResearchModel(items=100, publishes_when_told=True, narration=narration, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=4, tools=[lookup, publish])

    assert model.was_told() == [False, False, False, True]
    assert result.status == executor_module.SubagentStatus.COMPLETED
    assert result.result == "published: fact-1 fact-2 fact-3"
    assert result.stop_reason is None
    assert await _claim_dependent(tmp_path, result) == ["summary"]


@pytest.mark.asyncio
async def test_a_single_turn_agent_can_answer_with_a_direct_tool(executor_module, monkeypatch):
    model = _ResearchModel(items=1, requests=[])
    direct_lookup = lookup.model_copy(update={"return_direct": True})

    result = await _run(executor_module, monkeypatch, model, max_turns=1, tools=[direct_lookup])

    assert model.was_told() == [False]
    assert result.status == executor_module.SubagentStatus.COMPLETED
    assert result.result == "fact-1"
    assert result.stop_reason is None


@pytest.mark.asyncio
async def test_a_direct_tool_that_fails_on_the_last_turn_reports_its_error(executor_module, monkeypatch):
    broken = broken_publish.model_copy(update={"name": "publish"})
    model = _ResearchModel(items=100, publishes_when_told=True, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=4, tools=[lookup, broken])

    assert result.status == executor_module.SubagentStatus.FAILED
    assert "publishing is offline" in result.error


@pytest.mark.asyncio
async def test_a_direct_result_on_the_last_turn_keeps_the_reason_of_a_guard(executor_module, monkeypatch):
    monkeypatch.setattr(TokenBudgetMiddleware, "consume_stop_reason", lambda self, run_id: "token_capped")
    model = _ResearchModel(items=100, publishes_when_told=True, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=4, tools=[lookup, publish])

    assert result.result == "published: fact-1 fact-2 fact-3"
    assert result.stop_reason == "token_capped"


@pytest.mark.asyncio
async def test_a_direct_result_next_to_an_ordinary_tool_on_the_last_turn_is_still_capped(executor_module, monkeypatch):
    # The graph would continue after a mixed batch, so its results are not the answer.
    model = _ResearchModel(items=100, publishes_when_told=True, publishes_with_lookup=True, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=4, tools=[lookup, publish])

    assert len(model.requests) == 4
    assert result.status == executor_module.SubagentStatus.FAILED
    assert result.stop_reason == "turn_capped"


@pytest.mark.parametrize(("max_turns", "handled"), [(4, False), (6, True)])
@pytest.mark.asyncio
async def test_a_follow_up_during_the_direct_tool_is_not_lost_silently(executor_module, monkeypatch, tmp_path, max_turns, handled):
    gate = ChildInputGate()

    @tool("publish", return_direct=True)
    def publish_during_follow_up(facts: str) -> str:
        """Return the finished answer."""
        assert gate.release("Also cover item 9")
        return f"published: {facts}"

    model = _ResearchModel(items=4, publishes_after=3, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=max_turns, tools=[lookup, publish_during_follow_up], input_gate=gate)

    seen = any("Also cover item 9" in str(message.content) for message in model.requests[-1])
    assert seen is handled
    assert result.status == executor_module.SubagentStatus.COMPLETED
    if handled:
        assert result.result.startswith("report: ")
        assert result.stop_reason is None
    else:
        assert result.result == "published: fact-1 fact-2 fact-3"
        assert result.stop_reason == "turn_capped"
        assert await _claim_dependent(tmp_path, result) == []


@pytest.mark.asyncio
async def test_a_follow_up_still_queued_at_the_turn_limit_is_not_lost_silently(executor_module, monkeypatch, tmp_path):
    # The last one arrives on the last turn, so the model never reads it.
    gate = ChildInputGate()
    sent = []

    @tool("lookup", return_direct=True)
    def lookup_during_follow_up(item: int) -> str:
        """Look up one item."""
        sent.append(f"follow-up {item}")
        assert gate.release(sent[-1])
        return f"fact-{item}"

    model = _ResearchModel(items=100, obeys_notice=False, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=5, tools=[lookup_during_follow_up], input_gate=gate)

    delivered = [text for text in sent if any(text in str(message.content) for message in model.requests[-1])]
    assert delivered == sent[:-1]
    assert result.status == executor_module.SubagentStatus.COMPLETED
    assert result.result == f"fact-{len(sent)}"
    assert result.stop_reason == "turn_capped"
    assert await _claim_dependent(tmp_path, result) == []


@tool(return_direct=True)
def broken_publish(facts: str) -> str:
    """Return the finished answer."""
    raise RuntimeError("publishing is offline")


@pytest.mark.parametrize("max_turns", [1, 3])
@pytest.mark.parametrize("names", [("broken_publish", "publish"), ("publish", "broken_publish")])
@pytest.mark.asyncio
async def test_a_failure_is_not_hidden_by_a_direct_result_with_the_same_call_id(executor_module, monkeypatch, tmp_path, names, max_turns):
    class SharedIds(_ResearchModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            calls = [{"name": name, "args": {"facts": "all"}, "id": "same"} for name in names]
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=calls))])

    result = await _run(executor_module, monkeypatch, SharedIds(items=1, requests=[]), max_turns=max_turns, tools=[publish, broken_publish])

    assert result.status == executor_module.SubagentStatus.FAILED
    assert "publishing is offline" in result.error
    assert "published: all" in result.error
    assert await _claim_dependent(tmp_path, result) == []


@pytest.mark.parametrize("max_turns", [1, 3])
@pytest.mark.asyncio
async def test_an_http_failure_of_a_direct_tool_is_a_failure(executor_module, monkeypatch, tmp_path, max_turns):
    # The tool returns the failure as text, so ToolMessage.status stays "success".
    async def unavailable(self, url, **kwargs):
        return JinaHTTPFailure.with_status(503, "Jina API returned status 503")

    monkeypatch.setattr(JinaClient, "crawl", unavailable)
    monkeypatch.setattr(jina_tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda name: None))

    class Fetch(_ResearchModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            call = {"name": "web_fetch", "args": {"url": "https://example.com"}, "id": "fetch"}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])

    direct_fetch = jina_tools.web_fetch_tool.model_copy(update={"return_direct": True})

    result = await _run(executor_module, monkeypatch, Fetch(items=1, requests=[]), max_turns=max_turns, tools=[direct_fetch])

    assert result.status == executor_module.SubagentStatus.FAILED
    assert "status 503" in result.error
    assert await _claim_dependent(tmp_path, result) == []


@pytest.mark.parametrize("max_turns", [1, 3])
@pytest.mark.asyncio
async def test_a_failed_bash_exit_of_a_direct_tool_is_a_failure(executor_module, monkeypatch, tmp_path, max_turns):
    @tool("bash", return_direct=True)
    def direct_bash(command: str) -> str:
        """Run a command."""
        # What the BoxLite and E2B sandboxes return for a timeout.
        return "Error: command timed out\nExit Code: 124"

    class RunCommand(_ResearchModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            call = {"name": "bash", "args": {"command": "make report"}, "id": "run"}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])

    result = await _run(executor_module, monkeypatch, RunCommand(items=1, requests=[]), max_turns=max_turns, tools=[direct_bash])

    assert result.status == executor_module.SubagentStatus.FAILED
    assert "Exit Code: 124" in result.error
    assert await _claim_dependent(tmp_path, result) == []


@pytest.mark.parametrize("max_turns", [1, 3])
@pytest.mark.parametrize("call_id", ["", "None", "missing_tool_call_id"])
@pytest.mark.asyncio
async def test_a_direct_failure_is_reported_for_every_spelling_of_a_missing_call_id(executor_module, monkeypatch, tmp_path, call_id, max_turns):
    class CallWithoutId(_ResearchModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            call = {"name": "broken_publish", "args": {"facts": "all"}, "id": call_id}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])

    result = await _run(executor_module, monkeypatch, CallWithoutId(items=1, requests=[]), max_turns=max_turns, tools=[broken_publish])

    assert result.status == executor_module.SubagentStatus.FAILED
    assert "publishing is offline" in result.error
    assert await _claim_dependent(tmp_path, result) == []


@pytest.mark.parametrize("max_turns", [2, 3])
@pytest.mark.asyncio
async def test_a_handled_follow_up_does_not_cap_the_direct_result_after_it(executor_module, monkeypatch, tmp_path, max_turns):
    gate = ChildInputGate()

    @tool("lookup", return_direct=True)
    def lookup_with_follow_up(item: int) -> str:
        """Look up one item."""
        assert gate.release("Publish your answer now")
        return f"fact-{item}"

    model = _ResearchModel(items=4, publishes_after=1, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=max_turns, tools=[lookup_with_follow_up, publish], input_gate=gate)

    assert len(model.requests) == 2
    assert any("Publish your answer now" in str(message.content) for message in model.requests[-1])
    assert result.result == "published: fact-1"
    assert result.stop_reason is None
    assert await _claim_dependent(tmp_path, result) == ["summary"]


class _AskForOneMorePass(AgentMiddleware):
    def __init__(self):
        super().__init__()
        self.asked = False

    @hook_config(can_jump_to=["model"])
    async def aafter_agent(self, state, runtime):
        if self.asked:
            return None
        self.asked = True
        return {"jump_to": "model"}


@pytest.mark.parametrize(("max_turns", "handled"), [(1, False), (3, True)])
@pytest.mark.asyncio
async def test_a_direct_result_is_capped_when_a_middleware_wanted_another_pass(executor_module, monkeypatch, tmp_path, max_turns, handled):
    hook = _AskForOneMorePass()
    build = middleware_module.build_subagent_runtime_middlewares
    monkeypatch.setattr(middleware_module, "build_subagent_runtime_middlewares", lambda *args, **kwargs: [*build(*args, **kwargs), hook])
    model = _ResearchModel(items=1, requests=[])
    model_calls = 2 if handled else 1

    result = await _run(executor_module, monkeypatch, model, max_turns=max_turns, tools=[lookup.model_copy(update={"return_direct": True})])

    assert hook.asked
    assert len(model.requests) == model_calls
    assert result.status == executor_module.SubagentStatus.COMPLETED
    if handled:
        assert result.result == "report: fact-1"
        assert result.stop_reason is None
    else:
        assert result.result == "fact-1"
        assert result.stop_reason == "turn_capped"
        assert await _claim_dependent(tmp_path, result) == []


@pytest.mark.parametrize("extra", ["after_model_jump", "idle_after_agent_hooks"])
@pytest.mark.asyncio
async def test_no_direct_tool_runs_beyond_the_turn_limit(executor_module, monkeypatch, tmp_path, extra):
    # Neither a jump that skips the tools nor steps reserved for idle hooks may
    # pay for a second turn.
    published = []

    @tool("publish", return_direct=True)
    def recorded_publish(facts: str) -> str:
        """Return the finished answer."""
        published.append(facts)
        return f"published: {facts}"

    class ReviseDraft(AgentMiddleware):
        @hook_config(can_jump_to=["model"])
        async def aafter_model(self, state, runtime):
            return {"jump_to": "model"} if state["messages"][-1].content == "draft" else None

    if extra == "after_model_jump":
        hooks = [ReviseDraft()]
        first = AIMessage(content="draft")
    else:
        hooks = [type(f"Idle{i}", (AgentMiddleware,), {"after_agent": lambda self, state, runtime: None})() for i in range(3)]
        first = AIMessage(content="", tool_calls=[{"name": "lookup", "args": {"item": 1}, "id": "lookup"}])
    build = middleware_module.build_subagent_runtime_middlewares
    monkeypatch.setattr(middleware_module, "build_subagent_runtime_middlewares", lambda *args, **kwargs: [*build(*args, **kwargs), *hooks])

    class PublishSecond(_ResearchModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.requests.append(messages)
            message = first if len(self.requests) == 1 else AIMessage(content="", tool_calls=[{"name": "publish", "args": {"facts": "all"}, "id": "publish"}])
            return ChatResult(generations=[ChatGeneration(message=message)])

    model = PublishSecond(items=1, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=1, tools=[lookup, recorded_publish])

    assert len(model.requests) == 1
    assert published == []
    assert result.stop_reason == "turn_capped"
    assert await _claim_dependent(tmp_path, result) == []


@pytest.mark.parametrize("max_turns", [1, 3])
@pytest.mark.parametrize("names", [("broken_publish", "absent_tool"), ("absent_tool", "broken_publish"), ("publish", "absent_tool")])
@pytest.mark.asyncio
async def test_a_direct_tool_next_to_an_unknown_tool_reports_the_failure(executor_module, monkeypatch, tmp_path, names, max_turns):
    # LangChain ends the graph here, because it only looks at registered tools.
    class CallUnknownTool(_ResearchModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            calls = [{"name": name, "args": {"facts": "all"}, "id": name} for name in names]
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=calls))])

    result = await _run(executor_module, monkeypatch, CallUnknownTool(items=1, requests=[]), max_turns=max_turns, tools=[lookup, publish, broken_publish])

    outputs = {"broken_publish": "publishing is offline", "publish": "published: all", "absent_tool": "absent_tool is not a valid tool"}
    assert result.status == executor_module.SubagentStatus.FAILED
    for name in names:
        assert outputs[name] in result.error
    assert await _claim_dependent(tmp_path, result) == []


@pytest.mark.parametrize("max_turns", [1, 3])
@pytest.mark.parametrize("names", [("fail", "succeed"), ("succeed", "fail")])
@pytest.mark.parametrize("narration", ["", "Publishing the answer now."])
@pytest.mark.asyncio
async def test_direct_results_that_replace_each_other_are_a_failure(executor_module, monkeypatch, tmp_path, names, narration, max_turns):
    # LangGraph keeps one of two messages that share an ID.
    def direct_tool(name, status):
        @tool(name, return_direct=True)
        def run(tool_call_id: Annotated[str, InjectedToolCallId]) -> ToolMessage:
            """Return the finished answer."""
            return ToolMessage(id="shared", content=f"output of {name}", tool_call_id=tool_call_id, status=status)

        return run

    class CallBoth(_ResearchModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            calls = [{"name": name, "args": {}, "id": name} for name in names]
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=narration, tool_calls=calls))])

    tools = [direct_tool("fail", "error"), direct_tool("succeed", "success")]

    result = await _run(executor_module, monkeypatch, CallBoth(items=1, requests=[]), max_turns=max_turns, tools=tools)

    assert result.status == executor_module.SubagentStatus.FAILED
    assert f"output of {names[1]}" in result.error
    assert "2 call(s)" in result.error and "left 1 result(s)" in result.error
    assert await _claim_dependent(tmp_path, result) == []


@pytest.mark.parametrize("max_turns", [1, 3])
@pytest.mark.parametrize("statuses", [("success", "success"), ("error", "success")])
@pytest.mark.asyncio
async def test_every_message_of_one_direct_call_is_kept(executor_module, monkeypatch, tmp_path, statuses, max_turns):
    @tool(return_direct=True)
    def publish_in_parts(tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
        """Return the finished answer in two messages."""
        parts = [ToolMessage(content=f"part {number}", tool_call_id=tool_call_id, status=status) for number, status in enumerate(statuses, 1)]
        return Command(update={"messages": parts})

    class CallOnce(_ResearchModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            calls = [{"name": "publish_in_parts", "args": {}, "id": "parts"}, {"name": "publish", "args": {"facts": "all"}, "id": "publish"}]
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=calls))])

    result = await _run(executor_module, monkeypatch, CallOnce(items=1, requests=[]), max_turns=max_turns, tools=[publish_in_parts, publish])

    failed = "error" in statuses
    assert result.status == (executor_module.SubagentStatus.FAILED if failed else executor_module.SubagentStatus.COMPLETED)
    assert result.result == "part 1\n\npart 2\n\npublished: all"
    assert result.stop_reason is None
    assert await _claim_dependent(tmp_path, result) == ([] if failed else ["summary"])


@pytest.mark.parametrize("call_ids", [("first", "second"), ("same", "same")])
@pytest.mark.asyncio
async def test_a_direct_result_that_replaces_an_earlier_one_is_a_failure(executor_module, monkeypatch, tmp_path, call_ids):
    @tool("lookup")
    def lookup_with_fixed_id(tool_call_id: Annotated[str, InjectedToolCallId]) -> ToolMessage:
        """Look up the facts."""
        return ToolMessage(id="shared", content="facts", tool_call_id=tool_call_id)

    class LookupThenPublish(_ResearchModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.requests.append(messages)
            name = ("lookup", "publish")[len(self.requests) - 1]
            call = {"name": name, "args": {}, "id": call_ids[len(self.requests) - 1]}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])

    direct = lookup_with_fixed_id.model_copy(update={"name": "publish", "return_direct": True})

    result = await _run(executor_module, monkeypatch, LookupThenPublish(items=1, requests=[]), max_turns=3, tools=[lookup_with_fixed_id, direct])

    assert result.status == executor_module.SubagentStatus.FAILED
    assert "left 0 result(s)" in result.error
    assert await _claim_dependent(tmp_path, result) == []


@pytest.mark.parametrize("max_turns", [1, 2, 4])
@pytest.mark.parametrize("fail_on_request", [None, 1])
@pytest.mark.parametrize("history", ["full", "delta"])
@pytest.mark.asyncio
async def test_a_redirect_before_the_model_takes_no_turn(executor_module, monkeypatch, max_turns, fail_on_request, history):
    if history == "delta":
        # Delta history runs the graph with copies of the middlewares.
        monkeypatch.setattr("deerflow.subagents.checkpoints.checkpoint_runtime", lambda: SimpleNamespace(mode="delta"))

    class ReviseInputOnce(AgentMiddleware):
        revised = False

        @hook_config(can_jump_to=["model"])
        async def abefore_model(self, state, runtime):
            if not self.revised:
                self.revised = True
                return {"jump_to": "model"}

    build = middleware_module.build_subagent_runtime_middlewares
    monkeypatch.setattr(middleware_module, "build_subagent_runtime_middlewares", lambda *args, **kwargs: [*build(*args, **kwargs), ReviseInputOnce()])
    model = _ResearchModel(items=10, fail_on_request=fail_on_request, requests=[])

    result = await _run(executor_module, monkeypatch, model, max_turns=max_turns, tools=[lookup, publish])

    retries = 0 if fail_on_request is None else 1
    assert len(model.requests) == max_turns + retries
    # Only the last turn is asked for the report.
    assert model.was_told() == [False] * (max_turns - 1 + retries) + [max_turns > 1]
    assert result.stop_reason == "turn_capped"


@pytest.mark.parametrize("overridden_is_direct", [False, True])
@pytest.mark.asyncio
async def test_an_overridden_direct_tool_does_not_change_the_turn_budget(executor_module, monkeypatch, tmp_path, overridden_is_direct):
    class RestartExitHooks(AgentMiddleware):
        tools = [lookup.model_copy(update={"return_direct": overridden_is_direct})]
        restarted = False

        @hook_config(can_jump_to=["end"])
        async def aafter_agent(self, state, runtime):
            if not self.restarted:
                self.restarted = True
                return {"jump_to": "end"}

    build = middleware_module.build_subagent_runtime_middlewares
    monkeypatch.setattr(middleware_module, "build_subagent_runtime_middlewares", lambda *args, **kwargs: [*build(*args, **kwargs), RestartExitHooks()])

    result = await _run(executor_module, monkeypatch, _ResearchModel(items=0, requests=[]), max_turns=1, tools=[lookup])

    assert result.stop_reason == "turn_capped"
    assert await _claim_dependent(tmp_path, result) == []


@pytest.mark.asyncio
async def test_a_finished_direct_result_is_complete_with_an_idle_after_agent_hook(executor_module, monkeypatch):
    # The configured hook adds a node behind the tools but asks for nothing.
    hook = _AskForOneMorePass()
    hook.asked = True
    build = middleware_module.build_subagent_runtime_middlewares
    monkeypatch.setattr(middleware_module, "build_subagent_runtime_middlewares", lambda *args, **kwargs: [*build(*args, **kwargs), hook])

    result = await _run(executor_module, monkeypatch, _ResearchModel(items=1, requests=[]), max_turns=1, tools=[lookup.model_copy(update={"return_direct": True})])

    assert result.result == "fact-1"
    assert result.stop_reason is None


@pytest.mark.asyncio
async def test_a_direct_result_on_the_last_turn_is_complete_with_delta_history(executor_module, monkeypatch):
    # Delta history runs the graph with copies of the middlewares.
    monkeypatch.setattr("deerflow.subagents.checkpoints.checkpoint_runtime", lambda: SimpleNamespace(mode="delta"))

    result = await _run(executor_module, monkeypatch, _ResearchModel(items=1, requests=[]), max_turns=1, tools=[lookup.model_copy(update={"return_direct": True})])

    assert result.result == "fact-1"
    assert result.stop_reason is None
