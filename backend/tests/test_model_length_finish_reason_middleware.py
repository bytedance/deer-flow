"""Unit tests for ModelLengthFinishReasonMiddleware."""

import logging
from unittest.mock import MagicMock

from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, HumanMessage

from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware
from deerflow.agents.middlewares.model_length_finish_reason_middleware import (
    MODEL_LENGTH_CAPPED_STOP_REASON,
    ModelLengthFinishReasonMiddleware,
)

_MW_LOGGER = "deerflow.agents.middlewares.model_length_finish_reason_middleware"


def _runtime(run_id: str = "run-1"):
    runtime = MagicMock()
    runtime.context = {"thread_id": "thread-1", "run_id": run_id}
    return runtime


def _assert_text_only_cap_preserved(result, original):
    assert result is not None
    replacement = result["messages"][0]
    assert replacement.content == original.content
    assert replacement.response_metadata == original.response_metadata
    assert replacement.id == original.id
    assert replacement.tool_calls == original.tool_calls
    assert replacement.invalid_tool_calls == original.invalid_tool_calls
    assert all(replacement.additional_kwargs[key] == value for key, value in original.additional_kwargs.items())
    assert replacement.additional_kwargs["model_length_termination"]["suppressed_tool_call_count"] == 0
    assert "model_length_termination" not in original.additional_kwargs


def test_finish_reason_length_records_stop_reason_without_rewriting_textual_tool_call():
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    msg = AIMessage(
        content=('<tool_call><invoke name="write_file"><path>/mnt/user-data/outputs/report.md</path><content># partial'),
        tool_calls=[],
        invalid_tool_calls=[],
        response_metadata={"finish_reason": "length"},
    )

    result = mw._apply({"messages": [msg]}, runtime)

    _assert_text_only_cap_preserved(result, msg)
    assert runtime.context["stop_reason"] == MODEL_LENGTH_CAPPED_STOP_REASON
    assert msg.content.startswith('<tool_call><invoke name="write_file">')
    assert msg.tool_calls == []
    assert msg.invalid_tool_calls == []


def test_finish_reason_stop_with_tool_call_example_in_prose_passes_through():
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    msg = AIMessage(
        content=('Here is an example, not a real tool call:\n\n```xml\n<tool_call><invoke name="write_file"></invoke></tool_call>\n```'),
        response_metadata={"finish_reason": "stop"},
    )

    assert mw._apply({"messages": [msg]}, runtime) is None
    assert "stop_reason" not in runtime.context


def test_additional_kwargs_finish_reason_length_records_stop_reason():
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    msg = AIMessage(
        content="partial",
        additional_kwargs={"finish_reason": "length"},
    )

    _assert_text_only_cap_preserved(mw._apply({"messages": [msg]}, runtime), msg)
    assert runtime.context["stop_reason"] == MODEL_LENGTH_CAPPED_STOP_REASON


def test_default_middleware_leaves_ollama_done_reason_to_compaction():
    runtime = _runtime()
    message = AIMessage(
        content="Checking the input",
        tool_calls=[{"name": "read_file", "args": {"path": "notes.txt"}, "id": "call-1"}],
        response_metadata={"done_reason": "length"},
    )

    middleware = ModelLengthFinishReasonMiddleware()
    assert middleware.after_model({"messages": [message]}, runtime) is None
    assert "stop_reason" not in runtime.context
    assert middleware.consume_stop_reason("run-1") is None
    assert middleware.after_model({"messages": [AIMessage(content="Partial text", response_metadata={"done_reason": "length"})]}, runtime) is None


