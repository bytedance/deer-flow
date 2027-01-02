"""Tests for deerflow.models.patched_openai.PatchedChatOpenAI.

These tests verify that _restore_tool_call_signatures correctly re-injects
``thought_signature`` onto tool-call objects stored in
``additional_kwargs["tool_calls"]``, covering id-based matching, positional
fallback, camelCase keys, and several edge-cases.
"""

from __future__ import annotations

from langchain_core.messages import AIMessage, AIMessageChunk, ChatMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from openai.types.chat import ChatCompletion, ChatCompletionChunk

from deerflow.agents.middlewares.tool_call_metadata import clone_ai_message_with_tool_calls
from deerflow.models.patched_openai import PatchedChatOpenAI, _restore_tool_call_signatures

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

RAW_TC_SIGNED = {
    "id": "call_1",
    "type": "function",
    "function": {"name": "web_fetch", "arguments": '{"url":"http://example.com"}'},
    "thought_signature": "SIG_A==",
}

RAW_TC_UNSIGNED = {
    "id": "call_2",
    "type": "function",
    "function": {"name": "bash", "arguments": '{"cmd":"ls"}'},
}

PAYLOAD_TC_1 = {
    "type": "function",
    "id": "call_1",
    "function": {"name": "web_fetch", "arguments": '{"url":"http://example.com"}'},
}

PAYLOAD_TC_2 = {
    "type": "function",
    "id": "call_2",
    "function": {"name": "bash", "arguments": '{"cmd":"ls"}'},
}


def _ai_msg_with_raw_tool_calls(raw_tool_calls: list[dict]) -> AIMessage:
    return AIMessage(content="", additional_kwargs={"tool_calls": raw_tool_calls})


# ---------------------------------------------------------------------------
# Core: signed tool-call restoration
# ---------------------------------------------------------------------------


def test_tool_call_signature_restored_by_id():
    """thought_signature is copied to the payload tool-call matched by id."""
    payload_msg = {"role": "assistant", "content": None, "tool_calls": [PAYLOAD_TC_1.copy()]}
    orig = _ai_msg_with_raw_tool_calls([RAW_TC_SIGNED])

    _restore_tool_call_signatures(payload_msg, orig)

    assert payload_msg["tool_calls"][0]["thought_signature"] == "SIG_A=="


def test_tool_call_signature_for_parallel_calls():
    """For parallel function calls, only the first has a signature (per Gemini spec)."""
    payload_msg = {
        "role": "assistant",
        "content": None,
        "tool_calls": [PAYLOAD_TC_1.copy(), PAYLOAD_TC_2.copy()],
    }
    orig = _ai_msg_with_raw_tool_calls([RAW_TC_SIGNED, RAW_TC_UNSIGNED])

    _restore_tool_call_signatures(payload_msg, orig)

    assert payload_msg["tool_calls"][0]["thought_signature"] == "SIG_A=="
    assert "thought_signature" not in payload_msg["tool_calls"][1]


def test_tool_call_signature_camel_case():
    """thoughtSignature (camelCase) from some gateways is also handled."""
    raw_camel = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "web_fetch", "arguments": "{}"},
        "thoughtSignature": "SIG_CAMEL==",
    }
    payload_msg = {"role": "assistant", "content": None, "tool_calls": [PAYLOAD_TC_1.copy()]}
    orig = _ai_msg_with_raw_tool_calls([raw_camel])

    _restore_tool_call_signatures(payload_msg, orig)

    assert payload_msg["tool_calls"][0]["thought_signature"] == "SIG_CAMEL=="


def test_tool_call_signature_positional_fallback():
    """When ids don't match, falls back to positional matching."""
    raw_no_id = {
        "type": "function",
        "function": {"name": "web_fetch", "arguments": "{}"},
        "thought_signature": "SIG_POS==",
    }
    payload_tc = {
        "type": "function",
        "id": "call_99",
        "function": {"name": "web_fetch", "arguments": "{}"},
    }
    payload_msg = {"role": "assistant", "content": None, "tool_calls": [payload_tc]}
    orig = _ai_msg_with_raw_tool_calls([raw_no_id])

    _restore_tool_call_signatures(payload_msg, orig)

    assert payload_tc["thought_signature"] == "SIG_POS=="


# ---------------------------------------------------------------------------
# Edge cases: no-op scenarios for tool-call signatures
# ---------------------------------------------------------------------------


def test_tool_call_no_raw_tool_calls_is_noop():
    """No change when additional_kwargs has no tool_calls."""
    payload_msg = {"role": "assistant", "content": None, "tool_calls": [PAYLOAD_TC_1.copy()]}
    orig = AIMessage(content="", additional_kwargs={})

    _restore_tool_call_signatures(payload_msg, orig)

    assert "thought_signature" not in payload_msg["tool_calls"][0]


def test_tool_call_no_payload_tool_calls_is_noop():
    """No change when payload has no tool_calls."""
    payload_msg = {"role": "assistant", "content": "just text"}
    orig = _ai_msg_with_raw_tool_calls([RAW_TC_SIGNED])

    _restore_tool_call_signatures(payload_msg, orig)

    assert "tool_calls" not in payload_msg


def test_tool_call_unsigned_raw_entries_is_noop():
    """No signature added when raw tool-calls have no thought_signature."""
    payload_msg = {"role": "assistant", "content": None, "tool_calls": [PAYLOAD_TC_2.copy()]}
    orig = _ai_msg_with_raw_tool_calls([RAW_TC_UNSIGNED])

    _restore_tool_call_signatures(payload_msg, orig)

    assert "thought_signature" not in payload_msg["tool_calls"][0]


def test_tool_call_multiple_sequential_signatures():
    """Sequential tool calls each carry their own signature."""
    raw_tc_a = {
        "id": "call_a",
        "type": "function",
        "function": {"name": "check_flight", "arguments": "{}"},
        "thought_signature": "SIG_STEP1==",
    }
    raw_tc_b = {
        "id": "call_b",
        "type": "function",
        "function": {"name": "book_taxi", "arguments": "{}"},
        "thought_signature": "SIG_STEP2==",
    }
    payload_tc_a = {"type": "function", "id": "call_a", "function": {"name": "check_flight", "arguments": "{}"}}
    payload_tc_b = {"type": "function", "id": "call_b", "function": {"name": "book_taxi", "arguments": "{}"}}
    payload_msg = {"role": "assistant", "content": None, "tool_calls": [payload_tc_a, payload_tc_b]}
    orig = _ai_msg_with_raw_tool_calls([raw_tc_a, raw_tc_b])

    _restore_tool_call_signatures(payload_msg, orig)

    assert payload_tc_a["thought_signature"] == "SIG_STEP1=="
    assert payload_tc_b["thought_signature"] == "SIG_STEP2=="


# ---------------------------------------------------------------------------
# End-to-end PatchedChatOpenAI capture, streaming merge, checkpoint & replay
# ---------------------------------------------------------------------------


def _make_model(**kwargs) -> PatchedChatOpenAI:
    return PatchedChatOpenAI(
        model="gemini-2.5-pro",
        api_key="fake-key",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        **kwargs,
    )


def _roundtrip_checkpoint(msg: AIMessage) -> AIMessage:
    serde = JsonPlusSerializer()
    return serde.loads_typed(serde.dumps_typed(msg))


def test_non_streaming_capture_and_replay_across_wire_formats():
    """Typed ChatCompletion and dict responses preserve nested Google and top-level signatures."""
    model = _make_model()
    raw_response = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "gemini-2.5-pro",
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_google",
                            "type": "function",
                            "function": {"name": "get_weather", "arguments": '{"city":"Tokyo"}'},
                            "extra_content": {"google": {"thought_signature": "SIG_GOOGLE==", "tag": "keep"}},
                        },
                        {
                            "id": "call_unsigned",
                            "type": "function",
                            "function": {"name": "get_time", "arguments": '{"city":"Tokyo"}'},
                        },
                        {
                            "id": "call_camel",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": "{}"},
                            "thoughtSignature": "SIG_CAMEL==",
                        },
                    ],
                },
            }
        ],
    }

    for source in (raw_response, ChatCompletion.model_validate(raw_response)):
        ai_msg = _roundtrip_checkpoint(model._create_chat_result(source).generations[0].message)
        payload = model._get_request_payload(
            [
                HumanMessage(content="Check Tokyo"),
                ai_msg,
                ToolMessage(content="Sunny", tool_call_id="call_google"),
                ToolMessage(content="12:00", tool_call_id="call_unsigned"),
                ToolMessage(content="OK", tool_call_id="call_camel"),
            ]
        )
        tcs = payload["messages"][1]["tool_calls"]
        assert tcs[0]["extra_content"] == {"google": {"thought_signature": "SIG_GOOGLE==", "tag": "keep"}}
        assert "thought_signature" not in tcs[0]
        assert "extra_content" not in tcs[1] and "thought_signature" not in tcs[1]
        assert tcs[2]["thought_signature"] == "SIG_CAMEL=="


