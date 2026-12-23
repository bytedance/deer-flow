from __future__ import annotations

import pytest
from deerflow_extension_api import ContentKind, provenance_kwargs
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, SystemMessage, ToolMessage

from app.gateway.conversation_access import _visible_text
from app.gateway.conversation_reader import project_visible_event_message
from deerflow.runtime.goal_synthesis import build_synthesis_context
from deerflow.runtime.visible_conversation import project_visible_conversation, project_visible_message


def _request(*, question="Choose one", request_id="request-1"):
    return ToolMessage(
        content="raw tool result must not leak",
        tool_call_id="call-1",
        id="tool-1",
        artifact={
            "human_input": {
                "version": 1,
                "kind": "human_input_request",
                "source": "ask_clarification",
                "request_id": request_id,
                "question": question,
                "options": [{"id": "secret-id", "label": "A", "value": "secret-value"}],
                "context": {"credential": "secret"},
            }
        },
    )


def _response(*, hidden=True, value="Option A"):
    return HumanMessage(
        content="transport content must not replace the answer",
        additional_kwargs={
            "hide_from_ui": hidden,
            "human_input_response": {
                "version": 1,
                "kind": "human_input_response",
                "source": "ask_clarification",
                "request_id": "request-1",
                "response_kind": "option",
                "option_id": "a",
                "value": value,
            },
        },
    )


def test_projection_uses_original_user_text_and_only_text_blocks():
    message = HumanMessage(
        content=[{"type": "text", "text": "redacted"}, {"type": "image_url", "image_url": {"url": "https://invalid"}}, {"type": "reasoning", "text": "private"}],
        additional_kwargs={"original_user_content": "original user request"},
    )
    assert project_visible_message(message).text == "original user request"
    without_original = HumanMessage(content=[{"type": "text", "text": "one"}, {"type": "image", "data": "secret"}, {"type": "text", "text": "two"}])
    assert project_visible_message(without_original).text == "one\ntwo"


def test_projection_strips_thinking_and_drops_tool_only_ai():
    visible = project_visible_message(AIMessage(content=[{"type": "text", "text": "<think>private</think>answer"}, {"type": "reasoning", "text": "private"}]))
    assert visible.role == "assistant"
    assert visible.text == "answer"
    assert project_visible_message(AIMessage(content="", tool_calls=[{"name": "tool", "args": {"secret": True}, "id": "call", "type": "tool_call"}])) is None
    assert project_visible_message(AIMessage(content="<think>only reasoning</think>")) is None


def test_goal_synthesis_preserves_human_only_input_text():
    message = HumanMessage(content=[{"type": "input_text", "text": "Draft a release plan"}])
    assert project_visible_message(message) is None

    assert project_visible_message(message, include_provider_text=True).text == "Draft a release plan"
    assert build_synthesis_context([message], None) == "User: Draft a release plan"


def test_goal_synthesis_preserves_assistant_output_text_and_user_agreement():
    messages = [
        AIMessage(
            content=[
                {"type": "output_text", "text": "I will draft the release plan"},
                {"type": "input_text", "text": "not assistant text"},
                {"type": "reasoning", "text": "private"},
                {"type": "image_url", "image_url": {"url": "https://invalid"}},
            ]
        ),
        HumanMessage(content="Yes, proceed"),
    ]

    assert build_synthesis_context(messages, None) == "Assistant: I will draft the release plan\nUser: Yes, proceed"


def test_projection_preserves_valid_hidden_response_and_excludes_invalid_hidden_human():
    visible = project_visible_message(_response())
    assert (visible.role, visible.text, visible.request_id, visible.kind) == ("user", "Option A", "request-1", "human_input_response")
    invalid = HumanMessage(content="hidden raw content", additional_kwargs={"hide_from_ui": True, "human_input_response": {"kind": "human_input_response"}})
    assert project_visible_message(invalid) is None


