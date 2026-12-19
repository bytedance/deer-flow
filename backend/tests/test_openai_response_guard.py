from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock

import httpx
import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from deerflow.agents.middlewares.model_length_finish_reason_middleware import ModelLengthFinishReasonMiddleware
from deerflow.config.app_config import AppConfig
from deerflow.config.model_config import ModelConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.models.factory import create_chat_model
from deerflow.models.openai_response import GuardedChatOpenAI
from deerflow.models.patched_deepseek import PatchedChatDeepSeek
from deerflow.models.response_errors import STREAM_TRUNCATED_METADATA_KEY, EmptyModelResponseError
from deerflow.subagents.status_contract import make_subagent_additional_kwargs


def test_http_200_with_empty_choices_raises_retryable_response_error():
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200,
            json={
                "id": "chatcmpl-empty",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [],
            },
        )
    )
    http_client = httpx.Client(transport=transport, trust_env=False)
    http_async_client = httpx.AsyncClient(transport=transport, trust_env=False)
    model = GuardedChatOpenAI(
        model="test-model",
        api_key="sk-test",
        base_url="https://provider.invalid/v1",
        max_retries=0,
        http_client=http_client,
        http_async_client=http_async_client,
    )

    try:
        with pytest.raises(EmptyModelResponseError, match="empty choices"):
            model.invoke("hello")
    finally:
        http_client.close()
        asyncio.run(http_async_client.aclose())


# A streamed tool call that ends with no finish reason must not run (bytedance/deer-flow#8900).
_ARGS = json.dumps({"path": "/mnt/user-data/workspace/billing.py", "content": 'RATES = {"basic": 12, "pro": 36}\n\ndef invoice(plan):\n    return RATES[plan]\n'})
# Cut right after the first "}" inside the new content, as in the issue.
_CUT_ARGS = _ARGS[: _ARGS.index("}") + 1]

_WRITE_FILE = {
    "type": "function",
    "function": {
        "name": "write_file",
        "description": "Write a file.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]},
    },
}


def _chunk(delta: dict, finish_reason: str | None = None) -> str:
    body = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "test-model", "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}
    return f"data: {json.dumps(body)}\n\n"


