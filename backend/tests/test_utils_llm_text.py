"""Tests for ``deerflow.utils.llm_text``."""

from __future__ import annotations

import json
import time
from unittest.mock import Mock

import pytest

from deerflow.utils import llm_text
from deerflow.utils.llm_text import (
    decode_json_payload,
    extract_response_text,
    strip_leading_think_blocks,
    strip_markdown_code_fence,
    strip_think_blocks,
)


@pytest.mark.parametrize("language", ["json", "JSON", ""])
@pytest.mark.parametrize("line_ending", ["\n", "\r\n"])
def test_decode_json_payload_accepts_a_complete_fence_after_citations(language: str, line_ending: str) -> None:
    text = line_ending.join(("Source [1].", f"  ```{language}\t", "", '{"satisfied": true}', "  ```\t", "See [2]."))

    assert decode_json_payload(text) == {"satisfied": True}


def test_decode_json_payload_handles_many_unterminated_fences(monkeypatch: pytest.MonkeyPatch) -> None:
    fence_body_pattern = Mock(wraps=llm_text._JSON_FENCE_BODY_RE)
    monkeypatch.setattr(llm_text, "_JSON_FENCE_BODY_RE", fence_body_pattern)
    text = '["Q1"]\n' + "```json\n{\n" * 12_000

    assert decode_json_payload(text) == ["Q1"]
    assert fence_body_pattern.match.call_count == 1


@pytest.mark.parametrize(
    "text",
    [
        'The [test output](report.txt) confirms it.\n{"satisfied": true}',
        '{"satisfied": true}\nSee ["Test output"](report.txt).',
        'See ["Test output"](report(1).txt).\n{"satisfied": true}',
        'See [test output](<report final.txt>).\n{"satisfied": true}',
        '{"satisfied": true}\nSee ["Test output"](report.txt "Final report").',
    ],
)
def test_decode_json_payload_ignores_markdown_links(text: str) -> None:
    assert decode_json_payload(text) == {"satisfied": True}


@pytest.mark.parametrize(
    "text",
    [
        '- [x] Tests passed\n{"satisfied": true}',
        '{"satisfied": true}\n- [ ] File the test report',
        '```json\n{"satisfied": true}\n```\n1. [ ] File the test report',
    ],
)
def test_decode_json_payload_ignores_markdown_task_markers(text: str) -> None:
    assert decode_json_payload(text) == {"satisfied": True}


def test_decode_json_payload_preserves_standalone_empty_array() -> None:
    assert decode_json_payload("[ ]") == []


@pytest.mark.parametrize("language", ["text", ""])
def test_decode_json_payload_skips_closed_non_json_fence(language: str) -> None:
    text = f'```{language}\nTests passed\n```\n[Full report](report.txt)\n```json\n{{"satisfied": true}}\n```'

    assert decode_json_payload(text) == {"satisfied": True}


def test_decode_json_payload_keeps_shorter_fences_inside_code() -> None:
    log = "````text\n```\n[Full report](report.txt)\n````"
    text = log + '\n```json\n{"satisfied": true}\n```'

    assert decode_json_payload(text) == {"satisfied": True}


def test_decode_json_payload_preserves_array_before_parenthetical_prose() -> None:
    assert decode_json_payload('["Q1"](the answer is above)') == ["Q1"]


@pytest.mark.parametrize(
    "text",
    [
        '{"satisfied": true}\nSee ["Test output"](report.txt).\n{"satisfied": false}',
        '{"satisfied": true}\n["A second answer"](explanation follows here)',
        '{"satisfied": true} - [ ] File the test report',
    ],
)
def test_decode_json_payload_rejects_an_extra_payload(text: str) -> None:

    with pytest.raises(ValueError, match="More than one JSON payload"):
        decode_json_payload(text)


def test_decode_json_payload_skips_text_that_cannot_start_a_container(monkeypatch: pytest.MonkeyPatch) -> None:
    decoder = Mock(wraps=json.JSONDecoder())
    monkeypatch.setattr(llm_text.json, "JSONDecoder", Mock(return_value=decoder))
    text = '["Q1"]\n' + "{not-json\n" * 256

    assert decode_json_payload(text) == ["Q1"]
    assert decoder.raw_decode.call_count == 1


def test_decode_json_payload_limits_ambiguous_prose_scans(monkeypatch: pytest.MonkeyPatch) -> None:
    decoder = Mock(wraps=json.JSONDecoder())
    monkeypatch.setattr(llm_text.json, "JSONDecoder", Mock(return_value=decoder))
    text = '["Q1"]\n' + '{"key": invalid}\n' * 256

    with pytest.raises(ValueError, match="Too many ambiguous JSON payload candidates"):
        decode_json_payload(text)

    assert decoder.raw_decode.call_count == 1 + llm_text._MAX_EXTRA_JSON_CANDIDATE_CHECKS


