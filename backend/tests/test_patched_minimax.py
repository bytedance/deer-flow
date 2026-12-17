from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage, ToolMessage

from deerflow.models.patched_minimax import PatchedChatMiniMax


def _make_model(**kwargs) -> PatchedChatMiniMax:
    return PatchedChatMiniMax(
        model="MiniMax-M3",
        api_key="test-key",
        base_url="https://example.com/v1",
        **kwargs,
    )


def test_get_request_payload_preserves_thinking_and_forces_reasoning_split():
    model = _make_model(extra_body={"thinking": {"type": "disabled"}})

    payload = model._get_request_payload([HumanMessage(content="hello")])

    assert payload["extra_body"]["thinking"]["type"] == "disabled"
    assert payload["extra_body"]["reasoning_split"] is True


def test_get_request_payload_strips_inconsistent_user_message_names():
    """MiniMax rejects user messages whose `name` fields differ (error 2013).

    DeerFlow middlewares tag user messages with internal provenance names
    (e.g. "summary", "user-input", "loop_warning"). langchain serializes those
    into the OpenAI-compatible payload, and MiniMax requires every user-role
    name to be consistent. Strip them so the request is accepted.
    """
    model = _make_model()

    payload = model._get_request_payload(
        [
            SystemMessage(content="system"),
            HumanMessage(content="older summary", name="summary"),
            AIMessage(content="ok"),
            HumanMessage(content="latest question", name="user-input"),
        ]
    )

    user_messages = [m for m in payload["messages"] if m["role"] == "user"]
    assert len(user_messages) == 2
    assert all(m.get("name") is None for m in user_messages)


def test_get_request_payload_restores_assistant_reasoning_content_across_tool_calls():
    model = _make_model()
    assistant_turn = AIMessage(
        content="",
        tool_calls=[{"name": "get_weather", "args": {"city": "Tokyo"}, "id": "call_1", "type": "tool_call"}],
        additional_kwargs={"reasoning_content": "Need to check the weather first."},
    )

    payload = model._get_request_payload(
        [
            HumanMessage(content="What is the weather in Tokyo?"),
            assistant_turn,
            ToolMessage(content="Sunny 22C", tool_call_id="call_1"),
        ]
    )

    assistant_messages = [m for m in payload["messages"] if m["role"] == "assistant"]
    assert len(assistant_messages) == 1
    assert assistant_messages[0]["reasoning_content"] == "Need to check the weather first."
    assert assistant_messages[0]["tool_calls"][0]["id"] == "call_1"


def test_create_chat_result_maps_reasoning_details_to_reasoning_content():
    model = _make_model()
    response = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "最终答案",
                    "reasoning_details": [
                        {
                            "type": "reasoning.text",
                            "id": "reasoning-text-1",
                            "format": "MiniMax-response-v1",
                            "index": 0,
                            "text": "先分析问题，再给出答案。",
                        }
                    ],
                },
                "finish_reason": "stop",
            }
        ],
        "model": "MiniMax-M3",
    }

    result = model._create_chat_result(response)
    message = result.generations[0].message

    assert message.content == "最终答案"
    assert message.additional_kwargs["reasoning_content"] == "先分析问题，再给出答案。"
    assert result.generations[0].text == "最终答案"


def test_create_chat_result_maps_reasoning_content_to_reasoning_content():
    model = _make_model()
    response = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "最终答案",
                    "reasoning_content": "先分析问题，再给出答案。",
                },
                "finish_reason": "stop",
            }
        ],
        "model": "MiniMax-M3",
    }

    result = model._create_chat_result(response)
    message = result.generations[0].message

    assert message.content == "最终答案"
    assert message.additional_kwargs["reasoning_content"] == "先分析问题，再给出答案。"
    assert result.generations[0].text == "最终答案"


def test_create_chat_result_prefers_reasoning_details_over_reasoning_content():
    model = _make_model()
    response = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "最终答案",
                    "reasoning_details": [{"type": "reasoning.text", "text": "structured"}],
                    "reasoning_content": "native",
                },
                "finish_reason": "stop",
            }
        ],
        "model": "MiniMax-M3",
    }

    result = model._create_chat_result(response)

    assert result.generations[0].message.additional_kwargs["reasoning_content"] == "structured\n\nnative"


def test_create_chat_result_falls_back_when_reasoning_details_are_blank():
    model = _make_model()
    response = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "最终答案",
                    "reasoning_details": [{"type": "reasoning.text", "text": "  "}],
                    "reasoning_content": "native",
                },
                "finish_reason": "stop",
            }
        ],
        "model": "MiniMax-M3",
    }

    result = model._create_chat_result(response)

    assert result.generations[0].message.additional_kwargs["reasoning_content"] == "native"


def test_create_chat_result_strips_inline_think_tags():
    model = _make_model()
    response = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "<think>\n这是思考过程。\n</think>\n\n真正回答。",
                },
                "finish_reason": "stop",
            }
        ],
        "model": "MiniMax-M3",
    }

    result = model._create_chat_result(response)
    message = result.generations[0].message

    assert message.content == "真正回答。"
    assert message.additional_kwargs["reasoning_content"] == "这是思考过程。"
    assert result.generations[0].text == "真正回答。"


def test_create_chat_result_preserves_whitespace_without_inline_think_tags():
    model = _make_model()
    indented = "    example()\n"
    response = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": indented,
                },
                "finish_reason": "stop",
            }
        ],
        "model": "MiniMax-M3",
    }

    result = model._create_chat_result(response)
    message = result.generations[0].message

    assert message.content == indented
    assert "reasoning_content" not in message.additional_kwargs
    assert result.generations[0].text == indented