def _tool_stream(shape: str) -> bytes:
    args = _ARGS if shape == "full" else _CUT_ARGS
    events = [_chunk({"role": "assistant", "content": None, "tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "write_file", "arguments": ""}}]})]
    events += [_chunk({"tool_calls": [{"index": 0, "function": {"arguments": args[i : i + 40]}}]}) for i in range(0, len(args), 40)]
    if shape == "full":
        events += [_chunk({}, "tool_calls"), "data: [DONE]\n\n"]
    elif shape == "cut_length":
        events += [_chunk({}, "length"), "data: [DONE]\n\n"]
    # cut_nofinish: the body just ends, with no finish_reason chunk and no [DONE].
    return "".join(events).encode()


def _text_stream_no_finish() -> bytes:
    return (_chunk({"role": "assistant", "content": "Hello"}) + _chunk({"content": " there"})).encode()


def _model(body: bytes, model_class: type = GuardedChatOpenAI) -> tuple[GuardedChatOpenAI | PatchedChatDeepSeek, httpx.Client, httpx.AsyncClient]:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body))
    http_client = httpx.Client(transport=transport, trust_env=False)
    http_async_client = httpx.AsyncClient(transport=transport, trust_env=False)
    # ChatDeepSeek reads its endpoint from ``api_base``; ChatOpenAI from ``base_url``.
    endpoint_key = "api_base" if model_class is PatchedChatDeepSeek else "base_url"
    model = model_class(
        model="test-model",
        api_key="sk-test",
        max_retries=0,
        streaming=True,
        http_client=http_client,
        http_async_client=http_async_client,
        **{endpoint_key: "https://provider.invalid/v1"},
    )
    return model, http_client, http_async_client


# PatchedChatDeepSeek is the OpenAI-compatible adapter of the DeepSeek, Doubao,
# Kimi and GLM presets; it subclasses BaseChatOpenAI, not ChatOpenAI.
_STREAMING_ADAPTERS = pytest.mark.parametrize("model_class", [GuardedChatOpenAI, PatchedChatDeepSeek], ids=["openai", "deepseek"])


def _invoke(body: bytes, *, use_async: bool = False, tools: bool = True, model_class: type = GuardedChatOpenAI):
    model, http_client, http_async_client = _model(body, model_class)
    runnable = model.bind_tools([_WRITE_FILE]) if tools else model
    try:
        if use_async:
            return asyncio.run(runnable.ainvoke("Raise the prices in billing.py"))
        return runnable.invoke("Raise the prices in billing.py")
    finally:
        http_client.close()
        asyncio.run(http_async_client.aclose())


def _after_model(message):
    runtime = MagicMock()
    runtime.context = {"thread_id": "thread-1", "run_id": "run-1"}
    return ModelLengthFinishReasonMiddleware()._apply({"messages": [message]}, runtime)


@_STREAMING_ADAPTERS
@pytest.mark.parametrize("use_async", [False, True])
def test_cut_tool_call_stream_without_finish_reason_is_not_executed(use_async, model_class):
    message = _invoke(_tool_stream("cut_nofinish"), use_async=use_async, model_class=model_class)

    # LangChain completes the partial JSON, so the call looks whole on its own.
    assert message.tool_calls and message.tool_calls[0]["name"] == "write_file"
    assert message.response_metadata.get(STREAM_TRUNCATED_METADATA_KEY) is True

    result = _after_model(message)

    assert result is not None
    replacement = result["messages"][0]
    assert replacement.tool_calls == []
    assert replacement.additional_kwargs["model_length_termination"]["suppressed_tool_call_names"] == ["write_file"]
    assert replacement.additional_kwargs["model_length_termination"]["detector"] == "stream_truncated_tool_call"


@_STREAMING_ADAPTERS
def test_complete_tool_call_stream_still_runs(model_class):
    message = _invoke(_tool_stream("full"), model_class=model_class)

    assert message.response_metadata.get("finish_reason") == "tool_calls"
    assert STREAM_TRUNCATED_METADATA_KEY not in message.response_metadata
    assert json.loads(_ARGS) == message.tool_calls[0]["args"]
    assert _after_model(message) is None


@_STREAMING_ADAPTERS
def test_cut_tool_call_stream_with_length_is_handled_as_before(model_class):
    message = _invoke(_tool_stream("cut_length"), model_class=model_class)

    assert STREAM_TRUNCATED_METADATA_KEY not in message.response_metadata
    result = _after_model(message)
    assert result is not None
    assert result["messages"][0].tool_calls == []
    assert result["messages"][0].additional_kwargs["model_length_termination"]["detector"] == "openai_compatible_length"


@_STREAMING_ADAPTERS
def test_text_stream_without_finish_reason_is_not_marked(model_class):
    message = _invoke(_text_stream_no_finish(), tools=False, model_class=model_class)

    assert message.content == "Hello there"
    assert STREAM_TRUNCATED_METADATA_KEY not in message.response_metadata
    assert _after_model(message) is None


# The Responses API ends a reply with response.completed, not finish_reason.
def _responses_stream(*, cut: bool, response_id: str = "resp_1") -> bytes:
    args = _CUT_ARGS if cut else _ARGS
    item = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "write_file", "arguments": args, "status": "completed"}
    response = {
        "id": response_id,
        "object": "response",
        "created_at": 1,
        "model": "test-model",
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "output": [item],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": {"input_tokens": 1, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 1, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 2},
    }
    events = [
        {"type": "response.created", "response": {**response, "status": "in_progress", "output": [], "usage": None}},
        {"type": "response.output_item.added", "output_index": 0, "item": {**item, "arguments": "", "status": "in_progress"}},
    ]
    events += [{"type": "response.function_call_arguments.delta", "output_index": 0, "item_id": "fc_1", "delta": args[i : i + 40]} for i in range(0, len(args), 40)]
    if not cut:
        events += [{"type": "response.output_item.done", "output_index": 0, "item": item}, {"type": "response.completed", "response": response}]
    for sequence_number, event in enumerate(events):
        event["sequence_number"] = sequence_number
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


