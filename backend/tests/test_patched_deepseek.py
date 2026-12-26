"""Tests for deerflow.models.patched_deepseek.PatchedChatDeepSeek.

Covers:
- LangChain serialization protocol: is_lc_serializable, lc_secrets, to_json
- reasoning_content restoration in _get_request_payload (single and multi-turn)
- Positional fallback when message counts differ
- No-op when no reasoning_content present
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
import pytest_asyncio
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage


def _make_model(**kwargs):
    from deerflow.models.patched_deepseek import PatchedChatDeepSeek

    return PatchedChatDeepSeek(
        model="deepseek-v4-pro",
        api_key="test-key",
        **kwargs,
    )


@pytest_asyncio.fixture
async def cache_usage_model():
    """Exercise the real factory and SDK; supply only the provider HTTP response."""
    from deerflow.config.app_config import AppConfig
    from deerflow.models.factory import create_chat_model

    clients = []
    async_clients = []

    def build(usage, *, use="deerflow.models.patched_deepseek:PatchedChatDeepSeek"):
        requests = []

        def respond(request):
            payload = json.loads(request.content)
            requests.append(payload)
            common = {"id": "cache-test", "created": 1, "model": "deepseek-chat"}
            if not payload.get("stream"):
                return httpx.Response(200, json={**common, "object": "chat.completion", "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}], "usage": usage})
            chunks = [
                {**common, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "done"}, "finish_reason": None}]},
                {**common, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                {**common, "object": "chat.completion.chunk", "choices": [], "usage": usage},
            ]
            body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)

        client = httpx.Client(transport=httpx.MockTransport(respond))
        async_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        clients.append(client)
        async_clients.append(async_client)
        config = AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, "models": [{"name": "deepseek", "use": use, "model": "deepseek-chat", "api_key": "offline-test-key"}]})
        return create_chat_model("deepseek", app_config=config, attach_tracing=False, http_client=client, http_async_client=async_client), requests

    try:
        yield build
    finally:
        for client in clients:
            client.close()
        for client in async_clients:
            await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["invoke", "ainvoke", "stream", "astream"])
@pytest.mark.parametrize("use", ["langchain_deepseek:ChatDeepSeek", "deerflow.models.patched_deepseek:PatchedChatDeepSeek"])
async def test_native_cache_usage_survives_sdk_and_agent_accounting(cache_usage_model, mode, use):
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.journal import RunJournal
    from deerflow.subagents.token_collector import SubagentTokenCollector

    model, requests = cache_usage_model({"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120, "prompt_cache_hit_tokens": 80, "prompt_cache_miss_tokens": 20}, use=use)
    journal = RunJournal("lead-run", "thread", MemoryRunEventStore(), flush_threshold=100)
    collector = SubagentTokenCollector("subagent:research")
    config = {"callbacks": [journal, collector]}
    if mode == "invoke":
        message = model.invoke("Summarize the document", config=config)
    elif mode == "ainvoke":
        message = await model.ainvoke("Summarize the document", config=config)
    else:
        chunks = list(model.stream("Summarize the document", config=config)) if mode == "stream" else [chunk async for chunk in model.astream("Summarize the document", config=config)]
        message = sum(chunks[1:], chunks[0])
        assert requests[0]["stream_options"]["include_usage"] is True
    assert len(requests) == 1
    assert message.content == "done"
    assert message.usage_metadata == {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120, "input_token_details": {"cache_read": 80}, "output_token_details": {}}
    expected = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120, "cache_read_tokens": 80}
    assert journal.get_completion_data()["token_usage_by_model"] == {"deepseek-chat": expected}
    parent = RunJournal("parent-run", "thread", MemoryRunEventStore(), flush_threshold=100)
    records = collector.snapshot_records()
    assert len(records) == 1 and records[0]["cache_read_tokens"] == 80
    parent.record_external_llm_usage_records(records)
    parent.record_external_llm_usage_records(records)
    completion = parent.get_completion_data()
    assert completion["token_usage_by_model"] == {"deepseek-chat": expected}
    assert completion["total_tokens"] == 120


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "extra,expected",
    [
        ({"prompt_cache_hit_tokens": 80, "prompt_tokens_details": {"cached_tokens": 0}}, 0),
        ({"prompt_cache_hit_tokens": 80, "prompt_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 10}}, 60),
        ({"prompt_cache_hit_tokens": 0}, 0),
        ({"prompt_cache_hit_tokens": 80, "prompt_tokens_details": {"cached_tokens": None}}, 80),
        ({}, None),
        ({"prompt_cache_hit_tokens": -1}, None),
        ({"prompt_cache_hit_tokens": 101}, None),
        ({"prompt_cache_hit_tokens": True}, None),
        ({"prompt_cache_hit_tokens": "80"}, None),
    ],
)
async def test_cache_usage_preserves_standard_fields_and_ignores_invalid_hints(cache_usage_model, streaming, extra, expected):
    raw_usage = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120, **extra}
    original = json.dumps(raw_usage, sort_keys=True)
    model, requests = cache_usage_model(raw_usage)
    if streaming:
        chunks = [chunk async for chunk in model.astream("Continue")]
        message = sum(chunks[1:], chunks[0])
    else:
        message = await model.ainvoke("Continue")
    assert len(requests) == 1 and message.content == "done"
    usage = message.usage_metadata
    assert usage["input_tokens"] == 100 and usage["output_tokens"] == 20 and usage["total_tokens"] == 120
    assert usage.get("input_token_details", {}).get("cache_read") == expected
    if "cache_write_tokens" in extra.get("prompt_tokens_details", {}):
        assert usage["input_token_details"]["cache_creation"] == 10
    assert json.dumps(raw_usage, sort_keys=True) == original


# ---------------------------------------------------------------------------
# Serialization protocol
# ---------------------------------------------------------------------------


def test_is_lc_serializable_returns_true():
    from deerflow.models.patched_deepseek import PatchedChatDeepSeek

    assert PatchedChatDeepSeek.is_lc_serializable() is True


def test_lc_secrets_contains_api_key_mapping():
    model = _make_model()
    secrets = model.lc_secrets
    assert "api_key" in secrets
    assert secrets["api_key"] == "DEEPSEEK_API_KEY"
    assert "openai_api_key" in secrets


def test_to_json_produces_constructor_type():
    model = _make_model()
    result = model.to_json()
    assert result["type"] == "constructor"
    assert "kwargs" in result


def test_to_json_kwargs_contains_model():
    model = _make_model()
    result = model.to_json()
    assert result["kwargs"]["model_name"] == "deepseek-v4-pro"
    assert result["kwargs"]["api_base"] == "https://api.deepseek.com/v1"


def test_to_json_kwargs_contains_custom_api_base():
    model = _make_model(api_base="https://ark.cn-beijing.volces.com/api/v3")
    result = model.to_json()
    assert result["kwargs"]["api_base"] == "https://ark.cn-beijing.volces.com/api/v3"


def test_to_json_api_key_is_masked():
    """api_key must not appear as plain text in the serialized output."""
    model = _make_model()
    result = model.to_json()
    api_key_value = result["kwargs"].get("api_key") or result["kwargs"].get("openai_api_key")
    assert api_key_value is None or isinstance(api_key_value, dict), f"API key must not be plain text, got: {api_key_value!r}"


# ---------------------------------------------------------------------------
# reasoning_content preservation in _get_request_payload
# ---------------------------------------------------------------------------


def _make_payload_message(role: str, content: str | None = None, tool_calls: list | None = None) -> dict:
    msg: dict = {"role": role, "content": content}
    if tool_calls is not None:
        msg["tool_calls"] = tool_calls
    return msg


_TOOL_SPEC = [{"type": "function", "function": {"name": "bash", "parameters": {}}}]


def test_reasoning_content_injected_into_assistant_message():
    """reasoning_content from additional_kwargs is restored in the payload."""
    model = _make_model(extra_body={"thinking": {"type": "enabled"}})

    human = HumanMessage(content="What is 2+2?")
    ai = AIMessage(
        content="",
        additional_kwargs={"reasoning_content": "Let me think: 2+2=4"},
        tool_calls=[{"id": "call-1", "name": "calculator", "args": {"expression": "2+2"}}],
    )

    base_payload = {
        "tools": _TOOL_SPEC,
        "messages": [
            _make_payload_message("user", "What is 2+2?"),
            _make_payload_message(
                "assistant",
                None,
                tool_calls=[
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "calculator", "arguments": '{"expression":"2+2"}'},
                    }
                ],
            ),
        ],
    }

    with patch.object(type(model).__bases__[0], "_get_request_payload", return_value=base_payload):
        with patch.object(model, "_convert_input") as mock_convert:
            mock_convert.return_value = MagicMock(to_messages=lambda: [human, ai])
            payload = model._get_request_payload([human, ai])

    assistant_msg = next(m for m in payload["messages"] if m["role"] == "assistant")
    assert assistant_msg["reasoning_content"] == "Let me think: 2+2=4"
    assert assistant_msg["content"] == ""


def test_no_reasoning_content_is_noop():
    """Messages without reasoning_content are left unchanged."""
    model = _make_model()

    human = HumanMessage(content="hello")
    ai = AIMessage(content="hi", additional_kwargs={})

    base_payload = {
        "messages": [
            _make_payload_message("user", "hello"),
            _make_payload_message("assistant", "hi"),
        ]
    }

    with patch.object(type(model).__bases__[0], "_get_request_payload", return_value=base_payload):
        with patch.object(model, "_convert_input") as mock_convert:
            mock_convert.return_value = MagicMock(to_messages=lambda: [human, ai])
            payload = model._get_request_payload([human, ai])

    assistant_msg = next(m for m in payload["messages"] if m["role"] == "assistant")
    assert "reasoning_content" not in assistant_msg


def test_thinking_tool_call_without_reasoning_gets_empty_placeholder():
    model = _make_model(extra_body={"thinking": {"type": "enabled"}})
    human = HumanMessage(content="Check the repository")
    ai = AIMessage(
        content="",
        tool_calls=[{"id": "call-1", "name": "bash", "args": {"command": "git status"}}],
    )
    base_payload = {
        "messages": [
            _make_payload_message("user", "Check the repository"),
            _make_payload_message(
                "assistant",
                None,
                tool_calls=[
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "bash", "arguments": '{"command":"git status"}'},
                    }
                ],
            ),
        ]
    }

    with patch.object(type(model).__bases__[0], "_get_request_payload", return_value=base_payload):
        with patch.object(model, "_convert_input") as mock_convert:
            mock_convert.return_value = MagicMock(to_messages=lambda: [human, ai])
            payload = model._get_request_payload([human, ai])

    assistant_msg = payload["messages"][1]
    assert assistant_msg["content"] == ""
    assert assistant_msg["reasoning_content"] == ""


def test_disabled_thinking_tool_call_does_not_invent_reasoning_placeholder():
    """关闭思考时不为原本不存在的 reasoning_content 扩展协议形状。"""
    model = _make_model(extra_body={"thinking": {"type": "disabled"}})
    ai = AIMessage(
        content="",
        tool_calls=[{"id": "call-1", "name": "bash", "args": {"command": "pwd"}}],
    )
    base_payload = {
        "messages": [
            _make_payload_message(
                "assistant",
                None,
                tool_calls=[
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "bash", "arguments": '{"command":"pwd"}'},
                    }
                ],
            )
        ]
    }

    with patch.object(type(model).__bases__[0], "_get_request_payload", return_value=base_payload):
        with patch.object(model, "_convert_input") as mock_convert:
            mock_convert.return_value = MagicMock(to_messages=lambda: [ai])
            payload = model._get_request_payload([ai])

    assistant_msg = payload["messages"][0]
    assert assistant_msg["content"] == ""
    assert "reasoning_content" not in assistant_msg


def test_reasoning_content_multi_turn():
    """All assistant turns each get their own reasoning_content."""
    model = _make_model(extra_body={"thinking": {"type": "enabled"}})

    human1 = HumanMessage(content="Step 1?")
    ai1 = AIMessage(
        content="",
        additional_kwargs={"reasoning_content": "Thought1"},
        tool_calls=[{"id": "call-1", "name": "lookup", "args": {}}],
    )
    human2 = HumanMessage(content="Step 2?")
    ai2 = AIMessage(content="A2", additional_kwargs={"reasoning_content": "Thought2"})

    base_payload = {
        "tools": _TOOL_SPEC,
        "messages": [
            _make_payload_message("user", "Step 1?"),
            _make_payload_message(
                "assistant",
                None,
                tool_calls=[
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": "{}"},
                    }
                ],
            ),
            _make_payload_message("user", "Step 2?"),
            _make_payload_message("assistant", "A2"),
        ],
    }

    with patch.object(type(model).__bases__[0], "_get_request_payload", return_value=base_payload):
        with patch.object(model, "_convert_input") as mock_convert:
            mock_convert.return_value = MagicMock(to_messages=lambda: [human1, ai1, human2, ai2])
            payload = model._get_request_payload([human1, ai1, human2, ai2])

    assistant_msgs = [m for m in payload["messages"] if m["role"] == "assistant"]
    assert assistant_msgs[0]["reasoning_content"] == "Thought1"
    assert assistant_msgs[1]["reasoning_content"] == "Thought2"


def test_positional_fallback_when_count_differs():
    """Falls back to positional matching when payload/original message counts differ."""
    model = _make_model(extra_body={"thinking": {"type": "enabled"}})

    human = HumanMessage(content="hi")
    ai = AIMessage(
        content="",
        additional_kwargs={"reasoning_content": "My reasoning"},
        tool_calls=[{"id": "call-1", "name": "lookup", "args": {}}],
    )

    # Simulate count mismatch: payload has 3 messages, original has 2
    extra_system = _make_payload_message("system", "You are helpful.")
    base_payload = {
        "tools": _TOOL_SPEC,
        "messages": [
            extra_system,
            _make_payload_message("user", "hi"),
            _make_payload_message(
                "assistant",
                None,
                tool_calls=[
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": "{}"},
                    }
                ],
            ),
        ],
    }

    with patch.object(type(model).__bases__[0], "_get_request_payload", return_value=base_payload):
        with patch.object(model, "_convert_input") as mock_convert:
            mock_convert.return_value = MagicMock(to_messages=lambda: [human, ai])
            payload = model._get_request_payload([human, ai])

    assistant_msg = next(m for m in payload["messages"] if m["role"] == "assistant")
    assert assistant_msg["reasoning_content"] == "My reasoning"


def test_thinking_does_not_replay_reasoning_for_assistant_without_tool_calls():
    model = _make_model(extra_body={"thinking": {"type": "enabled"}})
    human = HumanMessage(content="continue")
    ai = AIMessage(content="local response")
    base_payload = {
        "tools": _TOOL_SPEC,
        "messages": [
            _make_payload_message("assistant", "local response"),
            _make_payload_message("user", "continue"),
        ],
    }

    with patch.object(type(model).__bases__[0], "_get_request_payload", return_value=base_payload):
        with patch.object(model, "_convert_input") as mock_convert:
            mock_convert.return_value = MagicMock(to_messages=lambda: [ai, human])
            payload = model._get_request_payload([ai, human])

    assistant_msg = next(m for m in payload["messages"] if m["role"] == "assistant")
    assert "reasoning_content" not in assistant_msg


def test_legacy_fallback_assistant_is_removed_before_deepseek_replay():
    model = _make_model(extra_body={"thinking": {"type": "enabled"}})
    fallback = AIMessage(
        content="temporary provider error",
        additional_kwargs={"deerflow_error_fallback": True},
    )
    human = HumanMessage(content="retry")
    base_payload = {
        "tools": _TOOL_SPEC,
        "messages": [_make_payload_message("user", "retry")],
    }

    with patch.object(type(model).__bases__[0], "_get_request_payload", return_value=base_payload):
        with patch.object(model, "_convert_input") as mock_convert:
            mock_convert.return_value = MagicMock(to_messages=lambda: [fallback, human])
            payload = model._get_request_payload([fallback, human])

    assert payload["messages"] == base_payload["messages"]
    assert not any(message.get("role") == "assistant" for message in payload["messages"])


# ---------------------------------------------------------------------------
# cache_write_tokens preservation (#7426)
# ---------------------------------------------------------------------------


def _chat_completion_response():
    from openai.types import CompletionUsage
    from openai.types.chat import ChatCompletion, ChatCompletionMessage
    from openai.types.chat.chat_completion import Choice

    return ChatCompletion(
        id="chatcmpl-cache-write",
        choices=[
            Choice(
                finish_reason="stop",
                index=0,
                message=ChatCompletionMessage(role="assistant", content="ok"),
            )
        ],
        created=1761200000,
        model="kimi-k3.1-pro",
        object="chat.completion",
        usage=CompletionUsage(
            prompt_tokens=373,
            completion_tokens=112,
            total_tokens=485,
            prompt_tokens_details={"cached_tokens": 100, "cache_write_tokens": 256},
            completion_tokens_details={"reasoning_tokens": 90},
        ),
    )


def test_cache_write_tokens_survive_the_conversion():
    """Moonshot reports ``prompt_tokens_details.cache_write_tokens``; the locked
    langchain-openai 1.2.1 conversion drops it, so the patch layer must restore
    it as ``input_token_details["cache_creation"]`` (#7426)."""
    model = _make_model()
    result = model._create_chat_result(_chat_completion_response())

    usage = result.generations[0].message.usage_metadata
    assert usage["input_tokens"] == 373
    assert usage["output_tokens"] == 112
    assert usage["input_token_details"]["cache_read"] == 100
    assert usage["input_token_details"]["cache_creation"] == 256
    assert usage["output_token_details"]["reasoning"] == 90


def test_cache_write_tokens_survive_streaming_conversion():
    """Streamed runs (web UI `messages-tuple`) go through
    `_convert_chunk_to_generation_chunk`, which must also restore
    `cache_creation` (#7426)."""
    from langchain_core.messages import ChatMessageChunk

    model = _make_model()
    chunk = {
        "id": "chatcmpl-cache-write",
        "object": "chat.completion.chunk",
        "created": 1761200000,
        "model": "kimi-k3.1-pro",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 373,
            "completion_tokens": 112,
            "total_tokens": 485,
            "prompt_tokens_details": {"cached_tokens": 100, "cache_write_tokens": 256},
            "completion_tokens_details": {"reasoning_tokens": 90},
        },
    }
    generation = model._convert_chunk_to_generation_chunk(chunk, ChatMessageChunk, None)

    usage = generation.message.usage_metadata
    assert usage["input_tokens"] == 373
    assert usage["input_token_details"]["cache_read"] == 100
    assert usage["input_token_details"]["cache_creation"] == 256