def test_streaming_chunks_merge_split_duplicated_and_metadata_only_signatures():
    """Streamed signature deltas survive chunk addition without string concatenation or phantom calls."""
    model = _make_model()
    raw_chunks = [
        {
            "id": "chatcmpl-s1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {"index": 0, "id": "call_a", "type": "function", "function": {"name": "search", "arguments": '{"q":'}},
                            {"index": 1, "id": "call_b", "type": "function", "function": {"name": "fetch", "arguments": ""}},
                        ],
                    },
                    "finish_reason": None,
                }
            ],
        },
        # Nested beta-stream wrapper carrying repeated signature + metadata-only delta without "function"
        {
            "chunk": {
                "id": "chatcmpl-s1",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "extra_content": {"google": {"thought_signature": "SIG_STREAM=="}}},
                                {"index": 1, "function": {"arguments": '{"url":"https://example.com"}'}},
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            }
        },
        ChatCompletionChunk.model_validate(
            {
                "id": "chatcmpl-s1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "gemini-2.5-pro",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"arguments": '"gemini"}'},
                                    "extra_content": {"google": {"thought_signature": "SIG_STREAM=="}},
                                },
                                {"index": 1, "function": None, "thought_signature": "SIG_TOP=="},
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            }
        ).model_dump(),
    ]

    merged: AIMessageChunk | None = None
    for raw in raw_chunks:
        gen = model._convert_chunk_to_generation_chunk(raw, AIMessageChunk, None)
        assert gen is not None
        merged = gen.message if merged is None else merged + gen.message

    assert merged is not None
    assert len(merged.tool_calls) == 2
    persisted = _roundtrip_checkpoint(AIMessage(content=merged.content, tool_calls=merged.tool_calls, additional_kwargs=merged.additional_kwargs))
    payload = model._get_request_payload(
        [
            HumanMessage(content="Run tools"),
            persisted,
            ToolMessage(content="r1", tool_call_id="call_a"),
            ToolMessage(content="r2", tool_call_id="call_b"),
        ]
    )
    tcs = payload["messages"][1]["tool_calls"]
    assert tcs[0]["extra_content"] == {"google": {"thought_signature": "SIG_STREAM=="}}
    assert tcs[1]["thought_signature"] == "SIG_TOP=="


def test_duplicate_call_ids_within_and_across_turns_and_dropped_calls():
    """Repeated call_0 IDs do not overwrite sibling signatures, shift across ChatMessage, or revive dropped calls."""
    model = _make_model()
    turn1 = (
        model._create_chat_result(
            {
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_0",
                                    "type": "function",
                                    "function": {"name": "bash", "arguments": '{"cmd":"pwd"}'},
                                    "extra_content": {"google": {"thought_signature": "SIG_T1_A=="}},
                                },
                                {
                                    "id": "call_0",
                                    "type": "function",
                                    "function": {"name": "ls", "arguments": "{}"},
                                    "extra_content": {"google": {"thought_signature": "SIG_T1_B=="}},
                                },
                            ],
                        },
                    }
                ]
            }
        )
        .generations[0]
        .message
    )
    turn2 = (
        model._create_chat_result(
            {
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_0",
                                    "type": "function",
                                    "function": {"name": "bash", "arguments": '{"cmd":"whoami"}'},
                                    "extra_content": {"google": {"thought_signature": "SIG_T2=="}},
                                }
                            ],
                        },
                    }
                ]
            }
        )
        .generations[0]
        .message
    )

    payload = model._get_request_payload(
        [
            ChatMessage(role="assistant", content="Prior note"),
            HumanMessage(content="Step 1"),
            turn1,
            ToolMessage(content="/workspace", tool_call_id="call_0"),
            ToolMessage(content="a.txt", tool_call_id="call_0"),
            HumanMessage(content="Step 2"),
            turn2,
            ToolMessage(content="root", tool_call_id="call_0"),
        ]
    )
    assistant_msgs = [m for m in payload["messages"] if m["role"] == "assistant"]
    assert [tc["extra_content"]["google"]["thought_signature"] for tc in assistant_msgs[1]["tool_calls"]] == [
        "SIG_T1_A==",
        "SIG_T1_B==",
    ]
    assert [tc["extra_content"]["google"]["thought_signature"] for tc in assistant_msgs[2]["tool_calls"]] == ["SIG_T2=="]

    # When a signed call is removed (e.g. truncated call stripped), its signature does not leak onto a different ID
    distinct_turn = (
        model._create_chat_result(
            {
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_dropped",
                                    "type": "function",
                                    "function": {"name": "write_file", "arguments": "{}"},
                                    "extra_content": {"google": {"thought_signature": "SIG_DROPPED=="}},
                                },
                                {
                                    "id": "call_kept",
                                    "type": "function",
                                    "function": {"name": "read_file", "arguments": "{}"},
                                },
                            ],
                        },
                    }
                ]
            }
        )
        .generations[0]
        .message
    )
    trimmed = clone_ai_message_with_tool_calls(distinct_turn, [distinct_turn.tool_calls[1]])
    trimmed_payload = model._get_request_payload([HumanMessage(content="Read"), trimmed, ToolMessage(content="ok", tool_call_id="call_kept")])
    kept_tcs = trimmed_payload["messages"][1]["tool_calls"]
    assert len(kept_tcs) == 1 and kept_tcs[0]["id"] == "call_kept"
    assert "extra_content" not in kept_tcs[0] and "thought_signature" not in kept_tcs[0]

    # Responses API mode stays a clean no-op
    responses_model = _make_model(use_responses_api=True)
    resp_payload = responses_model._get_request_payload([HumanMessage(content="Hi"), turn2, ToolMessage(content="root", tool_call_id="call_0")])
    assert "input" in resp_payload


def test_streaming_split_function_name_with_signature_on_second_fragment():
    """Streamed name fragments assemble to match LangChain's tool_call_chunks when the signature arrives later."""
    model = _make_model()
    chunks = [
        {
            "id": "chatcmpl-split-name",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_a",
                                "type": "function",
                                "function": {"name": "get_", "arguments": '{"city":'},
                            }
                        ],
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "chatcmpl-split-name",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"name": "weather", "arguments": '"Tokyo"}'},
                                "extra_content": {"google": {"thought_signature": "SIG_SPLIT_NAME=="}},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        },
    ]

    merged: AIMessageChunk | None = None
    for raw in chunks:
        gen = model._convert_chunk_to_generation_chunk(raw, AIMessageChunk, None)
        assert gen is not None
        merged = gen.message if merged is None else merged + gen.message

    assert merged is not None
    assert merged.tool_calls[0]["name"] == "get_weather"
    persisted = _roundtrip_checkpoint(AIMessage(content=merged.content, tool_calls=merged.tool_calls, additional_kwargs=merged.additional_kwargs))
    payload = model._get_request_payload(
        [
            HumanMessage(content="Weather in Tokyo?"),
            persisted,
            ToolMessage(content="Sunny", tool_call_id="call_a"),
        ]
    )
    replayed_tc = payload["messages"][1]["tool_calls"][0]
    assert replayed_tc["function"]["name"] == "get_weather"
    assert replayed_tc["extra_content"] == {"google": {"thought_signature": "SIG_SPLIT_NAME=="}}


def test_retaining_second_duplicate_id_and_name_call_preserves_its_own_signature():
    """Filtering two identical-(id, name) calls down to the second call keeps the second signature across checkpoints."""
    model = _make_model()
    msg = (
        model._create_chat_result(
            {
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "a",
                                    "type": "function",
                                    "function": {"name": "search", "arguments": '{"q": 12}'},
                                    "extra_content": {"google": {"thought_signature": "abc"}},
                                },
                                {
                                    "id": "a",
                                    "type": "function",
                                    "function": {"name": "search", "arguments": '{"q": 34}'},
                                    "extra_content": {"google": {"thought_signature": "def"}},
                                },
                            ],
                        },
                    }
                ]
            }
        )
        .generations[0]
        .message
    )

    # Round-trip before and after clone_ai_message_with_tool_calls (as well as copied dict filtering)
    checkpointed_before = _roundtrip_checkpoint(msg)
    for filtered in (
        _roundtrip_checkpoint(clone_ai_message_with_tool_calls(msg, [msg.tool_calls[1]])),
        _roundtrip_checkpoint(clone_ai_message_with_tool_calls(checkpointed_before, [checkpointed_before.tool_calls[1]])),
        _roundtrip_checkpoint(clone_ai_message_with_tool_calls(checkpointed_before, [dict(checkpointed_before.tool_calls[1])])),
    ):
        payload = model._get_request_payload(
            [
                HumanMessage(content="Search"),
                filtered,
                ToolMessage(content="result-34", tool_call_id="a"),
            ]
        )
        replayed_tcs = payload["messages"][1]["tool_calls"]
        assert len(replayed_tcs) == 1
        assert replayed_tcs[0]["id"] == "a"
        assert replayed_tcs[0]["function"]["name"] == "search"
        assert "34" in replayed_tcs[0]["function"]["arguments"]
        assert replayed_tcs[0]["extra_content"] == {"google": {"thought_signature": "def"}}

    # Also covers identical (id, name, args) when retaining msg.tool_calls[1] by occurrence
    same_args_msg = (
        model._create_chat_result(
            {
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "a",
                                    "type": "function",
                                    "function": {"name": "search", "arguments": '{"q": 12}'},
                                    "thought_signature": "abc",
                                },
                                {
                                    "id": "a",
                                    "type": "function",
                                    "function": {"name": "search", "arguments": '{"q": 12}'},
                                    "thought_signature": "def",
                                },
                            ],
                        },
                    }
                ]
            }
        )
        .generations[0]
        .message
    )
    kept_second_same_args = _roundtrip_checkpoint(clone_ai_message_with_tool_calls(same_args_msg, [same_args_msg.tool_calls[1]]))
    same_args_payload = model._get_request_payload(
        [
            HumanMessage(content="Search"),
            kept_second_same_args,
            ToolMessage(content="result", tool_call_id="a"),
        ]
    )
    assert same_args_payload["messages"][1]["tool_calls"][0]["thought_signature"] == "def"

    # Also covers streamed duplicate-(id, name) calls filtered to the second call
    stream_chunks = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {"index": 0, "id": "a", "type": "function", "function": {"name": "sea", "arguments": '{"q":'}},
                            {"index": 1, "id": "a", "type": "function", "function": {"name": "sea", "arguments": '{"q":'}},
                        ],
                    },
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "function": {"name": "rch", "arguments": "12}"}, "thought_signature": "abc"},
                            {"index": 1, "function": {"name": "rch", "arguments": "34}"}, "thought_signature": "def"},
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    ]
    merged_stream: AIMessageChunk | None = None
    for raw_chunk in stream_chunks:
        gen_chunk = model._convert_chunk_to_generation_chunk(raw_chunk, AIMessageChunk, None)
        assert gen_chunk is not None
        merged_stream = gen_chunk.message if merged_stream is None else merged_stream + gen_chunk.message
    assert merged_stream is not None
    stream_ai = AIMessage(
        content=merged_stream.content,
        tool_calls=merged_stream.tool_calls,
        additional_kwargs=merged_stream.additional_kwargs,
    )
    kept_stream_second = _roundtrip_checkpoint(clone_ai_message_with_tool_calls(stream_ai, [stream_ai.tool_calls[1]]))
    stream_payload = model._get_request_payload(
        [
            HumanMessage(content="Search"),
            kept_stream_second,
            ToolMessage(content="result-34", tool_call_id="a"),
        ]
    )
    assert stream_payload["messages"][1]["tool_calls"][0]["function"]["name"] == "search"
    assert "34" in stream_payload["messages"][1]["tool_calls"][0]["function"]["arguments"]
    assert stream_payload["messages"][1]["tool_calls"][0]["thought_signature"] == "def"