@pytest.mark.parametrize("cleaner", [strip_think_blocks, strip_leading_think_blocks])
@pytest.mark.parametrize("tag", ['<think note=">"/>', "<think note='>'/>", '<THINK note="a > b" />'])
def test_self_closing_think_attributes_preserve_answer(cleaner, tag):
    assert cleaner(tag + '{"answer":"yes"}') == '{"answer":"yes"}'


@pytest.mark.parametrize("cleaner", [strip_think_blocks, strip_leading_think_blocks])
def test_quoted_slash_angle_is_not_a_self_closing_tag(cleaner):
    assert cleaner('<think note="/>">reasoning</think>answer') == "answer"


@pytest.mark.parametrize("cleaner", [strip_think_blocks, strip_leading_think_blocks])
def test_many_quoted_delimiters_in_empty_think_tag(cleaner):
    assert cleaner('<think note="' + ">" * 100000 + '"/>answer') == "answer"


# ---------------------------------------------------------------------------
# strip_think_blocks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "example",
    [
        "Use ``a ` <think>sample</think>``",
        "````xml\n```\n<think>sample</think>\n````",
        "~~~xml\n<think>\n~~~",
        "Example:\n\n    <think>sample</think>",
        "- ```xml\n  <think>sample</think>\n  ```",
        "- ~~~xml\n  <think>sample</think>",
        "1. Example:\n    ~~~xml\n    <think>\n    ~~~",
        "> ~~~xml\n> <think>\n> ~~~",
        r"Escaped \` marker",
    ],
)
def test_strip_think_blocks_preserves_markdown_examples_between_reasoning_blocks(example):
    text = f"<think>draft\n```</think>\n{example}\n<think>revision</think>Answer"
    assert strip_think_blocks(text, preserve_markdown_code=True) == f"{example}\nAnswer"


@pytest.mark.parametrize("prefix", ["# Heading `", "Unfinished `\n---", "Unfinished `\n* * *", "Unfinished `\n___"])
def test_think_blocks_after_markdown_boundaries_are_not_inline_code(prefix):
    assert strip_think_blocks(f"{prefix}\n<think>private</think>Answer", preserve_markdown_code=True) == f"{prefix}\nAnswer"


def test_reasoning_in_a_list_preserves_the_following_code_fence():
    text = "1. Example:<think>draft</think>\n    ~~~xml\n    <think>\n    ~~~\n\nDone"
    assert strip_think_blocks(text, preserve_markdown_code=True) == "1. Example:\n    ~~~xml\n    <think>\n    ~~~\n\nDone"


def test_markdown_parsing_work_is_bounded_across_multiline_thoughts(monkeypatch):
    parse = Mock(wraps=llm_text._MARKDOWN_BLOCKS.parse)
    monkeypatch.setattr(llm_text._MARKDOWN_BLOCKS, "parse", parse)
    text = "Use `x`.<think>draft\nfoo</think>\n\n" * 120

    assert strip_think_blocks(text, preserve_markdown_code=True) == ("Use `x`.\n\n" * 120).strip()
    assert sum(len(call.args[0]) for call in parse.call_args_list) <= 2 * len(text)


def test_strip_think_blocks_removes_complete_block() -> None:
    assert strip_think_blocks("before<think>reasoning</think>after") == "beforeafter"


def test_strip_think_blocks_removes_multiline_block() -> None:
    # DOTALL: the block spans newlines and surrounding whitespace is stripped.
    text = "answer\n<think>\nmulti\nline\n</think>\n"
    assert strip_think_blocks(text) == "answer"


def test_strip_think_blocks_is_case_insensitive_and_tolerates_close_spacing() -> None:
    assert strip_think_blocks("<THINK>x</THINK >done") == "done"


def test_strip_think_blocks_handles_open_tag_attributes() -> None:
    assert strip_think_blocks('<think class="a">secret</think>visible') == "visible"


def test_strip_think_blocks_removes_multiple_blocks_non_greedy() -> None:
    # Non-greedy matching removes each block independently, not everything
    # between the first open and the last close.
    assert strip_think_blocks("a<think>1</think>b<think>2</think>c") == "abc"


def test_strip_think_blocks_response_that_is_only_reasoning_becomes_empty() -> None:
    assert strip_think_blocks("<think>only</think>") == ""


def test_strip_think_blocks_passes_plain_text_through() -> None:
    assert strip_think_blocks("just text") == "just text"