def test_create_chat_result_preserves_literal_think_tags_with_split_reasoning():
    model = _make_model()
    answer = "```xml\n<think>example</think>\n```"
    response = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": answer,
                    "reasoning_content": "Internal reasoning.",
                },
                "finish_reason": "stop",
            }
        ],
        "model": "MiniMax-M3",
    }

    result = model._create_chat_result(response)
    message = result.generations[0].message

    assert message.content == answer
    assert message.additional_kwargs["reasoning_content"] == "Internal reasoning."
    assert result.generations[0].text == answer


def test_create_chat_result_only_strips_leading_inline_think_block():
    model = _make_model()
    body_only = "Use `<think>example</think>` inside code."
    response_body_only = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": body_only,
                },
                "finish_reason": "stop",
            }
        ],
        "model": "MiniMax-M3",
    }

    result_body_only = model._create_chat_result(response_body_only)
    msg_body_only = result_body_only.generations[0].message
    assert msg_body_only.content == body_only
    assert "reasoning_content" not in msg_body_only.additional_kwargs

    response_leading_and_body = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "<think>plan</think>\n\nUse `<think>example</think>` inside code.",
                },
                "finish_reason": "stop",
            }
        ],
        "model": "MiniMax-M3",
    }

    result_leading = model._create_chat_result(response_leading_and_body)
    msg_leading = result_leading.generations[0].message
    assert msg_leading.content == body_only
    assert msg_leading.additional_kwargs["reasoning_content"] == "plan"


def test_convert_chunk_to_generation_chunk_preserves_reasoning_deltas():
    model = _make_model()
    first = model._convert_chunk_to_generation_chunk(
        {
            "choices": [
                {
                    "delta": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_details": [
                            {
                                "type": "reasoning.text",
                                "id": "reasoning-text-1",
                                "format": "MiniMax-response-v1",
                                "index": 0,
                                "text": "The user",
                            }
                        ],
                    }
                }
            ]
        },
        AIMessageChunk,
        {},
    )
    second = model._convert_chunk_to_generation_chunk(
        {
            "choices": [
                {
                    "delta": {
                        "content": "",
                        "reasoning_details": [
                            {
                                "type": "reasoning.text",
                                "id": "reasoning-text-1",
                                "format": "MiniMax-response-v1",
                                "index": 0,
                                "text": " asks.",
                            }
                        ],
                    }
                }
            ]
        },
        AIMessageChunk,
        {},
    )
    answer = model._convert_chunk_to_generation_chunk(
        {
            "choices": [
                {
                    "delta": {
                        "content": "最终答案",
                    },
                    "finish_reason": "stop",
                }
            ],
            "model": "MiniMax-M3",
        },
        AIMessageChunk,
        {},
    )

    assert first is not None
    assert second is not None
    assert answer is not None

    combined = first.message + second.message + answer.message

    assert combined.additional_kwargs["reasoning_content"] == "The user asks."
    assert combined.content == "最终答案"


def test_convert_chunk_to_generation_chunk_preserves_reasoning_content_deltas():
    model = _make_model()
    first = model._convert_chunk_to_generation_chunk(
        {
            "choices": [
                {
                    "delta": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": "The user",
                    }
                }
            ]
        },
        AIMessageChunk,
        {},
    )
    second = model._convert_chunk_to_generation_chunk(
        {
            "choices": [
                {
                    "delta": {
                        "reasoning_content": " asks.",
                    }
                }
            ]
        },
        AIMessageChunk,
        {},
    )
    answer = model._convert_chunk_to_generation_chunk(
        {
            "choices": [
                {
                    "delta": {
                        "content": "最终答案",
                    },
                    "finish_reason": "stop",
                }
            ],
            "model": "MiniMax-M3",
        },
        AIMessageChunk,
        {},
    )

    assert first is not None
    assert second is not None
    assert answer is not None

    combined = first.message + second.message + answer.message

    assert combined.additional_kwargs["reasoning_content"] == "The user asks."
    assert combined.content == "最终答案"


def test_convert_chunk_prefers_reasoning_details_over_reasoning_content():
    model = _make_model()

    chunk = model._convert_chunk_to_generation_chunk(
        {
            "choices": [
                {
                    "delta": {
                        "reasoning_details": [{"type": "reasoning.text", "text": "structured"}],
                        "reasoning_content": "native",
                    }
                }
            ]
        },
        AIMessageChunk,
        {},
    )

    assert chunk is not None
    assert chunk.message.additional_kwargs["reasoning_content"] == "structured"


def test_convert_chunk_falls_back_when_reasoning_details_are_blank():
    model = _make_model()

    chunk = model._convert_chunk_to_generation_chunk(
        {
            "choices": [
                {
                    "delta": {
                        "reasoning_details": [{"type": "reasoning.text", "text": "  "}],
                        "reasoning_content": "native",
                    }
                }
            ]
        },
        AIMessageChunk,
        {},
    )

    assert chunk is not None
    assert chunk.message.additional_kwargs["reasoning_content"] == "native"


def test_convert_chunk_to_generation_chunk_preserves_whitespace_reasoning_deltas():
    model = _make_model()
    chunks = []
    for reasoning in ["The", " ", "user", "\n  "]:
        chunks.append(
            model._convert_chunk_to_generation_chunk(
                {"choices": [{"delta": {"reasoning_content": reasoning}}]},
                AIMessageChunk,
                {},
            )
        )

    assert all(chunk is not None for chunk in chunks)
    combined = chunks[0].message
    for chunk in chunks[1:]:
        combined = combined + chunk.message

    assert combined.additional_kwargs["reasoning_content"] == "The user\n  "