def test_sdk_stream_preserves_complete_tool_call_without_index():
    """An SSE stream delta carrying a complete tool call with omitted/null index survives SDK streaming."""
    import json

    import httpx

    sse_events = [
        {
            "id": "chatcmpl-noindex",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "call_noindex",
                                "type": "function",
                                "function": {"name": "search", "arguments": '{"q":"tokyo"}'},
                                "extra_content": {"google": {"thought_signature": "SIG_NO_INDEX=="}},
                            },
                            {
                                "index": None,
                                "extra_content": {"google": {"thought_signature": "SIG_META_ONLY_IGNORED=="}},
                            },
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }
    ]
    sse_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in sse_events) + "data: [DONE]\n\n"

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse_body.encode("utf-8"),
        )

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    try:
        model = _make_model(http_client=client)
        merged: AIMessageChunk | None = None
        for chunk in model.stream([HumanMessage(content="Search Tokyo")]):
            merged = chunk if merged is None else merged + chunk
    finally:
        client.close()

    assert merged is not None
    assert len(merged.tool_calls) == 1
    assert merged.tool_calls[0]["id"] == "call_noindex"
    assert merged.tool_calls[0]["name"] == "search"
    assert merged.tool_calls[0]["args"] == {"q": "tokyo"}

    persisted = _roundtrip_checkpoint(AIMessage(content=merged.content, tool_calls=merged.tool_calls, additional_kwargs=merged.additional_kwargs))
    payload = model._get_request_payload(
        [
            HumanMessage(content="Search Tokyo"),
            persisted,
            ToolMessage(content="Tokyo result", tool_call_id="call_noindex"),
        ]
    )
    replayed_tc = payload["messages"][1]["tool_calls"][0]
    assert replayed_tc["extra_content"] == {"google": {"thought_signature": "SIG_NO_INDEX=="}}


def test_dropped_valid_call_does_not_donate_signature_to_invalid_sibling_and_deep_json_is_safe():
    """Removing a valid duplicate-(id, name) call leaves the surviving invalid call's own signature intact, including on deep JSON."""
    from types import SimpleNamespace

    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    deep_invalid_args = "[" * 20_000 + "]" * 20_000
    model = _make_model()

    for bad_args in ("{bad_json", deep_invalid_args):
        msg = _roundtrip_checkpoint(
            model._create_chat_result(
                {
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "a",
                                        "type": "function",
                                        "function": {"name": "search", "arguments": '{"q": 1}'},
                                        "thought_signature": "good",
                                    },
                                    {
                                        "id": "a",
                                        "type": "function",
                                        "function": {"name": "search", "arguments": bad_args},
                                        "thought_signature": "bad",
                                    },
                                ],
                            },
                        }
                    ]
                }
            )
            .generations[0]
            .message
        )
        assert len(msg.tool_calls) == 1
        assert len(msg.invalid_tool_calls) == 1

        # 1) Both valid and invalid present through DanglingToolCallMiddleware + replay (covers RecursionError on deep JSON)
        dangling = DanglingToolCallMiddleware()
        captured_both: list[list] = []
        dangling.wrap_model_call(
            SimpleNamespace(
                messages=[HumanMessage(content="Search"), msg, ToolMessage(content="ok", tool_call_id="a")],
                override=lambda **kw: SimpleNamespace(**kw),
            ),
            lambda req: (captured_both.append(req.messages), AIMessage(content="done"))[1],
        )
        both_payload = model._get_request_payload(captured_both[0])
        assert [tc["thought_signature"] for tc in both_payload["messages"][1]["tool_calls"]] == ["good", "bad"]

        # 2) Valid call dropped via clone_ai_message_with_tool_calls(msg, []), leaving only the invalid call
        only_invalid = _roundtrip_checkpoint(clone_ai_message_with_tool_calls(msg, []))
        assert only_invalid.tool_calls == []
        assert len(only_invalid.invalid_tool_calls) == 1

        captured_repaired: list[list] = []
        dangling.wrap_model_call(
            SimpleNamespace(
                messages=[HumanMessage(content="Search"), only_invalid],
                override=lambda **kw: SimpleNamespace(**kw),
            ),
            lambda req: (captured_repaired.append(req.messages), AIMessage(content="done"))[1],
        )
        repaired_payload = model._get_request_payload(captured_repaired[0])
        repaired_tcs = repaired_payload["messages"][1]["tool_calls"]
        assert len(repaired_tcs) == 1
        assert repaired_tcs[0]["thought_signature"] == "bad"


def test_unindexed_signature_update_and_duplicate_unindexed_calls_on_outgoing_sdk_requests():
    """Covers sync and async SDK outgoing requests for unindexed signature updates and duplicate unindexed calls."""
    import asyncio
    import json

    import httpx

    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    def _run_sdk_roundtrip(sse_events: list[dict], *, async_mode: bool) -> tuple[AIMessage, dict]:
        sse_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in sse_events) + "data: [DONE]\n\n"
        captured_requests: list[dict] = []
        ok_completion = json.dumps(
            {
                "id": "chatcmpl-next",
                "object": "chat.completion",
                "created": 2,
                "model": "gemini-2.5-pro",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            }
        ).encode("utf-8")

        if not async_mode:

            def _sync_handler(req: httpx.Request) -> httpx.Response:
                payload = json.loads(req.content.decode("utf-8"))
                captured_requests.append(payload)
                if payload.get("stream"):
                    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body.encode("utf-8"))
                return httpx.Response(200, headers={"content-type": "application/json"}, content=ok_completion)

            client = httpx.Client(transport=httpx.MockTransport(_sync_handler))
            try:
                model = _make_model(http_client=client)
                merged: AIMessageChunk | None = None
                for chunk in model.stream([HumanMessage(content="Go")]):
                    merged = chunk if merged is None else merged + chunk
                assert merged is not None
                persisted = _roundtrip_checkpoint(
                    AIMessage(
                        content=merged.content,
                        tool_calls=merged.tool_calls,
                        invalid_tool_calls=merged.invalid_tool_calls,
                        additional_kwargs=merged.additional_kwargs,
                    )
                )
                dangling = DanglingToolCallMiddleware()
                repaired_msgs: list[list] = []
                dangling.wrap_model_call(
                    type("Req", (), {"messages": [HumanMessage(content="Go"), persisted], "override": staticmethod(lambda **kw: type("Req", (), kw)())})(),
                    lambda r: (repaired_msgs.append(r.messages), AIMessage(content="ok"))[1],
                )
                model.invoke([*repaired_msgs[0], HumanMessage(content="Continue")])
                return persisted, captured_requests[-1]
            finally:
                client.close()

        async def _drive_async() -> tuple[AIMessage, dict]:
            async def _async_handler(req: httpx.Request) -> httpx.Response:
                payload = json.loads(req.content.decode("utf-8"))
                captured_requests.append(payload)
                if payload.get("stream"):
                    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body.encode("utf-8"))
                return httpx.Response(200, headers={"content-type": "application/json"}, content=ok_completion)

            aclient = httpx.AsyncClient(transport=httpx.MockTransport(_async_handler))
            try:
                model = _make_model(http_async_client=aclient)
                merged: AIMessageChunk | None = None
                async for chunk in model.astream([HumanMessage(content="Go")]):
                    merged = chunk if merged is None else merged + chunk
                assert merged is not None
                persisted = _roundtrip_checkpoint(
                    AIMessage(
                        content=merged.content,
                        tool_calls=merged.tool_calls,
                        invalid_tool_calls=merged.invalid_tool_calls,
                        additional_kwargs=merged.additional_kwargs,
                    )
                )
                dangling = DanglingToolCallMiddleware()
                repaired_msgs: list[list] = []
                dangling.wrap_model_call(
                    type("Req", (), {"messages": [HumanMessage(content="Go"), persisted], "override": staticmethod(lambda **kw: type("Req", (), kw)())})(),
                    lambda r: (repaired_msgs.append(r.messages), AIMessage(content="ok"))[1],
                )
                await model.ainvoke([*repaired_msgs[0], HumanMessage(content="Continue")])
                return persisted, captured_requests[-1]
            finally:
                await aclient.aclose()

        return asyncio.run(_drive_async())

    # 1) Indexed complete search call (id="a") followed by unindexed id="a" + signature-only delta
    indexed_then_unindexed_sig = [
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [{"index": 0, "id": "a", "type": "function", "function": {"name": "search", "arguments": '{"q": 1}'}}],
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "delta": {"tool_calls": [{"id": "a", "extra_content": {"google": {"thought_signature": "SIG_TRAILING_ID=="}}}]},
                    "finish_reason": "tool_calls",
                }
            ],
        },
    ]

    # 2) Two complete unindexed search calls sharing id="a" with different args and signatures
    two_unindexed_same_id = [
        {
            "id": "c2",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "a",
                                "type": "function",
                                "function": {"name": "search", "arguments": '{"q": 12}'},
                                "extra_content": {"google": {"thought_signature": "sig_12"}},
                            }
                        ],
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "c2",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "id": "a",
                                "type": "function",
                                "function": {"name": "search", "arguments": '{"q": 34}'},
                                "extra_content": {"google": {"thought_signature": "sig_34"}},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        },
    ]

    for async_mode in (False, True):
        persisted_1, outgoing_1 = _run_sdk_roundtrip(indexed_then_unindexed_sig, async_mode=async_mode)
        assert len(persisted_1.tool_calls) == 1
        assert persisted_1.invalid_tool_calls == []
        out_tcs_1 = outgoing_1["messages"][1]["tool_calls"]
        assert len(out_tcs_1) == 1
        assert out_tcs_1[0]["function"]["name"] == "search"
        assert out_tcs_1[0]["extra_content"] == {"google": {"thought_signature": "SIG_TRAILING_ID=="}}

        persisted_2, outgoing_2 = _run_sdk_roundtrip(two_unindexed_same_id, async_mode=async_mode)
        assert len(persisted_2.tool_calls) == 2
        out_tcs_2 = outgoing_2["messages"][1]["tool_calls"]
        assert len(out_tcs_2) == 2
        assert [tc["function"]["name"] for tc in out_tcs_2] == ["search", "search"]
        assert [tc["extra_content"]["google"]["thought_signature"] for tc in out_tcs_2] == ["sig_12", "sig_34"]