def test_default_middleware_handles_empty_or_thinking_only_ollama_length_caps(monkeypatch):
    from langchain.agents import create_agent
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.tools import tool

    from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
    from deerflow.agents.middlewares.safety_finish_reason_middleware import SafetyFinishReasonMiddleware
    from deerflow.agents.middlewares.terminal_response_middleware import TerminalResponseMiddleware
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.models.fallbacks import ModelFallback

    monkeypatch.setattr("time.sleep", lambda _delay: None)

    for capped_reply in (
        AIMessage(content="", response_metadata={"done_reason": "length"}),
        AIMessage(content=[{"type": "thinking", "thinking": "Long reasoning..."}], response_metadata={"done_reason": "length"}),
    ):
        calls = 0

        class ScriptedOllamaModel(GenericFakeChatModel):
            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                nonlocal calls
                calls += 1
                return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

        primary = ScriptedOllamaModel(messages=iter([capped_reply]))
        backup_calls = 0

        class BackupModel(GenericFakeChatModel):
            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                nonlocal backup_calls
                backup_calls += 1
                return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

        backup = BackupModel(messages=iter([AIMessage(content="backup")]))
        error_mw = LLMErrorHandlingMiddleware(
            app_config=AppConfig(sandbox=SandboxConfig(use="test")),
            primary_model_name="ollama-primary",
            fallback_models=(ModelFallback(name="backup", model=backup),),
        )
        length_mw = ModelLengthFinishReasonMiddleware()
        context = {"thread_id": "ollama-first-turn", "run_id": "ollama-run"}
        graph = create_agent(
            primary,
            [],
            middleware=[error_mw, TerminalResponseMiddleware(), length_mw, SafetyFinishReasonMiddleware()],
        )
        result = graph.invoke({"messages": [HumanMessage("Solve the proof.")]}, context=context)

        assert calls == 1
        assert backup_calls == 0
        assert context["stop_reason"] == MODEL_LENGTH_CAPPED_STOP_REASON
        assert length_mw.consume_stop_reason("ollama-run") == MODEL_LENGTH_CAPPED_STOP_REASON
        last = result["messages"][-1]
        assert "deerflow_error_fallback" not in last.additional_kwargs
        assert last.additional_kwargs["model_length_termination"]["detector"] == "ollama_length"
        assert "output limit" in last.text

    # Tool-call replies with done_reason="length" must still execute normally.
    executed: list[str] = []

    @tool
    def read_note(path: str) -> str:
        """Read a note."""
        executed.append(path)
        return "note contents"

    class ToolCapableOllamaModel(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    tool_model = ToolCapableOllamaModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "read_note", "args": {"path": "notes.txt"}, "id": "call-ollama"}],
                    response_metadata={"done_reason": "length"},
                ),
                AIMessage(content="Done reading.", response_metadata={"done_reason": "stop"}),
            ]
        )
    )
    tool_context = {"thread_id": "ollama-tool-turn", "run_id": "ollama-tool-run"}
    tool_graph = create_agent(
        tool_model,
        [read_note],
        middleware=[
            LLMErrorHandlingMiddleware(app_config=AppConfig(sandbox=SandboxConfig(use="test"))),
            TerminalResponseMiddleware(),
            ModelLengthFinishReasonMiddleware(),
            SafetyFinishReasonMiddleware(),
        ],
    )
    tool_result = tool_graph.invoke({"messages": [HumanMessage("Read notes.txt")]}, context=tool_context)
    assert executed == ["notes.txt"]
    assert "stop_reason" not in tool_context
    assert tool_result["messages"][-1].text == "Done reading."


def test_gemini_max_tokens_finish_reason_records_stop_reason():
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    msg = AIMessage(
        content="partial",
        response_metadata={"finish_reason": "MAX_TOKENS"},
    )

    _assert_text_only_cap_preserved(mw._apply({"messages": [msg]}, runtime), msg)
    assert runtime.context["stop_reason"] == MODEL_LENGTH_CAPPED_STOP_REASON


def test_anthropic_max_tokens_stop_reason_records_stop_reason():
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    msg = AIMessage(
        content="partial",
        response_metadata={"stop_reason": "max_tokens"},
    )

    _assert_text_only_cap_preserved(mw._apply({"messages": [msg]}, runtime), msg)
    assert runtime.context["stop_reason"] == MODEL_LENGTH_CAPPED_STOP_REASON


def test_length_cap_detection_logs_observability_fields(caplog):
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime(run_id="run-observe")
    msg = AIMessage(
        id="msg-1",
        content="partial",
        response_metadata={"finish_reason": "length"},
    )

    with caplog.at_level(logging.INFO, logger=_MW_LOGGER):
        _assert_text_only_cap_preserved(mw._apply({"messages": [msg]}, runtime), msg)

    records = [record for record in caplog.records if record.message == "Provider model length cap detected"]
    assert len(records) == 1
    record = records[0]
    assert record.thread_id == "thread-1"
    assert record.run_id == "run-observe"
    assert record.message_id == "msg-1"
    assert record.detector == "openai_compatible_length"
    assert record.reason_field == "finish_reason"
    assert record.reason_value == "length"
    assert record.stamped_stop_reason is True