# ---------------------------------------------------------------------------
# DanglingToolCallMiddleware + PatchedChatDeepSeek loopback integration
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def deepseek_loopback_server():
    """Run a local loopback OpenAI-compatible HTTP server capturing wire JSON payloads."""
    captured_payloads: list[dict] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content_length = int(self.headers.get("content-length") or 0)
            raw_body = self.rfile.read(content_length)
            payload = json.loads(raw_body.decode("utf-8"))
            with lock:
                captured_payloads.append(payload)

            model_name = payload.get("model", "deepseek-reasoner")
            if payload.get("stream"):
                common = {
                    "id": "chatcmpl-loopback",
                    "object": "chat.completion.chunk",
                    "created": 1761200000,
                    "model": model_name,
                }
                chunks = [
                    {**common, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "rec"}, "finish_reason": None}]},
                    {**common, "choices": [{"index": 0, "delta": {"content": "overed"}, "finish_reason": None}]},
                    {**common, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                ]
                response_body = ("".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n").encode("utf-8")
                content_type = "text/event-stream"
            else:
                response_body = json.dumps(
                    {
                        "id": "chatcmpl-loopback",
                        "object": "chat.completion",
                        "created": 1761200000,
                        "model": model_name,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "recovered"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
                    }
                ).encode("utf-8")
                content_type = "application/json"

            self.send_response(200)
            self.send_header("content-type", content_type)
            self.send_header("content-length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()

    sync_clients: list[httpx.Client] = []
    async_clients: list[httpx.AsyncClient] = []

    def build_model(*, extra_body: dict | None = None):
        from deerflow.models.patched_deepseek import PatchedChatDeepSeek

        sync_client = httpx.Client(trust_env=False)
        async_client = httpx.AsyncClient(trust_env=False)
        sync_clients.append(sync_client)
        async_clients.append(async_client)
        return PatchedChatDeepSeek(
            model="deepseek-reasoner",
            api_key="offline-test-key",
            api_base=f"http://127.0.0.1:{server.server_port}/v1",
            extra_body=extra_body,
            max_retries=0,
            http_client=sync_client,
            http_async_client=async_client,
        )

    try:
        yield SimpleNamespace(build_model=build_model, payloads=captured_payloads)
    finally:
        for client in sync_clients:
            client.close()
        for async_client in async_clients:
            await async_client.aclose()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)
        assert not thread.is_alive(), "Loopback HTTP server thread did not exit within timeout"


async def _run_wrapped_model_call(middleware, request: ModelRequest, mode: str) -> ModelResponse:
    if mode == "invoke":
        return middleware.wrap_model_call(
            request,
            lambda req: ModelResponse(result=[req.model.invoke(req.messages)]),
        )
    if mode == "stream":

        def _sync_stream_handler(req: ModelRequest) -> ModelResponse:
            chunks = list(req.model.stream(req.messages))
            return ModelResponse(result=[sum(chunks[1:], chunks[0])])

        return middleware.wrap_model_call(request, _sync_stream_handler)
    if mode == "ainvoke":

        async def _async_handler(req: ModelRequest) -> ModelResponse:
            return ModelResponse(result=[await req.model.ainvoke(req.messages)])

        return await middleware.awrap_model_call(request, _async_handler)
    if mode == "astream":

        async def _async_stream_handler(req: ModelRequest) -> ModelResponse:
            chunks = [chunk async for chunk in req.model.astream(req.messages)]
            return ModelResponse(result=[sum(chunks[1:], chunks[0])])

        return await middleware.awrap_model_call(request, _async_stream_handler)
    raise AssertionError(f"Unsupported mode: {mode}")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["invoke", "ainvoke", "stream", "astream"])