def test_exact_id_reserved_before_positional_fallback_when_malformed_id_precedes_valid_idless_call():
    """Malformed ID-bearing call followed by a valid ID-less call keeps each signature after repair in sync & async SDK calls."""
    import asyncio
    import json

    import httpx

    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    first_completion = json.dumps(
        {
            "id": "chatcmpl-mixed",
            "object": "chat.completion",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "a",
                                "type": "function",
                                "function": {"name": "search", "arguments": "{bad"},
                                "extra_content": {"google": {"thought_signature": "sig_malformed_a"}},
                            },
                            {
                                "type": "function",
                                "function": {"name": "search", "arguments": '{"q": 1}'},
                                "extra_content": {"google": {"thought_signature": "sig_valid_idless"}},
                            },
                        ],
                    },
                }
            ],
        }
    ).encode("utf-8")
    second_completion = json.dumps(
        {
            "id": "chatcmpl-ok",
            "object": "chat.completion",
            "created": 2,
            "model": "gemini-2.5-pro",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
        }
    ).encode("utf-8")

    for async_mode in (False, True):
        captured: list[dict] = []
        if not async_mode:

            def _sync_handler(req: httpx.Request) -> httpx.Response:
                captured.append(json.loads(req.content.decode("utf-8")))
                body = first_completion if len(captured) == 1 else second_completion
                return httpx.Response(200, headers={"content-type": "application/json"}, content=body)

            client = httpx.Client(transport=httpx.MockTransport(_sync_handler))
            try:
                model = _make_model(http_client=client)
                first_msg = _roundtrip_checkpoint(model.invoke([HumanMessage(content="Search")]))
                dangling = DanglingToolCallMiddleware()
                repaired: list[list] = []
                dangling.wrap_model_call(
                    type("Req", (), {"messages": [HumanMessage(content="Search"), first_msg], "override": staticmethod(lambda **kw: type("Req", (), kw)())})(),
                    lambda r: (repaired.append(r.messages), AIMessage(content="ok"))[1],
                )
                model.invoke([*repaired[0], HumanMessage(content="Retry")])
            finally:
                client.close()
        else:

            async def _run_async() -> None:
                async def _async_handler(req: httpx.Request) -> httpx.Response:
                    captured.append(json.loads(req.content.decode("utf-8")))
                    body = first_completion if len(captured) == 1 else second_completion
                    return httpx.Response(200, headers={"content-type": "application/json"}, content=body)

                aclient = httpx.AsyncClient(transport=httpx.MockTransport(_async_handler))
                try:
                    model = _make_model(http_async_client=aclient)
                    first_msg = _roundtrip_checkpoint(await model.ainvoke([HumanMessage(content="Search")]))
                    dangling = DanglingToolCallMiddleware()
                    repaired: list[list] = []
                    dangling.wrap_model_call(
                        type("Req", (), {"messages": [HumanMessage(content="Search"), first_msg], "override": staticmethod(lambda **kw: type("Req", (), kw)())})(),
                        lambda r: (repaired.append(r.messages), AIMessage(content="ok"))[1],
                    )
                    await model.ainvoke([*repaired[0], HumanMessage(content="Retry")])
                finally:
                    await aclient.aclose()

            asyncio.run(_run_async())

        out_tcs = captured[1]["messages"][1]["tool_calls"]
        assert len(out_tcs) == 2
        # LangChain serializes valid calls first (with synthetic ID), then repaired invalid calls (id="a")
        assert out_tcs[0]["id"].startswith("deerflow_synthetic_tool_call_")
        assert out_tcs[0]["extra_content"] == {"google": {"thought_signature": "sig_valid_idless"}}
        assert out_tcs[1]["id"] == "a"
        assert out_tcs[1]["extra_content"] == {"google": {"thought_signature": "sig_malformed_a"}}


def test_repeated_call_ids_across_turns_keep_signatures_on_correct_turn():
    """Three-request replay with identical assistant text and call ID 'a' keeps sig0 on turn 1 and sig1 on turn 2."""
    import asyncio
    import json

    import httpx

    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    responses = [
        json.dumps(
            {
                "id": "chatcmpl-t1",
                "object": "chat.completion",
                "created": 1,
                "model": "gemini-2.5-pro",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "Calling search",
                            "tool_calls": [
                                {
                                    "id": "a",
                                    "type": "function",
                                    "function": {"name": "search", "arguments": "{bad"},
                                    "extra_content": {"google": {"thought_signature": "sig0"}},
                                }
                            ],
                        },
                    }
                ],
            }
        ).encode("utf-8"),
        json.dumps(
            {
                "id": "chatcmpl-t2",
                "object": "chat.completion",
                "created": 2,
                "model": "gemini-2.5-pro",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "Calling search",
                            "tool_calls": [
                                {
                                    "id": "a",
                                    "type": "function",
                                    "function": {"name": "search", "arguments": '{"q": "valid"}'},
                                    "extra_content": {"google": {"thought_signature": "sig1"}},
                                }
                            ],
                        },
                    }
                ],
            }
        ).encode("utf-8"),
        json.dumps(
            {
                "id": "chatcmpl-t3",
                "object": "chat.completion",
                "created": 3,
                "model": "gemini-2.5-pro",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "All done"}, "finish_reason": "stop"}],
            }
        ).encode("utf-8"),
    ]

    def _repair(messages: list) -> list:
        dangling = DanglingToolCallMiddleware()
        repaired: list[list] = []
        dangling.wrap_model_call(
            type("Req", (), {"messages": messages, "override": staticmethod(lambda **kw: type("Req", (), kw)())})(),
            lambda r: (repaired.append(r.messages), AIMessage(content="ok"))[1],
        )
        return repaired[0]

    for async_mode in (False, True):
        captured: list[dict] = []
        if not async_mode:

            def _sync_handler(req: httpx.Request) -> httpx.Response:
                captured.append(json.loads(req.content.decode("utf-8")))
                return httpx.Response(200, headers={"content-type": "application/json"}, content=responses[len(captured) - 1])

            client = httpx.Client(transport=httpx.MockTransport(_sync_handler))
            try:
                model = _make_model(http_client=client)
                turn1 = _roundtrip_checkpoint(model.invoke([HumanMessage(content="Start")]))
                hist1 = [_roundtrip_checkpoint(m) for m in _repair([HumanMessage(content="Start"), turn1])]
                turn2 = _roundtrip_checkpoint(model.invoke([*hist1, HumanMessage(content="Retry")]))
                hist2 = [_roundtrip_checkpoint(m) for m in _repair([*hist1, HumanMessage(content="Retry"), turn2])]
                model.invoke([*hist2, HumanMessage(content="Finish")])
            finally:
                client.close()
        else:

            async def _run_async() -> None:
                async def _async_handler(req: httpx.Request) -> httpx.Response:
                    captured.append(json.loads(req.content.decode("utf-8")))
                    return httpx.Response(200, headers={"content-type": "application/json"}, content=responses[len(captured) - 1])

                aclient = httpx.AsyncClient(transport=httpx.MockTransport(_async_handler))
                try:
                    model = _make_model(http_async_client=aclient)
                    turn1 = _roundtrip_checkpoint(await model.ainvoke([HumanMessage(content="Start")]))
                    hist1 = [_roundtrip_checkpoint(m) for m in _repair([HumanMessage(content="Start"), turn1])]
                    turn2 = _roundtrip_checkpoint(await model.ainvoke([*hist1, HumanMessage(content="Retry")]))
                    hist2 = [_roundtrip_checkpoint(m) for m in _repair([*hist1, HumanMessage(content="Retry"), turn2])]
                    await model.ainvoke([*hist2, HumanMessage(content="Finish")])
                finally:
                    await aclient.aclose()

            asyncio.run(_run_async())

        assert len(captured) == 3
        assistant_turns = [m for m in captured[2]["messages"] if m["role"] == "assistant"]
        assert len(assistant_turns) == 2
        assert assistant_turns[0]["content"] == "Calling search"
        assert assistant_turns[0]["tool_calls"][0]["id"] == "a"
        assert assistant_turns[0]["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig0"}}
        assert assistant_turns[1]["content"] == "Calling search"
        assert assistant_turns[1]["tool_calls"][0]["id"] == "a"
        assert assistant_turns[1]["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig1"}}