def test_strip_think_blocks_truncates_unclosed_by_default() -> None:
    # A dangling open tag means the model was truncated mid-thought; drop the
    # rest of the text so downstream JSON parsers do not choke on it.
    assert strip_think_blocks("visible answer <think>partial reasoning") == "visible answer"


def test_strip_think_blocks_keeps_unclosed_tag_when_truncation_disabled() -> None:
    text = "visible answer <think>partial reasoning"
    assert strip_think_blocks(text, truncate_unclosed=False) == text


def test_strip_think_blocks_removes_complete_then_truncates_dangling() -> None:
    assert strip_think_blocks("<think>done</think>keep<think>trunc") == "keep"


def test_strip_think_blocks_removes_complete_and_keeps_dangling_when_disabled() -> None:
    result = strip_think_blocks("<think>done</think>keep<think>trunc", truncate_unclosed=False)
    assert result == "keep<think>trunc"


def test_strip_think_blocks_does_not_treat_junk_close_prefix_as_closing_tag() -> None:
    text = "a<think>x</thinky>b"
    assert strip_think_blocks(text) == "a"
    assert strip_think_blocks(text, truncate_unclosed=False) == text


def test_strip_think_blocks_accepts_multiline_whitespace_before_close() -> None:
    assert strip_think_blocks("<THINK>x</THINK\n >ok") == "ok"


def test_strip_think_blocks_consumes_multiple_opens_through_first_close() -> None:
    assert strip_think_blocks("<think>a<think>b</think>c") == "c"


@pytest.mark.parametrize("tag", ["<think>", "<think"])
@pytest.mark.parametrize("truncate_unclosed", [True, False])
def test_strip_think_blocks_handles_many_unclosed_tags_in_bounded_time(tag: str, truncate_unclosed: bool) -> None:
    text = "answer" + tag * 12_000
    expected = "answer" if tag.endswith(">") and truncate_unclosed else text
    start = time.perf_counter()
    assert strip_think_blocks(text, truncate_unclosed=truncate_unclosed) == expected
    assert time.perf_counter() - start < 1.0


# ---------------------------------------------------------------------------
# strip_markdown_code_fence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fence", ["```", "~~~"])
@pytest.mark.parametrize("line_ending", ["\n", "\r\n", "\r"])
def test_strip_markdown_code_fence_unwraps_language_fence(fence: str, line_ending: str) -> None:
    payload = '{"a": 1, "text": "first\u0085second\u2028third\u2029last"}'
    assert strip_markdown_code_fence(f"{fence}json{line_ending}{payload}{line_ending}{fence}") == payload


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_strip_markdown_code_fence_unwraps_bare_fence(fence: str) -> None:
    assert strip_markdown_code_fence(f"{fence}\nhello\n{fence}") == "hello"


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_strip_markdown_code_fence_ignores_surrounding_whitespace(fence: str) -> None:
    assert strip_markdown_code_fence(f"  {fence}json\n{{}}\n  {fence}  ") == "{}"


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_strip_markdown_code_fence_preserves_multiline_body(fence: str) -> None:
    fenced = f"{fence}python\r\ndef f():\r\n    return 1\r\n{fence}"
    assert strip_markdown_code_fence(fenced) == "def f():\r\n    return 1"


@pytest.mark.parametrize("line_ending", ["\n", "\r\n", "\r"])
def test_strip_markdown_code_fence_preserves_body_whitespace(line_ending: str) -> None:
    body = f"    x=1{line_ending}    y=2  "
    assert strip_markdown_code_fence(f"~~~markdown{line_ending}{body}{line_ending}~~~") == body


@pytest.mark.parametrize(
    ("fenced", "expected"),
    [
        ("~~~markdown\n```python\ndef f():\n    return 1\n```\n~~~", "```python\ndef f():\n    return 1\n```"),
        ("```markdown\n~~~\ninner\n~~~\n```", "~~~\ninner\n~~~"),
        ("~~~~markdown\n~~~\ninner\n~~~\n~~~~", "~~~\ninner\n~~~"),
        ("````markdown\n```\ninner\n```\n````", "```\ninner\n```"),
        ("~~~text\nhello\n~~~~", "hello"),
        ("```text\nhello\n````", "hello"),
        ("~~~foo`bar~baz\nhello\n~~~", "hello"),
        ("```markdown\nexample:\n    ```\nstill code\n```", "example:\n    ```\nstill code"),
    ],
)
def test_strip_markdown_code_fence_unwraps_commonmark_outer_fences(fenced: str, expected: str) -> None:
    assert strip_markdown_code_fence(fenced) == expected


def test_strip_markdown_code_fence_returns_plain_text_unchanged() -> None:
    assert strip_markdown_code_fence("plain text") == "plain text"