@pytest.mark.parametrize("use", ["langchain_openai:ChatOpenAI", "langchain_openai.chat_models:ChatOpenAI", "langchain_openai.chat_models.base:ChatOpenAI"])
@pytest.mark.parametrize("responses", [False, True], ids=["chat", "responses"])
@pytest.mark.parametrize("direct", [False, True], ids=["bound-tool", "request-dict"])
@pytest.mark.asyncio
async def test_str_replace_omits_only_root_oneof_on_openai_wire(use, responses, direct):
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from deerflow.sandbox.tools import str_replace_tool

    tool = convert_to_openai_tool(str_replace_tool)
    original = json.loads(json.dumps(tool))
    expected = original["function"]["parameters"]
    assert "oneOf" in expected
    other = {"type": "function", "function": {**original["function"], "name": "custom_edit"}}

    def handle(request: httpx.Request) -> httpx.Response:
        first, second = json.loads(request.content)["tools"]
        edit, custom = (first, second) if responses else (first["function"], second["function"])
        if "oneOf" in edit["parameters"]:
            return httpx.Response(400, json={"error": {"message": "Invalid schema for function 'str_replace'", "code": "invalid_function_parameters"}})
        assert edit["name"] == "str_replace"
        assert edit["parameters"] == {k: v for k, v in expected.items() if k != "oneOf"}
        assert custom["parameters"] == expected
        body = _responses_stream(cut=False) if responses else _tool_stream("full")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    transport = httpx.MockTransport(handle)
    with httpx.Client(transport=transport, trust_env=False) as sync_client:
        async with httpx.AsyncClient(transport=transport, trust_env=False) as async_client:
            model = create_chat_model(
                app_config=AppConfig(
                    models=[ModelConfig(name="test-model", model="test-model", use=use)],
                    sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
                ),
                attach_tracing=False,
                api_key="sk-test",
                base_url="https://provider.invalid/v1",
                max_retries=0,
                streaming=True,
                use_responses_api=responses,
                http_client=sync_client,
                http_async_client=async_client,
            )
            if direct:
                await model.ainvoke("Hello", tools=[tool, other])
            else:
                model.bind_tools([str_replace_tool, other]).invoke("Hello")
    assert tool == original
    assert convert_to_openai_tool(str_replace_tool) == original


def _invoke_responses(body: bytes, *, use_async: bool = False):
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body))
    http_client = httpx.Client(transport=transport, trust_env=False)
    http_async_client = httpx.AsyncClient(transport=transport, trust_env=False)
    model = GuardedChatOpenAI(
        model="test-model",
        api_key="sk-test",
        base_url="https://provider.invalid/v1",
        max_retries=0,
        streaming=True,
        use_responses_api=True,
        http_client=http_client,
        http_async_client=http_async_client,
    ).bind_tools([_WRITE_FILE])
    try:
        if use_async:
            return asyncio.run(model.ainvoke("Raise the prices in billing.py"))
        return model.invoke("Raise the prices in billing.py")
    finally:
        http_client.close()
        asyncio.run(http_async_client.aclose())


@pytest.mark.parametrize("use_async", [False, True])
def test_completed_responses_tool_call_stream_still_runs(use_async):
    message = _invoke_responses(_responses_stream(cut=False), use_async=use_async)

    assert message.response_metadata.get("status") == "completed"
    assert STREAM_TRUNCATED_METADATA_KEY not in message.response_metadata
    assert json.loads(_ARGS) == message.tool_calls[0]["args"]
    assert _after_model(message) is None


