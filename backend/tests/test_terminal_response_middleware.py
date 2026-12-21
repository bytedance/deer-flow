from __future__ import annotations

from typing import Any

import pytest
from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from deerflow.agents.middlewares.clarification_middleware import ClarificationMiddleware
from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware
from deerflow.agents.middlewares.terminal_response_middleware import TerminalResponseMiddleware
from deerflow.runtime.runs.worker import _extract_llm_error_fallback_message
from deerflow.subagents.executor import _extract_llm_error_fallback


@tool
def lookup_status() -> str:
    """Return a deterministic tool result."""
    return "tool completed"


class _PostToolResponseModel(BaseChatModel):
    response: AIMessage
    call_count: int = 0

    @property
    def _llm_type(self) -> str:
        return "post-tool-response"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.call_count += 1
        if self.call_count == 1:
            message = AIMessage(
                content="",
                tool_calls=[{"id": "call-1", "name": "lookup_status", "args": {}}],
                response_metadata={"finish_reason": "tool_calls"},
            )
        else:
            message = self.response
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _agent(model: BaseChatModel):
    return create_agent(
        model=model,
        tools=[lookup_status],
        middleware=[TerminalResponseMiddleware()],
    )


def _runtime(run_id: str = "run-1"):
    return type("RuntimeStub", (), {"context": {"thread_id": "thread-1", "run_id": run_id}})()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lead", "invalid_names"),
    [
        pytest.param(True, ["write_file"], id="lead"),
        pytest.param(False, ["write_file"], id="subagent"),
        pytest.param(True, ["ask_clarification"], id="invalid-clarification"),
        pytest.param(True, ["ask_clarification", "write_file"], id="two-invalid-calls"),
    ],
)
async def test_invalid_only_response_reports_failure_without_repeating_the_tool(lead, invalid_names):
    response = AIMessage(
        content="",
        invalid_tool_calls=[{"id": f"call-{i}", "name": name, "args": "{", "error": "JSONDecodeError"} for i, name in enumerate(invalid_names, start=2)],
        response_metadata={"finish_reason": "tool_calls"},
    )
    model = _PostToolResponseModel(response=response)
    middleware = [DanglingToolCallMiddleware()]
    if lead:
        middleware.extend([TerminalResponseMiddleware(), ClarificationMiddleware()])
    agent = create_agent(model=model, tools=[lookup_status], middleware=middleware)
    result = await agent.ainvoke({"messages": [HumanMessage(content="Check and save the status")]}, context={"thread_id": "thread-1", "run_id": "run-1"})

    assert model.call_count == 2
    assert [m.tool_call_id for m in result["messages"] if isinstance(m, ToolMessage)] == ["call-1"]
    final = result["messages"][-1]
    assert final.content
    assert final.additional_kwargs["error_reason"] == "invalid_tool_call"
    assert final.invalid_tool_calls == response.invalid_tool_calls
    if lead:
        assert _extract_llm_error_fallback_message(result)
    else:
        assert _extract_llm_error_fallback(result)


def test_empty_post_tool_response_becomes_fallback_without_graph_retry():
    model = _PostToolResponseModel(response=AIMessage(content="", response_metadata={"finish_reason": "stop"}))

    result = _agent(model).invoke(
        {"messages": [HumanMessage(content="Check the status")]},
        context={"thread_id": "thread-1", "run_id": "run-1"},
    )

    assert model.call_count == 2
    final = result["messages"][-1]
    assert isinstance(final, AIMessage)
    assert "returned no final response" in str(final.content)
    assert final.additional_kwargs["deerflow_error_fallback"] is True
    assert _extract_llm_error_fallback_message(result) == "Model returned an empty terminal response"
    assert not any(isinstance(message, RemoveMessage) for message in result["messages"])


@pytest.mark.asyncio
async def test_async_empty_post_tool_response_becomes_fallback_without_graph_retry():
    model = _PostToolResponseModel(response=AIMessage(content="", response_metadata={"finish_reason": "stop"}))

    result = await _agent(model).ainvoke(
        {"messages": [HumanMessage(content="Check the status")]},
        context={"thread_id": "thread-async", "run_id": "run-async"},
    )

    assert model.call_count == 2
    assert result["messages"][-1].additional_kwargs["deerflow_error_fallback"] is True