def test_sdk_streaming_indexed_signature_update_after_unindexed_call():
    """Unindexed complete search call followed by indexed metadata-only signature update yields one signed search call."""
    import asyncio
    import json

    import httpx

    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    sse_events = [
        {
            "id": "c-rev",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "a",
                                "type": "function",
                                "function": {"name": "search", "arguments": '{"q": 1}'},
                            }
                        ],
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "c-rev",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "a",
                                "extra_content": {"google": {"thought_signature": "SIG_INDEXED_AFTER_UNINDEXED=="}},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        },
    ]
    sse_body = ("".join(f"data: {json.dumps(ev)}\n\n" for ev in sse_events) + "data: [DONE]\n\n").encode("utf-8")
    ok_body = json.dumps(
        {
            "id": "c-ok",
            "object": "chat.completion",
            "created": 2,
            "model": "gemini-2.5-pro",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        }
    ).encode("utf-8")

    for async_mode in (False, True):
        captured: list[dict] = []
        if not async_mode:

            def _sync_handler(req: httpx.Request) -> httpx.Response:
                captured.append(json.loads(req.content.decode("utf-8")))
                if len(captured) == 1:
                    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)
                return httpx.Response(200, headers={"content-type": "application/json"}, content=ok_body)

            client = httpx.Client(transport=httpx.MockTransport(_sync_handler))
            try:
                model = _make_model(http_client=client)
                merged: AIMessageChunk | None = None
                for chunk in model.stream([HumanMessage(content="Go")]):
                    merged = chunk if merged is None else merged + chunk
                assert merged is not None
                persisted = _roundtrip_checkpoint(
                    AIMessage(
                        content=merged.content,
                        tool_calls=merged.tool_calls,
                        invalid_tool_calls=merged.invalid_tool_calls,
                        additional_kwargs=merged.additional_kwargs,
                    )
                )
                dangling = DanglingToolCallMiddleware()
                repaired: list[list] = []
                dangling.wrap_model_call(
                    type("Req", (), {"messages": [HumanMessage(content="Go"), persisted], "override": staticmethod(lambda **kw: type("Req", (), kw)())})(),
                    lambda r: (repaired.append(r.messages), AIMessage(content="ok"))[1],
                )
                model.invoke([*repaired[0], HumanMessage(content="Continue")])
            finally:
                client.close()
        else:

            async def _run_async() -> AIMessage:
                async def _async_handler(req: httpx.Request) -> httpx.Response:
                    captured.append(json.loads(req.content.decode("utf-8")))
                    if len(captured) == 1:
                        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)
                    return httpx.Response(200, headers={"content-type": "application/json"}, content=ok_body)

                aclient = httpx.AsyncClient(transport=httpx.MockTransport(_async_handler))
                try:
                    model = _make_model(http_async_client=aclient)
                    merged_async: AIMessageChunk | None = None
                    async for chunk in model.astream([HumanMessage(content="Go")]):
                        merged_async = chunk if merged_async is None else merged_async + chunk
                    assert merged_async is not None
                    persisted_async = _roundtrip_checkpoint(
                        AIMessage(
                            content=merged_async.content,
                            tool_calls=merged_async.tool_calls,
                            invalid_tool_calls=merged_async.invalid_tool_calls,
                            additional_kwargs=merged_async.additional_kwargs,
                        )
                    )
                    dangling = DanglingToolCallMiddleware()
                    repaired: list[list] = []
                    dangling.wrap_model_call(
                        type("Req", (), {"messages": [HumanMessage(content="Go"), persisted_async], "override": staticmethod(lambda **kw: type("Req", (), kw)())})(),
                        lambda r: (repaired.append(r.messages), AIMessage(content="ok"))[1],
                    )
                    await model.ainvoke([*repaired[0], HumanMessage(content="Continue")])
                    return persisted_async
                finally:
                    await aclient.aclose()

            persisted = asyncio.run(_run_async())

        assert len(persisted.tool_calls) == 1
        assert persisted.invalid_tool_calls == []
        out_tcs = captured[1]["messages"][1]["tool_calls"]
        assert len(out_tcs) == 1
        assert out_tcs[0]["id"] == "a"
        assert out_tcs[0]["function"]["name"] == "search"
        assert json.loads(out_tcs[0]["function"]["arguments"]) == {"q": 1}
        assert out_tcs[0]["extra_content"] == {"google": {"thought_signature": "SIG_INDEXED_AFTER_UNINDEXED=="}}


def test_signed_tool_name_matches_after_dangling_call_whitespace_normalization():
    """Signed calls with padded names like ' search ' preserve their signature after dangling-call repair in sync & async SDK calls."""
    import asyncio
    import json

    import httpx

    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    first_completion = json.dumps(
        {
            "id": "chatcmpl-ws",
            "object": "chat.completion",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "a",
                                "type": "function",
                                "function": {"name": " search ", "arguments": '{"q": "exact"}'},
                                "extra_content": {"google": {"thought_signature": "sig_ws_exact"}},
                            },
                            {
                                "type": "function",
                                "function": {"name": " search ", "arguments": '{"q": "fallback"}'},
                                "extra_content": {"google": {"thought_signature": "sig_ws_fallback"}},
                            },
                        ],
                    },
                }
            ],
        }
    ).encode("utf-8")
    second_completion = json.dumps(
        {
            "id": "chatcmpl-ws-ok",
            "object": "chat.completion",
            "created": 2,
            "model": "gemini-2.5-pro",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
        }
    ).encode("utf-8")

    for async_mode in (False, True):
        captured: list[dict] = []
        if not async_mode:

            def _sync_handler(req: httpx.Request) -> httpx.Response:
                captured.append(json.loads(req.content.decode("utf-8")))
                body = first_completion if len(captured) == 1 else second_completion
                return httpx.Response(200, headers={"content-type": "application/json"}, content=body)

            client = httpx.Client(transport=httpx.MockTransport(_sync_handler))
            try:
                model = _make_model(http_client=client)
                first_msg = _roundtrip_checkpoint(model.invoke([HumanMessage(content="Search")]))
                dangling = DanglingToolCallMiddleware()
                repaired: list[list] = []
                dangling.wrap_model_call(
                    type("Req", (), {"messages": [HumanMessage(content="Search"), first_msg], "override": staticmethod(lambda **kw: type("Req", (), kw)())})(),
                    lambda r: (repaired.append(r.messages), AIMessage(content="ok"))[1],
                )
                repaired_persisted = [_roundtrip_checkpoint(m) for m in repaired[0]]
                model.invoke([*repaired_persisted, HumanMessage(content="Continue")])
            finally:
                client.close()
        else:

            async def _run_async() -> None:
                async def _async_handler(req: httpx.Request) -> httpx.Response:
                    captured.append(json.loads(req.content.decode("utf-8")))
                    body = first_completion if len(captured) == 1 else second_completion
                    return httpx.Response(200, headers={"content-type": "application/json"}, content=body)

                aclient = httpx.AsyncClient(transport=httpx.MockTransport(_async_handler))
                try:
                    model = _make_model(http_async_client=aclient)
                    first_msg = _roundtrip_checkpoint(await model.ainvoke([HumanMessage(content="Search")]))
                    dangling = DanglingToolCallMiddleware()
                    repaired: list[list] = []
                    dangling.wrap_model_call(
                        type("Req", (), {"messages": [HumanMessage(content="Search"), first_msg], "override": staticmethod(lambda **kw: type("Req", (), kw)())})(),
                        lambda r: (repaired.append(r.messages), AIMessage(content="ok"))[1],
                    )
                    repaired_persisted = [_roundtrip_checkpoint(m) for m in repaired[0]]
                    await model.ainvoke([*repaired_persisted, HumanMessage(content="Continue")])
                finally:
                    await aclient.aclose()

            asyncio.run(_run_async())

        out_tcs = captured[1]["messages"][1]["tool_calls"]
        assert len(out_tcs) == 2
        assert out_tcs[0]["id"] == "a"
        assert out_tcs[0]["function"]["name"] == "search"
        assert out_tcs[0]["extra_content"] == {"google": {"thought_signature": "sig_ws_exact"}}
        assert out_tcs[1]["id"].startswith("deerflow_synthetic_tool_call_")
        assert out_tcs[1]["function"]["name"] == "search"
        assert out_tcs[1]["extra_content"] == {"google": {"thought_signature": "sig_ws_fallback"}}