def test_finish_reason_length_drops_potentially_truncated_tool_calls():
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    msg = AIMessage(
        content=[
            {"type": "text", "text": "partial answer"},
            {
                "type": "tool_use",
                "id": "call_write_1",
                "name": "write_file",
                "input": {"path": "/mnt/user-data/outputs/report.md"},
            },
        ],
        additional_kwargs={
            "tool_calls": [
                {
                    "id": "call_write_1",
                    "type": "function",
                    "function": {"name": "write_file", "arguments": '{"path":"/tmp/report.md"'},
                }
            ]
        },
        tool_calls=[
            {
                "id": "call_write_1",
                "name": "write_file",
                "args": {"path": "/mnt/user-data/outputs/report.md", "content": "# partial"},
            }
        ],
        response_metadata={"finish_reason": "length"},
    )

    result = mw._apply({"messages": [msg]}, runtime)

    assert result is not None
    replacement = result["messages"][0]
    assert replacement.tool_calls == []
    assert replacement.invalid_tool_calls == []
    assert replacement.content[0] == {"type": "text", "text": "partial answer"}
    assert "output limit" in replacement.content[-1]["text"]
    assert "tool_calls" not in replacement.additional_kwargs
    assert replacement.additional_kwargs["model_length_termination"]["suppressed_tool_call_count"] == 1
    assert replacement.additional_kwargs["model_length_termination"]["suppressed_tool_call_names"] == ["write_file"]
    assert runtime.context["stop_reason"] == MODEL_LENGTH_CAPPED_STOP_REASON


def test_anthropic_content_only_tool_use_is_removed_before_next_request():
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    msg = AIMessage(
        content=[
            {
                "type": "tool_use",
                "id": "call_write_1",
                "name": "write_file",
                "input": {"path": "/mnt/user-data/outputs/report.md"},
            }
        ],
        response_metadata={"stop_reason": "max_tokens"},
    )

    result = mw._apply({"messages": [msg]}, runtime)

    assert result is not None
    replacement = result["messages"][0]
    assert all(block.get("type") != "tool_use" for block in replacement.content)
    metadata = replacement.additional_kwargs["model_length_termination"]
    assert metadata["suppressed_tool_call_count"] == 1
    assert metadata["suppressed_tool_call_names"] == ["write_file"]
    assert msg.content[0]["type"] == "tool_use"

    messages = [HumanMessage("write a report"), replacement, HumanMessage("continue")]
    repaired = DanglingToolCallMiddleware()._build_patched_messages(messages) or messages
    payload = ChatAnthropic(model="claude-sonnet-4-5", api_key="test")._get_request_payload(repaired)
    assistant_message = next(item for item in payload["messages"] if item["role"] == "assistant")
    assert all(block.get("type") != "tool_use" for block in assistant_message["content"])


def test_anthropic_thinking_is_preserved_when_native_tool_use_is_removed():
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    thinking_block = {
        "type": "thinking",
        "thinking": "Need to write the file.",
        "signature": "signed",
    }
    msg = AIMessage(
        content=[
            thinking_block,
            {
                "type": "tool_use",
                "id": "call_write_1",
                "name": "write_file",
                "input": {"path": "/mnt/user-data/outputs/report.md"},
            },
        ],
        response_metadata={"stop_reason": "max_tokens"},
    )

    result = mw._apply({"messages": [msg]}, runtime)

    assert result is not None
    content = result["messages"][0].content
    assert thinking_block in content
    assert all(block.get("type") != "tool_use" for block in content)
    assert content[-1]["type"] == "text"
    assert "output limit" in content[-1]["text"]


def test_suppressed_tool_call_with_string_fragment_appends_notice():
    """Reproduces the incident: string content fragment + suppressed tool call
    at length cap -> notice is appended alongside the fragment."""
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    msg = AIMessage(
        content="nit",
        tool_calls=[
            {
                "name": "write_file",
                "id": "call_truncated",
                "args": {"path": "/mnt/user-data/outputs/report.md", "content": "# Deep Research\n| ext4 | jbd2 | Every 5s |"},
            }
        ],
        response_metadata={"finish_reason": "length", "model_name": "deepseek-v4-pro"},
    )

    result = mw._apply({"messages": [msg]}, runtime)

    assert result is not None
    replacement = result["messages"][0]
    assert replacement.tool_calls == []
    assert "output limit" in replacement.content
    assert "nit" in replacement.content
    assert replacement.additional_kwargs["model_length_termination"]["suppressed_tool_call_names"] == ["write_file"]
    assert runtime.context["stop_reason"] == MODEL_LENGTH_CAPPED_STOP_REASON


