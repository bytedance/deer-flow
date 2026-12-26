"""Tests for shared assistant payload replay helpers."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage
from langchain_openai.chat_models.base import _convert_message_to_dict

from deerflow.models.assistant_payload_replay import (
    restore_additional_kwargs_field,
    restore_assistant_payloads,
    restore_reasoning_content,
)


def _restore_reasoning(payload_msg: dict, orig_msg: AIMessage) -> None:
    restore_additional_kwargs_field(payload_msg, orig_msg, "reasoning_content")


def test_restore_additional_kwargs_field_copies_present_values_only():
    payload_message = {"role": "assistant"}
    orig_message = AIMessage(
        content="answer",
        additional_kwargs={
            "reasoning_content": "",
            "ignored_none": None,
        },
    )

    restore_additional_kwargs_field(payload_message, orig_message, "reasoning_content")
    restore_additional_kwargs_field(payload_message, orig_message, "ignored_none")
    restore_additional_kwargs_field(payload_message, orig_message, "missing")

    assert payload_message == {"role": "assistant", "reasoning_content": ""}


def test_restore_reasoning_content_copies_reasoning_content():
    payload_message = {"role": "assistant"}
    orig_message = AIMessage(content="answer", additional_kwargs={"reasoning_content": "thought"})

    restore_reasoning_content(payload_message, orig_message)

    assert payload_message["reasoning_content"] == "thought"


def test_restore_assistant_payloads_matches_by_position_when_lengths_match():
    original_messages = [
        HumanMessage(content="question"),
        AIMessage(content="answer", additional_kwargs={"reasoning_content": "thought"}),
    ]
    payload_messages = [
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "answer"},
    ]

    restore_assistant_payloads(payload_messages, original_messages, _restore_reasoning)

    assert payload_messages[1]["reasoning_content"] == "thought"


def test_restore_assistant_payloads_fallback_matches_unique_content_signature():
    original_messages = [
        AIMessage(content="first", additional_kwargs={"reasoning_content": "first-thought"}),
        AIMessage(content="second", additional_kwargs={"reasoning_content": "second-thought"}),
    ]
    payload_messages = [{"role": "assistant", "content": "second"}]

    restore_assistant_payloads(payload_messages, original_messages, _restore_reasoning)

    assert payload_messages[0]["reasoning_content"] == "second-thought"


def test_restore_assistant_payloads_fallback_matches_unique_tool_call_signature():
    original_messages = [
        AIMessage(
            content="",
            additional_kwargs={"reasoning_content": "first-thought"},
            tool_calls=[{"id": "call_first", "name": "tool", "args": {}}],
        ),
        AIMessage(
            content="",
            additional_kwargs={"reasoning_content": "second-thought"},
            tool_calls=[{"id": "call_second", "name": "tool", "args": {}}],
        ),
    ]
    payload_messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_second", "type": "function", "function": {"name": "tool", "arguments": "{}"}}],
        }
    ]

    restore_assistant_payloads(payload_messages, original_messages, _restore_reasoning)

    assert payload_messages[0]["reasoning_content"] == "second-thought"


def test_restore_assistant_payloads_fallback_matches_structured_content_signature():
    original_messages = [
        AIMessage(
            content=[{"type": "text", "text": "first"}],
            additional_kwargs={"reasoning_content": "first-thought"},
        ),
        AIMessage(
            content=[{"type": "text", "text": "second"}],
            additional_kwargs={"reasoning_content": "second-thought"},
        ),
    ]
    payload_messages = [{"role": "assistant", "content": [{"text": "second", "type": "text"}]}]

    restore_assistant_payloads(payload_messages, original_messages, _restore_reasoning)

    assert payload_messages[0]["reasoning_content"] == "second-thought"


def test_restore_assistant_payloads_fallback_uses_order_when_signature_is_ambiguous():
    original_messages = [
        AIMessage(content="", additional_kwargs={"reasoning_content": "first-thought"}),
        AIMessage(content="", additional_kwargs={"reasoning_content": "second-thought"}),
    ]
    payload_messages = [{"role": "assistant", "content": ""}]

    restore_assistant_payloads(payload_messages, original_messages, _restore_reasoning)

    assert payload_messages[0]["reasoning_content"] == "first-thought"


def test_restore_assistant_payloads_fallback_uses_next_unused_when_ordinal_taken():
    # Serialization dropped a leading empty assistant message, so payload ordinals
    # no longer line up with the original AIMessage indices. The first payload
    # uniquely matches a non-ordinal index by signature, which leaves the later
    # ambiguous payload's exact ordinal index already used. It must still fall
    # back to the remaining unused AIMessage (scanning forward from the ordinal)
    # instead of silently dropping the field.
    original_messages = [
        AIMessage(content="", additional_kwargs={"reasoning_content": "dropped-thought"}),
        AIMessage(content="unique", additional_kwargs={"reasoning_content": "unique-thought"}),
        AIMessage(content="", additional_kwargs={"reasoning_content": "trailing-thought"}),
    ]
    payload_messages = [
        {"role": "assistant", "content": "unique"},
        {"role": "assistant", "content": ""},
    ]

    restore_assistant_payloads(payload_messages, original_messages, _restore_reasoning)

    assert payload_messages[0]["reasoning_content"] == "unique-thought"
    # Forward scan from the taken ordinal picks the trailing message, not the
    # dropped leading one (which a naive min-unused scan would wrongly select).
    assert payload_messages[1]["reasoning_content"] == "trailing-thought"


def test_restore_assistant_payloads_does_not_wrap_to_earlier_unused_message():
    original_messages = [
        HumanMessage(content="leading user"),
        AIMessage(content="", additional_kwargs={"reasoning_content": "dropped-leading-thought"}),
        AIMessage(content="unique", additional_kwargs={"reasoning_content": "unique-thought"}),
    ]
    payload_messages = [
        {"role": "assistant", "content": "unique"},
        {"role": "assistant", "content": ""},
    ]

    restore_assistant_payloads(payload_messages, original_messages, _restore_reasoning)

    assert payload_messages[0]["reasoning_content"] == "unique-thought"
    assert "reasoning_content" not in payload_messages[1]


def test_restore_assistant_payloads_matches_invalid_tool_calls_only_with_system_offset():
    first_ai = AIMessage(
        content="The model returned a malformed tool call that could not be executed. Please try again.",
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_invalid_first",
                "name": "write_file",
                "args": "{}",
                "error": "malformed json",
            }
        ],
        additional_kwargs={"reasoning_content": "first-invalid-thought"},
    )
    second_ai = AIMessage(
        content="The model returned a malformed tool call that could not be executed. Please try again.",
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_invalid_second",
                "name": "write_file",
                "args": "{}",
                "error": "malformed json",
            }
        ],
        additional_kwargs={"reasoning_content": "second-invalid-thought"},
    )
    empty_content_first = AIMessage(
        content="",
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_empty_first",
                "name": "bash",
                "args": "{}",
                "error": "malformed json",
            }
        ],
        additional_kwargs={"reasoning_content": "empty-first-thought"},
    )
    empty_content_second = AIMessage(
        content="",
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_empty_second",
                "name": "bash",
                "args": "{}",
                "error": "malformed json",
            }
        ],
        additional_kwargs={"reasoning_content": "empty-second-thought"},
    )

    payload_messages = [
        {"role": "system", "content": "Extra injected system prompt."},
        _convert_message_to_dict(second_ai),
        _convert_message_to_dict(empty_content_second),
    ]

    restore_assistant_payloads(
        payload_messages,
        [first_ai, second_ai, empty_content_first, empty_content_second],
        _restore_reasoning,
    )

    assert payload_messages[1]["reasoning_content"] == "second-invalid-thought"
    assert payload_messages[2]["reasoning_content"] == "empty-second-thought"


def test_restore_assistant_payloads_matches_mixed_valid_and_invalid_tool_calls_with_offset():
    valid_only = AIMessage(
        content="",
        tool_calls=[{"id": "call_valid_1", "name": "bash", "args": {}}],
        additional_kwargs={"reasoning_content": "valid-only-thought"},
    )
    mixed = AIMessage(
        content="",
        tool_calls=[{"id": "call_valid_1", "name": "bash", "args": {}}],
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_invalid_2",
                "name": "write_file",
                "args": "{}",
                "error": "malformed json",
            }
        ],
        additional_kwargs={"reasoning_content": "mixed-valid-invalid-thought"},
    )
    payload_messages = [
        {"role": "system", "content": "Extra injected system prompt."},
        _convert_message_to_dict(mixed),
    ]

    restore_assistant_payloads(payload_messages, [valid_only, mixed], _restore_reasoning)

    assert payload_messages[1]["reasoning_content"] == "mixed-valid-invalid-thought"


def test_restore_assistant_payloads_prefers_invalid_tool_calls_over_raw_additional_kwargs():
    stale_raw = AIMessage(
        content="",
        additional_kwargs={
            "reasoning_content": "stale-raw-thought",
            "tool_calls": [{"id": "call_raw_only", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
        },
    )
    structured_invalid = AIMessage(
        content="",
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_invalid_authoritative",
                "name": "write_file",
                "args": "{}",
                "error": "malformed json",
            }
        ],
        additional_kwargs={
            "reasoning_content": "authoritative-invalid-thought",
            "tool_calls": [{"id": "call_raw_shadowed", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
        },
    )
    malformed_raw_container = AIMessage(
        content="plain",
        additional_kwargs={"reasoning_content": "plain-thought", "tool_calls": "not-a-sequence"},
    )
    payload_messages = [
        {"role": "system", "content": "Extra injected system prompt."},
        _convert_message_to_dict(structured_invalid),
        {"role": "assistant", "content": "plain"},
    ]

    restore_assistant_payloads(
        payload_messages,
        [stale_raw, structured_invalid, malformed_raw_container],
        _restore_reasoning,
    )

    assert payload_messages[1]["reasoning_content"] == "authoritative-invalid-thought"
    assert payload_messages[2]["reasoning_content"] == "plain-thought"


def test_restore_assistant_payloads_matches_empty_block_list_content_with_tool_calls():
    first_ai = AIMessage(
        content=[],
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_list_first",
                "name": "write_file",
                "args": "{}",
                "error": "malformed json",
            }
        ],
        additional_kwargs={"reasoning_content": "first-list-thought"},
    )
    second_ai = AIMessage(
        content=[],
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_list_second",
                "name": "write_file",
                "args": "{}",
                "error": "malformed json",
            }
        ],
        additional_kwargs={"reasoning_content": "second-list-thought"},
    )
    payload_messages = [
        {"role": "system", "content": "Extra injected system prompt."},
        _convert_message_to_dict(second_ai),
    ]

    restore_assistant_payloads(payload_messages, [first_ai, second_ai], _restore_reasoning)

    assert payload_messages[1]["content"] is None
    assert payload_messages[1]["reasoning_content"] == "second-list-thought"


def test_restore_assistant_payloads_reused_id_with_stripped_blocks_and_empty_string():
    for stripped_block in (
        {"type": "thinking", "thinking": "Sydney hidden reasoning"},
        {"type": "tool_use", "id": "call_1", "name": "lookup", "input": {"city": "Sydney"}},
    ):
        sydney_ai = AIMessage(
            content=[stripped_block],
            tool_calls=[{"id": "call_1", "name": "lookup", "args": {"city": "Sydney"}}],
            additional_kwargs={"reasoning_content": "Sydney thought"},
        )
        london_ai = AIMessage(
            content="",
            tool_calls=[{"id": "call_1", "name": "lookup", "args": {"city": "London"}}],
            additional_kwargs={"reasoning_content": "London thought"},
        )
        payload_messages = [
            _convert_message_to_dict(sydney_ai),
            _convert_message_to_dict(london_ai),
        ]

        restore_assistant_payloads(payload_messages, [sydney_ai, london_ai], _restore_reasoning)

        assert payload_messages[0]["content"] is None
        assert payload_messages[1]["content"] is None
        assert payload_messages[0]["reasoning_content"] == "Sydney thought"
        assert payload_messages[1]["reasoning_content"] == "London thought"


def test_restore_assistant_payloads_flatten_text_blocks_aligns_reused_id_turns():
    first_ai = AIMessage(
        content=[{"type": "text", "text": "same"}],
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_0",
                "name": "lookup",
                "args": "{}",
                "error": "parse error",
            }
        ],
        additional_kwargs={"reasoning_content": "first thought"},
    )
    second_ai = AIMessage(
        content="same",
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "id": "call_0",
                "name": "lookup",
                "args": "{}",
                "error": "parse error",
            }
        ],
        additional_kwargs={"reasoning_content": "second thought"},
    )
    first_payload = _convert_message_to_dict(first_ai)
    # Mirror ChatDeepSeek._get_request_payload text-block flattening.
    first_payload["content"] = "".join(block.get("text", "") for block in first_payload["content"] if isinstance(block, dict) and block.get("type") == "text")
    payload_messages = [first_payload, _convert_message_to_dict(second_ai)]

    restore_assistant_payloads(
        payload_messages,
        [first_ai, second_ai],
        _restore_reasoning,
        flatten_text_blocks=True,
    )

    assert payload_messages[0]["reasoning_content"] == "first thought"
    assert payload_messages[1]["reasoning_content"] == "second thought"
