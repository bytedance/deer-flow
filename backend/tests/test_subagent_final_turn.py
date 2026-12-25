"""A subagent that runs out of turns still reports what it gathered.

These cases run the real executor with its full middleware chain; only the model
is scripted.
"""

import importlib.util
import re
import sys
from pathlib import Path

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from deerflow.agents.middlewares.tool_error_handling_middleware import build_subagent_runtime_middlewares
from deerflow.config.app_config import AppConfig
from deerflow.subagents.config import SubagentConfig
from deerflow.subagents.final_turn import FINAL_TURN_NOTICE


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
        if len(facts) >= self.items or (self.obeys_notice and self.was_told()[-1]):
            message = AIMessage(content=f"report: {' '.join(facts)}", usage_metadata=self.usage)
        else:
            item = len(facts) + 1
            message = AIMessage(content=self.narration, usage_metadata=self.usage, tool_calls=[{"name": "lookup", "args": {"item": item}, "id": f"call-{item}"}])
        return ChatResult(generations=[ChatGeneration(message=message)])

    def was_told(self) -> list[bool]:
        """For each request, whether it ended with the final-turn notice."""
        return [request[-1].content == FINAL_TURN_NOTICE for request in self.requests]


async def _run(executor_module, monkeypatch, model, *, max_turns, token_budget=None, input_budget=None):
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
        config=SubagentConfig(name="researcher", description="d", system_prompt="s", max_turns=max_turns),
        tools=[lookup],
        app_config=app_config,
        parent_model="offline",
        thread_id="thread",
        run_id="run",
        user_id="user",
    )
    return await executor._aexecute("Research every item")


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
