"""Tests for deerflow.utils.messages text extraction.

``message_to_text`` is the shared extractor that ``RunJournal._message_text``
(BaseMessage, with ``.text`` fallback) and the gateway thread-messages helper
(dict-shaped run_events rows, no fallback) now delegate to — see the
"consolidate message->text helpers" tracking issue.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from deerflow.utils.messages import (
    ORIGINAL_USER_CONTENT_KEY,
    is_real_user_message,
    message_content_to_text,
    message_to_text,
    restore_original_human_message,
)

# ---------- message_to_text: content shapes ----------


def test_plain_string_content():
    assert message_to_text(SimpleNamespace(content="hello")) == "hello"
    assert message_to_text({"content": "hi"}) == "hi"
    assert message_to_text(SimpleNamespace(content="")) == ""


def test_list_content_joins_without_separator():
    content = ["a", {"text": "B"}, {"content": "C"}, {"other": 1}, 42]
    expected = "aBC"  # strings + dict["text"] + nested dict["content"]; non-text dropped
    assert message_to_text(SimpleNamespace(content=content)) == expected
    assert message_to_text({"content": content}) == expected


def test_mapping_content_text_then_content_key():
    assert message_to_text(SimpleNamespace(content={"text": "T"})) == "T"
    assert message_to_text(SimpleNamespace(content={"content": "N"})) == "N"
    assert message_to_text(SimpleNamespace(content={"other": "x"})) == ""


def test_dict_message_without_content_key():
    assert message_to_text({}) == ""
    assert message_to_text({"role": "user"}) == ""


def test_non_text_content_returns_empty():
    assert message_to_text(SimpleNamespace(content=None)) == ""
    assert message_to_text(SimpleNamespace(content=123)) == ""


# ---------- text_attribute_fallback (journal behavior) ----------


def test_text_attribute_fallback_only_when_enabled():
    # Content yields nothing, but the message has a ``.text`` attribute.
    msg = SimpleNamespace(content=None, text="from-attr")
    assert message_to_text(msg, text_attribute_fallback=True) == "from-attr"
    assert message_to_text(msg) == ""  # default: no fallback


def test_empty_string_content_is_not_overridden_by_fallback():
    # Empty-string content matches the str branch and wins over the fallback.
    msg = SimpleNamespace(content="", text="from-attr")
    assert message_to_text(msg, text_attribute_fallback=True) == ""


def test_non_string_text_attribute_ignored():
    msg = SimpleNamespace(content=None, text=lambda: "callable-not-str")
    assert message_to_text(msg, text_attribute_fallback=True) == ""


# ---------- message_content_to_text unchanged (newline join, takes content) ----------


def test_message_content_to_text_still_joins_with_newline():
    assert message_content_to_text(["a", {"text": "b"}]) == "a\nb"


def test_message_content_to_text_none_content_is_empty_not_literal_none():
    # Content-less messages (tool-call-only turns, ``model_copy(update={"content": None})``
    # rewrites) must yield empty text: ``str(None)`` is the truthy literal ``"None"``, which
    # survives the ``text if text else ...`` fallbacks in the subagent executor and archive.
    assert message_content_to_text(None) == ""
    assert message_content_to_text(None) == message_to_text(SimpleNamespace(content=None))


@pytest.mark.parametrize("content, expected", [("None", "None"), (0, "0"), (False, "False")])
def test_message_content_to_text_preserves_non_none_values(content, expected):
    assert message_content_to_text(content) == expected


# ---------- restore_original_human_message ----------


def test_restore_original_human_message_restores_string_without_mutating_model_copy():
    wrapped = HumanMessage(
        content="--- BEGIN USER INPUT ---\nhello\n--- END USER INPUT ---",
        id="human-1",
        name="request",
        additional_kwargs={ORIGINAL_USER_CONTENT_KEY: "hello", "hide_from_ui": False},
        response_metadata={"source": "gateway"},
    )

    restored = restore_original_human_message(wrapped)

    assert restored is not wrapped
    assert restored.content == "hello"
    assert restored.id == "human-1"
    assert restored.name == "request"
    assert restored.additional_kwargs == {"hide_from_ui": False}
    assert restored.response_metadata == {"source": "gateway"}
    assert wrapped.content.startswith("--- BEGIN USER INPUT ---")
    assert wrapped.additional_kwargs[ORIGINAL_USER_CONTENT_KEY] == "hello"


def test_restore_original_human_message_preserves_mixed_non_text_blocks_in_order():
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}}
    file_block = {"type": "file", "file_id": "file-1"}
    document = {"type": "text-plain", "mime_type": "text/plain", "text": "document body"}
    wrapped = HumanMessage(
        content=[
            image,
            document,
            {"type": "input_text", "text": "--- BEGIN USER INPUT ---\ncompare\n--- END USER INPUT ---"},
            file_block,
        ],
        additional_kwargs={ORIGINAL_USER_CONTENT_KEY: "compare", "metadata": {"source": "user"}},
    )

    restored = restore_original_human_message(wrapped)

    assert restored.content == [image, document, {"type": "text", "text": "compare"}, file_block]
    assert restored.additional_kwargs == {"metadata": {"source": "user"}}
    assert wrapped.content[2]["text"].startswith("--- BEGIN USER INPUT ---")

    assert restored.content[0] is not wrapped.content[0]
    assert restored.content[0]["image_url"] is not wrapped.content[0]["image_url"]
    assert restored.additional_kwargs["metadata"] is not wrapped.additional_kwargs["metadata"]

    restored.content[0]["image_url"]["url"] = "data:image/png;base64,changed"
    restored.additional_kwargs["metadata"]["source"] = "history"

    assert wrapped.content[0]["image_url"]["url"] == "data:image/png;base64,abc"
    assert wrapped.additional_kwargs["metadata"]["source"] == "user"


@pytest.mark.parametrize("preamble", ["current_uploads", "uploaded_files"])
def test_restore_legacy_upload_history_keeps_only_captions_editable(preamble):
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}}
    document = {"type": "text-plain", "text": "document body"}
    wrapped = HumanMessage(
        content=[
            {"type": "text", "text": f"<{preamble}>report.txt</{preamble}>\n\n"},
            {"type": "input_text", "text": " caption A"},
            image,
            document,
            {"type": "text", "text": "caption B\n"},
        ],
        additional_kwargs={ORIGINAL_USER_CONTENT_KEY: " caption A\ndocument body\ncaption B\n"},
    )

    assert restore_original_human_message(wrapped).content == [
        {"type": "text", "text": " caption A"},
        image,
        document,
        {"type": "text", "text": "caption B\n"},
    ]


def test_restore_original_human_message_without_original_metadata_is_unchanged():
    message = HumanMessage(content="already UI-facing", additional_kwargs={"source": "user"})

    assert restore_original_human_message(message) is message


# ---------- is_real_user_message ----------


def _human_input_response(*, response_kind: str = "text", value: str = "staging") -> dict[str, object]:
    response: dict[str, object] = {
        "version": 1,
        "kind": "human_input_response",
        "source": "ask_clarification",
        "request_id": "clarification:call-abc",
        "response_kind": response_kind,
        "value": value,
    }
    if response_kind == "option":
        response["option_id"] = "yes"
    return response


def test_is_real_user_message_accepts_visible_human_message():
    assert is_real_user_message(HumanMessage(content="hello")) is True


def test_is_real_user_message_rejects_hidden_framework_message():
    message = HumanMessage(content="internal", additional_kwargs={"hide_from_ui": True})

    assert is_real_user_message(message) is False


def test_is_real_user_message_accepts_hidden_text_input_response():
    message = HumanMessage(
        content="staging",
        additional_kwargs={"hide_from_ui": True, "human_input_response": _human_input_response()},
    )

    assert is_real_user_message(message) is True


def test_is_real_user_message_accepts_hidden_option_input_response():
    message = HumanMessage(
        content="yes",
        additional_kwargs={"hide_from_ui": True, "human_input_response": _human_input_response(response_kind="option")},
    )

    assert is_real_user_message(message) is True


def test_is_real_user_message_rejects_malformed_hidden_input_response():
    message = HumanMessage(
        content="staging",
        additional_kwargs={
            "hide_from_ui": True,
            "human_input_response": {"version": 1, "kind": "human_input_response"},
        },
    )

    assert is_real_user_message(message) is False


def test_is_real_user_message_rejects_summary_even_with_input_response():
    message = HumanMessage(
        content="summary answer",
        name="summary",
        additional_kwargs={"hide_from_ui": True, "human_input_response": _human_input_response()},
    )

    assert is_real_user_message(message) is False