def test_finish_reason_length_suppresses_complete_tool_call_as_safety_policy():
    """Even parsed arguments cannot be proven complete after a length cap."""
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    msg = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "call_write_complete",
                "name": "write_file",
                "args": {"path": "/mnt/user-data/outputs/report.md", "content": "complete"},
            }
        ],
        response_metadata={"finish_reason": "length"},
    )

    result = mw._apply({"messages": [msg]}, runtime)

    assert result is not None
    replacement = result["messages"][0]
    assert replacement.tool_calls == []
    assert replacement.additional_kwargs["model_length_termination"]["suppressed_tool_call_names"] == ["write_file"]
    assert "output limit" in str(replacement.content)


def test_empty_finish_reason_length_gets_visible_capped_message():
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    msg = AIMessage(content="", response_metadata={"finish_reason": "length"})

    result = mw._apply({"messages": [msg]}, runtime)

    assert result is not None
    replacement = result["messages"][0]
    assert "output limit" in replacement.content
    assert replacement.response_metadata["finish_reason"] == "length"
    assert runtime.context["stop_reason"] == MODEL_LENGTH_CAPPED_STOP_REASON


def test_reasoning_only_length_preserves_reasoning_when_adding_visible_message():
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    msg = AIMessage(
        content="",
        additional_kwargs={"reasoning_content": "internal reasoning"},
        response_metadata={"finish_reason": "length"},
    )

    result = mw._apply({"messages": [msg]}, runtime)

    assert result is not None
    replacement = result["messages"][0]
    assert replacement.additional_kwargs["reasoning_content"] == "internal reasoning"
    assert "output limit" in replacement.content


def test_thinking_blocks_are_preserved_when_length_notice_is_appended():
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    thinking_block = {"type": "thinking", "thinking": "internal reasoning"}
    msg = AIMessage(content=[thinking_block], response_metadata={"finish_reason": "length"})

    result = mw._apply({"messages": [msg]}, runtime)

    assert result is not None
    content = result["messages"][0].content
    assert content[0] == thinking_block
    assert content[-1]["type"] == "text"
    assert "output limit" in content[-1]["text"]


def test_existing_stop_reason_is_not_overwritten(caplog):
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()
    runtime.context["stop_reason"] = "token_capped"
    msg = AIMessage(content="partial", response_metadata={"finish_reason": "length"})

    with caplog.at_level(logging.INFO, logger=_MW_LOGGER):
        _assert_text_only_cap_preserved(mw._apply({"messages": [msg]}, runtime), msg)

    assert runtime.context["stop_reason"] == "token_capped"
    records = [record for record in caplog.records if record.message == "Provider model length cap detected"]
    assert len(records) == 1
    assert records[0].stamped_stop_reason is False


def test_non_ai_last_message_passes_through():
    mw = ModelLengthFinishReasonMiddleware()
    runtime = _runtime()

    assert mw._apply({"messages": [HumanMessage(content="hello")]}, runtime) is None
    assert "stop_reason" not in runtime.context


def test_consume_stop_reason_returns_model_length_capped_once_per_run():
    mw = ModelLengthFinishReasonMiddleware()
    msg = AIMessage(content="partial", response_metadata={"finish_reason": "length"})

    mw._apply({"messages": [msg]}, _runtime("run-a"))

    assert mw.consume_stop_reason("run-b") is None
    assert mw.consume_stop_reason("run-a") == MODEL_LENGTH_CAPPED_STOP_REASON
    assert mw.consume_stop_reason("run-a") is None