@pytest.mark.parametrize("text", ["see `code` here", "see ~tilde~ here"])
def test_strip_markdown_code_fence_ignores_inline_delimiters(text: str) -> None:
    assert strip_markdown_code_fence(text) == text


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_strip_markdown_code_fence_leaves_lone_fence_line_unchanged(fence: str) -> None:
    # Fewer than three lines cannot be an opening + body + closing fence.
    assert strip_markdown_code_fence(f"{fence}json") == f"{fence}json"
    assert strip_markdown_code_fence(f"{fence}\n{fence}") == f"{fence}\n{fence}"


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_strip_markdown_code_fence_leaves_unterminated_fence_unchanged(fence: str) -> None:
    assert strip_markdown_code_fence(f"{fence}\ncontent") == f"{fence}\ncontent"


@pytest.mark.parametrize(
    "text",
    [
        "```json\n{}\n~~~",
        "~~~json\n{}\n```",
        "````json\n{}\n```",
        "~~~~json\n{}\n~~~",
        "```json\n{}\n```python",
        "~~~json\n{}\n~~~ extra",
        "```foo`bar\nhello\n```",
        "```json\n{}\n    ```",
        "~~~json\n{}\n\t~~~",
        "```python\na = 1\n```\n\nand\n\n```python\nb = 2\n```",
        "~~~python\na = 1\n~~~\n\nand\n\n~~~python\nb = 2\n~~~",
        "```json\u2028hello\n```",
        "```json\nhello\u2028```",
        "~~~json\u0085hello\n~~~",
    ],
)
def test_strip_markdown_code_fence_leaves_invalid_or_multi_block_fences_unchanged(text: str) -> None:
    assert strip_markdown_code_fence(text) == text


@pytest.mark.parametrize("text", ["    ~~~text\nexample\n~~~", "~~~text\nexample\n~~~\u2028"])
def test_strip_markdown_code_fence_validates_before_trimming(text: str) -> None:
    assert strip_markdown_code_fence(text) == text.strip()


@pytest.mark.parametrize("delimiter", ["`", "~"])
def test_strip_markdown_code_fence_handles_adversarial_inputs_in_bounded_time(delimiter: str) -> None:
    long_line = delimiter * 50_000 + "json\nhello\n" + delimiter * 50_000
    many_lines = f"{delimiter * 4}text\n" + f"{delimiter * 3}\n" * 10_000 + f"{delimiter * 4}"
    start = time.perf_counter()
    assert strip_markdown_code_fence(long_line) == "hello"
    assert strip_markdown_code_fence(many_lines) == f"{delimiter * 3}\n" * 9_999 + delimiter * 3
    assert time.perf_counter() - start < 1.0


# ---------------------------------------------------------------------------
# extract_response_text
# ---------------------------------------------------------------------------


def test_extract_response_text_passes_string_through_verbatim() -> None:
    # No stripping: the raw string content is returned unchanged.
    assert extract_response_text("  hi  ") == "  hi  "


def test_extract_response_text_joins_string_blocks() -> None:
    assert extract_response_text(["a", "b"]) == "a\nb"


def test_extract_response_text_reads_text_and_output_text_blocks() -> None:
    content = [
        {"type": "text", "text": "x"},
        {"type": "output_text", "text": "y"},
    ]
    assert extract_response_text(content) == "x\ny"


def test_extract_response_text_ignores_non_text_blocks() -> None:
    content = [
        {"type": "tool_use", "text": "ignored"},
        {"type": "text", "text": "kept"},
    ]
    assert extract_response_text(content) == "kept"


def test_extract_response_text_mixes_string_and_dict_blocks() -> None:
    content = ["intro", {"type": "text", "text": "body"}]
    assert extract_response_text(content) == "intro\nbody"


def test_extract_response_text_skips_blocks_with_non_string_text() -> None:
    content = [{"type": "text", "text": 123}, {"type": "text", "text": "ok"}]
    assert extract_response_text(content) == "ok"


@pytest.mark.parametrize("block_type", [[], {}, ["text"], {"type": "text"}, None, False, 0, "image"])
def test_extract_response_text_skips_invalid_types_and_preserves_text(block_type: object) -> None:
    content = [
        "intro",
        {"type": block_type, "text": "ignored"},
        {"type": "text", "text": "body"},
        {"type": "output_text", "text": "ending"},
    ]
    assert extract_response_text(content) == "intro\nbody\nending"


def test_extract_response_text_returns_empty_for_empty_list() -> None:
    assert extract_response_text([]) == ""


def test_extract_response_text_returns_empty_for_none() -> None:
    assert extract_response_text(None) == ""


def test_extract_response_text_stringifies_other_types() -> None:
    assert extract_response_text(123) == "123"
    assert extract_response_text({"a": 1}) == str({"a": 1})
