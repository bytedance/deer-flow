"""Tests for ClaudeChatModel._apply_prompt_caching.

Validates that the function never places more than 4 cache_control breakpoints
(the hard limit enforced by the Anthropic API and AWS Bedrock) regardless of
how many system blocks, message content blocks, or tool definitions are present,
and that it never writes into blocks the caller still owns.
"""

import asyncio
import copy
import json
from unittest import mock

import anthropic
import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from deerflow.models.claude_provider import ClaudeChatModel


def _make_model(prompt_cache_size: int = 3) -> ClaudeChatModel:
    """Return a minimal ClaudeChatModel instance without network calls."""
    with mock.patch.object(ClaudeChatModel, "model_post_init"):
        m = ClaudeChatModel(
            model="claude-sonnet-4-6",
            anthropic_api_key="sk-ant-fake",  # type: ignore[call-arg]
            prompt_cache_size=prompt_cache_size,
        )
    m._is_oauth = False
    m.enable_prompt_caching = True
    return m


def _count_cache_control(payload: dict) -> int:
    """Count the total number of cache_control markers in a payload."""
    count = 0

    system = payload.get("system", [])
    if isinstance(system, list):
        for block in system:
            if isinstance(block, dict) and "cache_control" in block:
                count += 1

    for msg in payload.get("messages", []):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content", [])
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and "cache_control" in block:
                    count += 1

    for tool in payload.get("tools", []):
        if isinstance(tool, dict) and "cache_control" in tool:
            count += 1

    return count


@pytest.fixture()
def model() -> ClaudeChatModel:
    return _make_model()


# ---------------------------------------------------------------------------
# Basic correctness
# ---------------------------------------------------------------------------


def test_single_system_block_gets_cached(model):
    payload: dict = {"system": [{"type": "text", "text": "sys"}]}
    model._apply_prompt_caching(payload)
    assert payload["system"][0].get("cache_control") == {"type": "ephemeral"}


def test_string_system_converted_and_cached(model):
    payload: dict = {"system": "you are helpful"}
    model._apply_prompt_caching(payload)
    assert isinstance(payload["system"], list)
    assert payload["system"][0].get("cache_control") == {"type": "ephemeral"}


def test_last_tool_gets_cached_when_budget_allows(model):
    payload: dict = {
        "tools": [{"name": "t1"}, {"name": "t2"}],
    }
    model._apply_prompt_caching(payload)
    # With no system or messages the last tool should be cached.
    assert payload["tools"][-1].get("cache_control") == {"type": "ephemeral"}
    assert "cache_control" not in payload["tools"][0]


def test_recent_messages_get_cached(model):
    """The last prompt_cache_size messages' content blocks should be cached."""
    payload: dict = {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        ],
    }
    model._apply_prompt_caching(payload)
    assert payload["messages"][0]["content"][0].get("cache_control") == {"type": "ephemeral"}


def test_string_message_content_converted_and_cached(model):
    payload: dict = {
        "messages": [
            {"role": "user", "content": "simple string"},
        ],
    }
    model._apply_prompt_caching(payload)
    assert isinstance(payload["messages"][0]["content"], list)
    assert payload["messages"][0]["content"][0].get("cache_control") == {"type": "ephemeral"}


# ---------------------------------------------------------------------------
# Budget enforcement (the core regression test for issue #2448)
# ---------------------------------------------------------------------------


def test_never_exceeds_4_breakpoints_with_large_system(model):
    """Many system text blocks must not produce more than 4 breakpoints total."""
    payload: dict = {
        "system": [{"type": "text", "text": f"sys {i}"} for i in range(6)],
        "tools": [{"name": "t1"}],
    }
    model._apply_prompt_caching(payload)
    assert _count_cache_control(payload) <= 4