def test_projection_uses_only_normalized_human_input_question():
    visible = project_visible_message(_request())
    assert (visible.role, visible.text, visible.request_id, visible.kind) == ("assistant", "Choose one", "request-1", "human_input_question")
    empty = _request(question="")
    empty.content = "must not become a fabricated question"
    assert project_visible_message(empty) is None
    assert project_visible_message(ToolMessage(content="ordinary result", tool_call_id="call")) is None


def test_multiline_question_is_normalized_across_canonical_consumers():
    message = _request(question="  First line\n\nsecond\t  line  ")

    visible = project_visible_message(message)

    assert visible.text == "First line second line"
    assert project_visible_conversation([message]) == [visible]
    assert "Assistant (waiting for input): First line second line" in build_synthesis_context([message], None)


def test_plain_string_blocks_and_malformed_names_degrade_safely():
    message = HumanMessage(content=["reconcile", {"type": "text", "text": "state"}])
    assert project_visible_message(message).text == "reconcile\nstate"

    for name in (["summary"], {"name": "summary"}):
        malformed = {"type": "human", "content": "still visible", "name": name, "additional_kwargs": {}}
        assert project_visible_message(malformed).text == "still visible"


@pytest.mark.parametrize("additional_kwargs", [None, [], "malformed", 7])
def test_malformed_additional_kwargs_fall_back_to_visible_content(additional_kwargs):
    message = {"type": "human", "content": "still visible", "additional_kwargs": additional_kwargs}

    assert project_visible_message(message).text == "still visible"


@pytest.mark.parametrize(
    "message",
    [
        SystemMessage(content="system"),
        RemoveMessage(id="remove"),
        HumanMessage(content="summary", name="summary"),
        AIMessage(content="child result", name="subagent-result"),
        HumanMessage(content="memory", additional_kwargs=provenance_kwargs(ContentKind.MEMORY, "test")),
        HumanMessage(content="durable", additional_kwargs=provenance_kwargs(ContentKind.DURABLE_CONTEXT, "test")),
        HumanMessage(content="image", additional_kwargs=provenance_kwargs(ContentKind.IMAGE_PAYLOAD, "test")),
        HumanMessage(content="injected", additional_kwargs=provenance_kwargs(ContentKind.MIDDLEWARE_INJECTION, "test")),
        AIMessage(content="skill", additional_kwargs=provenance_kwargs(ContentKind.SKILL_BODY, "test")),
        HumanMessage(content="hidden", additional_kwargs={"hide_from_ui": True}),
    ],
)
def test_projection_excludes_non_conversation_messages(message):
    assert project_visible_message(message) is None


def test_goal_and_event_readers_share_the_canonical_turns():
    messages = [HumanMessage(content="Ship the change"), _request(), _response(), AIMessage(content="Done")]
    projected = project_visible_conversation(messages)
    context = build_synthesis_context(messages, None)
    assert [item.text for item in projected] == ["Ship the change", "Choose one", "Option A", "Done"]
    assert "Assistant (waiting for input): Choose one" in context
    assert "User (Human Input Card answer): Option A" in context
    for message, expected in zip(messages, projected, strict=True):
        row = {"seq": 1, "content": message.model_dump(), "metadata": {"caller": "lead_agent"}}
        if isinstance(message, ToolMessage):
            row["content"]["artifact"] = message.artifact
        assert project_visible_event_message(row).text == expected.text
        assert _visible_text(row) == (expected.role, expected.text)


def test_event_row_middleware_filter_is_preserved():
    row = {"seq": 1, "content": HumanMessage(content="injected").model_dump(), "metadata": {"caller": "middleware:memory"}}
    assert project_visible_event_message(row).text == "injected"
    assert _visible_text(row) is None


def test_empty_question_does_not_create_contentless_visible_or_goal_turn():
    message = _request(question="")
    assert project_visible_message(message) is None
    assert "waiting for input" not in build_synthesis_context([message], None)
    assert "raw tool result" not in build_synthesis_context([message], None)