def test_token_budget_hard_stop_preserves_unsigned_invalid_call_positions():
    """Pruning a valid sibling leaves only the second malformed ID-less search call signed after repair."""
    import asyncio
    import json
    from unittest.mock import MagicMock

    import httpx

    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware
    from deerflow.agents.middlewares.token_budget_middleware import TokenBudgetMiddleware
    from deerflow.config.token_budget_config import TokenBudgetConfig

    first_completion = json.dumps(
        {
            "id": "chatcmpl-inv-pos",
            "object": "chat.completion",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "Searching",
                        "tool_calls": [
                            {
                                "id": "valid-1",
                                "type": "function",
                                "function": {"name": "search", "arguments": '{"q": "ok"}'},
                            },
                            {
                                "type": "function",
                                "function": {"name": "search", "arguments": "{bad_first"},
                            },
                            {
                                "type": "function",
                                "function": {"name": "search", "arguments": "{bad_second"},
                                "extra_content": {"google": {"thought_signature": "sig_second_invalid"}},
                            },
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 600, "completion_tokens": 600, "total_tokens": 1200},
        }
    ).encode("utf-8")
    second_completion = json.dumps(
        {
            "id": "chatcmpl-inv-pos-ok",
            "object": "chat.completion",
            "created": 2,
            "model": "gemini-2.5-pro",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
        }
    ).encode("utf-8")

    for async_mode in (False, True):
        captured: list[dict] = []
        budget_mw = TokenBudgetMiddleware.from_config(TokenBudgetConfig(max_tokens=1000, hard_stop=True, enabled=True))
        runtime = MagicMock()
        runtime.context = {"thread_id": "t-inv", "run_id": f"r-inv-{async_mode}"}

        if not async_mode:

            def _sync_handler(req: httpx.Request) -> httpx.Response:
                captured.append(json.loads(req.content.decode("utf-8")))
                body = first_completion if len(captured) == 1 else second_completion
                return httpx.Response(200, headers={"content-type": "application/json"}, content=body)

            client = httpx.Client(transport=httpx.MockTransport(_sync_handler))
            try:
                model = _make_model(http_client=client)
                raw_msg = model.invoke([HumanMessage(content="Search")])
                budget_update = budget_mw.after_model({"messages": [raw_msg]}, runtime)
                assert budget_update is not None
                stopped_msg = _roundtrip_checkpoint(budget_update["messages"][0])
                assert stopped_msg.tool_calls == []
                assert len(stopped_msg.invalid_tool_calls) == 2

                dangling = DanglingToolCallMiddleware()
                repaired: list[list] = []
                dangling.wrap_model_call(
                    type("Req", (), {"messages": [HumanMessage(content="Search"), stopped_msg], "override": staticmethod(lambda **kw: type("Req", (), kw)())})(),
                    lambda r: (repaired.append(r.messages), AIMessage(content="ok"))[1],
                )
                model.invoke([*repaired[0], HumanMessage(content="Continue")])
            finally:
                client.close()
        else:

            async def _run_async() -> None:
                async def _async_handler(req: httpx.Request) -> httpx.Response:
                    captured.append(json.loads(req.content.decode("utf-8")))
                    body = first_completion if len(captured) == 1 else second_completion
                    return httpx.Response(200, headers={"content-type": "application/json"}, content=body)

                aclient = httpx.AsyncClient(transport=httpx.MockTransport(_async_handler))
                try:
                    model = _make_model(http_async_client=aclient)
                    raw_msg = await model.ainvoke([HumanMessage(content="Search")])
                    budget_update = await budget_mw.aafter_model({"messages": [raw_msg]}, runtime)
                    assert budget_update is not None
                    stopped_msg = _roundtrip_checkpoint(budget_update["messages"][0])
                    assert stopped_msg.tool_calls == []
                    assert len(stopped_msg.invalid_tool_calls) == 2

                    dangling = DanglingToolCallMiddleware()
                    repaired: list[list] = []
                    dangling.wrap_model_call(
                        type("Req", (), {"messages": [HumanMessage(content="Search"), stopped_msg], "override": staticmethod(lambda **kw: type("Req", (), kw)())})(),
                        lambda r: (repaired.append(r.messages), AIMessage(content="ok"))[1],
                    )
                    await model.ainvoke([*repaired[0], HumanMessage(content="Continue")])
                finally:
                    await aclient.aclose()

            asyncio.run(_run_async())

        out_tcs = captured[1]["messages"][1]["tool_calls"]
        assert len(out_tcs) == 2
        assert out_tcs[0]["id"].startswith("deerflow_synthetic_tool_call_")
        assert out_tcs[1]["id"].startswith("deerflow_synthetic_tool_call_")
        assert out_tcs[0]["id"] != out_tcs[1]["id"]
        assert "extra_content" not in out_tcs[0]
        assert "thought_signature" not in out_tcs[0]
        assert out_tcs[1]["extra_content"] == {"google": {"thought_signature": "sig_second_invalid"}}


def test_invalid_args_before_empty_args_duplicate_id_does_not_swap_signatures():
    """An invalid call before a valid empty-arg call sharing id and name keeps each signature in streaming replay."""
    import json

    import httpx

    for bad_args in ("]bad", "[1, 2]", "123", '"hello"'):
        captured: list[dict] = []
        events = [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "dup",
                                    "type": "function",
                                    "function": {"name": "search", "arguments": bad_args},
                                    "extra_content": {"google": {"thought_signature": "sig_bad"}},
                                },
                                {
                                    "index": 1,
                                    "id": "dup",
                                    "type": "function",
                                    "function": {"name": "search", "arguments": ""},
                                    "extra_content": {"google": {"thought_signature": "sig_empty_ok"}},
                                },
                            ],
                        },
                    }
                ]
            },
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        ]
        sse_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"

        def _handler(req: httpx.Request) -> httpx.Response:
            captured.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        try:
            model = _make_model(http_client=client)
            merged: AIMessageChunk | None = None
            for chunk in model.stream([HumanMessage(content="Search")]):
                merged = chunk if merged is None else merged + chunk
            assert merged is not None
            msg = _roundtrip_checkpoint(
                AIMessage(
                    content=merged.content,
                    tool_calls=merged.tool_calls,
                    invalid_tool_calls=merged.invalid_tool_calls,
                    additional_kwargs=merged.additional_kwargs,
                )
            )
            list(model.stream([HumanMessage(content="Search"), msg, HumanMessage(content="Continue")]))
        finally:
            client.close()

        out_tcs = captured[1]["messages"][1]["tool_calls"]
        assert len(out_tcs) == 2
        assert [(tc["function"]["arguments"], tc["extra_content"]["google"]["thought_signature"]) for tc in out_tcs] == [
            ("{}", "sig_empty_ok"),
            (bad_args, "sig_bad"),
        ]


def test_invalid_args_before_none_args_duplicate_id_does_not_swap_signatures():
    """An invalid call before a valid None-arg call sharing id and name keeps each signature in non-streaming replay."""
    model = _make_model()
    raw_response = {
        "id": "chatcmpl-swap-none",
        "object": "chat.completion",
        "created": 1,
        "model": "gemini-2.5-pro",
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "dup",
                            "type": "function",
                            "function": {"name": "search", "arguments": "{bad"},
                            "extra_content": {"google": {"thought_signature": "sig_bad"}},
                        },
                        {
                            "id": "dup",
                            "type": "function",
                            "function": {"name": "search", "arguments": None},
                            "extra_content": {"google": {"thought_signature": "sig_none_ok"}},
                        },
                    ],
                },
            }
        ],
    }
    msg = _roundtrip_checkpoint(model._create_chat_result(raw_response).generations[0].message)
    assert [tc["args"] for tc in msg.tool_calls] == [{}]
    assert [tc["args"] for tc in msg.invalid_tool_calls] == ["{bad"]

    payload = model._get_request_payload([HumanMessage(content="Search"), msg, HumanMessage(content="Continue")])
    out_tcs = payload["messages"][1]["tool_calls"]
    assert len(out_tcs) == 2
    assert [(tc["function"]["arguments"], tc["extra_content"]["google"]["thought_signature"]) for tc in out_tcs] == [
        ("{}", "sig_none_ok"),
        ("{bad", "sig_bad"),
    ]


def test_duplicate_unindexed_calls_then_indexed_metadata_delta_has_no_phantom_call():
    """An indexed metadata-only delta after two unindexed calls sharing an id must not fabricate a tool call."""
    import json

    import httpx

    events = [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "search", "arguments": '{"q": 1}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"id": "a", "type": "function", "function": {"name": "search", "arguments": '{"q": 2}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "a", "extra_content": {"google": {"thought_signature": "sig_ambiguous"}}}]}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    sse_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"

    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    try:
        model = _make_model(http_client=client)
        merged: AIMessageChunk | None = None
        for chunk in model.stream([HumanMessage(content="Search")]):
            merged = chunk if merged is None else merged + chunk
    finally:
        client.close()

    assert merged is not None
    assert [(tc["name"], tc["args"], tc["id"]) for tc in merged.tool_calls] == [
        ("search", {"q": 1}, "a"),
        ("search", {"q": 2}, "a"),
    ]
    assert merged.invalid_tool_calls == []


def test_unmatched_retained_call_does_not_steal_dropped_call_metadata():
    """A retained call with no original match must not take the id or signature reserved for a dropped call."""
    orig = AIMessage(
        content="",
        tool_calls=[
            {"id": "call_dropped", "name": "search", "args": {"q": "old"}, "type": "tool_call"},
            {"id": "call_kept", "name": "search", "args": {"q": "keep"}, "type": "tool_call"},
        ],
        additional_kwargs={
            "__deerflow_openai_tool_signatures__": [
                {"slot": 0, "id": "call_dropped", "name": "search", "args": '{"q": "old"}', "extra_content": {"google": {"thought_signature": "sig_dropped"}}},
                {"slot": 1, "id": "call_kept", "name": "search", "args": '{"q": "keep"}', "extra_content": {"google": {"thought_signature": "sig_kept"}}},
            ]
        },
    )
    cloned = clone_ai_message_with_tool_calls(
        orig,
        [
            {"id": None, "name": "search", "args": {"q": "new"}, "type": "tool_call"},
            orig.tool_calls[1],
        ],
    )
    synced = cloned.additional_kwargs["__deerflow_openai_tool_signatures__"]
    assert synced[0].get("id") != "call_dropped"
    assert "extra_content" not in synced[0]
    assert "thought_signature" not in synced[0]
    assert synced[1]["id"] == "call_kept"
    assert synced[1]["extra_content"] == {"google": {"thought_signature": "sig_kept"}}