def test_never_exceeds_4_breakpoints_multi_turn_with_multi_block_messages(model):
    """Multi-turn conversation where each message has multiple content blocks."""
    # 1 system block + 3 messages × 2 blocks + 1 tool = 8 candidates → must cap at 4
    payload: dict = {
        "system": [{"type": "text", "text": "system prompt"}],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "user text"},
                    {"type": "tool_result", "tool_use_id": "x", "content": "result"},
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "assistant text"},
                    {"type": "tool_use", "id": "y", "name": "bash", "input": {}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "follow up"},
                    {"type": "text", "text": "second block"},
                ],
            },
        ],
        "tools": [{"name": "bash"}],
    }
    model._apply_prompt_caching(payload)
    total = _count_cache_control(payload)
    assert total <= 4, f"Expected ≤ 4 breakpoints, got {total}"


def test_never_exceeds_4_breakpoints_many_messages(model):
    """Large number of messages with multiple blocks per message."""
    messages = []
    for i in range(10):
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"msg {i} block a"},
                    {"type": "text", "text": f"msg {i} block b"},
                ],
            }
        )
    payload: dict = {
        "system": [{"type": "text", "text": "sys 1"}, {"type": "text", "text": "sys 2"}],
        "messages": messages,
        "tools": [{"name": "tool_a"}, {"name": "tool_b"}],
    }
    model._apply_prompt_caching(payload)
    total = _count_cache_control(payload)
    assert total <= 4, f"Expected ≤ 4 breakpoints, got {total}"


def test_exactly_4_breakpoints_when_4_or_more_candidates(model):
    """When there are at least 4 candidates, exactly 4 breakpoints are placed."""
    payload: dict = {
        "system": [{"type": "text", "text": f"sys {i}"} for i in range(3)],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "user"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "asst"}]},
            {"role": "user", "content": [{"type": "text", "text": "follow"}]},
        ],
        "tools": [{"name": "bash"}],
    }
    model._apply_prompt_caching(payload)
    total = _count_cache_control(payload)
    assert total == 4


def test_breakpoints_placed_on_last_candidates(model):
    """Breakpoints should be on the *last* candidates, not the first."""
    # 5 system blocks but budget = 4 → first system block should NOT be cached,
    # last 4 (indices 1-4) should be.
    payload: dict = {
        "system": [{"type": "text", "text": f"sys {i}"} for i in range(5)],
    }
    model._apply_prompt_caching(payload)
    # First block is NOT in the last-4 window
    assert "cache_control" not in payload["system"][0]
    # Last 4 blocks ARE cached
    for i in range(1, 5):
        assert payload["system"][i].get("cache_control") == {"type": "ephemeral"}, f"block {i} should be cached"


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_no_candidates_is_a_no_op(model):
    payload: dict = {}
    model._apply_prompt_caching(payload)
    assert _count_cache_control(payload) == 0


def test_non_text_system_blocks_not_added_as_candidates(model):
    """Image blocks in system should not receive cache_control."""
    payload: dict = {
        "system": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "abc"}},
            {"type": "text", "text": "text block"},
        ],
    }
    model._apply_prompt_caching(payload)
    assert "cache_control" not in payload["system"][0]
    assert payload["system"][1].get("cache_control") == {"type": "ephemeral"}


def test_old_messages_outside_cache_window_not_cached(model):
    """Messages older than prompt_cache_size should not be cached."""
    m = _make_model(prompt_cache_size=1)
    payload: dict = {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "old message"}]},
            {"role": "user", "content": [{"type": "text", "text": "recent message"}]},
        ],
    }
    m._apply_prompt_caching(payload)
    # Only the last message should be within the cache window
    assert "cache_control" not in payload["messages"][0]["content"][0]
    assert payload["messages"][1]["content"][0].get("cache_control") == {"type": "ephemeral"}


# ---------------------------------------------------------------------------
# Caller-owned blocks
# ---------------------------------------------------------------------------


def _native_image() -> dict:
    """A Claude-native image block, which langchain-anthropic forwards by reference."""
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}


