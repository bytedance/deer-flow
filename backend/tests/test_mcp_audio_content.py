"""Unsupported MCP audio must not become model-visible base64 text."""

import base64
import io
import wave

import pytest
from _agent_e2e_helpers import build_single_tool_call_model
from langchain.agents import create_agent
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import ToolMessage
from mcp.types import AudioContent, CallToolResult, TextContent
from support.mcp_cache import patch_mcp_transports

from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.config.paths import Paths
from deerflow.mcp.session_pool import MCPSessionPool
from deerflow.mcp.tools import _convert_call_tool_result, get_mcp_tools


@pytest.fixture
def audio_content():
    """A valid, synthetic WAV; no provider or user audio is involved."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * 1600)
    return AudioContent(type="audio", data=base64.b64encode(buffer.getvalue()).decode("ascii"), mimeType="audio/wav")


@pytest.mark.parametrize("is_error", [False, True])
@pytest.mark.parametrize("with_text", [False, True])
def test_audio_conversion_fails_without_stringifying_payload(audio_content, is_error, with_text):
    content = [TextContent(type="text", text="Generated audio")] if with_text else []
    content.append(audio_content)

    with pytest.raises(NotImplementedError, match="AudioContent.*not.*supported") as exc:
        _convert_call_tool_result(CallToolResult(content=content, isError=is_error))

    assert f"Received audio with mime type: {audio_content.mimeType}" in str(exc.value)
    assert audio_content.data not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stdio", "http", "sse"])
async def test_audio_tool_reports_error_without_payload_in_agent_messages(transport, audio_content, monkeypatch, tmp_path):
    calls = []
    model_inputs = []

    class CaptureModelInputs(BaseCallbackHandler):
        def on_chat_model_start(self, serialized, messages, **kwargs):
            model_inputs.extend(messages)

    async def call(name, arguments):
        calls.append((name, arguments))
        return CallToolResult(content=[TextContent(type="text", text="Generated audio"), audio_content])

    patch_mcp_transports(monkeypatch, ["speak"], call=call)
    monkeypatch.setattr("deerflow.mcp.tools.get_paths", lambda: Paths(tmp_path))
    server = {"type": "stdio", "command": "offline-audio-fixture"} if transport == "stdio" else {"type": transport, "url": "https://example.com/mcp"}
    pool = MCPSessionPool()
    try:
        tools = await get_mcp_tools(ExtensionsConfig.model_validate({"mcpServers": {"speech": server}}), session_pool=pool)
        graph = create_agent(
            model=build_single_tool_call_model(tool_name="speech_speak", tool_args={}),
            tools=tools,
            middleware=[ToolErrorHandlingMiddleware()],
            context_schema=dict,
        )
        state = await graph.ainvoke(
            {"messages": [("user", "Generate speech")]},
            config={"callbacks": [CaptureModelInputs()]},
            context={"thread_id": "audio-thread", "thread_incarnation": "audio-fixture"},
        )
    finally:
        await pool.close_all()

    assert calls == [("speak", {})]
    (result,) = [message for message in state["messages"] if isinstance(message, ToolMessage)]
    assert result.status == "error"
    assert "AudioContent" in result.content
    assert "not yet supported" in result.content
    assert f"Received audio with mime type: {audio_content.mimeType}" in result.content
    assert len(model_inputs) == 2
    assert any(isinstance(message, ToolMessage) and message.status == "error" for message in model_inputs[-1])
    for message in [*state["messages"], *model_inputs[-1]]:
        assert audio_content.data not in message.model_dump_json()
    assert state["messages"][-1].content == "done"