@pytest.mark.parametrize("reasoning_content", ["Plan: write the summary file.", None])
async def test_invalid_tool_call_fallback_replays_paired_assistant_and_tool_message(
    deepseek_loopback_server,
    mode: str,
    reasoning_content: str | None,
):
    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    middleware = DanglingToolCallMiddleware()
    model = deepseek_loopback_server.build_model(extra_body={"thinking": {"type": "enabled"}})

    first_user = HumanMessage(content="Write the report to disk.")
    malformed_ai = AIMessage(
        content="",
        tool_calls=[],
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_invalid_1",
                "name": "write_file",
                "args": '{"path":"/tmp/report.md","content":"unterminated',
                "error": "JSONDecodeError: Unterminated string",
            }
        ],
        additional_kwargs={"reasoning_content": reasoning_content} if reasoning_content is not None else {},
    )

    if mode in ("invoke", "stream"):
        after_update = middleware.after_model({"messages": [first_user, malformed_ai]}, None)
    else:
        after_update = await middleware.aafter_model({"messages": [first_user, malformed_ai]}, None)

    assert after_update is not None
    fallback_ai = after_update["messages"][-1]
    assert fallback_ai.additional_kwargs["deerflow_error_fallback"] is True
    assert fallback_ai.invalid_tool_calls

    follow_up_user = HumanMessage(content="Please retry with valid JSON.")
    request = ModelRequest(model=model, messages=[first_user, fallback_ai, follow_up_user])
    response = await _run_wrapped_model_call(middleware, request, mode)

    assert response.result[0].content == "recovered"
    assert len(deepseek_loopback_server.payloads) == 1
    assert bool(deepseek_loopback_server.payloads[0].get("stream")) is (mode in ("stream", "astream"))

    wire_messages = deepseek_loopback_server.payloads[0]["messages"]
    assert [msg["role"] for msg in wire_messages] == ["user", "assistant", "tool", "user"]

    assistant_msg = wire_messages[1]
    tool_msg = wire_messages[2]
    assert assistant_msg["tool_calls"] == [
        {
            "id": "call_invalid_1",
            "type": "function",
            "function": {"name": "write_file", "arguments": "{}"},
        }
    ]
    assert assistant_msg["reasoning_content"] == (reasoning_content if reasoning_content is not None else "")
    assert tool_msg["tool_call_id"] == "call_invalid_1"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["invoke", "ainvoke", "stream", "astream"])