def test_indexed_metadata_delta_before_later_function_keeps_id_and_signature():
    """An indexed metadata-only delta for a slot whose function arrives later keeps the call ID and signature."""
    import json

    import httpx

    events = [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "search", "arguments": '{"q": 1}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"id": "a", "type": "function", "function": {"name": "search", "arguments": '{"q": 2}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 2, "id": "a", "thought_signature": "sig3"}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 2, "function": {"name": "search", "arguments": '{"q": 3}'}}]}, "finish_reason": "tool_calls"}]},
    ]
    sse_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"

    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    try:
        model = _make_model(http_client=client)
        merged: AIMessageChunk | None = None
        for chunk in model.stream([HumanMessage(content="Search")]):
            merged = chunk if merged is None else merged + chunk
    finally:
        client.close()

    assert merged is not None
    assert [(tc["name"], tc["args"], tc["id"]) for tc in merged.tool_calls] == [
        ("search", {"q": 1}, "a"),
        ("search", {"q": 2}, "a"),
        ("search", {"q": 3}, "a"),
    ]
    persisted = _roundtrip_checkpoint(AIMessage(content=merged.content, tool_calls=merged.tool_calls, invalid_tool_calls=merged.invalid_tool_calls, additional_kwargs=merged.additional_kwargs))
    payload = model._get_request_payload([HumanMessage(content="Search"), persisted, HumanMessage(content="Continue")])
    out_tcs = payload["messages"][1]["tool_calls"]
    assert [tc["id"] for tc in out_tcs] == ["a", "a", "a"]
    assert out_tcs[2]["function"]["arguments"] == '{"q": 3}'
    assert out_tcs[2]["thought_signature"] == "sig3"


def test_retained_replacement_does_not_steal_signature_reserved_for_surviving_invalid_call():
    """A retained valid call that replaces an original call must not take the signature of a surviving invalid call."""
    orig = AIMessage(
        content="",
        tool_calls=[{"id": None, "name": "search", "args": {"q": 1}, "type": "tool_call"}],
        invalid_tool_calls=[{"id": None, "name": "search", "args": "{bad", "type": "invalid_tool_call", "error": None}],
        additional_kwargs={
            "__deerflow_openai_tool_signatures__": [
                {"slot": 0, "name": "search", "args": '{"q": 1}'},
                {"slot": 1, "name": "search", "args": "{bad", "extra_content": {"google": {"thought_signature": "sig_invalid"}}},
            ]
        },
    )
    cloned = clone_ai_message_with_tool_calls(
        orig,
        [{"id": "new", "name": "search", "args": {"q": 99}, "type": "tool_call"}],
    )
    model = _make_model()
    payload = model._get_request_payload([HumanMessage(content="Search"), cloned, HumanMessage(content="Continue")])
    out_tcs = payload["messages"][1]["tool_calls"]
    assert len(out_tcs) == 2
    assert out_tcs[0]["id"] == "new"
    assert out_tcs[0]["function"]["arguments"] == '{"q": 99}'
    assert "extra_content" not in out_tcs[0] and "thought_signature" not in out_tcs[0]
    assert out_tcs[1]["function"]["arguments"] == "{bad"
    assert out_tcs[1]["extra_content"] == {"google": {"thought_signature": "sig_invalid"}}


def test_partial_json_repaired_stream_calls_keep_their_own_signatures():
    """Arguments repaired by LangChain's partial-JSON parser still match their own captured records."""
    model = _make_model()
    msg = AIMessage(
        content="",
        tool_calls=[
            {"id": "a", "name": "search", "args": {"q": 1}, "type": "tool_call"},
            {"id": "a", "name": "search", "args": {"q": 2}, "type": "tool_call"},
        ],
        additional_kwargs={
            "__deerflow_openai_tool_signatures__": [
                {"slot": 0, "stream": True, "id": "a", "name": "search", "args": '{"q":1', "extra_content": {"google": {"thought_signature": "sig1"}}},
                {"slot": 1, "stream": True, "id": "a", "name": "search", "args": '{"q": 2}', "extra_content": {"google": {"thought_signature": "sig2"}}},
            ]
        },
    )
    for candidate in (msg, clone_ai_message_with_tool_calls(msg, msg.tool_calls)):
        payload = model._get_request_payload([HumanMessage(content="Search"), candidate, HumanMessage(content="Continue")])
        out_tcs = payload["messages"][1]["tool_calls"]
        assert [(tc["function"]["arguments"], tc["extra_content"]) for tc in out_tcs] == [
            ('{"q": 1}', {"google": {"thought_signature": "sig1"}}),
            ('{"q": 2}', {"google": {"thought_signature": "sig2"}}),
        ]


def test_indexed_metadata_delta_after_function_delta_keeps_id_and_signature():
    """A metadata-only delta after the slot's function delta still supplies the call ID and signature."""
    import json

    import httpx

    events = [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "search", "arguments": '{"q": 1}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"id": "a", "type": "function", "function": {"name": "search", "arguments": '{"q": 2}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 2, "function": {"name": "search", "arguments": '{"q": 3}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 2, "id": "a", "thought_signature": "s3"}]}, "finish_reason": "tool_calls"}]},
    ]
    sse_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"

    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    try:
        model = _make_model(http_client=client)
        merged: AIMessageChunk | None = None
        for chunk in model.stream([HumanMessage(content="Search")]):
            merged = chunk if merged is None else merged + chunk
    finally:
        client.close()

    assert merged is not None
    assert [(tc["name"], tc["args"], tc["id"]) for tc in merged.tool_calls] == [
        ("search", {"q": 1}, "a"),
        ("search", {"q": 2}, "a"),
        ("search", {"q": 3}, "a"),
    ]
    persisted = _roundtrip_checkpoint(AIMessage(content=merged.content, tool_calls=merged.tool_calls, invalid_tool_calls=merged.invalid_tool_calls, additional_kwargs=merged.additional_kwargs))
    payload = model._get_request_payload([HumanMessage(content="Search"), persisted, HumanMessage(content="Continue")])
    out_tcs = payload["messages"][1]["tool_calls"]
    assert [(tc["id"], tc["function"]["arguments"], tc.get("thought_signature")) for tc in out_tcs] == [
        ("a", '{"q": 1}', None),
        ("a", '{"q": 2}', None),
        ("a", '{"q": 3}', "s3"),
    ]


def test_later_slot_completion_preserves_slot_order_for_subagent_limit():
    """A call whose slot completes first still reaches LangChain after an earlier pending slot."""
    import json

    import httpx

    from deerflow.agents.middlewares.subagent_limit_middleware import SubagentLimitMiddleware

    events = [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "search", "arguments": '{"q": 1}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"id": "a", "type": "function", "function": {"name": "search", "arguments": '{"q": 2}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 2, "id": "a", "thought_signature": "s2"}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 3, "id": "b", "type": "function", "function": {"name": "task", "arguments": '{"prompt": "second"}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 2, "id": "a", "type": "function", "function": {"name": "task", "arguments": '{"prompt": "first"}'}}]}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]

    for drop_finish_reason in (False, True):
        stream_events = events[:-1] if drop_finish_reason else events
        sse_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in stream_events) + "data: [DONE]\n\n"

        def _handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        try:
            model = _make_model(http_client=client)
            merged: AIMessageChunk | None = None
            for chunk in model.stream([HumanMessage(content="Go")]):
                merged = chunk if merged is None else merged + chunk
        finally:
            client.close()

        assert merged is not None
        assert [(tc["name"], tc["args"], tc["id"]) for tc in merged.tool_calls] == [
            ("search", {"q": 1}, "a"),
            ("search", {"q": 2}, "a"),
            ("task", {"prompt": "first"}, "a"),
            ("task", {"prompt": "second"}, "b"),
        ]
        persisted = _roundtrip_checkpoint(AIMessage(content=merged.content, tool_calls=merged.tool_calls, invalid_tool_calls=merged.invalid_tool_calls, additional_kwargs=merged.additional_kwargs))
        payload = model._get_request_payload([HumanMessage(content="Go"), persisted, HumanMessage(content="Continue")])
        out_tcs = payload["messages"][1]["tool_calls"]
        assert [(tc["id"], tc["function"]["name"], tc["function"]["arguments"]) for tc in out_tcs] == [
            ("a", "search", '{"q": 1}'),
            ("a", "search", '{"q": 2}'),
            ("a", "task", '{"prompt": "first"}'),
            ("b", "task", '{"prompt": "second"}'),
        ]
        assert out_tcs[2]["thought_signature"] == "s2"

        limited = SubagentLimitMiddleware(max_concurrent=1)._truncate_task_calls({"messages": [persisted]})
        assert limited is not None
        kept_tasks = [tc for tc in limited["messages"][0].tool_calls if tc["name"] == "task"]
        assert [tc["args"]["prompt"] for tc in kept_tasks] == ["first"]


def test_orphan_metadata_does_not_take_zero_argument_call_signature():
    """Unbound metadata never wins over a record with an explicit matching name and arguments."""
    import json

    import httpx

    events = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {"id": "a", "type": "function", "function": {"name": "search", "arguments": '{"q": 1}'}, "thought_signature": "s1"},
                            {"id": "a", "type": "function", "function": {"name": "search", "arguments": '{"q": 2}'}, "thought_signature": "s2"},
                        ],
                    },
                }
            ]
        },
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "a", "thought_signature": "late"}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 2, "id": "a", "type": "function", "function": {"name": "search", "arguments": "{}"}, "thought_signature": "s3"}]}, "finish_reason": "tool_calls"}]},
    ]
    sse_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"

    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    try:
        model = _make_model(http_client=client)
        merged: AIMessageChunk | None = None
        for chunk in model.stream([HumanMessage(content="Search")]):
            merged = chunk if merged is None else merged + chunk
    finally:
        client.close()

    assert merged is not None
    assert [(tc["name"], tc["args"], tc["id"]) for tc in merged.tool_calls] == [
        ("search", {"q": 1}, "a"),
        ("search", {"q": 2}, "a"),
        ("search", {}, "a"),
    ]
    persisted = _roundtrip_checkpoint(AIMessage(content=merged.content, tool_calls=merged.tool_calls, invalid_tool_calls=merged.invalid_tool_calls, additional_kwargs=merged.additional_kwargs))
    payload = model._get_request_payload([HumanMessage(content="Search"), persisted, HumanMessage(content="Continue")])
    out_tcs = payload["messages"][1]["tool_calls"]
    assert [(tc["function"]["arguments"], tc.get("thought_signature")) for tc in out_tcs] == [
        ('{"q": 1}', "s1"),
        ('{"q": 2}', "s2"),
        ("{}", "s3"),
    ]