def test_direct_fallback_replaces_same_message_without_remove_or_jump():
    middleware = TerminalResponseMiddleware()
    empty = AIMessage(id="empty-1", content="", response_metadata={"finish_reason": "stop"})
    state = {
        "messages": [
            HumanMessage(content="Check the status"),
            ToolMessage(content="tool completed", tool_call_id="call-1"),
            empty,
        ]
    }

    result = middleware.after_model(state, _runtime())

    assert result is not None
    assert "jump_to" not in result
    assert len(result["messages"]) == 1
    replacement = result["messages"][0]
    assert isinstance(replacement, AIMessage)
    assert replacement.id == "empty-1"
    assert replacement.additional_kwargs["deerflow_error_fallback"] is True
    assert not isinstance(replacement, RemoveMessage)


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(
            {
                "version": 1,
                "kind": "human_input_response",
                "source": "ask_clarification",
                "request_id": "req-1",
                "response_kind": "text",
                "value": "Use inches",
            },
            id="text",
        ),
        pytest.param(
            {
                "version": 1,
                "kind": "human_input_response",
                "source": "ask_clarification",
                "request_id": "req-1",
                "response_kind": "option",
                "option_id": "inches",
                "value": "Use inches",
            },
            id="option",
        ),
    ],
)
def test_hidden_human_input_response_starts_current_turn_for_fallback(response: dict[str, Any]):
    middleware = TerminalResponseMiddleware()
    empty = AIMessage(content="", response_metadata={"finish_reason": "stop"})
    state = {
        "messages": [
            HumanMessage(
                content="Use inches",
                additional_kwargs={"hide_from_ui": True, "human_input_response": response},
            ),
            AIMessage(
                content="",
                tool_calls=[{"id": "call-write", "name": "write_file", "args": {}}],
            ),
            ToolMessage(content="OK", tool_call_id="call-write"),
            empty,
        ]
    }

    result = middleware.after_model(state, _runtime())

    assert result is not None
    replacement = result["messages"][0]
    assert "returned no final response" in str(replacement.content)
    assert replacement.additional_kwargs["deerflow_error_fallback"] is True


def test_tool_result_before_latest_human_input_response_does_not_trigger_fallback():
    middleware = TerminalResponseMiddleware()
    response = {
        "version": 1,
        "kind": "human_input_response",
        "source": "ask_clarification",
        "request_id": "req-2",
        "response_kind": "text",
        "value": "Use inches",
    }
    state = {
        "messages": [
            HumanMessage(content="Check the status"),
            ToolMessage(content="tool completed", tool_call_id="call-1"),
            HumanMessage(
                content="Use inches",
                additional_kwargs={"hide_from_ui": True, "human_input_response": response},
            ),
            AIMessage(content="", response_metadata={"finish_reason": "stop"}),
        ]
    }

    assert middleware.after_model(state, _runtime()) is None


def test_hidden_message_without_human_input_response_does_not_move_turn_boundary():
    middleware = TerminalResponseMiddleware()
    state = {
        "messages": [
            HumanMessage(content="Check the status"),
            ToolMessage(content="tool completed", tool_call_id="call-1"),
            HumanMessage(
                content="injected context",
                additional_kwargs={"hide_from_ui": True},
            ),
            AIMessage(content="", response_metadata={"finish_reason": "stop"}),
        ]
    }

    result = middleware.after_model(state, _runtime())

    assert result is not None
    replacement = result["messages"][0]
    assert "returned no final response" in str(replacement.content)
    assert replacement.additional_kwargs["deerflow_error_fallback"] is True


def test_empty_response_without_tool_result_is_not_handled_by_terminal_guard():
    middleware = TerminalResponseMiddleware()
    message = AIMessage(content="", response_metadata={"finish_reason": "stop"})
    state = {"messages": [HumanMessage(content="Hello"), message]}

    assert middleware.after_model(state, _runtime()) is None


def test_unhandled_first_turn_filtered_response_becomes_terminal_fallback():
    middleware = TerminalResponseMiddleware()
    message = AIMessage(
        id="filtered-1",
        content=[{"type": "reasoning", "id": "rs-1", "summary": []}],
        response_metadata={"status": "incomplete", "incomplete_details": {"reason": "content_filter"}},
    )
    state = {"messages": [HumanMessage(content="Hello"), message]}

    result = middleware.after_model(state, _runtime())

    assert result is not None
    replacement = result["messages"][0]
    assert replacement.id == "filtered-1"
    assert replacement.additional_kwargs["deerflow_error_fallback"] is True
    assert replacement.additional_kwargs["error_reason"] == "content_filter"
    assert "content_filter" in replacement.text
    assert _extract_llm_error_fallback_message(result) == "Model response stopped with content_filter and no visible content"