async def test_plain_error_fallback_filtered_while_tool_call_fallbacks_preserved(
    deepseek_loopback_server,
    mode: str,
):
    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    middleware = DanglingToolCallMiddleware()
    model = deepseek_loopback_server.build_model(extra_body={"thinking": {"type": "disabled"}})

    plain_fallback = AIMessage(
        content="Temporary upstream 503 error.",
        additional_kwargs={"deerflow_error_fallback": True},
    )
    malformed_str_raw_fallback = AIMessage(
        content="Corrupted string tool_calls metadata.",
        additional_kwargs={"deerflow_error_fallback": True, "tool_calls": "not-a-list"},
    )
    malformed_dict_raw_fallback = AIMessage(
        content="Corrupted dict tool_calls metadata.",
        additional_kwargs={"deerflow_error_fallback": True, "tool_calls": {"id": "not-a-list"}},
    )
    malformed_item_raw_fallback = AIMessage(
        content="Corrupted item in tool_calls metadata.",
        additional_kwargs={"deerflow_error_fallback": True, "tool_calls": ["not-a-dict"]},
    )
    structured_tool_fallback = AIMessage(
        content="Structured tool call fallback.",
        tool_calls=[{"id": "call_struct_1", "name": "bash", "args": {"command": "pwd"}}],
        additional_kwargs={"deerflow_error_fallback": True},
    )
    raw_tool_fallback = AIMessage(
        content="Malformed raw tool call fallback.",
        additional_kwargs={
            "deerflow_error_fallback": True,
            "tool_calls": [
                {
                    "id": "call_raw_1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"},
                }
            ],
        },
    )
    messages = [
        HumanMessage(content="First attempt"),
        plain_fallback,
        malformed_str_raw_fallback,
        malformed_dict_raw_fallback,
        malformed_item_raw_fallback,
        HumanMessage(content="Second attempt"),
        structured_tool_fallback,
        ToolMessage(content="structured tool error", tool_call_id="call_struct_1", name="bash"),
        raw_tool_fallback,
        ToolMessage(content="raw tool error", tool_call_id="call_raw_1", name="lookup"),
        HumanMessage(content="Third attempt"),
    ]
    request = ModelRequest(model=model, messages=messages)
    response = await _run_wrapped_model_call(middleware, request, mode)

    assert response.result[0].content == "recovered"
    assert len(deepseek_loopback_server.payloads) == 1
    assert bool(deepseek_loopback_server.payloads[0].get("stream")) is (mode in ("stream", "astream"))

    wire_messages = deepseek_loopback_server.payloads[0]["messages"]
    assert [msg["role"] for msg in wire_messages] == [
        "user",
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "user",
    ]
    filtered_contents = {
        "Temporary upstream 503 error.",
        "Corrupted string tool_calls metadata.",
        "Corrupted dict tool_calls metadata.",
        "Corrupted item in tool_calls metadata.",
    }
    assert all(msg.get("content") not in filtered_contents for msg in wire_messages)
    assert wire_messages[2]["tool_calls"][0]["id"] == "call_struct_1"
    assert wire_messages[3]["tool_call_id"] == "call_struct_1"
    assert wire_messages[4]["tool_calls"][0]["id"] == "call_raw_1"
    assert "reasoning_content" not in wire_messages[4]
    assert wire_messages[5]["tool_call_id"] == "call_raw_1"


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed_tool_calls", ["not-a-list", 42, {"id": "not-a-list"}, ["not-a-dict"]])
async def test_corrupted_raw_tool_calls_fallback_filtered_without_serialization_error(
    deepseek_loopback_server,
    malformed_tool_calls,
):
    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    middleware = DanglingToolCallMiddleware()
    model = deepseek_loopback_server.build_model(extra_body={"thinking": {"type": "enabled"}})
    corrupted_fallback = AIMessage(
        content="Corrupted persisted fallback.",
        additional_kwargs={"deerflow_error_fallback": True, "tool_calls": malformed_tool_calls},
    )

    request = ModelRequest(
        model=model,
        messages=[HumanMessage(content="Retry"), corrupted_fallback, HumanMessage(content="Continue")],
    )
    response = await _run_wrapped_model_call(middleware, request, "ainvoke")

    assert response.result[0].content == "recovered"
    assert len(deepseek_loopback_server.payloads) == 1
    wire_messages = deepseek_loopback_server.payloads[0]["messages"]
    assert [msg["role"] for msg in wire_messages] == ["user", "user"]
    assert all(msg.get("content") != "Corrupted persisted fallback." for msg in wire_messages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "corrupted_invalid_tool_calls",
    [
        [{"id": "missing_name_and_args"}],
        [{"id": "missing_args", "name": "write_file"}],
        [{"name": "write_file", "args": "{}"}],
        ["not-a-dict"],
    ],
)
async def test_corrupted_invalid_tool_calls_fallback_filtered_without_serialization_error(
    deepseek_loopback_server,
    corrupted_invalid_tool_calls,
):
    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    middleware = DanglingToolCallMiddleware()
    model = deepseek_loopback_server.build_model(extra_body={"thinking": {"type": "enabled"}})
    corrupted_fallback = AIMessage.model_construct(
        content="Corrupted invalid_tool_calls fallback.",
        tool_calls=[],
        invalid_tool_calls=corrupted_invalid_tool_calls,
        additional_kwargs={"deerflow_error_fallback": True},
    )

    request = ModelRequest(
        model=model,
        messages=[HumanMessage(content="Retry"), corrupted_fallback, HumanMessage(content="Continue")],
    )
    response = await _run_wrapped_model_call(middleware, request, "ainvoke")

    assert response.result[0].content == "recovered"
    assert len(deepseek_loopback_server.payloads) == 1
    wire_messages = deepseek_loopback_server.payloads[0]["messages"]
    assert [msg["role"] for msg in wire_messages] == ["user", "user"]
    assert all(msg.get("content") != "Corrupted invalid_tool_calls fallback." for msg in wire_messages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stripped_block",
    [
        {"type": "thinking", "thinking": "Sydney hidden reasoning"},
        {"type": "tool_use", "id": "call_1", "name": "lookup", "input": {"city": "Sydney"}},
    ],
)
async def test_reused_tool_call_id_with_stripped_content_blocks_preserves_reasoning_order(
    deepseek_loopback_server,
    stripped_block: dict,
):
    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    middleware = DanglingToolCallMiddleware()
    model = deepseek_loopback_server.build_model(extra_body={"thinking": {"type": "enabled"}})
    messages = [
        HumanMessage(content="Check Sydney and London."),
        AIMessage(
            content=[stripped_block],
            tool_calls=[{"id": "call_1", "name": "lookup", "args": {"city": "Sydney"}}],
            additional_kwargs={"reasoning_content": "Sydney reasoning"},
        ),
        ToolMessage(content="Sydney: 22C", tool_call_id="call_1", name="lookup"),
        AIMessage(
            content="",
            tool_calls=[{"id": "call_1", "name": "lookup", "args": {"city": "London"}}],
            additional_kwargs={"reasoning_content": "London reasoning"},
        ),
        ToolMessage(content="London: 14C", tool_call_id="call_1", name="lookup"),
        HumanMessage(content="Summarize both cities."),
    ]
    request = ModelRequest(model=model, messages=messages)
    response = await _run_wrapped_model_call(middleware, request, "ainvoke")

    assert response.result[0].content == "recovered"
    assert len(deepseek_loopback_server.payloads) == 1
    assistant_msgs = [msg for msg in deepseek_loopback_server.payloads[0]["messages"] if msg["role"] == "assistant"]
    assert [msg["reasoning_content"] for msg in assistant_msgs] == [
        "Sydney reasoning",
        "London reasoning",
    ]