def test_breakpoints_are_placed_on_copies_of_caller_blocks(model):
    system_block = {"type": "text", "text": "sys"}
    image = _native_image()
    tool = {"name": "bash"}
    payload: dict = {
        "system": [system_block],
        "messages": [{"role": "user", "content": [image]}],
        "tools": [tool],
    }

    model._apply_prompt_caching(payload)

    assert _count_cache_control(payload) == 3
    assert payload["messages"][0]["content"][0] == {**_native_image(), "cache_control": {"type": "ephemeral"}}
    assert "cache_control" not in system_block
    assert "cache_control" not in image
    assert "cache_control" not in tool


def test_repeated_requests_leave_thread_messages_unmarked(model):
    """Regression: a marker written into a message's own block was checkpointed.

    Every later request then carried the stale markers of earlier turns on top
    of its own four, and the API rejected the thread from the third turn on.
    """
    history: list = [SystemMessage(content="You are helpful.")]
    for turn in range(1, 6):
        history.append(HumanMessage(content=[_native_image()], id=f"human-{turn}"))
        payload = model._get_request_payload(history)
        assert _count_cache_control(payload) <= 4, f"turn {turn}"
        history.append(AIMessage(content=f"answer {turn}", id=f"ai-{turn}"))

    assert all(message.content == [_native_image()] for message in history if isinstance(message, HumanMessage))


@pytest.mark.parametrize("enable_prompt_caching", [True, False])
def test_markers_stored_in_the_thread_stop_reaching_the_api(model, enable_prompt_caching):
    """Threads checkpointed before the fix carry a marker on every such block.

    Recovery must not depend on caching being on: switching it off is the
    obvious reaction to the 400s, and five stored markers still exceed the limit.
    """
    model.enable_prompt_caching = enable_prompt_caching
    stored = {**_native_image(), "cache_control": {"type": "ephemeral"}}
    history: list = [SystemMessage(content="You are helpful.")]
    for turn in range(1, 6):
        history.append(HumanMessage(content=[dict(stored)], id=f"human-{turn}"))
        payload = model._get_request_payload(history)
        assert _count_cache_control(payload) <= (4 if enable_prompt_caching else 0), f"turn {turn}"
        history.append(AIMessage(content=f"answer {turn}", id=f"ai-{turn}"))


def test_markers_already_in_the_request_are_replaced(model):
    """Checkpoints written by older versions can carry markers on old blocks."""
    stale = [{**_native_image(), "cache_control": {"type": "ephemeral"}} for _ in range(5)]
    payload: dict = {
        "system": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": [block]} for block in stale],
        "tools": [{"name": "bash", "cache_control": {"type": "ephemeral"}}],
    }

    model._apply_prompt_caching(payload)

    # Candidates: the system block, the last three messages, the tool — the
    # system block falls outside the last four.
    assert _count_cache_control(payload) == 4
    assert [index for index, message in enumerate(payload["messages"]) if "cache_control" in message["content"][0]] == [2, 3, 4]
    assert "cache_control" not in payload["system"][0]
    assert payload["tools"][0]["cache_control"] == {"type": "ephemeral"}
    assert all("cache_control" in block for block in stale)