def test_tool_call_is_not_treated_as_empty_terminal():
    middleware = TerminalResponseMiddleware()
    message = AIMessage(
        content="",
        tool_calls=[{"id": "call-2", "name": "lookup_status", "args": {}}],
        response_metadata={"finish_reason": "tool_calls"},
    )
    state: dict[str, list[Any]] = {
        "messages": [
            HumanMessage(content="Check the status"),
            ToolMessage(content="tool completed", tool_call_id="call-2"),
            message,
        ]
    }

    assert middleware.after_model(state, _runtime()) is None


@pytest.mark.parametrize(
    "message",
    [
        AIMessage(content="   ", response_metadata={"finish_reason": "stop"}),
        AIMessage(
            content="",
            additional_kwargs={"reasoning_content": "thinking"},
            response_metadata={"finish_reason": "stop"},
        ),
        AIMessage(content="", response_metadata={"finish_reason": "length"}),
    ],
)
def test_nonvisible_post_tool_response_becomes_terminal_fallback(message: AIMessage):
    middleware = TerminalResponseMiddleware()
    state: dict[str, list[Any]] = {
        "messages": [
            HumanMessage(content="Check the status"),
            ToolMessage(content="tool completed", tool_call_id="call-2"),
            message,
        ]
    }

    result = middleware.after_model(state, _runtime())

    assert result is not None
    replacement = result["messages"][0]
    assert "returned no final response" in str(replacement.content)
    assert replacement.additional_kwargs["deerflow_error_fallback"] is True
    if "reasoning_content" in message.additional_kwargs:
        assert replacement.additional_kwargs["reasoning_content"] == "thinking"


def test_thinking_blocks_are_preserved_when_terminal_fallback_is_appended():
    middleware = TerminalResponseMiddleware()
    thinking_block = {"type": "thinking", "thinking": "internal reasoning"}
    message = AIMessage(content=[thinking_block], response_metadata={"finish_reason": "stop"})
    state = {
        "messages": [
            HumanMessage(content="Check the status"),
            ToolMessage(content="tool completed", tool_call_id="call-2"),
            message,
        ]
    }

    result = middleware.after_model(state, _runtime())

    assert result is not None
    content = result["messages"][0].content
    assert content[0] == thinking_block
    assert content[-1]["type"] == "text"
    assert "returned no final response" in content[-1]["text"]


@pytest.mark.asyncio
async def test_subagent_unhandled_empty_non_stop_response_fails_instead_of_completing(monkeypatch, tmp_path):
    import importlib.util
    import sys
    from pathlib import Path

    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    from deerflow.config.app_config import AppConfig
    from deerflow.subagents.config import SubagentConfig

    path = Path(__file__).parents[1] / "packages/harness/deerflow/subagents/executor.py"
    spec = importlib.util.spec_from_file_location("_subagent_terminal_response_executor", path)
    assert spec is not None and spec.loader is not None
    executor_module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, executor_module)
    spec.loader.exec_module(executor_module)
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))

    calls = 0

    class ScriptedSubagentModel(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            nonlocal calls
            calls += 1
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    try:
        model = ScriptedSubagentModel(
            messages=iter(
                [
                    AIMessage(
                        content=[{"type": "reasoning", "id": "rs-subagent", "summary": []}],
                        response_metadata={"status": "incomplete", "incomplete_details": {"reason": "content_filter"}},
                    )
                ]
            )
        )
        monkeypatch.setattr(executor_module, "create_chat_model", lambda **kwargs: model)
        app_config = AppConfig.model_validate(
            {
                "models": [{"name": "offline", "use": "langchain_openai:ChatOpenAI", "model": "offline"}],
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "summarization": {"enabled": False},
                "safety_finish_reason": {
                    "detectors": [
                        {
                            "use": "deerflow.agents.middlewares.safety_termination_detectors:OpenAICompatibleContentFilterDetector",
                            "config": {"finish_reasons": ["content_filter", "sensitive", "risk_control"]},
                        },
                        {"use": "deerflow.agents.middlewares.safety_termination_detectors:AnthropicRefusalDetector"},
                        {"use": "deerflow.agents.middlewares.safety_termination_detectors:GeminiSafetyDetector"},
                    ]
                },
            }
        )
        executor = executor_module.SubagentExecutor(
            config=SubagentConfig(name="writer", description="Offline writer", skills=[]),
            tools=[],
            parent_model="offline",
            app_config=app_config,
            thread_id="subagent-terminal-thread",
            user_id="subagent-terminal-user",
        )

        result = await executor._aexecute("Solve the proof")

        assert calls == 1
        assert result.status == executor_module.SubagentStatus.FAILED
        assert result.provider_outage is False
        assert result.error is not None
        assert "content_filter" in result.error
        assert "returned no content" in result.error
    finally:
        executor_module._shutdown_isolated_subagent_loop()