@pytest.mark.asyncio
async def test_reused_tool_call_id_with_flattened_text_blocks_preserves_reasoning_order(
    deepseek_loopback_server,
):
    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    middleware = DanglingToolCallMiddleware()
    model = deepseek_loopback_server.build_model(extra_body={"thinking": {"type": "enabled"}})

    # Case 1: explicit list text block vs plain string with reused call_0.
    explicit_messages = [
        HumanMessage(content="Run lookup twice."),
        AIMessage(
            content=[{"type": "text", "text": "same"}],
            invalid_tool_calls=[
                {
                    "type": "invalid_tool_call",
                    "id": "call_0",
                    "name": "lookup",
                    "args": "{broken",
                    "error": "JSONDecodeError",
                }
            ],
            additional_kwargs={"reasoning_content": "Turn 1 reasoning", "deerflow_error_fallback": True},
        ),
        AIMessage(
            content="same",
            invalid_tool_calls=[
                {
                    "type": "invalid_tool_call",
                    "id": "call_0",
                    "name": "lookup",
                    "args": "{broken",
                    "error": "JSONDecodeError",
                }
            ],
            additional_kwargs={"reasoning_content": "Turn 2 reasoning", "deerflow_error_fallback": True},
        ),
        HumanMessage(content="Retry cleanly."),
    ]
    response = await _run_wrapped_model_call(middleware, ModelRequest(model=model, messages=explicit_messages), "ainvoke")
    assert response.result[0].content == "recovered"
    assistant_msgs = [msg for msg in deepseek_loopback_server.payloads[0]["messages"] if msg["role"] == "assistant"]
    assert [msg["reasoning_content"] for msg in assistant_msgs] == [
        "Turn 1 reasoning",
        "Turn 2 reasoning",
    ]

    # Case 2: real DanglingToolCallMiddleware.after_model path on content=[] vs content="".
    first_malformed = AIMessage(
        content=[],
        tool_calls=[],
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_0",
                "name": "lookup",
                "args": "{broken",
                "error": "JSONDecodeError",
            }
        ],
        additional_kwargs={"reasoning_content": "List fallback reasoning"},
    )
    second_malformed = AIMessage(
        content="",
        tool_calls=[],
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_0",
                "name": "lookup",
                "args": "{broken",
                "error": "JSONDecodeError",
            }
        ],
        additional_kwargs={"reasoning_content": "String fallback reasoning"},
    )
    first_fallback = middleware.after_model({"messages": [HumanMessage(content="First"), first_malformed]}, None)["messages"][-1]
    second_fallback = middleware.after_model({"messages": [HumanMessage(content="Second"), second_malformed]}, None)["messages"][-1]
    assert isinstance(first_fallback.content, list)
    assert isinstance(second_fallback.content, str)

    fallback_messages = [
        HumanMessage(content="First"),
        first_fallback,
        HumanMessage(content="Second"),
        second_fallback,
        HumanMessage(content="Third"),
    ]
    response = await _run_wrapped_model_call(middleware, ModelRequest(model=model, messages=fallback_messages), "ainvoke")
    assert response.result[0].content == "recovered"
    assistant_msgs = [msg for msg in deepseek_loopback_server.payloads[1]["messages"] if msg["role"] == "assistant"]
    assert [msg["reasoning_content"] for msg in assistant_msgs] == [
        "List fallback reasoning",
        "String fallback reasoning",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed_raw_tool_calls",
    [
        [{"id": "oops", "type": "function", "function": None}],
        [{"id": "oops"}],
        [{"id": "oops", "type": "custom", "function": {"name": "lookup", "arguments": "{}"}}],
    ],
)
@pytest.mark.parametrize("with_persisted_tool_result", [False, True])
async def test_malformed_raw_function_shape_and_orphan_tool_message_dropped_on_wire(
    deepseek_loopback_server,
    malformed_raw_tool_calls: list[dict],
    with_persisted_tool_result: bool,
):
    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    middleware = DanglingToolCallMiddleware()
    model = deepseek_loopback_server.build_model(extra_body={"thinking": {"type": "enabled"}})
    corrupted_fallback = AIMessage.model_construct(
        content="Malformed raw function payload.",
        type="ai",
        tool_calls=[],
        invalid_tool_calls=[],
        additional_kwargs={
            "deerflow_error_fallback": True,
            "tool_calls": malformed_raw_tool_calls,
        },
        response_metadata={},
    )
    messages: list = [HumanMessage(content="Start"), corrupted_fallback]
    if with_persisted_tool_result:
        messages.append(ToolMessage(content="stale result", tool_call_id="oops", name="lookup"))
    messages.append(HumanMessage(content="Continue"))

    response = await _run_wrapped_model_call(middleware, ModelRequest(model=model, messages=messages), "ainvoke")

    assert response.result[0].content == "recovered"
    assert len(deepseek_loopback_server.payloads) == 1
    wire_messages = deepseek_loopback_server.payloads[0]["messages"]
    assert [msg["role"] for msg in wire_messages] == ["user", "user"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["invalid_tool_calls", "raw_tool_calls", "tool_calls"])
