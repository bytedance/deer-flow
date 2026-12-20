"""Reasoning cleanup must not consume unrelated tag names."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.gateway.routers import input_polish, suggestions
from deerflow.utils.llm_text import leading_answer_prefix, strip_leading_think_blocks, strip_think_blocks


@pytest.mark.parametrize("name", ["think-tank", "think:note", "think.note", "think/other", "think=note", "THINK-card"])
@pytest.mark.parametrize("truncate_unclosed", [True, False])
def test_unrelated_tag_names_survive_between_real_reasoning_blocks(name: str, truncate_unclosed: bool) -> None:
    literal = f"<{name}>public content</{name}>"
    text = f"<think>first reasoning</think>before{literal}<think>second reasoning</think>after"
    assert strip_think_blocks(text, truncate_unclosed=truncate_unclosed) == f"before{literal}after"


@pytest.mark.parametrize("name", ["think-tank", "think:note", "think.note", "THINK-card"])
def test_unrelated_unclosed_tag_does_not_truncate_response(name: str) -> None:
    text = f"Explain <{name}> without dropping this answer."
    assert strip_think_blocks(text) == text


@pytest.mark.parametrize("text", ["<think", "<THINK", "<think>", "<think class='reasoning'>"])
def test_leading_unfinished_reasoning_still_has_no_visible_answer(text: str) -> None:
    assert strip_leading_think_blocks(text) == ""


@pytest.mark.parametrize("tag", ["<think/>", "<think />", "<THINK class='reasoning'/>"])
@pytest.mark.parametrize("truncate_unclosed", [True, False])
def test_self_closing_think_tag_preserves_text_before_next_reasoning_block(tag: str, truncate_unclosed: bool) -> None:
    text = f"before{tag}middle<think>private reasoning</think>after"
    assert strip_think_blocks(text, truncate_unclosed=truncate_unclosed) == "beforemiddleafter"


@pytest.mark.parametrize("tag", ["<think/>", "<think />", "<THINK class='reasoning'/>"])
def test_leading_self_closing_think_tag_preserves_answer_and_literal_tags(tag: str) -> None:
    assert strip_leading_think_blocks(f"{tag}answer <think>literal example</think>") == "answer <think>literal example</think>"


@pytest.mark.parametrize("cleaner", [strip_think_blocks, strip_leading_think_blocks], ids=["inline", "leading"])
def test_self_closing_and_complete_reasoning_blocks_can_be_combined(cleaner) -> None:
    assert cleaner("<think/><think>private reasoning</think><think />answer") == "answer"


@pytest.mark.parametrize("cleaner", [strip_think_blocks, strip_leading_think_blocks], ids=["inline", "leading"])
@pytest.mark.parametrize("quote", ["'", '"'])
def test_self_closing_delimiter_inside_quoted_attribute_does_not_expose_reasoning(cleaner, quote: str) -> None:
    text = f"<think note={quote}/>{quote}>private reasoning</think>answer"
    assert cleaner(text) == "answer"


@pytest.mark.parametrize("name", ["think/other", "think//"])
def test_unrelated_slash_tag_remains_visible_in_leading_answer(name: str) -> None:
    text = f"<{name}>public content</{name}>"
    assert strip_leading_think_blocks(text) == text


@pytest.mark.parametrize("tag", ["<think/>", "<think />"])
@pytest.mark.parametrize("indent", ["    ", "\t"])
def test_self_closing_think_tag_in_indented_code_remains_literal(tag: str, indent: str) -> None:
    text = f"{indent}{tag}\nanswer"
    assert strip_leading_think_blocks(text) == text.strip()


@pytest.mark.parametrize("tag", ["<think/>", "<think />"])
def test_self_closing_think_tag_does_not_hide_suggestions(tag: str) -> None:
    assert suggestions._parse_json_string_list(f'{tag}["What next?"]') == ["What next?"]


@pytest.mark.parametrize("tag", ["<think/>", "<think />"])
def test_input_polish_removes_self_closing_tag_without_losing_draft(tag: str) -> None:
    assert input_polish._clean_rewritten_text(f"before{tag}after") == "beforeafter"


def test_suggestions_parser_preserves_unrelated_tag_inside_json() -> None:
    text = '<think>choose questions</think>\n["How does <think-tank> work?", "What next?"]'
    assert suggestions._parse_json_string_list(text) == ["How does <think-tank> work?", "What next?"]


def test_generate_suggestions_keeps_questions_with_unrelated_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(suggestions, "get_current_user_from_request", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(suggestions, "authorize_model_use", lambda *_args, **_kwargs: None)
    invoke = AsyncMock(return_value='<think>choose questions</think>\n["How does <think-tank> work?", "What next?"]')
    monkeypatch.setattr(suggestions, "run_oneshot_llm", invoke)
    result = asyncio.run(
        suggestions.generate_suggestions.__wrapped__(
            "thread-tags",
            suggestions.SuggestionsRequest(messages=[suggestions.SuggestionMessage(role="user", content="Explain custom HTML tags")], n=2),
            request=None,
            config=SimpleNamespace(suggestions=SimpleNamespace(enabled=True, max_suggestions=2)),
        )
    )
    assert result.suggestions == ["How does <think-tank> work?", "What next?"]
    invoke.assert_awaited_once()


def test_input_polish_keeps_unrelated_tag_before_real_reasoning() -> None:
    text = "Use <think-tank>public content</think-tank>.<think>private reasoning</think>"
    assert input_polish._clean_rewritten_text(text) == "Use <think-tank>public content</think-tank>."


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("<think>Compare candidates.</think>The release checklist is complete.", "The release checklist is complete."),
        ("\n<think>\nCompare candidates.\n</think>\nThe release checklist is complete.", "The release checklist is complete."),
        ('<THINK class="reasoning">Compare candidates.</THINK >\nVisible answer.', "Visible answer."),
        ("<think>First.</think>\n<think>Second.</think>\nVisible answer.", "Visible answer."),
        ("<think>Only reasoning.</think>", ""),
        ("<think>Unfinished reasoning.", ""),
        ("<thi", ""),
        ("```xml\n<think>literal example</think>\n```", "```xml\n<think>literal example</think>\n```"),
        ("`<think>literal example</think>`", "`<think>literal example</think>`"),
        ("Use <think>literal example</think> in this document.", "Use <think>literal example</think> in this document."),
        ("    <think>indented code</think>", "<think>indented code</think>"),
        ("<thinker>ordinary XML</thinker>", "<thinker>ordinary XML</thinker>"),
        ("<think/>answer <think>literal example</think>", "answer <think>literal example</think>"),
        ("<think>Reasoning.</think>\n`<think>literal example</think>`", "`<think>literal example</think>`"),
        ("answer   ", "answer"),
    ],
)
@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 9])
def test_leading_answer_prefix_is_stable_across_streamed_chunks(content, expected, chunk_size):
    emitted = ""
    for end in range(chunk_size, len(content) + chunk_size, chunk_size):
        prefix = leading_answer_prefix(content[:end])
        assert prefix.startswith(emitted)
        emitted = prefix
    assert emitted == expected
    assert leading_answer_prefix(content) == expected
    if content != "<thi":
        # A partial leading tag is withheld until the full text proves whether
        # it starts a reasoning block; complete text matches the final cleaner.
        assert strip_leading_think_blocks(content) == expected


def test_leading_answer_prefix_handles_empty_text():
    assert leading_answer_prefix("") == ""