def test_strip_cache_control_copies_instead_of_popping():
    system_block = {"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}
    image = {**_native_image(), "cache_control": {"type": "ephemeral"}}
    tool = {"name": "bash", "cache_control": {"type": "ephemeral"}}
    message = {"role": "user", "content": [image], "cache_control": {"type": "ephemeral"}}
    payload: dict = {"system": [system_block], "messages": [message], "tools": [tool]}

    ClaudeChatModel._strip_cache_control(payload)

    assert _count_cache_control(payload) == 0
    assert payload["messages"][0] == {"role": "user", "content": [_native_image()]}
    assert all("cache_control" in item for item in (system_block, image, tool, message))


def _thinking_block(block_type: str) -> dict:
    if block_type == "thinking":
        return {"type": "thinking", "thinking": "Check the report before answering.", "signature": "test-signature"}
    return {"type": "redacted_thinking", "data": "test-redacted-data"}


@pytest.mark.parametrize("block_type", ["thinking", "redacted_thinking"])
@pytest.mark.parametrize("thinking_last", [False, True])
@pytest.mark.parametrize("stale_marker", [False, True])
def test_thinking_blocks_do_not_consume_cache_breakpoints(model, block_type, thinking_last, stale_marker):
    thinking = _thinking_block(block_type)
    if stale_marker:
        thinking["cache_control"] = {"type": "ephemeral"}
    text = {"type": "text", "text": "Report ready."}
    payload = {
        "system": [{"type": "text", "text": "System one"}, {"type": "text", "text": "System two"}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Prepare the report."}]},
            {"role": "assistant", "content": [text, thinking] if thinking_last else [thinking, text]},
            {"role": "user", "content": [{"type": "text", "text": "Save it."}]},
        ],
        "tools": [{"name": "save_report"}],
    }
    original = copy.deepcopy(payload)

    model._apply_prompt_caching(payload)

    assistant = payload["messages"][1]["content"]
    assert next(block for block in assistant if block["type"] == block_type) == _thinking_block(block_type)
    assert _count_cache_control(payload) == 4
    assert all("cache_control" not in block for block in payload["system"])
    assert payload["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert next(block for block in assistant if block["type"] == "text")["cache_control"] == {"type": "ephemeral"}
    assert payload["messages"][2]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert payload["tools"][0]["cache_control"] == {"type": "ephemeral"}
    assert original["messages"][1]["content"][1 if thinking_last else 0] == thinking
    assert original["messages"][1]["content"][0 if thinking_last else 1] == text


@pytest.mark.parametrize("block_type", ["thinking", "redacted_thinking"])
@pytest.mark.parametrize("invocation", ["invoke", "ainvoke"])
@pytest.mark.parametrize("enable_prompt_caching", [True, False])
def test_thinking_tool_followup_uses_valid_cache_breakpoints(block_type, invocation, enable_prompt_caching):
    history = [
        SystemMessage(content="Check report status."),
        HumanMessage(content="Is report.md ready?"),
        AIMessage(content=[_thinking_block(block_type), {"type": "tool_use", "id": "call-report", "name": "read_report", "input": {"name": "report.md"}}]),
        ToolMessage(content="Report ready.", tool_call_id="call-report"),
    ]
    original = [message.model_dump() for message in history]
    requests = []

    def handle_request(request):
        payload = json.loads(request.content)
        requests.append(payload)
        blocks = [block for message in payload["messages"] if isinstance(message["content"], list) for block in message["content"]]
        if any(block["type"] in ("thinking", "redacted_thinking") and "cache_control" in block for block in blocks):
            return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "Thinking blocks cannot have cache_control."}})
        return httpx.Response(
            200,
            json={
                "id": "msg-report",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Report ready."}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 20, "output_tokens": 3},
            },
        )

    m = ClaudeChatModel(model="claude-sonnet-4-6", anthropic_api_key="sk-ant-fake", max_tokens=4096, thinking={"type": "enabled", "budget_tokens": 1024}, enable_prompt_caching=enable_prompt_caching, max_retries=0, retry_max_attempts=1)
    caller = m.bind_tools([{"name": "read_report", "description": "Read report status.", "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}])
    transport = httpx.MockTransport(handle_request)
    if invocation == "invoke":
        with anthropic.Anthropic(api_key="sk-ant-fake", max_retries=0, http_client=httpx.Client(transport=transport)) as client:
            m._client = client
            result = caller.invoke(history)
    else:

        async def run():
            async with anthropic.AsyncAnthropic(api_key="sk-ant-fake", max_retries=0, http_client=httpx.AsyncClient(transport=transport)) as client:
                m._async_client = client
                return await caller.ainvoke(history)

        result = asyncio.run(run())

    assert result.content == "Report ready."
    assert result.usage_metadata == {"input_tokens": 20, "output_tokens": 3, "total_tokens": 23, "input_token_details": {}}
    assert len(requests) == 1
    payload = requests[0]
    assert _count_cache_control(payload) == (4 if enable_prompt_caching else 0)
    assistant = next(message for message in payload["messages"] if message["role"] == "assistant")
    assert assistant["content"][0] == _thinking_block(block_type)
    assert assistant["content"][1]["type"] == "tool_use"
    assert payload["messages"][-1]["content"][0]["tool_use_id"] == "call-report"
    assert [message.model_dump() for message in history] == original


@pytest.mark.parametrize(
    ("model_name", "thinking_enabled", "expected_thinking"),
    [
        ("claude-sonnet-5-5", True, None),
        ("claude-opus-4-5", True, {"type": "enabled", "budget_tokens": 4096}),
        ("claude-opus-4-5", False, {"type": "disabled"}),
    ],
)
def test_wizard_anthropic_preset_marks_cache_without_adding_a_thinking_budget(model_name, thinking_enabled, expected_thinking):
    """The setup-wizard Anthropic preset must cache a plain API-key request.

    Sonnet 5.5 rejects ``budget_tokens`` and ``thinking`` disabled, so an
    enabled thinking flag must still leave ``thinking`` off that request.
    Opus keeps the wizard's explicit 4096 budget (80% of its 16000
    ``max_tokens`` would be 12800) and a disabled request stays
    ``{"type": "disabled"}``.
    """
    from langchain_core.messages import HumanMessage, SystemMessage
    from wizard.providers import LLM_PROVIDERS

    from deerflow.config.app_config import AppConfig
    from deerflow.models.factory import create_chat_model

    provider = next(item for item in LLM_PROVIDERS if item.name == "anthropic")
    extra = provider.extra_config_for(model_name)
    app_config = AppConfig.model_validate(
        {
            "sandbox": {"use": "test"},
            "models": [{"name": model_name, "use": provider.use, "model": model_name, "api_key": "sk-ant-api03-offline-test", **extra}],
        }
    )
    model = create_chat_model(model_name, thinking_enabled=thinking_enabled, app_config=app_config, attach_tracing=False)
    captured: dict = {}

    def handle_request(request):
        captured["request"] = request
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "msg-test",
                "type": "message",
                "role": "assistant",
                "model": model_name,
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 5, "output_tokens": 1},
            },
        )

    caller = model.bind_tools([{"name": "connection_check", "description": "Check the connection", "input_schema": {"type": "object", "properties": {}}}])
    with anthropic.Anthropic(api_key="sk-ant-api03-offline-test", max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handle_request))) as client:
        model._client = client
        caller.invoke([SystemMessage(content="static system prompt"), HumanMessage(content="Call connection_check.")])

    request = captured["request"]
    payload = captured["body"]
    assert request.headers["x-api-key"] == "sk-ant-api03-offline-test"
    assert "authorization" not in request.headers
    assert payload.get("thinking") == expected_thinking
    system = payload.get("system")
    assert isinstance(system, list)
    assert system[0]["cache_control"] == {"type": "ephemeral"}
    assert payload["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert isinstance(model, ClaudeChatModel)
    assert model._is_oauth is False
    assert provider.use == "deerflow.models.claude_provider:ClaudeChatModel"


@pytest.mark.parametrize(
    "use",
    [
        "deerflow.models.claude_provider:ClaudeChatModel",
        "langchain_anthropic:ChatAnthropic",
        "langchain_anthropic.chat_models:ChatAnthropic",
    ],
    ids=[
        "claude_chat_model",
        "langchain_chat_anthropic",
        "langchain_chat_models_chat_anthropic",
    ],
)
@pytest.mark.parametrize(
    "mode",
    ["bound-raw", "bound-openai-dict", "bound-anthropic-dict", "request-anthropic-dict"],
)
def test_anthropic_models_strip_top_level_oneof_from_str_replace_schema(use, mode):
    """Anthropic rejects root-level oneOf/anyOf/allOf/not on tools[].input_schema with HTTP 400."""
    from langchain_anthropic.chat_models import convert_to_anthropic_tool
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from deerflow.config.app_config import AppConfig
    from deerflow.models.factory import create_chat_model
    from deerflow.sandbox.tools import read_file_tool, str_replace_tool

    app_config = AppConfig.model_validate(
        {
            "sandbox": {"use": "test"},
            "models": [
                {
                    "name": "claude-test",
                    "use": use,
                    "model": "claude-sonnet-4-6",
                    "api_key": "sk-ant-api03-offline-test",
                    "max_tokens": 4096,
                }
            ],
        }
    )
    model = create_chat_model("claude-test", app_config=app_config, attach_tracing=False)
    caller_anthropic_tool = dict(convert_to_anthropic_tool(str_replace_tool))
    original_caller_tool = copy.deepcopy(caller_anthropic_tool)
    assert "oneOf" in original_caller_tool["input_schema"]

    requests: list[dict] = []

    def handle_request(request):
        body = json.loads(request.content)
        requests.append(body)
        for index, tool_def in enumerate(body.get("tools", [])):
            schema = tool_def.get("input_schema")
            if isinstance(schema, dict) and not {"oneOf", "anyOf", "allOf", "not"}.isdisjoint(schema):
                return httpx.Response(
                    400,
                    json={
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": f"tools.{index}.custom.input_schema: input_schema does not support oneOf, allOf, or anyOf at the top level",
                        },
                    },
                )
        return httpx.Response(
            200,
            json={
                "id": "msg-str-replace",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Edited."}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 12, "output_tokens": 2},
            },
        )

    server_tool = {"type": "web_search_20250305", "name": "web_search"}
    with anthropic.Anthropic(
        api_key="sk-ant-api03-offline-test",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handle_request)),
    ) as client:
        model._client = client
        if mode == "bound-raw":
            caller = model.bind_tools([server_tool, read_file_tool, str_replace_tool])
            result = caller.invoke([HumanMessage(content="Edit app.py")])
        elif mode == "bound-openai-dict":
            caller = model.bind_tools([read_file_tool, convert_to_openai_tool(str_replace_tool)])
            result = caller.invoke([HumanMessage(content="Edit app.py")])
        elif mode == "bound-anthropic-dict":
            caller = model.bind_tools([read_file_tool, caller_anthropic_tool])
            result = caller.invoke([HumanMessage(content="Edit app.py")])
        else:
            result = model.invoke(
                [HumanMessage(content="Edit app.py")],
                tools=[dict(convert_to_anthropic_tool(read_file_tool)), caller_anthropic_tool],
            )

    assert result.text == "Edited."
    assert len(requests) == 1
    payload = requests[0]
    tools_by_name = {tool_def["name"]: tool_def for tool_def in payload["tools"]}
    str_replace_schema = tools_by_name["str_replace"]["input_schema"]
    assert str_replace_schema["type"] == "object"
    assert str_replace_schema["required"] == ["path"]
    assert str_replace_schema["additionalProperties"] is False
    assert set(str_replace_schema["properties"]) == {"path", "old_str", "new_str", "description", "replace_all", "edits"}
    assert {"oneOf", "anyOf", "allOf", "not"}.isdisjoint(str_replace_schema)
    assert "not" in str_replace_schema["properties"]["new_str"]
    assert "not" in str_replace_schema["properties"]["edits"]["items"]["properties"]["new_str"]
    anthropic.transform_schema(str_replace_schema)
    assert caller_anthropic_tool == original_caller_tool
    assert "oneOf" in str_replace_tool.tool_call_schema.model_json_schema()
    if isinstance(model, ClaudeChatModel):
        assert payload["tools"][-1]["cache_control"] == {"type": "ephemeral"}