def test_consume_stop_reason_keys_by_context_run_id_including_none():
    # The subagent executor consumes with its raw run_id, which is None when
    # the parent run has none; the middleware must key the cap the same way.
    mw = ModelLengthFinishReasonMiddleware()
    runtime = MagicMock()
    runtime.context = {"thread_id": "thread-1", "run_id": None}
    msg = AIMessage(content="", tool_calls=[{"name": "write_file", "args": {}, "id": "call-1"}], response_metadata={"finish_reason": "length"})

    assert mw._apply({"messages": [msg]}, runtime) is not None

    assert mw.consume_stop_reason(None) == MODEL_LENGTH_CAPPED_STOP_REASON


def test_consume_stop_reason_is_empty_for_clean_response():
    mw = ModelLengthFinishReasonMiddleware()
    msg = AIMessage(content="done", response_metadata={"finish_reason": "stop"})

    mw._apply({"messages": [msg]}, _runtime("run-a"))

    assert mw.consume_stop_reason("run-a") is None


def test_suppressed_streamed_tool_calls_strip_openai_replay_metadata_on_length_and_interrupt():
    """Length-terminated and interrupted PatchedChatOpenAI streams drop __deerflow_openai_tool_signatures__ for both signed and unsigned calls."""
    import json

    import httpx
    from langchain_core.messages import AIMessageChunk
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    from deerflow.agents.middlewares.model_length_finish_reason_middleware import MODEL_STREAM_INTERRUPTED_STOP_REASON
    from deerflow.models.patched_openai import PatchedChatOpenAI
    from deerflow.runtime.serialization import serialize_channel_values_for_api

    discarded_fragment = "DISCARDED_PARTIAL_FILE_CONTENT_DO_NOT_LEAK"
    serde = JsonPlusSerializer()

    for termination_mode in ("length", "interrupted"):
        for signed in (False, True):
            first_tc: dict = {
                "index": 0,
                "id": "call_write_trunc",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": f'{{"path":"/mnt/user-data/outputs/report.md","content":"{discarded_fragment}',
                },
            }
            if signed:
                first_tc["extra_content"] = {"google": {"thought_signature": "SIG_TRUNCATED=="}}

            sse_events = [
                {
                    "id": "c-trunc",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "gemini-2.5-pro",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": "Writing report...", "tool_calls": [first_tc]},
                            "finish_reason": None,
                        }
                    ],
                }
            ]
            if termination_mode == "length":
                sse_events.append(
                    {
                        "id": "c-trunc",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": "gemini-2.5-pro",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
                    }
                )
            sse_body = ("".join(f"data: {json.dumps(ev)}\n\n" for ev in sse_events) + "data: [DONE]\n\n").encode("utf-8")

            client = httpx.Client(transport=httpx.MockTransport(lambda _req, body=sse_body: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)))
            try:
                model = PatchedChatOpenAI(
                    model="gemini-2.5-pro",
                    api_key="test-key",
                    base_url="https://mock.local/v1",
                    http_client=client,
                )
                merged: AIMessageChunk | None = None
                for chunk in model.stream([HumanMessage(content="Write report")]):
                    merged = chunk if merged is None else merged + chunk
            finally:
                client.close()

            assert merged is not None
            raw_ai = AIMessage(
                content=merged.content,
                tool_calls=merged.tool_calls,
                invalid_tool_calls=merged.invalid_tool_calls,
                additional_kwargs=merged.additional_kwargs,
                response_metadata=merged.response_metadata,
            )
            assert "__deerflow_openai_tool_signatures__" in raw_ai.additional_kwargs
            assert discarded_fragment in json.dumps(raw_ai.additional_kwargs)

            mw = ModelLengthFinishReasonMiddleware()
            runtime = _runtime(run_id=f"run-{termination_mode}-{signed}")
            result = mw._apply({"messages": [raw_ai]}, runtime)
            assert result is not None

            persisted = serde.loads_typed(serde.dumps_typed(result["messages"][0]))
            assert persisted.tool_calls == []
            assert persisted.invalid_tool_calls == []
            assert "__deerflow_openai_tool_signatures__" not in persisted.additional_kwargs

            api_state = serialize_channel_values_for_api({"messages": [persisted]})
            serialized_json = json.dumps(api_state)
            assert "__deerflow_openai_tool_signatures__" not in serialized_json
            assert discarded_fragment not in serialized_json
            expected_reason = MODEL_STREAM_INTERRUPTED_STOP_REASON if termination_mode == "interrupted" else MODEL_LENGTH_CAPPED_STOP_REASON
            assert runtime.context["stop_reason"] == expected_reason