@pytest.mark.parametrize("use_async", [False, True])
def test_responses_tool_call_stream_cut_before_completion_is_not_executed(use_async):
    message = _invoke_responses(_responses_stream(cut=True), use_async=use_async)

    assert message.response_metadata.get(STREAM_TRUNCATED_METADATA_KEY) is True
    result = _after_model(message)
    assert result is not None
    assert result["messages"][0].tool_calls == []


def _chained_requests(*turns: bytes) -> list[dict]:
    """Run one turn per body with chaining on, through the length guard; return the outgoing request bodies."""
    requests: list[dict] = []
    bodies = [*turns, _responses_stream(cut=False)]

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=bodies[len(requests) - 1])

    with httpx.Client(transport=httpx.MockTransport(handle), trust_env=False) as http_client:
        model = GuardedChatOpenAI(
            model="test-model",
            api_key="sk-test",
            base_url="https://provider.invalid/v1",
            max_retries=0,
            streaming=True,
            use_responses_api=True,
            use_previous_response_id=True,
            http_client=http_client,
        ).bind_tools([_WRITE_FILE])
        history: list = []
        for number in range(len(bodies)):
            history.append(HumanMessage(content=f"turn {number + 1}"))
            reply = model.invoke(history)
            replaced = _after_model(reply)
            reply = replaced["messages"][0] if replaced else reply
            history.append(reply)
            history += [ToolMessage(content="ok", tool_call_id=call["id"]) for call in reply.tool_calls]
    return requests


def test_interrupted_responses_stream_is_not_chained_to():
    second = _chained_requests(_responses_stream(cut=True))[1]

    assert "previous_response_id" not in second
    # With no usable response id the whole sanitized history is replayed.
    assert "turn 1" in json.dumps(second["input"])
    assert not [item for item in second["input"] if item.get("type") == "function_call"]


def test_interrupted_responses_stream_chains_to_the_last_completed_response():
    third = _chained_requests(_responses_stream(cut=False), _responses_stream(cut=True, response_id="resp_2"))[2]

    assert third["previous_response_id"] == "resp_1"
    assert "turn 2" in json.dumps(third["input"])
    assert not [item for item in third["input"] if item.get("type") == "function_call"]


def test_interrupted_stream_is_reported_as_interrupted_not_as_length_cap():
    middleware = ModelLengthFinishReasonMiddleware()
    runtime = MagicMock()
    runtime.context = {"thread_id": "thread-1", "run_id": "run-1"}

    replacement = middleware._apply({"messages": [_invoke(_tool_stream("cut_nofinish"))]}, runtime)["messages"][0]

    assert "interrupted" in replacement.content
    assert "output limit" not in replacement.content
    assert runtime.context["stop_reason"] == "model_stream_interrupted"
    assert middleware.consume_stop_reason("run-1") == "model_stream_interrupted"
    assert make_subagent_additional_kwargs("completed", result="partial", stop_reason="model_stream_interrupted")["subagent_stop_reason"] == "model_stream_interrupted"


def _responses_tool_message(*calls: tuple[str, str], response_id: str = "resp_chain_1", extra_metadata: dict | None = None):
    from langchain_core.messages import AIMessage

    tool_calls = [{"id": call_id, "name": name, "args": {"arg": "value"}, "type": "tool_call"} for call_id, name in calls]
    content = [{"type": "function_call", "id": f"fc_{idx}", "call_id": call_id, "name": name, "arguments": '{"arg":"value"}'} for idx, (call_id, name) in enumerate(calls, start=1)]
    metadata = {"id": response_id, "status": "completed", "model_name": "gpt-4.1"}
    if extra_metadata:
        metadata.update(extra_metadata)
    return AIMessage(content=content, tool_calls=tool_calls, response_metadata=metadata)