async def test_mixed_valid_and_malformed_tool_calls_preserve_surviving_pair_on_wire(
    deepseek_loopback_server,
    source: str,
):
    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    middleware = DanglingToolCallMiddleware()
    model = deepseek_loopback_server.build_model(extra_body={"thinking": {"type": "enabled"}})

    if source == "invalid_tool_calls":
        mixed_ai = AIMessage.model_construct(
            content="Mixed invalid fallback.",
            type="ai",
            tool_calls=[],
            invalid_tool_calls=[
                {
                    "type": "invalid_tool_call",
                    "id": "call_valid",
                    "name": "write_file",
                    "args": "{broken",
                    "error": "JSONDecodeError",
                },
                None,
                {"id": "bad"},
            ],
            additional_kwargs={
                "deerflow_error_fallback": True,
                "reasoning_content": "mixed invalid reasoning",
            },
            response_metadata={},
        )
        expected_name = "write_file"
        expected_reasoning = "mixed invalid reasoning"
    elif source == "raw_tool_calls":
        mixed_ai = AIMessage.model_construct(
            content="Mixed raw fallback.",
            type="ai",
            tool_calls=[],
            invalid_tool_calls=[],
            additional_kwargs={
                "deerflow_error_fallback": True,
                "reasoning_content": "mixed raw reasoning",
                "tool_calls": [
                    {
                        "id": "call_valid",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": "{}"},
                    },
                    None,
                    {"id": "oops", "type": "function", "function": None},
                ],
            },
            response_metadata={},
        )
        expected_name = "lookup"
        expected_reasoning = "mixed raw reasoning"
    else:
        mixed_ai = AIMessage.model_construct(
            content="Mixed structured fallback.",
            type="ai",
            tool_calls=[
                {"id": "call_valid", "name": "bash", "args": {"command": "pwd"}},
                None,
                {"id": "bad"},
            ],
            invalid_tool_calls=[],
            additional_kwargs={
                "deerflow_error_fallback": True,
                "reasoning_content": "mixed struct reasoning",
            },
            response_metadata={},
        )
        expected_name = "bash"
        expected_reasoning = "mixed struct reasoning"

    request = ModelRequest(
        model=model,
        messages=[HumanMessage(content="Run tool"), mixed_ai, HumanMessage(content="Continue")],
    )
    response = await _run_wrapped_model_call(middleware, request, "ainvoke")

    assert response.result[0].content == "recovered"
    assert len(deepseek_loopback_server.payloads) == 1
    wire_messages = deepseek_loopback_server.payloads[0]["messages"]
    assert [msg["role"] for msg in wire_messages] == ["user", "assistant", "tool", "user"]
    assert len(wire_messages[1]["tool_calls"]) == 1
    assert wire_messages[1]["tool_calls"][0]["id"] == "call_valid"
    assert wire_messages[1]["tool_calls"][0]["function"]["name"] == expected_name
    assert wire_messages[1]["reasoning_content"] == expected_reasoning
    assert wire_messages[2]["tool_call_id"] == "call_valid"


