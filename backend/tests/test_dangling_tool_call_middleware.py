"""Tests for DanglingToolCallMiddleware."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

# Intentional private import: these tests lock the OpenAI serialization boundary
# that strict providers reject when assistant tool-call names or arguments are malformed.
from langchain_openai.chat_models.base import _convert_message_to_dict

from deerflow.agents.middlewares.dangling_tool_call_middleware import (
    DanglingToolCallMiddleware,
)


def _ai_with_tool_calls(tool_calls):
    return AIMessage(content="", tool_calls=tool_calls)


def _ai_with_invalid_tool_calls(invalid_tool_calls):
    return AIMessage(content="", tool_calls=[], invalid_tool_calls=invalid_tool_calls)


def _tool_msg(tool_call_id, name="test_tool"):
    return ToolMessage(content="result", tool_call_id=tool_call_id, name=name)


def _tc(name="bash", tc_id="call_1"):
    return {"name": name, "id": tc_id, "args": {}}


def _invalid_tc(name="write_file", tc_id="write_file:36", error="Failed to parse tool arguments: malformed JSON"):
    return {
        "type": "invalid_tool_call",
        "name": name,
        "id": tc_id,
        "args": '{"description":"write report","path":"/mnt/user-data/outputs/report.md","content":"bad {"json"}"}',
        "error": error,
    }


@pytest.mark.parametrize(
    "message",
    [
        AIMessage(content="Which directory?", invalid_tool_calls=[_invalid_tc("ask_clarification")]),
        AIMessage(content="partial answer", invalid_tool_calls=[_invalid_tc()]),
        AIMessage(content="", tool_calls=[_tc()], invalid_tool_calls=[_invalid_tc()]),
    ],
)
def test_invalid_only_guard_preserves_clarification_text_and_executable_calls(message):
    assert DanglingToolCallMiddleware().after_model({"messages": [message]}, None) is None


class TestBuildPatchedMessagesNoPatch:
    def test_empty_messages(self):
        mw = DanglingToolCallMiddleware()
        assert mw._build_patched_messages([]) is None

    def test_no_ai_messages(self):
        mw = DanglingToolCallMiddleware()
        msgs = [HumanMessage(content="hello")]
        assert mw._build_patched_messages(msgs) is None

    def test_ai_without_tool_calls(self):
        mw = DanglingToolCallMiddleware()
        msgs = [AIMessage(content="hello")]
        assert mw._build_patched_messages(msgs) is None

    def test_all_tool_calls_responded(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_1")]),
            _tool_msg("call_1", "bash"),
        ]
        assert mw._build_patched_messages(msgs) is None

    def test_valid_tool_call_names_are_sanitization_noop(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage(
                content="",
                tool_calls=[_tc("bash", "call_1")],
                additional_kwargs={
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "bash", "arguments": "{}"},
                        }
                    ]
                },
            ),
            _tool_msg("call_1", "bash"),
        ]

        assert mw._build_patched_messages(msgs) is None


class TestBuildPatchedMessagesPatching:
    def test_single_dangling_call(self):
        mw = DanglingToolCallMiddleware()
        msgs = [_ai_with_tool_calls([_tc("bash", "call_1")])]
        patched = mw._build_patched_messages(msgs)
        assert patched is not None
        assert len(patched) == 2
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].tool_call_id == "call_1"
        assert patched[1].status == "error"

    def test_multiple_dangling_calls_same_message(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_1"), _tc("read", "call_2")]),
        ]
        patched = mw._build_patched_messages(msgs)
        assert patched is not None
        # Original AI + 2 synthetic ToolMessages
        assert len(patched) == 3
        tool_msgs = [m for m in patched if isinstance(m, ToolMessage)]
        assert len(tool_msgs) == 2
        assert {tm.tool_call_id for tm in tool_msgs} == {"call_1", "call_2"}

    def test_patch_inserted_after_offending_ai_message(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            HumanMessage(content="hi"),
            _ai_with_tool_calls([_tc("bash", "call_1")]),
            HumanMessage(content="still here"),
        ]
        patched = mw._build_patched_messages(msgs)
        assert patched is not None
        # HumanMessage, AIMessage, synthetic ToolMessage, HumanMessage
        assert len(patched) == 4
        assert isinstance(patched[0], HumanMessage)
        assert isinstance(patched[1], AIMessage)
        assert isinstance(patched[2], ToolMessage)
        assert patched[2].tool_call_id == "call_1"
        assert isinstance(patched[3], HumanMessage)

    def test_mixed_responded_and_dangling(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_1"), _tc("read", "call_2")]),
            _tool_msg("call_1", "bash"),
        ]
        patched = mw._build_patched_messages(msgs)
        assert patched is not None
        synthetic = [m for m in patched if isinstance(m, ToolMessage) and m.status == "error"]
        assert len(synthetic) == 1
        assert synthetic[0].tool_call_id == "call_2"

    def test_multiple_ai_messages_each_patched(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_1")]),
            HumanMessage(content="next turn"),
            _ai_with_tool_calls([_tc("read", "call_2")]),
        ]
        patched = mw._build_patched_messages(msgs)
        assert patched is not None
        synthetic = [m for m in patched if isinstance(m, ToolMessage)]
        assert len(synthetic) == 2

    def test_synthetic_message_content(self):
        mw = DanglingToolCallMiddleware()
        msgs = [_ai_with_tool_calls([_tc("bash", "call_1")])]
        patched = mw._build_patched_messages(msgs)
        tool_msg = patched[1]
        assert "interrupted" in tool_msg.content.lower()
        assert tool_msg.name == "bash"

    def test_raw_provider_tool_calls_are_patched(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage(
                content="",
                tool_calls=[],
                additional_kwargs={
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "bash", "arguments": '{"command":"ls"}'},
                        }
                    ]
                },
            )
        ]
        patched = mw._build_patched_messages(msgs)
        assert patched is not None
        assert len(patched) == 2
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].tool_call_id == "call_1"
        assert patched[1].name == "bash"
        assert patched[1].status == "error"

    def test_empty_structured_tool_call_name_is_sanitized(self):
        mw = DanglingToolCallMiddleware()
        msgs = [_ai_with_tool_calls([_tc("", "empty_name_call")])]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[0].tool_calls[0]["name"] == "unknown_tool"
        payload = _convert_message_to_dict(patched[0])
        assert payload["tool_calls"][0]["function"]["name"] == "unknown_tool"
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].tool_call_id == "empty_name_call"
        assert patched[1].name == "unknown_tool"
        assert patched[1].status == "error"
        assert "name was missing or empty" in patched[1].content

    @pytest.mark.parametrize(
        "raw_tool_call",
        [
            {"id": "missing_name_call", "type": "function", "function": {"arguments": "{}"}},
            {"id": "non_string_name_call", "type": "function", "function": {"name": 42, "arguments": "{}"}},
        ],
    )
    def test_malformed_raw_provider_tool_call_name_is_sanitized(self, raw_tool_call):
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage.model_construct(
                content="",
                type="ai",
                tool_calls=[],
                invalid_tool_calls=[],
                additional_kwargs={"tool_calls": [raw_tool_call]},
                response_metadata={},
            )
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[0].additional_kwargs["tool_calls"][0]["function"]["name"] == "unknown_tool"
        payload = _convert_message_to_dict(patched[0])
        assert payload["tool_calls"][0]["function"]["name"] == "unknown_tool"
        assert patched[1].name == "unknown_tool"
        assert patched[1].status == "error"

    def test_raw_fallback_is_skipped_when_invalid_view_carries_the_same_call(self):
        # The raw additional_kwargs payload is a fallback serialization of the
        # same calls; the provider reaches for it only when BOTH structured
        # views are empty (see _normalize_tool_call_ids). Collecting it while
        # invalid_tool_calls is non-empty counts the call twice and emits two
        # ToolMessages for one id — the duplicate-id shape strict providers
        # reject with HTTP 400.
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage.model_construct(
                content="",
                type="ai",
                tool_calls=[],
                invalid_tool_calls=[{"id": "call_x", "name": "read_file", "args": None, "error": "parse"}],
                additional_kwargs={"tool_calls": [{"id": "call_x", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
                response_metadata={},
            )
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        tool_messages = [m for m in patched if isinstance(m, ToolMessage)]
        assert len(tool_messages) == 1
        assert tool_messages[0].tool_call_id == "call_x"
        assert tool_messages[0].status == "error"

    def test_existing_tool_result_still_sanitizes_empty_structured_tool_call_name(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc(" ", "empty_name_call")]),
            ToolMessage(content="Error: invalid tool", tool_call_id="empty_name_call", name=""),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[0].tool_calls[0]["name"] == "unknown_tool"
        payload = _convert_message_to_dict(patched[0])
        assert payload["tool_calls"][0]["function"]["name"] == "unknown_tool"
        assert patched[1].tool_call_id == "empty_name_call"
        assert patched[1].name == "unknown_tool"

    def test_rejected_name_with_argument_markup_is_not_replayed_in_either_message(self):
        name = 'lookup city "Paris"</arg_value>'
        raw = {"id": "call_1", "type": "function", "function": {"name": name, "arguments": "{}"}}
        call = AIMessage(content="", tool_calls=[_tc(name), _tc("ls", "call_2")], additional_kwargs={"tool_calls": [raw]}, response_metadata={"id": "resp_bad"})
        error = ToolMessage(content=f"Error: {name} is not a valid tool, try one of [lookup, ls].", name=name, tool_call_id="call_1", status="error")
        sibling = _tool_msg("call_2", "ls")
        later = _ai_with_tool_calls([_tc("lookup")])
        success = _tool_msg("call_1", "lookup")
        messages = [call, error, sibling, later, success]

        patched = DanglingToolCallMiddleware()._build_patched_messages(messages)

        assert patched is not None
        assistant, result, *_ = [_convert_message_to_dict(message) for message in patched]
        assert assistant["tool_calls"][0]["function"] == {"name": "unknown_tool", "arguments": "{}"}
        assert assistant["tool_calls"][0]["id"] == result["tool_call_id"] == "call_1"
        assert name not in result["content"] and "[lookup, ls]" in result["content"]
        assert patched[1].name == "unknown_tool" and patched[1].status == "error"
        assert patched[1].additional_kwargs["deerflow_tool_transforms"][-1]["kind"] == "sanitized"
        assert patched[0].additional_kwargs["tool_calls"][0]["function"]["name"] == "unknown_tool"
        assert "id" not in patched[0].response_metadata
        assert patched[0].tool_calls[1] == call.tool_calls[1]
        assert patched[2:] == [sibling, later, success]
        assert call.tool_calls[0]["name"] == raw["function"]["name"] == error.name == name
        assert name in error.content and not error.additional_kwargs and call.response_metadata["id"] == "resp_bad"

    @pytest.mark.parametrize("view", ["raw", "invalid", "responses"])
    def test_markup_in_rejected_name_is_removed_from_the_provider_view(self, view):
        name = "lookup<key>city</key>"
        if view == "raw":
            raw = {"id": "c", "type": "function", "function": {"name": name, "arguments": "{}"}}
            call = AIMessage.model_construct(content="", additional_kwargs={"tool_calls": [raw]})
        elif view == "invalid":
            call = _ai_with_invalid_tool_calls([_invalid_tc(name, "c")])
        else:
            block = {"type": "function_call", "id": "fc_1", "call_id": "c", "name": name, "arguments": "{}"}
            call = AIMessage(content=[block], tool_calls=[_tc(name, "c")])
        error = ToolMessage(content=f"Rejected {name}", name=name, tool_call_id="c", status="error")
        patched = DanglingToolCallMiddleware()._build_patched_messages([call, error])

        assert patched is not None
        assert name not in json.dumps([m.model_dump() for m in patched])
        assert _convert_message_to_dict(patched[0])["tool_calls"][0]["function"]["name"] == patched[1].name == "unknown_tool"

    @pytest.mark.parametrize(("name", "status"), [("ns.lookup:v2", "error"), ("lookup</value>", "success")])
    def test_ordinary_error_and_successful_tool_names_are_unchanged(self, name, status):
        call = _ai_with_tool_calls([_tc(name)])
        result = ToolMessage(content=f"{name} returned </value>", name=name, tool_call_id="call_1", status=status)
        assert DanglingToolCallMiddleware()._build_patched_messages([call, result]) is None

    def test_rejected_name_does_not_mask_a_sibling_sharing_its_id(self):
        name = "lookup</value>"
        call = _ai_with_tool_calls([_tc(name), _tc(name)])
        error = ToolMessage(content=f"Rejected {name}", name=name, tool_call_id="call_1", status="error")
        success = _tool_msg("call_1", name)
        assert DanglingToolCallMiddleware()._build_patched_messages([call, error, success]) is None

    def test_rejected_name_keeps_unrelated_error_blocks(self):
        name = "lookup</value>"
        diagnostic = {"type": "text", "text": "Access denied"}
        error = ToolMessage(content=[diagnostic, {"type": "text", "text": name}, name], name=name, tool_call_id="call_1", status="error")
        _, result = DanglingToolCallMiddleware()._build_patched_messages([_ai_with_tool_calls([_tc(name)]), error])
        assert result.content[0] == diagnostic
        assert name not in result.text and name in error.text

    def test_raw_provider_tool_call_empty_function_name_is_sanitized(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage(
                content="",
                tool_calls=[],
                additional_kwargs={
                    "tool_calls": [
                        {
                            "id": "raw_empty_name_call",
                            "type": "function",
                            "function": {"name": "", "arguments": "{}"},
                        }
                    ]
                },
            )
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        raw_tool_call = patched[0].additional_kwargs["tool_calls"][0]
        assert raw_tool_call["function"]["name"] == "unknown_tool"
        payload = _convert_message_to_dict(patched[0])
        assert payload["tool_calls"][0]["function"]["name"] == "unknown_tool"
        assert patched[1].tool_call_id == "raw_empty_name_call"
        assert patched[1].name == "unknown_tool"
        assert patched[1].status == "error"
        assert "name was missing or empty" in patched[1].content

    def test_valid_structured_call_with_empty_raw_provider_name_is_sanitized(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage.model_construct(
                content="",
                type="ai",
                tool_calls=[_tc("bash", "call_1")],
                invalid_tool_calls=[],
                additional_kwargs={
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "", "arguments": "{}"},
                        }
                    ]
                },
                response_metadata={},
            ),
            _tool_msg("call_1", "bash"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[0].tool_calls[0]["name"] == "bash"
        raw_tool_call = patched[0].additional_kwargs["tool_calls"][0]
        assert raw_tool_call["function"]["name"] == "unknown_tool"
        payload = _convert_message_to_dict(patched[0])
        assert payload["tool_calls"][0]["function"]["name"] == "bash"
        assert patched[1].tool_call_id == "call_1"
        assert patched[1].name == "bash"

    def test_empty_name_invalid_tool_call_uses_name_recovery_message(self):
        mw = DanglingToolCallMiddleware()
        msgs = [_ai_with_invalid_tool_calls([_invalid_tc(name="", tc_id="empty_invalid_call")])]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[1].tool_call_id == "empty_invalid_call"
        assert patched[1].name == "unknown_tool"
        assert "name was missing or empty" in patched[1].content
        assert "arguments were invalid" not in patched[1].content

    def test_issue_4172_mixed_tool_calls_serialize_with_valid_names_and_arguments(self):
        mw = DanglingToolCallMiddleware()
        invalid_args = '{"description": "读取CSV数据文件前部内容", "path": "/mnt/user-data/uploads/test2.csv"}}'
        ai_message = AIMessage(
            content="",
            tool_calls=[
                _tc("read_file", "valid_call"),
                _tc("", "empty_name_call"),
            ],
            invalid_tool_calls=[
                {
                    "type": "invalid_tool_call",
                    "id": "invalid_args_call",
                    "name": "read_file",
                    "args": invalid_args,
                    "error": None,
                }
            ],
        )
        msgs = [
            ai_message,
            _tool_msg("valid_call", "read_file"),
            ToolMessage(
                content="Error: invalid tool",
                tool_call_id="empty_name_call",
                name="",
                status="error",
            ),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        payload = _convert_message_to_dict(patched[0])
        assert all(call["function"]["name"] for call in payload["tool_calls"])
        assert [json.loads(call["function"]["arguments"]) for call in payload["tool_calls"]] == [
            {},
            {},
            {},
        ]
        assert ai_message.invalid_tool_calls[0]["args"] == invalid_args
        tool_messages = [message for message in patched if isinstance(message, ToolMessage)]
        assert [message.tool_call_id for message in tool_messages] == [
            "valid_call",
            "empty_name_call",
            "invalid_args_call",
        ]
        assert tool_messages[1].name == "unknown_tool"
        assert tool_messages[2].status == "error"

    def test_empty_name_and_malformed_arguments_in_invalid_tool_call_are_sanitized(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_invalid_tool_calls(
                [
                    _invalid_tc(
                        name="",
                        tc_id="empty_invalid_call",
                        error="Failed to parse tool arguments: malformed JSON",
                    )
                ]
            )
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        payload_call = _convert_message_to_dict(patched[0])["tool_calls"][0]
        assert payload_call["function"]["name"] == "unknown_tool"
        assert json.loads(payload_call["function"]["arguments"]) == {}

    @pytest.mark.parametrize(
        "arguments",
        [
            '{"path":"/tmp/data.csv"}}',
            None,
            '["not", "an", "object"]',
            {"path": "/tmp/data.csv"},
        ],
    )
    def test_raw_provider_tool_call_arguments_are_sanitized(self, arguments):
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage.model_construct(
                content="",
                type="ai",
                tool_calls=[],
                invalid_tool_calls=[],
                additional_kwargs={
                    "tool_calls": [
                        {
                            "id": "raw_invalid_args_call",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": arguments},
                        }
                    ]
                },
                response_metadata={},
            )
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        raw_arguments = patched[0].additional_kwargs["tool_calls"][0]["function"]["arguments"]
        assert json.loads(raw_arguments) == (arguments if isinstance(arguments, dict) else {})

    def test_valid_invalid_tool_call_arguments_are_sanitization_noop(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_invalid_tool_calls(
                [
                    {
                        "type": "invalid_tool_call",
                        "id": "valid_args_call",
                        "name": "read_file",
                        "args": '{"path": "/tmp/data.csv"}',
                        "error": "schema validation failed",
                    }
                ]
            ),
            _tool_msg("valid_args_call", "read_file"),
        ]

        assert mw._build_patched_messages(msgs) is None

    def test_non_adjacent_tool_result_is_moved_next_to_tool_call(self):
        middleware = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_1")]),
            HumanMessage(content="interruption"),
            _tool_msg("call_1", "bash"),
        ]
        patched = middleware._build_patched_messages(msgs)
        assert patched is not None
        assert isinstance(patched[0], AIMessage)
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].tool_call_id == "call_1"
        assert isinstance(patched[2], HumanMessage)

    def test_multiple_tool_results_stay_grouped_after_ai_tool_call(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_1"), _tc("read", "call_2")]),
            HumanMessage(content="interruption"),
            _tool_msg("call_2", "read"),
            _tool_msg("call_1", "bash"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert isinstance(patched[0], AIMessage)
        assert isinstance(patched[1], ToolMessage)
        assert isinstance(patched[2], ToolMessage)
        assert [patched[1].tool_call_id, patched[2].tool_call_id] == ["call_1", "call_2"]
        assert isinstance(patched[3], HumanMessage)

    def test_non_tool_message_inserted_between_partial_tool_results_is_regrouped(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_1"), _tc("read", "call_2")]),
            _tool_msg("call_1", "bash"),
            HumanMessage(content="interruption"),
            _tool_msg("call_2", "read"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert isinstance(patched[0], AIMessage)
        assert isinstance(patched[1], ToolMessage)
        assert isinstance(patched[2], ToolMessage)
        assert [patched[1].tool_call_id, patched[2].tool_call_id] == ["call_1", "call_2"]
        assert isinstance(patched[3], HumanMessage)

    def test_valid_adjacent_tool_results_are_unchanged(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage(content="", tool_calls=[_tc("bash", "call_1")], response_metadata={"id": "resp_valid"}),
            _tool_msg("call_1", "bash"),
            HumanMessage(content="next"),
        ]

        assert mw._build_patched_messages(msgs) is None
        assert msgs[0].response_metadata["id"] == "resp_valid"

    def test_reused_tool_call_ids_across_ai_turns_keep_their_own_tool_results(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            HumanMessage(content="summary", name="summary", additional_kwargs={"hide_from_ui": True}),
            _ai_with_tool_calls(
                [
                    _tc("web_search", "web_search:11"),
                    _tc("web_search", "web_search:12"),
                    _tc("web_search", "web_search:13"),
                ]
            ),
            _tool_msg("web_search:11", "web_search"),
            _tool_msg("web_search:12", "web_search"),
            _tool_msg("web_search:13", "web_search"),
            _ai_with_tool_calls(
                [
                    _tc("web_search", "web_search:9"),
                    _tc("web_search", "web_search:10"),
                    _tc("web_search", "web_search:11"),
                ]
            ),
            _tool_msg("web_search:9", "web_search"),
            _tool_msg("web_search:10", "web_search"),
            _tool_msg("web_search:11", "web_search"),
        ]

        assert mw._build_patched_messages(msgs) is None

    def test_reused_tool_call_id_patches_second_dangling_occurrence(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("web_search", "web_search:11")]),
            _tool_msg("web_search:11", "web_search"),
            _ai_with_tool_calls([_tc("web_search", "web_search:11")]),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].tool_call_id == "web_search:11"
        assert patched[1].status == "success"
        assert isinstance(patched[3], ToolMessage)
        assert patched[3].tool_call_id == "web_search:11"
        assert patched[3].status == "error"

    def test_reused_tool_call_id_result_answers_the_later_call_not_the_dangling_one(self):
        mw = DanglingToolCallMiddleware()
        result = _tool_msg("web_search:11", "web_search")
        msgs = [
            _ai_with_tool_calls([_tc("web_search", "web_search:11")]),
            _ai_with_tool_calls([_tc("web_search", "web_search:11")]),
            result,
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].tool_call_id == "web_search:11"
        assert patched[1].status == "error"
        assert patched[3] is result

    @pytest.mark.parametrize(("later_tool", "result_name"), [("ls", "ls"), ("bash", "bash"), ("ls", None)])
    def test_interrupted_call_does_not_take_a_later_turns_result_for_a_reused_id(self, later_tool, result_name):
        # Some providers number every response's calls from call_0. The first
        # turn was stopped while its call ran, so it has no stored result.
        mw = DanglingToolCallMiddleware()
        later_result = ToolMessage(content="report.pdf", tool_call_id="call_0", name=result_name)
        msgs = [
            HumanMessage(content="run the long job"),
            _ai_with_tool_calls([_tc("bash", "call_0")]),
            HumanMessage(content="never mind, list the files"),
            _ai_with_tool_calls([_tc(later_tool, "call_0")]),
            later_result,
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert [type(message).__name__ for message in patched] == ["HumanMessage", "AIMessage", "ToolMessage", "HumanMessage", "AIMessage", "ToolMessage"]
        assert patched[2].status == "error"
        assert patched[2].name == "bash"
        assert "interrupted" in patched[2].content
        assert patched[5] is later_result

    def test_every_later_turn_keeps_its_own_result_after_an_interrupted_reused_id(self):
        mw = DanglingToolCallMiddleware()
        results = [ToolMessage(content=f"listing {turn}", tool_call_id="call_0", name="ls") for turn in range(3)]
        msgs = [_ai_with_tool_calls([_tc("bash", "call_0")]), HumanMessage(content="list the files instead")]
        for result in results:
            msgs += [_ai_with_tool_calls([_tc("ls", "call_0")]), result]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[1].status == "error"
        assert patched[2:] == msgs[1:]

    @pytest.mark.parametrize("earlier_tool", ["bash", "ls"])
    def test_second_result_for_the_latest_call_is_not_given_to_an_earlier_interrupted_call(self, earlier_tool):
        # With the same tool name, a duplicate and a delayed result for the
        # interrupted call look alike, so the latest turn keeps ownership.
        mw = DanglingToolCallMiddleware()
        result = _tool_msg("call_0", "ls")
        duplicate = _tool_msg("call_0", "ls")
        msgs = [
            _ai_with_tool_calls([_tc(earlier_tool, "call_0")]),
            HumanMessage(content="next"),
            _ai_with_tool_calls([_tc("ls", "call_0")]),
            result,
            duplicate,
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[1].status == "error"
        assert patched[2:] == [msgs[1], msgs[2], result]
        assert not any(message is duplicate for message in patched)

    def test_delayed_result_named_for_an_earlier_tool_reaches_that_call(self):
        # Different tools reused call_0 and their results arrived out of order.
        mw = DanglingToolCallMiddleware()
        bash_result = ToolMessage(content="bash output", tool_call_id="call_0", name="bash")
        ls_result = ToolMessage(content="listing", tool_call_id="call_0", name="ls")
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_0")]),
            HumanMessage(content="next"),
            _ai_with_tool_calls([_tc("ls", "call_0")]),
            bash_result,
            ls_result,
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched == [msgs[0], bash_result, msgs[1], msgs[2], ls_result]

    def test_named_result_prefers_an_earlier_exact_call_over_a_later_unnamed_one(self):
        # A call that named no tool cannot rule a result out, but an exact name
        # match in an earlier turn is the stronger claim.
        mw = DanglingToolCallMiddleware()
        bash_result = ToolMessage(content="bash output", tool_call_id="call_0", name="bash")
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_0")]),
            HumanMessage(content="next"),
            _ai_with_tool_calls([_tc("", "call_0")]),
            bash_result,
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[1] is bash_result
        assert patched[4].status == "error"

    def test_delayed_named_result_answers_the_most_recent_earlier_call_with_its_name(self):
        mw = DanglingToolCallMiddleware()
        bash_result = ToolMessage(content="bash output", tool_call_id="call_0", name="bash")
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_0")]),
            HumanMessage(content="retry"),
            _ai_with_tool_calls([_tc("bash", "call_0")]),
            HumanMessage(content="list instead"),
            _ai_with_tool_calls([_tc("ls", "call_0")]),
            bash_result,
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[1].status == "error"
        assert patched[4] is bash_result
        assert patched[7].status == "error"

    def test_waiting_result_answers_a_later_call_that_named_no_tool(self):
        # A missing name on either side cannot contradict a pairing.
        mw = DanglingToolCallMiddleware()
        ls_result = ToolMessage(content="listing", tool_call_id="call_0", name="ls")
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_0")]),
            ToolMessage(content="bash output", tool_call_id="call_0", name="bash"),
            ls_result,
            _ai_with_tool_calls([_tc("", "call_0")]),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[-1].content == "listing"
        assert patched[-1].tool_call_id == "call_0"

    def test_unnamed_result_cannot_take_the_slot_of_a_named_result(self):
        mw = DanglingToolCallMiddleware()
        bash_result = ToolMessage(content="bash output", tool_call_id="call_0")
        ls_result = ToolMessage(content="listing", tool_call_id="call_0", name="ls")
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_0")]),
            HumanMessage(content="next"),
            _ai_with_tool_calls([_tc("ls", "call_0")]),
            bash_result,
            ls_result,
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched == [msgs[0], bash_result, msgs[1], msgs[2], ls_result]

    def test_delayed_sibling_results_keep_their_order_in_an_earlier_turn(self):
        mw = DanglingToolCallMiddleware()
        first = ToolMessage(content="first", tool_call_id="call_0", name="bash")
        second = ToolMessage(content="second", tool_call_id="call_0", name="bash")
        listing = ToolMessage(content="listing", tool_call_id="call_0", name="ls")
        msgs = [
            _ai_with_tool_calls([{"name": "bash", "id": "call_0", "args": {"command": "a"}}, {"name": "bash", "id": "call_0", "args": {"command": "b"}}]),
            HumanMessage(content="next"),
            _ai_with_tool_calls([_tc("ls", "call_0")]),
            first,
            second,
            listing,
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched == [msgs[0], first, second, msgs[1], msgs[2], listing]

    def test_call_without_a_tool_name_takes_the_name_of_its_result(self):
        # The answered call's result says it ran bash, so a later ls result is
        # not its duplicate and waits for the ls call.
        mw = DanglingToolCallMiddleware()
        bash_result = ToolMessage(content="bash output", tool_call_id="call_0", name="bash")
        ls_result = ToolMessage(content="listing", tool_call_id="call_0", name="ls")
        msgs = [
            _ai_with_tool_calls([_tc("", "call_0")]),
            bash_result,
            HumanMessage(content="next"),
            ls_result,
            _ai_with_tool_calls([_tc("ls", "call_0")]),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[1].content == "bash output"
        assert patched[3:] == [msgs[4], ls_result]

    def test_duplicate_of_a_result_for_a_call_without_a_tool_name_is_dropped(self):
        mw = DanglingToolCallMiddleware()
        duplicate = ToolMessage(content="bash output again", tool_call_id="call_0", name="bash")
        msgs = [
            _ai_with_tool_calls([_tc("", "call_0")]),
            ToolMessage(content="bash output", tool_call_id="call_0", name="bash"),
            duplicate,
            HumanMessage(content="next"),
            _ai_with_tool_calls([_tc("bash", "call_0")]),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[-1].status == "error"
        assert not any(message is duplicate for message in patched)

    def test_early_result_named_for_a_later_tool_survives_an_answered_reused_id(self):
        mw = DanglingToolCallMiddleware()
        bash_result = ToolMessage(content="bash output", tool_call_id="call_0", name="bash")
        ls_result = ToolMessage(content="listing", tool_call_id="call_0", name="ls")
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_0")]),
            bash_result,
            HumanMessage(content="next"),
            ls_result,
            _ai_with_tool_calls([_tc("ls", "call_0")]),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched == [msgs[0], bash_result, msgs[2], msgs[4], ls_result]

    def test_waiting_result_skips_a_later_call_whose_name_it_contradicts(self):
        mw = DanglingToolCallMiddleware()
        ls_result = ToolMessage(content="listing", tool_call_id="call_0", name="ls")
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_0")]),
            ToolMessage(content="bash output", tool_call_id="call_0", name="bash"),
            ls_result,
            _ai_with_tool_calls([_tc("bash", "call_0")]),
            _ai_with_tool_calls([_tc("ls", "call_0")]),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[:3] == [msgs[0], msgs[1], msgs[3]]
        assert patched[3].name == "bash" and patched[3].status == "error"
        assert patched[4:] == [msgs[4], ls_result]

    def test_duplicate_result_for_an_answered_call_does_not_answer_a_later_call(self):
        mw = DanglingToolCallMiddleware()
        duplicate = ToolMessage(content="bash output again", tool_call_id="call_0", name="bash")
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_0")]),
            ToolMessage(content="bash output", tool_call_id="call_0", name="bash"),
            duplicate,
            HumanMessage(content="next"),
            _ai_with_tool_calls([_tc("bash", "call_0")]),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[4].status == "error"
        assert not any(message is duplicate for message in patched)

    def test_delayed_result_still_finds_its_call_when_a_later_turn_reuses_another_id(self):
        mw = DanglingToolCallMiddleware()
        later_result = _tool_msg("call_0", "ls")
        delayed_result = _tool_msg("call_1", "read_file")
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_0"), _tc("read_file", "call_1")]),
            HumanMessage(content="interruption"),
            _ai_with_tool_calls([_tc("ls", "call_0")]),
            later_result,
            delayed_result,
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[1].tool_call_id == "call_0"
        assert patched[1].status == "error"
        assert patched[2] is delayed_result
        assert patched[3:] == [msgs[1], msgs[2], later_result]

    def test_results_for_an_id_repeated_in_one_message_pair_in_storage_order(self):
        mw = DanglingToolCallMiddleware()
        first = ToolMessage(content="first", tool_call_id="dup", name="bash")
        second = ToolMessage(content="second", tool_call_id="dup", name="bash")
        msgs = [_ai_with_tool_calls([_tc("bash", "dup"), _tc("bash", "dup")]), first, second]

        assert mw._build_patched_messages(msgs) is None

    @pytest.mark.parametrize("result_name", ["bash", None])
    def test_result_stored_before_its_call_still_pairs_with_that_call(self, result_name):
        mw = DanglingToolCallMiddleware()
        early_result = ToolMessage(content="result", tool_call_id="call_1", name=result_name)
        msgs = [
            HumanMessage(content="start"),
            early_result,
            _ai_with_tool_calls([_tc("bash", "call_1")]),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched == [msgs[0], msgs[2], early_result]

    def test_tool_results_are_grouped_with_their_own_ai_turn_across_multiple_ai_messages(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_1")]),
            HumanMessage(content="interruption"),
            _ai_with_tool_calls([_tc("read", "call_2")]),
            _tool_msg("call_1", "bash"),
            _tool_msg("call_2", "read"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert isinstance(patched[0], AIMessage)
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].tool_call_id == "call_1"
        assert isinstance(patched[2], HumanMessage)
        assert isinstance(patched[3], AIMessage)
        assert isinstance(patched[4], ToolMessage)
        assert patched[4].tool_call_id == "call_2"

    def test_orphan_tool_message_is_dropped_during_grouping(self):
        """An orphan ToolMessage — one whose tool_call_id has no matching AIMessage
        tool_call — is dropped from the patched output.

        Behavior intentionally changed: strict OpenAI-compatible providers reject a
        ToolMessage that does not follow an assistant tool_call, so an orphan left
        over from interruption/compaction must not be forwarded.
        """
        mw = DanglingToolCallMiddleware()
        orphan = _tool_msg("orphan_call", "orphan")
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_1")]),
            orphan,
            HumanMessage(content="interruption"),
            _tool_msg("call_1", "bash"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        # The orphan is dropped; call_1's result is regrouped right after its AIMessage.
        assert isinstance(patched[0], AIMessage)
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].tool_call_id == "call_1"
        assert isinstance(patched[2], HumanMessage)
        assert orphan not in patched
        assert patched.count(orphan) == 0
        assert len(patched) == 3

    def test_leading_orphan_tool_message_is_dropped(self):
        """A ToolMessage that leads the transcript with no preceding tool_call is an
        orphan and must be dropped (leaving a valid grouped transcript)."""
        mw = DanglingToolCallMiddleware()
        leading_orphan = _tool_msg("stale_call", "stale")
        msgs = [
            leading_orphan,
            _ai_with_tool_calls([_tc("bash", "call_1")]),
            _tool_msg("call_1", "bash"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert leading_orphan not in patched
        assert isinstance(patched[0], AIMessage)
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].tool_call_id == "call_1"
        assert len(patched) == 2

    def test_tool_call_id_none_orphan_is_dropped(self):
        """A ToolMessage whose tool_call_id is None is always an orphan —
        no valid tool call uses ``None`` as its id — and must be dropped."""
        mw = DanglingToolCallMiddleware()
        # Use model_construct to bypass pydantic validation (ToolMessage requires
        # a string tool_call_id at construction, but a corrupt serialized payload
        # or edge-case provider could still produce None at runtime).
        none_id_orphan = ToolMessage.model_construct(content="ghost", tool_call_id=None)
        msgs = [
            _ai_with_tool_calls([_tc("bash", "call_1")]),
            none_id_orphan,
            _tool_msg("call_1", "bash"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert none_id_orphan not in patched
        assert len(patched) == 2
        assert isinstance(patched[0], AIMessage)
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].tool_call_id == "call_1"

    def test_invalid_tool_call_is_patched(self):
        mw = DanglingToolCallMiddleware()
        msgs = [_ai_with_invalid_tool_calls([_invalid_tc()])]
        patched = mw._build_patched_messages(msgs)
        assert patched is not None
        assert len(patched) == 2
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].tool_call_id == "write_file:36"
        assert patched[1].name == "write_file"
        assert patched[1].status == "error"
        assert "write_file failed before execution" in patched[1].content
        assert "no file was written" in patched[1].content
        assert "very large Markdown file in a single tool call" in patched[1].content
        assert "Do not retry the same large `write_file` payload" in patched[1].content
        assert "split the file into smaller sections" in patched[1].content
        assert "normal assistant text" in patched[1].content
        assert "Failed to parse tool arguments" in patched[1].content
        assert 'bad {"json"}' not in patched[1].content

    def test_non_write_file_invalid_tool_call_uses_generic_recovery_message(self):
        mw = DanglingToolCallMiddleware()
        msgs = [_ai_with_invalid_tool_calls([_invalid_tc(name="search", tc_id="search:1")])]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[1].tool_call_id == "search:1"
        assert patched[1].name == "search"
        assert "arguments were invalid" in patched[1].content
        assert "Failed to parse tool arguments" in patched[1].content
        assert "write_file failed before execution" not in patched[1].content

    def test_valid_and_invalid_tool_calls_are_both_patched(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage(
                content="",
                tool_calls=[_tc("bash", "call_1")],
                invalid_tool_calls=[_invalid_tc()],
            )
        ]
        patched = mw._build_patched_messages(msgs)
        assert patched is not None
        tool_msgs = [m for m in patched if isinstance(m, ToolMessage)]
        assert len(tool_msgs) == 2
        assert {tm.tool_call_id for tm in tool_msgs} == {"call_1", "write_file:36"}

    def test_invalid_tool_call_already_responded_is_sanitized_without_placeholder(self):
        mw = DanglingToolCallMiddleware()
        ai_message = _ai_with_invalid_tool_calls([_invalid_tc()])
        tool_message = _tool_msg("write_file:36", "write_file")
        msgs = [
            ai_message,
            tool_message,
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert patched[1] is tool_message
        assert json.loads(_convert_message_to_dict(patched[0])["tool_calls"][0]["function"]["arguments"]) == {}
        assert ai_message.invalid_tool_calls[0]["args"] == _invalid_tc()["args"]

    @pytest.mark.parametrize("raw_container", [42, "not-a-list", {"id": "not-a-list"}])
    def test_non_list_raw_tool_calls_container_is_stripped_without_error(self, raw_container):
        mw = DanglingToolCallMiddleware()
        patched = mw._build_patched_messages([AIMessage(content="corrupted container", additional_kwargs={"tool_calls": raw_container})])

        assert patched is not None
        assert len(patched) == 1
        assert "tool_calls" not in patched[0].additional_kwargs
        assert "tool_calls" not in _convert_message_to_dict(patched[0])

    @pytest.mark.parametrize(
        "malformed_raw_calls",
        [
            [{"id": "oops", "type": "function", "function": None}],
            [{"id": "oops"}],
            [{"id": "oops", "type": "custom", "function": {"name": "bash", "arguments": "{}"}}],
        ],
    )
    def test_malformed_raw_tool_calls_dropped_along_with_orphan_results(self, malformed_raw_calls):
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage.model_construct(content="malformed raw call", additional_kwargs={"tool_calls": malformed_raw_calls}),
            ToolMessage(content="stale result", tool_call_id="oops", name="bash"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert len(patched) == 1
        assert isinstance(patched[0], AIMessage)
        assert "tool_calls" not in patched[0].additional_kwargs
        assert "tool_calls" not in _convert_message_to_dict(patched[0])

    def test_mixed_valid_and_malformed_entries_strip_bad_siblings_before_pairing(self):
        mw = DanglingToolCallMiddleware()
        mixed_invalid = AIMessage.model_construct(
            content="",
            invalid_tool_calls=[_invalid_tc(tc_id="call_valid_invalid"), None, {"id": "missing_name_and_args"}, {"id": "missing_args", "name": "write_file"}],
        )
        mixed_raw = AIMessage.model_construct(
            content="",
            additional_kwargs={
                "tool_calls": [
                    {"id": "call_valid_raw", "type": "function", "function": {"name": "lookup", "arguments": "{}"}},
                    None,
                    {"id": "oops", "type": "function", "function": None},
                    {"id": "only_id"},
                ]
            },
        )
        mixed_struct = AIMessage.model_construct(content="", tool_calls=[_tc("bash", "call_valid_struct"), None, {"id": "bad_struct"}])

        for ai_msg, expected_id in (
            (mixed_invalid, "call_valid_invalid"),
            (mixed_raw, "call_valid_raw"),
            (mixed_struct, "call_valid_struct"),
        ):
            patched = mw._build_patched_messages([ai_msg])
            assert patched is not None
            assert len(patched) == 2
            assert [tc["id"] for tc in _convert_message_to_dict(patched[0])["tool_calls"]] == [expected_id]
            assert isinstance(patched[1], ToolMessage)
            assert patched[1].tool_call_id == expected_id


class TestMalformedToolCallIdRecovery:
    """Empty/missing tool-call ids get the same recovery as empty names (#4008).

    A provider that omits the id parses into a well-formed ``tool_calls`` entry with
    ``id=""``/``None``, so these reach the middleware through the normal path.
    """

    @pytest.mark.parametrize("tc_id", ["", "   ", None])
    def test_malformed_structured_tool_call_id_is_normalized(self, tc_id):
        mw = DanglingToolCallMiddleware()
        msgs = [_ai_with_tool_calls([_tc("bash", tc_id)])]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        normalized_id = patched[0].tool_calls[0]["id"]
        assert normalized_id
        assert normalized_id.strip()
        payload = _convert_message_to_dict(patched[0])
        assert payload["tool_calls"][0]["id"] == normalized_id
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].tool_call_id == normalized_id
        assert patched[1].status == "error"

    def test_empty_tool_call_id_keeps_its_paired_tool_result(self):
        """The destructive case: the result exists, so it must survive and stay paired.

        Without id normalization the empty id never enters the pairing set, so the
        real result is dropped as an orphan while the AIMessage keeps ``id=""``.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", "")]),
            ToolMessage(content="REAL RESULT", tool_call_id="", name="bash"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert len(patched) == 2
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].content == "REAL RESULT"
        assert patched[1].tool_call_id == patched[0].tool_calls[0]["id"]
        assert patched[1].status != "error"

    def test_multiple_empty_ids_get_distinct_ids_and_pair_in_order(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", ""), _tc("ls", "")]),
            ToolMessage(content="first", tool_call_id="", name="bash"),
            ToolMessage(content="second", tool_call_id="", name="ls"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        first_id, second_id = (tc["id"] for tc in patched[0].tool_calls)
        assert first_id != second_id
        assert [m.content for m in patched[1:]] == ["first", "second"]
        assert [m.tool_call_id for m in patched[1:]] == [first_id, second_id]

    @pytest.mark.parametrize(
        ("calls", "result_names", "expected"),
        [
            (["bash", "ls"], [None, "bash"], ["second", "first"]),
            (["", "ls"], [None, "bash"], ["second", "first"]),
            (["bash", "ls", "grep"], [None, "ls", "bash"], ["third", "second", "first"]),
            (["bash", "bash", "ls"], [None, None, "bash"], ["first", "third", "second"]),
            (["bash", "bash", "ls"], [None, "ls", "bash"], ["first", "third", "second"]),
        ],
    )
    def test_idless_results_reserve_named_calls_before_using_position(self, calls, result_names, expected):
        messages = [
            _ai_with_tool_calls([_tc(name, "") for name in calls]),
            *(ToolMessage(content=text, tool_call_id="", name=name) for text, name in zip(("first", "second", "third"), result_names, strict=False)),
        ]
        patched = DanglingToolCallMiddleware()._build_patched_messages(messages)

        assert patched is not None
        assistant, *results = [_convert_message_to_dict(message) for message in patched]
        assert [result["content"] for result in results] == expected
        assert [result["tool_call_id"] for result in results] == [call["id"] for call in assistant["tool_calls"]]
        assert all(call["id"] == "" for call in messages[0].tool_calls)
        assert all(result.tool_call_id == "" for result in messages[1:])

    @pytest.mark.parametrize("calls", [["bash", "ls"], ["bash", "ls", "grep"]])
    def test_conflicting_results_do_not_justify_positional_pairing(self, calls):
        messages = [
            _ai_with_tool_calls([_tc(name, "") for name in calls]),
            ToolMessage(content="ambiguous", tool_call_id=""),
            ToolMessage(content="shell output", tool_call_id="", name="bash"),
            ToolMessage(content="duplicate", tool_call_id="", name="bash"),
        ]
        _, shell, *remaining = DanglingToolCallMiddleware()._build_patched_messages(messages)
        assert shell.content == "shell output"
        assert all(result.status == "error" for result in remaining)

    @pytest.mark.parametrize("prefix_id", ["resp_earlier", "msg_earlier"])
    def test_responses_replays_repaired_pairs_without_resuming_the_original_turn(self, prefix_id):
        from langchain_openai import ChatOpenAI

        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", use_responses_api=True, use_previous_response_id=True)
        messages = [
            AIMessage(content="earlier", response_metadata={"id": prefix_id}),
            AIMessage(content="legacy").model_copy(update={"response_metadata": ["legacy"]}),
            AIMessage(content="", tool_calls=[_tc("bash", ""), _tc("ls", "")], response_metadata={"id": "resp_latest"}),
            ToolMessage(content="listing", tool_call_id=""),
            ToolMessage(content="shell output", tool_call_id="", name="bash"),
            AIMessage(content="later reply", response_metadata={"id": "resp_later", "model_name": "gpt-4.1"}),
            HumanMessage(content="continue"),
        ]
        patched = DanglingToolCallMiddleware()._build_patched_messages(messages)
        payload = model._get_request_payload(patched)
        if prefix_id == "resp_earlier":
            assert payload["previous_response_id"] == prefix_id
        else:
            assert "previous_response_id" not in payload
        assert patched[0] is messages[0]
        assert patched[1].response_metadata == {}
        assert messages[1].response_metadata == ["legacy"]
        assert patched[-2].response_metadata == {"model_name": "gpt-4.1"}
        calls = [item["call_id"] for item in payload["input"] if item.get("type") == "function_call"]
        outputs = [(item["call_id"], item["output"]) for item in payload["input"] if item.get("type") == "function_call_output"]
        assert outputs == [(calls[0], "shell output"), (calls[1], "listing")]
        assert model._get_request_payload(messages)["previous_response_id"] == "resp_later"
        assert messages[2].response_metadata["id"] == "resp_latest"

    @pytest.mark.parametrize("metadata", [["legacy"], None, {"id": 42, "model_name": "legacy"}])
    def test_repaired_history_handles_malformed_response_metadata(self, metadata):
        from langchain_openai import ChatOpenAI

        call = _ai_with_tool_calls([_tc("ls", "")]).model_copy(update={"response_metadata": metadata})
        patched = DanglingToolCallMiddleware()._build_patched_messages([call])

        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", use_responses_api=True, use_previous_response_id=True)
        payload = model._get_request_payload(patched)
        assert "previous_response_id" not in payload
        request_call, output = payload["input"]
        assert request_call["call_id"] == output["call_id"]
        assert call.response_metadata == metadata

    @pytest.mark.parametrize("change", ["placeholder", "orphan", "regroup"])
    def test_replay_starts_at_first_changed_message(self, change):
        prefix = AIMessage(content="before", response_metadata={"id": "resp_prefix"})
        later = AIMessage(content="after", response_metadata={"id": "resp_later"})
        call = _ai_with_tool_calls([_tc("ls", "call_1")])
        result = _tool_msg("call_1", "ls")
        edit = {"placeholder": [call], "orphan": [result], "regroup": [call, HumanMessage(content="note"), result]}[change]

        patched = DanglingToolCallMiddleware()._build_patched_messages([prefix, *edit, later])
        assert patched[0] is prefix
        assert "id" not in patched[-1].response_metadata
        assert later.response_metadata["id"] == "resp_later"

    def test_empty_id_invalid_tool_call_is_normalized(self):
        mw = DanglingToolCallMiddleware()
        msgs = [_ai_with_invalid_tool_calls([_invalid_tc(tc_id="")])]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        normalized_id = patched[0].invalid_tool_calls[0]["id"]
        assert normalized_id
        payload = _convert_message_to_dict(patched[0])
        assert payload["tool_calls"][0]["id"] == normalized_id
        assert patched[1].tool_call_id == normalized_id

    def test_empty_id_raw_provider_tool_call_is_normalized(self):
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage.model_construct(
                content="",
                type="ai",
                tool_calls=[],
                invalid_tool_calls=[],
                additional_kwargs={"tool_calls": [{"id": "", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
                response_metadata={},
            )
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        normalized_id = patched[0].additional_kwargs["tool_calls"][0]["id"]
        assert normalized_id
        payload = _convert_message_to_dict(patched[0])
        assert payload["tool_calls"][0]["id"] == normalized_id
        assert patched[1].tool_call_id == normalized_id

    def test_only_the_serialized_view_of_a_call_gets_a_recovered_id(self):
        """When both views of one call are present, only the read one is relabelled.

        ``_message_tool_calls`` and the OpenAI serializer both prefer structured
        tool_calls and ignore the raw payload while they coexist. Relabelling raw here
        would invent a *second* id for a call that already got one, so the two views of
        the same call would disagree; the raw ids cannot simply be copied from
        structured either, since a partially-parsed turn splits calls across
        ``invalid_tool_calls`` and breaks positional alignment.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage.model_construct(
                content="",
                type="ai",
                tool_calls=[_tc("bash", "")],
                invalid_tool_calls=[],
                additional_kwargs={"tool_calls": [{"id": "", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
                response_metadata={},
            )
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        recovered_id = patched[0].tool_calls[0]["id"]
        assert recovered_id
        payload = _convert_message_to_dict(patched[0])
        assert payload["tool_calls"][0]["id"] == recovered_id
        assert patched[1].tool_call_id == recovered_id
        # The unread view keeps the provider's value rather than a second invented id.
        assert patched[0].additional_kwargs["tool_calls"][0]["id"] == ""
        # ...which is only safe while the serializer ignores raw once structured exists.
        # If that ever changes, the id="" above would ride onto the wire as a second
        # tool_calls entry and cause the 400 this recovery exists to prevent.
        assert len(payload["tool_calls"]) == 1

    def test_raw_view_shadowed_by_invalid_calls_gets_no_placeholder(self):
        """A shadowed raw payload is not a call of its own, so it is owed no placeholder.

        ``_convert_message_to_dict`` serializes ``tool_calls + invalid_tool_calls`` and
        reaches for the raw ``additional_kwargs`` view only in its ``elif`` — i.e. never
        while *either* structured view is non-empty. Relabelling raw here would mint a
        second id for a call the provider never sees, and that id's placeholder would
        reach the wire as a tool result with no matching tool_call: the exact HTTP 400
        this middleware exists to prevent. Sibling of
        ``test_only_the_serialized_view_of_a_call_gets_a_recovered_id`` — there the
        shadowing view is ``tool_calls``, here it is ``invalid_tool_calls``.

        This is the realistic malformed-``write_file`` shape (#2894): LangChain parks the
        parse failure in ``invalid_tool_calls`` while the raw payload stays in
        ``additional_kwargs``, so both views describe one call.
        """
        mw = DanglingToolCallMiddleware()
        bad_args = '{"path": "/mnt/user-data/outputs/report.md", "content": "## Report {"'
        msgs = [
            AIMessage.model_construct(
                content="",
                type="ai",
                tool_calls=[],
                invalid_tool_calls=[{"name": "write_file", "args": bad_args, "id": "", "error": "Unterminated string"}],
                additional_kwargs={"tool_calls": [{"id": "", "type": "function", "function": {"name": "write_file", "arguments": bad_args}}]},
                response_metadata={},
            ),
            ToolMessage(content="REAL RESULT", tool_call_id="", name="write_file"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        # Assert on the serialized request, because that is where a strict provider rejects.
        wire = [_convert_message_to_dict(m) for m in patched]
        call_ids = [tc["id"] for m in wire if m["role"] == "assistant" for tc in m.get("tool_calls", [])]
        result_ids = [m["tool_call_id"] for m in wire if m["role"] == "tool"]
        assert [i for i in result_ids if i not in call_ids] == []
        assert len(call_ids) == 1
        assert result_ids == call_ids
        assert patched[1].content == "REAL RESULT"

    def test_none_id_call_reclaims_its_own_none_id_result(self):
        """A ``None``-id result is an orphan only when no call used ``None`` as its id.

        Sibling of ``test_tool_call_id_none_orphan_is_dropped``: there the call's id is
        valid, so the result stays an orphan. Here the call itself carries the ``None``
        id, so the result is its own and must follow the call to its recovered id
        instead of being dropped. Both are reachable only from a corrupt serialized
        payload, which is why the ToolMessage is built with ``model_construct``.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", None)]),
            ToolMessage.model_construct(content="REAL RESULT", tool_call_id=None),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert len(patched) == 2
        assert isinstance(patched[1], ToolMessage)
        assert patched[1].content == "REAL RESULT"
        assert patched[1].tool_call_id == patched[0].tool_calls[0]["id"]

    def test_dangling_call_does_not_consume_a_later_turns_result(self):
        """A result answers the turn that issued it, never an earlier dangling call.

        Malformed originals are all equally empty, so pairing on the original id alone
        lets the first empty-id call claim a later turn's result: the real result is
        served to the wrong call while the call that actually ran gets the placeholder.
        The retried tool shares the interrupted one's name — the realistic shape, and
        the one where nothing but document order can tell the two turns apart.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", "")]),  # interrupted: never produced a result
            _ai_with_tool_calls([_tc("bash", "")]),  # retried, and this one ran
            ToolMessage(content="REAL RESULT", tool_call_id="", name="bash"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        interrupted_call, interrupted_result, retried_call, retried_result = patched
        assert interrupted_result.tool_call_id == interrupted_call.tool_calls[0]["id"]
        assert interrupted_result.status == "error"
        assert retried_result.tool_call_id == retried_call.tool_calls[0]["id"]
        assert retried_result.content == "REAL RESULT"

    def test_orphan_result_is_not_adopted_by_a_later_malformed_call(self):
        """An orphan malformed result stays an orphan and is dropped.

        A result whose originating AIMessage is gone (e.g. dropped by summarization)
        has no call to return to. Pairing on the original id alone lets a *later*
        malformed call adopt it, resurrecting a stale result as the answer to a call
        that never produced it — and swallowing the placeholder that call is owed.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            ToolMessage(content="STALE ORPHAN", tool_call_id="", name="search"),
            HumanMessage(content="continue"),
            _ai_with_tool_calls([_tc("write_file", "")]),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert all(getattr(m, "content", None) != "STALE ORPHAN" for m in patched)
        human, write_call, write_result = patched
        assert isinstance(human, HumanMessage)
        assert write_result.tool_call_id == write_call.tool_calls[0]["id"]
        assert write_result.status == "error"

    def test_sibling_call_does_not_consume_its_neighbours_result(self):
        """Parallel calls in one turn: the result goes to the sibling that ran.

        Interrupting one of several parallel calls is this middleware's own trigger,
        and within a turn the empty originals cannot tell the siblings apart either.
        The result's name can, so it must not be handed to whichever sibling is first.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("search", ""), _tc("write_file", "")]),
            ToolMessage(content="REAL RESULT", tool_call_id="", name="write_file"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        search_id, write_id = (tc["id"] for tc in patched[0].tool_calls)
        results = {m.tool_call_id: m for m in patched[1:]}
        assert results[write_id].content == "REAL RESULT"
        assert results[search_id].status == "error"

    def test_nameless_result_is_dropped_when_several_siblings_are_eligible(self):
        """With nothing to tell two malformed siblings apart, the result names neither.

        ``ToolMessage.name`` is optional, and a missing name cannot contradict any call,
        so every open call in the turn stays eligible. Handing the result to whichever
        sibling comes first is a guess: the interrupted call may be the first one, which
        would serve a real result to the wrong call and give the one that actually ran a
        placeholder — the same corruption as the cross-turn case, inside one turn.
        Position cannot break the tie here either: one call has no result at all, so the
        two no longer line up.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("search", ""), _tc("write_file", "")]),
            ToolMessage.model_construct(content="REAL RESULT", tool_call_id="", name=None),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert all(getattr(m, "content", None) != "REAL RESULT" for m in patched)
        assert [m.status for m in patched[1:]] == ["error", "error"]

    def test_identical_parallel_calls_pair_with_their_results_in_order(self):
        """Indistinguishable siblings that all answered are paired by position.

        Two ``bash`` calls cannot be told apart by name, so a per-result "claim only a
        unique candidate" rule would drop *both* real results and report two interrupted
        calls. Position is real evidence precisely because nothing is missing: LangGraph's
        ``ToolNode`` builds these results with ``asyncio.gather`` / ``executor.map`` over
        ``tool_calls``, which yield in input order regardless of completion order, so a
        fully answered turn lines up by construction. Contrast the test above, where one
        call is unanswered and that alignment is gone.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", ""), _tc("bash", "")]),
            ToolMessage(content="RESULT A", tool_call_id="", name="bash"),
            ToolMessage(content="RESULT B", tool_call_id="", name="bash"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        first_id, second_id = (tc["id"] for tc in patched[0].tool_calls)
        assert [m.tool_call_id for m in patched[1:]] == [first_id, second_id]
        assert [m.content for m in patched[1:]] == ["RESULT A", "RESULT B"]

    def test_identical_parallel_calls_drop_a_lone_ambiguous_result(self):
        """Position is only evidence while the turn is fully answered.

        Same two indistinguishable ``bash`` calls, but one result: the alignment that
        justifies pairing by position no longer holds, and the name cannot narrow the
        pair either, so there is no evidence tying the result to a call. Guards against
        the positional tie-break widening into a first-sibling default.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", ""), _tc("bash", "")]),
            ToolMessage(content="LONE RESULT", tool_call_id="", name="bash"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert all(getattr(m, "content", None) != "LONE RESULT" for m in patched)
        assert [m.status for m in patched[1:]] == ["error", "error"]

    def test_result_naming_no_call_is_dropped_rather_than_misattributed(self):
        """An unattributable result is dropped, not repurposed.

        When the name matches no open call there is no evidence tying the result to
        any of them. Dropping it is what it already gets today; handing it to an
        arbitrary call would invent a pairing and corrupt the transcript instead.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("search", ""), _tc("write_file", "")]),
            ToolMessage(content="RESULT OF NEITHER", tool_call_id="", name="grep"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        assert all(getattr(m, "content", None) != "RESULT OF NEITHER" for m in patched)
        assert [m.status for m in patched[1:]] == ["error", "error"]

    def test_valid_ids_are_left_byte_for_byte_unchanged(self):
        """Delta-set guard: normalization must only fire on malformed ids.

        A valid id is matched against ``ToolMessage.tool_call_id`` verbatim, so
        rewriting (e.g. stripping) one would break pairing that works today. The
        malformed sibling is what makes this assert on the patched output rather than
        on the no-op path: with only the whitespace id present the transcript is fully
        responded, ``_build_patched_messages`` returns ``None``, and the guarantee is
        never actually exercised through the rewriting code.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            _ai_with_tool_calls([_tc("bash", " call_1 "), _tc("ls", "")]),
            ToolMessage(content="result", tool_call_id=" call_1 ", name="bash"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        kept_id, recovered_id = (tc["id"] for tc in patched[0].tool_calls)
        assert kept_id == " call_1 "
        assert recovered_id and recovered_id != " call_1 "
        results = {m.tool_call_id: m for m in patched[1:]}
        assert results[" call_1 "].content == "result"
        assert results[recovered_id].status == "error"

    def test_invalid_sibling_result_does_not_disable_positional_pairing(self):
        """A result only an invalid call can own must not turn positional pairing off.

        Two identical executable ``bash`` calls plus one invalid sibling, all with the
        empty id, and three real results. The invalid call's own result is a legitimate
        member of the turn, so the turn is fully accounted for and position still
        identifies which result belongs to which executable call. Counting only
        executable results in the denominator made this turn look incomplete, and all
        three real outputs were dropped in favour of error placeholders.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage.model_construct(
                content="",
                type="ai",
                tool_calls=[
                    {"name": "bash", "args": {"cmd": "one"}, "id": ""},
                    {"name": "bash", "args": {"cmd": "two"}, "id": ""},
                ],
                invalid_tool_calls=[
                    {"name": "bash", "args": "{", "id": "", "error": "Unterminated object"},
                ],
                additional_kwargs={},
                response_metadata={},
            ),
            ToolMessage(content="EXEC ONE", tool_call_id="", name="bash"),
            ToolMessage(content="EXEC TWO", tool_call_id="", name="bash"),
            ToolMessage(content="INVALID OWN OUTPUT", tool_call_id="", name="bash"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        results = {m.tool_call_id: m for m in patched[1:]}
        contents = sorted(m.content for m in patched[1:])
        # Every real result survives; none is swapped for the interrupted placeholder.
        assert contents == ["EXEC ONE", "EXEC TWO", "INVALID OWN OUTPUT"]
        assert all(m.status != "error" for m in patched[1:])
        # The two executable calls keep their own outputs in call order.
        (first, second) = (tc["id"] for tc in patched[0].tool_calls)
        assert results[first].content == "EXEC ONE"
        assert results[second].content == "EXEC TWO"

    @pytest.mark.parametrize("missing_name", [None, "", "   "])
    def test_exact_name_wins_over_an_unnamed_executable_sibling(self, missing_name):
        mw = DanglingToolCallMiddleware()
        messages = [
            AIMessage.model_construct(
                content="",
                tool_calls=[_tc(missing_name, "")],
                invalid_tool_calls=[_invalid_tc(name="read_file", tc_id="")],
            ),
            ToolMessage(content="PERSISTED OUTPUT", tool_call_id="", name="read_file"),
        ]

        patched = mw._build_patched_messages(messages)

        assert patched is not None
        assert patched[0].tool_calls[0]["name"] == "unknown_tool"
        unnamed_id = patched[0].tool_calls[0]["id"]
        named_id = patched[0].invalid_tool_calls[0]["id"]
        results = {message.tool_call_id: message for message in patched[1:]}
        assert results[named_id].content == "PERSISTED OUTPUT"
        assert results[named_id].status == "success"
        assert results[unnamed_id].status == "error"

    def test_executable_call_wins_over_a_same_name_invalid_sibling(self):
        """An invalid sibling with the same name must not steal the real result (#7821).

        Both calls carry the empty id, so only the name and position can pair them. The
        invalid call never executes, so its ToolMessage is this middleware's placeholder;
        the executable call's result is the only real output in the turn. Dropping that
        result and injecting an "interrupted" placeholder instead is the bug covered here.
        """
        mw = DanglingToolCallMiddleware()
        msgs = [
            AIMessage.model_construct(
                content="",
                type="ai",
                tool_calls=[{"name": "ls", "args": {"path": "."}, "id": ""}],
                invalid_tool_calls=[{"name": "ls", "args": "{", "id": "", "error": "Unterminated object"}],
                additional_kwargs={},
                response_metadata={},
            ),
            ToolMessage(content="REAL RESULT", tool_call_id="", name="ls"),
        ]

        patched = mw._build_patched_messages(msgs)

        assert patched is not None
        (executable_id,) = (tc["id"] for tc in patched[0].tool_calls)
        (invalid_id,) = (tc["id"] for tc in patched[0].invalid_tool_calls)
        results = {m.tool_call_id: m for m in patched[1:]}

        # The real output lands on the executable call, not on the sibling's placeholder.
        assert results[executable_id].content == "REAL RESULT"
        assert results[executable_id].status == "success"
        # The invalid call still gets its own injected error placeholder.
        assert results[invalid_id].status == "error"
        assert "REAL RESULT" not in results[invalid_id].content


class TestWrapModelCall:
    def test_no_patch_passthrough(self):
        mw = DanglingToolCallMiddleware()
        request = MagicMock()
        request.messages = [AIMessage(content="hello")]
        handler = MagicMock(return_value="response")

        result = mw.wrap_model_call(request, handler)

        handler.assert_called_once_with(request)
        assert result == "response"

    def test_patched_request_forwarded(self):
        mw = DanglingToolCallMiddleware()
        request = MagicMock()
        request.messages = [_ai_with_tool_calls([_tc("bash", "call_1")])]
        patched_request = MagicMock()
        request.override.return_value = patched_request
        handler = MagicMock(return_value="response")

        result = mw.wrap_model_call(request, handler)

        # Verify override was called with the patched messages
        request.override.assert_called_once()
        call_kwargs = request.override.call_args
        passed_messages = call_kwargs.kwargs["messages"]
        assert len(passed_messages) == 2
        assert isinstance(passed_messages[1], ToolMessage)
        assert passed_messages[1].tool_call_id == "call_1"

        handler.assert_called_once_with(patched_request)
        assert result == "response"

    def test_agent_model_sees_each_reused_id_result_under_its_own_call(self):
        # Through a real agent, so the paired history is what the model receives.
        from langchain.agents import create_agent
        from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel

        class RecordingModel(FakeMessagesListChatModel):
            seen: list = []

            def bind_tools(self, tools, **kwargs):
                return self

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                self.seen.append(list(messages))
                return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

        model = RecordingModel(responses=[AIMessage(content="done")])
        agent = create_agent(model=model, tools=[], middleware=[DanglingToolCallMiddleware()])
        history = [
            HumanMessage(content="run the long job"),
            _ai_with_tool_calls([_tc("bash", "call_0")]),
            HumanMessage(content="never mind, list the files"),
            _ai_with_tool_calls([_tc("ls", "call_0")]),
            ToolMessage(content="report.pdf", tool_call_id="call_0", name="ls"),
        ]

        agent.invoke({"messages": history})

        [sent] = model.seen
        assert [type(message).__name__ for message in sent] == ["HumanMessage", "AIMessage", "ToolMessage", "HumanMessage", "AIMessage", "ToolMessage"]
        assert (sent[2].name, sent[2].status, sent[2].content) == ("bash", "error", "[Tool call was interrupted and did not return a result.]")
        assert (sent[5].name, sent[5].status, sent[5].content) == ("ls", "success", "report.pdf")


class TestAwrapModelCall:
    @pytest.mark.anyio
    async def test_async_no_patch(self):
        mw = DanglingToolCallMiddleware()
        request = MagicMock()
        request.messages = [AIMessage(content="hello")]
        handler = AsyncMock(return_value="response")

        result = await mw.awrap_model_call(request, handler)

        handler.assert_called_once_with(request)
        assert result == "response"

    @pytest.mark.anyio
    async def test_async_patched(self):
        mw = DanglingToolCallMiddleware()
        request = MagicMock()
        request.messages = [_ai_with_tool_calls([_tc("bash", "call_1")])]
        patched_request = MagicMock()
        request.override.return_value = patched_request
        handler = AsyncMock(return_value="response")

        result = await mw.awrap_model_call(request, handler)

        # Verify override was called with the patched messages
        request.override.assert_called_once()
        call_kwargs = request.override.call_args
        passed_messages = call_kwargs.kwargs["messages"]
        assert len(passed_messages) == 2
        assert isinstance(passed_messages[1], ToolMessage)
        assert passed_messages[1].tool_call_id == "call_1"

        handler.assert_called_once_with(patched_request)
        assert result == "response"