def test_non_streaming_literal_control_characters_in_arguments_keep_signatures():
    """Non-streaming arguments with a literal newline or tab match LangChain's lenient JSON parsing."""
    model = _make_model()
    for control_char in ("\n", "\t"):
        raw_args = '{"q":"line1' + control_char + 'line2"}'
        raw_response = {
            "id": "chatcmpl-ctrl",
            "object": "chat.completion",
            "created": 1,
            "model": "gemini-2.5-pro",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {"id": "a", "type": "function", "function": {"name": "search", "arguments": raw_args}, "extra_content": {"google": {"thought_signature": "s1"}}},
                            {"id": "a", "type": "function", "function": {"name": "search", "arguments": '{"q":2}'}, "extra_content": {"google": {"thought_signature": "s2"}}},
                        ],
                    },
                }
            ],
        }
        msg = _roundtrip_checkpoint(model._create_chat_result(raw_response).generations[0].message)
        assert [tc["args"] for tc in msg.tool_calls] == [{"q": f"line1{control_char}line2"}, {"q": 2}]
        assert msg.invalid_tool_calls == []

        payload = model._get_request_payload([HumanMessage(content="Search"), msg, HumanMessage(content="Continue")])
        out_tcs = payload["messages"][1]["tool_calls"]
        assert [tc["extra_content"] for tc in out_tcs] == [
            {"google": {"thought_signature": "s1"}},
            {"google": {"thought_signature": "s2"}},
        ]


def test_flushed_tool_calls_at_eof_mark_stream_truncated():
    """Calls flushed after a stream ends without a finish reason still mark the reply truncated."""
    import asyncio
    import json

    import httpx

    events = [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"index": 0, "id": "a", "thought_signature": "s0"}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 1, "id": "b", "type": "function", "function": {"name": "search", "arguments": '{"q": 1}'}}]}}]},
    ]

    def _drive(stream_events: list[dict], *, async_mode: bool) -> AIMessageChunk:
        sse_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in stream_events) + "data: [DONE]\n\n"

        if not async_mode:

            def _handler(_req: httpx.Request) -> httpx.Response:
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

            client = httpx.Client(transport=httpx.MockTransport(_handler))
            try:
                model = _make_model(http_client=client)
                merged: AIMessageChunk | None = None
                for chunk in model.stream([HumanMessage(content="Go")]):
                    merged = chunk if merged is None else merged + chunk
            finally:
                client.close()
            assert merged is not None
            return merged

        async def _run() -> AIMessageChunk:
            async def _async_handler(_req: httpx.Request) -> httpx.Response:
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

            aclient = httpx.AsyncClient(transport=httpx.MockTransport(_async_handler))
            try:
                model = _make_model(http_async_client=aclient)
                merged_async: AIMessageChunk | None = None
                async for chunk in model.astream([HumanMessage(content="Go")]):
                    merged_async = chunk if merged_async is None else merged_async + chunk
            finally:
                await aclient.aclose()
            assert merged_async is not None
            return merged_async

        return asyncio.run(_run())

    for async_mode in (False, True):
        truncated = _drive(events, async_mode=async_mode)
        assert [(tc["name"], tc["args"], tc["id"]) for tc in truncated.tool_calls] == [("search", {"q": 1}, "b")]
        assert truncated.response_metadata.get("stream_truncated") is True

        finished = _drive(events + [{"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}], async_mode=async_mode)
        assert [(tc["name"], tc["args"], tc["id"]) for tc in finished.tool_calls] == [("search", {"q": 1}, "b")]
        assert finished.response_metadata.get("stream_truncated") is not True


def test_buffered_fragments_merge_before_continuation():
    """A continuation arriving after the earlier-slot barrier clears merges with its buffered fragment."""
    import json

    import httpx

    events = [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"index": 0, "id": "a", "thought_signature": "s0"}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 1, "id": "b", "type": "function", "function": {"name": "search", "arguments": '{"q":'}}]}}]},
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": "a", "type": "function", "function": {"name": "task", "arguments": '{"prompt":"p"}'}},
                            {"index": 1, "function": {"arguments": "2}"}},
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    ]
    sse_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"

    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    try:
        model = _make_model(http_client=client)
        merged: AIMessageChunk | None = None
        for chunk in model.stream([HumanMessage(content="Go")]):
            merged = chunk if merged is None else merged + chunk
    finally:
        client.close()

    assert merged is not None
    assert [(tc["name"], tc["args"], tc["id"]) for tc in merged.tool_calls] == [
        ("task", {"prompt": "p"}, "a"),
        ("search", {"q": 2}, "b"),
    ]
    assert merged.invalid_tool_calls == []


def test_null_function_in_metadata_update_keeps_buffered_call():
    """A metadata-only update carrying ``function: null`` does not erase a held call's function payload."""
    import json

    import httpx

    events = [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"index": 0, "id": "a", "thought_signature": "s0"}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 1, "id": "b", "type": "function", "function": {"name": "search", "arguments": '{"q": 1}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 1, "id": "b", "thought_signature": "s1", "function": None}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "a", "type": "function", "function": {"name": "task", "arguments": '{"prompt":"p"}'}}]}, "finish_reason": "tool_calls"}]},
    ]
    sse_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"

    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    try:
        model = _make_model(http_client=client)
        merged: AIMessageChunk | None = None
        for chunk in model.stream([HumanMessage(content="Go")]):
            merged = chunk if merged is None else merged + chunk
    finally:
        client.close()

    assert merged is not None
    assert [(tc["name"], tc["args"], tc["id"]) for tc in merged.tool_calls] == [
        ("task", {"prompt": "p"}, "a"),
        ("search", {"q": 1}, "b"),
    ]
    persisted = _roundtrip_checkpoint(AIMessage(content=merged.content, tool_calls=merged.tool_calls, invalid_tool_calls=merged.invalid_tool_calls, additional_kwargs=merged.additional_kwargs))
    payload = model._get_request_payload([HumanMessage(content="Go"), persisted, HumanMessage(content="Continue")])
    out_tcs = payload["messages"][1]["tool_calls"]
    assert [(tc["function"]["name"], tc.get("thought_signature")) for tc in out_tcs] == [("task", "s0"), ("search", "s1")]


def test_reordered_stream_keeps_signatures_for_retained_task():
    """Calls drained in slot order still pair each signature record with its own call after truncation."""
    import json

    import httpx

    from deerflow.agents.middlewares.subagent_limit_middleware import SubagentLimitMiddleware

    events = [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"index": 0, "id": "x", "thought_signature": "s0"}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 2, "id": "a", "type": "function", "function": {"name": "task", "arguments": '{"prompt": "second"}'}, "thought_signature": "s2"}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 1, "id": "a", "type": "function", "function": {"name": "task", "arguments": '{"prompt": "first"}'}, "thought_signature": "s1"}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "x", "type": "function", "function": {"name": "search", "arguments": '{"q": 0}'}}]}, "finish_reason": "tool_calls"}]},
    ]
    sse_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"

    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    try:
        model = _make_model(http_client=client)
        merged: AIMessageChunk | None = None
        for chunk in model.stream([HumanMessage(content="Go")]):
            merged = chunk if merged is None else merged + chunk
    finally:
        client.close()

    assert merged is not None
    assert [(tc["name"], tc["args"], tc["id"]) for tc in merged.tool_calls] == [
        ("search", {"q": 0}, "x"),
        ("task", {"prompt": "first"}, "a"),
        ("task", {"prompt": "second"}, "a"),
    ]
    persisted = _roundtrip_checkpoint(AIMessage(content=merged.content, tool_calls=merged.tool_calls, invalid_tool_calls=merged.invalid_tool_calls, additional_kwargs=merged.additional_kwargs))
    limited = SubagentLimitMiddleware(max_concurrent=1)._truncate_task_calls({"messages": [persisted]})
    assert limited is not None
    kept = limited["messages"][0]
    assert [(tc["name"], tc["args"]) for tc in kept.tool_calls] == [("search", {"q": 0}), ("task", {"prompt": "first"})]
    payload = model._get_request_payload([HumanMessage(content="Go"), kept, HumanMessage(content="Continue")])
    out_tcs = payload["messages"][1]["tool_calls"]
    assert [(tc["function"]["name"], tc["function"]["arguments"], tc.get("thought_signature")) for tc in out_tcs] == [
        ("search", '{"q": 0}', "s0"),
        ("task", '{"prompt": "first"}', "s1"),
    ]