@pytest.mark.asyncio
async def test_direct_deepseek_invoke_drops_orphan_tool_messages_for_stripped_calls(
    deepseek_loopback_server,
):
    model = deepseek_loopback_server.build_model(extra_body={"thinking": {"type": "enabled"}})

    # Case 1: entire malformed raw fallback AIMessage dropped -> trailing matching ToolMessage dropped too.
    dropped_raw_fallback = AIMessage.model_construct(
        content="Malformed raw fallback.",
        type="ai",
        tool_calls=[],
        invalid_tool_calls=[],
        additional_kwargs={
            "deerflow_error_fallback": True,
            "tool_calls": [{"id": "oops", "type": "function", "function": None}],
        },
        response_metadata={},
    )
    result = await model.ainvoke(
        [
            HumanMessage(content="Start"),
            dropped_raw_fallback,
            ToolMessage(content="stale raw result", tool_call_id="oops", name="lookup"),
            HumanMessage(content="Continue"),
        ]
    )
    assert result.content == "recovered"
    wire_messages = deepseek_loopback_server.payloads[0]["messages"]
    assert [msg["role"] for msg in wire_messages] == ["user", "user"]

    # Case 2: mixed invalid_tool_calls where one sibling is stripped -> only its ToolMessage is dropped.
    mixed_ai = AIMessage.model_construct(
        content="Mixed direct invoke.",
        type="ai",
        tool_calls=[],
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_valid",
                "name": "write_file",
                "args": "{}",
                "error": "parse error",
            },
            {"id": "oops", "name": "write_file"},
        ],
        additional_kwargs={"reasoning_content": "direct mixed reasoning"},
        response_metadata={},
    )
    result = await model.ainvoke(
        [
            HumanMessage(content="Start"),
            mixed_ai,
            ToolMessage(content="valid output", tool_call_id="call_valid", name="write_file"),
            ToolMessage(content="stale missing-args output", tool_call_id="oops", name="write_file"),
            HumanMessage(content="Continue"),
        ]
    )
    assert result.content == "recovered"
    wire_messages = deepseek_loopback_server.payloads[1]["messages"]
    assert [msg["role"] for msg in wire_messages] == ["user", "assistant", "tool", "user"]
    assert [tc["id"] for tc in wire_messages[1]["tool_calls"]] == ["call_valid"]
    assert wire_messages[1]["reasoning_content"] == "direct mixed reasoning"
    assert wire_messages[2]["tool_call_id"] == "call_valid"