def _responses_request_payload(history: list) -> dict:
    from langchain_openai import ChatOpenAI

    model = ChatOpenAI(
        model="gpt-4.1",
        api_key="sk-test",
        use_responses_api=True,
        use_previous_response_id=True,
    )
    return model._get_request_payload(history)


def test_clone_ai_message_strips_resp_id_when_mutated_but_preserves_otherwise():
    from langchain_core.messages import AIMessage

    from deerflow.agents.middlewares.tool_call_metadata import clone_ai_message_with_tool_calls

    original = _responses_tool_message(("call_1", "bash"), ("call_2", "bash"), extra_metadata={"incomplete_details": {"reason": "max_output_tokens"}})
    truncated = clone_ai_message_with_tool_calls(original, original.tool_calls[:1])
    assert "id" not in truncated.response_metadata
    assert truncated.response_metadata == {"status": "completed", "model_name": "gpt-4.1", "incomplete_details": {"reason": "max_output_tokens"}}
    assert [tc["id"] for tc in truncated.tool_calls] == ["call_1"]
    assert [block["call_id"] for block in truncated.content] == ["call_1"]

    noop = clone_ai_message_with_tool_calls(original, list(original.tool_calls))
    assert noop.response_metadata["id"] == "resp_chain_1"

    non_resp = AIMessage(content="", tool_calls=original.tool_calls, response_metadata={"id": "msg_123", "status": "completed"})
    non_resp_cloned = clone_ai_message_with_tool_calls(non_resp, [])
    assert non_resp_cloned.response_metadata["id"] == "msg_123"


def test_tool_call_truncating_middlewares_clear_responses_chain_id_for_replay():
    from langchain_core.messages import AIMessage

    from deerflow.agents.middlewares.clarification_middleware import ClarificationMiddleware
    from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware
    from deerflow.agents.middlewares.run_input_middleware import RunInputReplanMiddleware
    from deerflow.agents.middlewares.subagent_limit_middleware import SubagentLimitMiddleware

    runtime = MagicMock()
    runtime.context = {"thread_id": "thread-1", "run_id": "run-1"}

    # 1. ClarificationMiddleware drops sibling tool calls next to ask_clarification
    clarify_msg = _responses_tool_message(("call_1", "ask_clarification"), ("call_2", "bash"))
    clarified = ClarificationMiddleware().after_model({"messages": [HumanMessage("hi"), clarify_msg]}, runtime)["messages"][0]
    assert "id" not in clarified.response_metadata
    clarify_payload = _responses_request_payload([HumanMessage("hi"), clarified, ToolMessage("asked", tool_call_id="call_1", name="ask_clarification"), HumanMessage("option A")])
    assert "previous_response_id" not in clarify_payload
    assert [item.get("call_id") for item in clarify_payload["input"] if item.get("type") == "function_call"] == ["call_1"]

    # 2. SubagentLimitMiddleware truncates excess parallel task calls
    limit_msg = _responses_tool_message(("call_1", "task"), ("call_2", "task"), ("call_3", "task"), ("call_4", "task"))
    limited = SubagentLimitMiddleware(max_concurrent=2).after_model({"messages": [HumanMessage("hi"), limit_msg]}, runtime)["messages"][0]
    assert "id" not in limited.response_metadata
    limit_payload = _responses_request_payload([HumanMessage("hi"), limited, ToolMessage("done 1", tool_call_id="call_1", name="task"), ToolMessage("done 2", tool_call_id="call_2", name="task")])
    assert "previous_response_id" not in limit_payload
    assert [item.get("call_id") for item in limit_payload["input"] if item.get("type") == "function_call"] == ["call_1", "call_2"]

    # 3. RunInputReplanMiddleware drops tool calls before jumping back to model
    from deerflow.runtime.runs.input_control import RunInputControl
    from deerflow.runtime.runs.inputs import INPUT_CONTEXT_KEY, RunInputs
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    async def _run_replan():
        store = MemoryRunStore()
        await store.put("run-1", thread_id="thread-1", user_id="owner", status="running", owner_worker_id="worker")
        inputs = RunInputs(store, "run-1", "owner", "worker")
        await inputs.submit("immediate", "steer instead", "steer")
        control = RunInputControl(inputs, agent_runs=None, thread_id="thread-1", checkpointer=None)
        replan_runtime = MagicMock()
        replan_runtime.context = {"thread_id": "thread-1", "run_id": "run-1", INPUT_CONTEXT_KEY: control}
        replan_msg = _responses_tool_message(("call_1", "bash"))
        return await RunInputReplanMiddleware().aafter_model({"messages": [HumanMessage("hi"), replan_msg]}, replan_runtime)

    replanned = asyncio.run(_run_replan())["messages"][0]
    assert "id" not in replanned.response_metadata
    replan_payload = _responses_request_payload([HumanMessage("hi"), replanned, HumanMessage("steer instead")])
    assert "previous_response_id" not in replan_payload
    assert not [item for item in replan_payload["input"] if item.get("type") == "function_call"]

    # 4. LoopDetectionMiddleware hard-stop strips repeated calls
    loop_mw = LoopDetectionMiddleware(warn_threshold=1, hard_limit=1)
    first_call = AIMessage(content="", tool_calls=[{"id": "call_0", "name": "bash", "args": {"arg": "value"}, "type": "tool_call"}])
    loop_mw.after_model({"messages": [HumanMessage("hi"), first_call]}, runtime)
    loop_msg = _responses_tool_message(("call_3", "bash"))
    loop_stopped = loop_mw.after_model(
        {"messages": [HumanMessage("hi"), first_call, ToolMessage("ok", tool_call_id="call_0", name="bash"), loop_msg]},
        runtime,
    )["messages"][0]
    assert "id" not in loop_stopped.response_metadata
    loop_payload = _responses_request_payload([HumanMessage("hi"), first_call, ToolMessage("ok", tool_call_id="call_0", name="bash"), loop_stopped, HumanMessage("next")])
    assert "previous_response_id" not in loop_payload
    assert "call_3" not in {item.get("call_id") for item in loop_payload["input"] if item.get("type") == "function_call"}