@pytest.mark.asyncio
async def test_repairable_raw_function_fields_normalized_and_paired_on_wire(
    deepseek_loopback_server,
):
    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    middleware = DanglingToolCallMiddleware()
    model = deepseek_loopback_server.build_model(extra_body={"thinking": {"type": "enabled"}})
    repairable_raw_ai = AIMessage.model_construct(
        content="Repairable raw fallback.",
        type="ai",
        tool_calls=[],
        invalid_tool_calls=[],
        additional_kwargs={
            "deerflow_error_fallback": True,
            "reasoning_content": "repairable raw reasoning",
            "tool_calls": [
                {"id": "call_bad_name_missing_args", "type": "function", "function": {"name": 123}},
                {"id": "call_dict_args", "type": "function", "function": {"name": "lookup", "arguments": {"k": "v"}}},
                {"id": "oops", "type": "function", "function": None},
            ],
        },
        response_metadata={},
    )

    request = ModelRequest(
        model=model,
        messages=[HumanMessage(content="Run tool"), repairable_raw_ai, HumanMessage(content="Continue")],
    )
    response = await _run_wrapped_model_call(middleware, request, "ainvoke")

    assert response.result[0].content == "recovered"
    assert len(deepseek_loopback_server.payloads) == 1
    wire_messages = deepseek_loopback_server.payloads[0]["messages"]
    assert [msg["role"] for msg in wire_messages] == ["user", "assistant", "tool", "tool", "user"]
    assert wire_messages[1]["tool_calls"] == [
        {
            "id": "call_bad_name_missing_args",
            "type": "function",
            "function": {"name": "unknown_tool", "arguments": "{}"},
        },
        {
            "id": "call_dict_args",
            "type": "function",
            "function": {"name": "lookup", "arguments": '{"k": "v"}'},
        },
    ]
    assert wire_messages[1]["reasoning_content"] == "repairable raw reasoning"
    assert [wire_messages[2]["tool_call_id"], wire_messages[3]["tool_call_id"]] == [
        "call_bad_name_missing_args",
        "call_dict_args",
    ]