def test_length_capped_responses_tool_calls_strip_resp_id_while_text_cap_keeps_it():
    from langchain_core.messages import AIMessage

    middleware = ModelLengthFinishReasonMiddleware()
    runtime = MagicMock()
    runtime.context = {"thread_id": "thread-1", "run_id": "run-1"}

    capped_with_calls = _responses_tool_message(
        ("call_1", "write_file"),
        response_id="resp_len_calls",
        extra_metadata={"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
    )
    patched = middleware._apply({"messages": [HumanMessage("write"), capped_with_calls]}, runtime)["messages"][0]
    assert "id" not in patched.response_metadata
    assert patched.response_metadata["incomplete_details"] == {"reason": "max_output_tokens"}
    payload = _responses_request_payload([HumanMessage("write"), patched, HumanMessage("continue")])
    assert "previous_response_id" not in payload
    assert not [item for item in payload["input"] if item.get("type") == "function_call"]

    text_only_cap = AIMessage(
        content="partial text",
        response_metadata={"id": "resp_len_text", "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
    )
    text_patched = middleware._apply({"messages": [HumanMessage("write"), text_only_cap]}, MagicMock(context={"thread_id": "t1", "run_id": "r2"}))["messages"][0]
    assert text_patched.response_metadata == text_only_cap.response_metadata


def test_length_capped_stream_keeps_the_length_notice():
    runtime = MagicMock()
    runtime.context = {"thread_id": "thread-1", "run_id": "run-1"}

    replacement = ModelLengthFinishReasonMiddleware()._apply({"messages": [_invoke(_tool_stream("cut_length"))]}, runtime)["messages"][0]

    assert "output limit" in replacement.content
    assert runtime.context["stop_reason"] == "model_length_capped"
