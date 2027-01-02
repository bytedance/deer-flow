"""Utilities for normalizing LLM response text before structured parsing."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator

from markdown_it import MarkdownIt

# A word boundary also accepts punctuation in unrelated XML/HTML tag names.
# Keep the exact unfinished prefix for leading-summary cleanup.
# Accept the self-closing delimiter without treating <think/other> as reasoning.
_THINK_OPEN_PREFIX_RE = re.compile(r"<think(?=[\s>]|/>|$)", re.IGNORECASE)
_THINK_CLOSE_PREFIX_RE = re.compile(r"</think", re.IGNORECASE)
# Only block source ranges matter. Treat <think> as text, never as an HTML block.
_MARKDOWN_BLOCKS = MarkdownIt("commonmark", {"html": False}).disable(["inline", "reference"])
_LINE_BREAK_RE = re.compile(r"\r\n?|\n")
_CODE_MARKER_RE = re.compile(r"`|~~~| {4}|\t")
_INLINE_TOKEN_RE = re.compile(rf"`+|{_THINK_OPEN_PREFIX_RE.pattern}", re.IGNORECASE)


# A bare link destination ends at whitespace. Task markers need a list prefix.
_JSON_PROSE_TOKEN_RE = re.compile(
    r"^[ \t]*(?:[-+*]|[0-9]{1,9}[.)])[ \t]+\[[ xX]\](?=[ \t]|\r?$)"
    r"|\[(?:[^\[\]\r\n]|\[[^\[\]\r\n]*\])*\]\([ \t]*+"
    r"(?:<[^<>\r\n]*>|(?:[^()<>\s]|\([^()<>\s]*\))*+)"
    r"""(?:[ \t]++(?:"[^"\r\n]*"|'[^'\r\n]*'|\([^()\r\n]*\)))?[ \t]*+\)"""
    r"|(?P<container>[\[{])",
    re.MULTILINE,
)
_JSON_CONTAINER_START_RE = re.compile(r'\{[ \t\r\n]*(?=["}])|\[[ \t\r\n]*(?=[\[\]{"0-9tfnNI-])')
_MAX_EXTRA_JSON_CANDIDATE_CHECKS = 32
_NUMERIC_CITATION_RE = re.compile(r"\[[0-9]+(?:[ \t]*,[ \t]*[0-9]+)*\]")
_BACKTICK_FENCE_LINE_RE = re.compile(r"^[ \t]*(?P<delimiter>`{3,})(?P<info>[^`\r\n]*)\r?$", re.MULTILINE)
_JSON_FENCE_BODY_RE = re.compile(r"\s*(?=[\[{])")


def _split_json_fence(text: str) -> tuple[str, tuple[str, str]] | None:
    """Split out the first complete JSON fence in one pass over delimiter lines."""
    opening: re.Match[str] | None = None
    body_start: int | None = None
    for line in _BACKTICK_FENCE_LINE_RE.finditer(text):
        info = line["info"].strip()
        if opening is not None:
            closing_width = line.end("delimiter") - line.start("delimiter")
            if info or closing_width < opening.end("delimiter") - opening.start("delimiter"):
                continue
            if body_start is not None:
                return text[body_start : line.start()], (text[: opening.start()], text[line.end() :])
            opening = None
            continue

        opening = line
        if info.casefold() in ("", "json") and line.end() < len(text):
            body = _JSON_FENCE_BODY_RE.match(text, line.end() + 1)
            if body is not None:
                body_start = body.end()
    return None


def _json_container_offsets(text: str) -> Iterator[int]:
    """Find container openers outside Markdown links and task markers."""
    for token in _JSON_PROSE_TOKEN_RE.finditer(text):
        if token["container"]:
            yield token.start()


def decode_json_payload(text: str) -> object:
    """Decode a single outer container, allowing prose, citations and links.

    Reject ambiguous prose if checking the remaining container candidates
    requires too many decodes.
    """
    text = strip_think_blocks_outside_json_strings(text)
    fence = _split_json_fence(text)
    if fence is not None:
        candidate, surrounding = fence
    else:
        for start in _json_container_offsets(text):
            # A numeric bracket after prose can be a citation. A container
            # at the start of the reply still goes through caller validation.
            if start > 0 and _NUMERIC_CITATION_RE.match(text, start):
                continue
            candidate = text[start:]
            break
        else:
            raise ValueError("JSON payload was not found.")
        surrounding = ()

    decoder = json.JSONDecoder()
    value, end = decoder.raw_decode(candidate)
    remaining_checks = _MAX_EXTRA_JSON_CANDIDATE_CHECKS
    # Keep the closing delimiter so an inline suffix stays on the JSON line.
    for prose in (*surrounding, candidate[end - 1 :]):
        for start in _json_container_offsets(prose):
            if _NUMERIC_CITATION_RE.match(prose, start) or not _JSON_CONTAINER_START_RE.match(prose, start):
                continue
            # A failed decode may scan the full text to build its error. Cap
            # attempts across the response so ambiguous prose cannot repeat
            # that work without bound. Callers can retry a rejected payload.
            if remaining_checks == 0:
                raise ValueError("Too many ambiguous JSON payload candidates.")
            remaining_checks -= 1
            try:
                decoder.raw_decode(prose, idx=start)
            except json.JSONDecodeError:
                continue
            raise ValueError("More than one JSON payload was found.")
    return value


def _find_tag_end(text: str, start: int) -> int:
    """Find the closing delimiter outside single- or double-quoted attributes."""
    quote = ""
    for index in range(start, len(text)):
        char = text[index]
        if quote:
            if char == quote:
                quote = ""
        elif char in {"'", '"'}:
            quote = char
        elif char == ">":
            return index
    return -1


def _markdown_think_open(text: str, start: int, candidate: re.Match[str], prefix: str) -> re.Match[str] | None:
    """Parse through the candidate, growing the window only when it falls in code."""
    offset = start - len(prefix)
    stop = min(len(text), candidate.end() + 1)
    while True:
        source = prefix + text[start:stop]
        lines = [offset, *(offset + m.end() for m in _LINE_BREAK_RE.finditer(source)), stop]
        for token in _MARKDOWN_BLOCKS.parse(source):
            if token.type == "inline" and token.map:
                first, last = token.map
                match = _think_in_prose(text, max(start, lines[first]), lines[last])
                if match and match.end() < stop:
                    return match
        if stop == len(text):
            return None
        # Geometric growth bounds the total work even for many literal tags.
        stop = min(len(text), stop + (stop - offset))


def _think_in_prose(text: str, start: int, stop: int) -> re.Match[str] | None:
    """Inline code cannot cross a Markdown block boundary."""
    inline = ""
    for token in _INLINE_TOKEN_RE.finditer(text, start, stop):
        ticks = token[0]
        if ticks.startswith("`"):
            if not inline:
                pos = token.start()
                while pos and text[pos - 1] == "\\":
                    pos -= 1
                # An odd number of backslashes escapes only the first backtick.
                inline = ticks[1:] if (token.start() - pos) % 2 else ticks
            elif ticks == inline:
                inline = ""
        elif not inline:
            return token
    return None


def _is_self_closing_think_tag(text: str, start: int, end: int) -> bool:
    """Recognize a terminal slash only when it is outside quoted attributes."""
    if text[end - 2] != "/":
        return False
    quote = ""
    for char in text[start : end - 1]:
        if quote:
            if char == quote:
                quote = ""
        elif char in {"'", '"'}:
            quote = char
    return not quote


def _find_think_close(text: str, start: int) -> tuple[int, int] | None:
    """Find the first closing tag, allowing whitespace before its final ``>``."""
    while match := _THINK_CLOSE_PREFIX_RE.search(text, start):
        end = match.end()
        while end < len(text) and text[end].isspace():
            end += 1
        if end < len(text) and text[end] == ">":
            return match.start(), end + 1
        start = match.end()
    return None


def strip_think_blocks(text: str, *, truncate_unclosed: bool = True, preserve_markdown_code: bool = False) -> str:
    """Remove inline reasoning ``<think>`` blocks from a model response.

    With ``preserve_markdown_code``, tags inside code examples are literal. Self-closing
    ``<think/>`` tags are empty blocks and leave following text intact. A dangling,
    unclosed ``<think>`` open tag is treated as a model that was truncated
    mid-thought: when ``truncate_unclosed`` is True (the default, used by JSON
    parsers like suggestions/goal where trailing garbage must be dropped) the
    text is cut at that tag. Callers that may legitimately echo a literal
    ``<think>`` substring in their output (e.g. the input polisher rewriting a
    draft that mentions the tag) pass ``truncate_unclosed=False`` so the tag is
    preserved instead of silently discarding the rest of the text.
    """
    parts: list[str] = []
    start = 0
    while match := _THINK_OPEN_PREFIX_RE.search(text, start):
        if preserve_markdown_code and _CODE_MARKER_RE.search(text, start, match.start()):
            # Keep the preceding prose (including any list marker) and one non-space
            # column for the removed tag when the previous line has prose, without
            # inventing a paragraph before a root-level indented code block.
            prev = parts[-1] if parts else ""
            # Text emitted before this tag, including the gap since the last removal.
            before = "".join(parts) + text[start : match.start()]
            line_start = max(before.rfind("\n"), before.rfind("\r")) + 1
            if before[line_start:].strip():
                # Prose earlier on the same line: keep the removed tag's column.
                keep_column = True
            elif line_start == 0:
                # First line: same line as an earlier removed tag when something was removed.
                keep_column = bool(parts)
            else:
                # The tag starts its own line: only a blank preceding line makes it
                # root-level indented code; prose on the preceding line does not.
                prev_end = line_start - 1
                if before[prev_end] == "\n" and prev_end > 0 and before[prev_end - 1] == "\r":
                    prev_end -= 1
                prev_start = max(before.rfind("\n", 0, prev_end), before.rfind("\r", 0, prev_end)) + 1
                keep_column = bool(before[prev_start:prev_end].strip())
            prefix = prev + "x" if keep_column and parts else prev
            match = _markdown_think_open(text, start, match, prefix)
            if match is None:
                break
        end = _find_tag_end(text, match.end())
        if end < 0:
            break
        opening = match.start(), end + 1
        if _is_self_closing_think_tag(text, *opening):
            parts.append(text[start : opening[0]])
            start = opening[1]
            continue
        closing = _find_think_close(text, opening[1])
        if closing is None:
            if truncate_unclosed:
                return ("".join(parts) + text[start : opening[0]]).strip()
            break
        parts.append(text[start : opening[0]])
        start = closing[1]
    parts.append(text[start:])
    return "".join(parts).strip()


def strip_leading_think_blocks(text: str) -> str:
    """Remove leading reasoning for display summaries, leaving tags in the answer intact.

    Unlike structured-response parsing, a displayed answer may explain the
    tag in prose or code. Only a leading XML-style reasoning section is
    removed; an unfinished section has no answer to summarize. Leading
    self-closing tags are removed as empty reasoning sections.
    """
    start = 0
    while True:
        whitespace_start = start
        while start < len(text) and text[start].isspace():
            start += 1
        newline = text.rfind("\n", whitespace_start, start)
        indent = text[max(newline + 1, whitespace_start) : start]
        if (whitespace_start == 0 or newline >= 0) and ("\t" in indent or indent.startswith("    ")):
            break  # Root-level indented Markdown code is a literal example.
        opening = _THINK_OPEN_PREFIX_RE.match(text, start)
        if opening is None:
            break
        end = _find_tag_end(text, opening.end())
        if end >= 0 and _is_self_closing_think_tag(text, start, end + 1):
            start = end + 1
            continue
        closing = _find_think_close(text, end + 1) if end >= 0 else None
        if closing is None:
            return ""
        start = closing[1]
    return text[start:].strip()


def strip_markdown_code_fence(text: str) -> str:
    """Remove a single wrapping markdown code fence without rewriting its body."""
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines(keepends=True)
    if len(lines) >= 3 and lines[0].startswith("```") and lines[-1].startswith("```"):
        return "".join(lines[1:-1]).strip()
    return stripped


def extract_response_text(content: object) -> str:
    """Extract textual content from common chat-model response content shapes."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in ("text", "output_text"):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def strip_think_blocks_outside_json_strings(text: str) -> str:
    """Remove reasoning while preserving tags inside JSON string values.

    A response can contain citation brackets before the payload or multiple
    containers, so preserve quoted data in each container. An unclosed
    reasoning tag outside a string truncates the response.
    """
    out: list[str] = []
    quote = False
    depth = 0
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            out.append(char)
            if char == "\\" and index + 1 < len(text):
                out.append(text[index + 1])
                index += 2
                continue
            if char == '"':
                quote = False
            index += 1
            continue
        if char == '"' and depth:
            quote = True
            out.append(char)
            index += 1
            continue
        if char in "{[":
            depth += 1
            out.append(char)
            index += 1
            continue
        if char in "}]" and depth:
            depth -= 1
        if char == "<":
            opening = _THINK_OPEN_PREFIX_RE.match(text, index)
            if opening is not None:
                end = _find_tag_end(text, opening.end())
                if end >= 0:
                    if _is_self_closing_think_tag(text, index, end + 1):
                        index = end + 1
                        continue
                    closing = _find_think_close(text, end + 1)
                    if closing is not None:
                        index = closing[1]
                        continue
                    # Unclosed outside a string: truncated mid-thought, so the
                    # remainder cannot hold a payload either.
                    return "".join(out).strip()
        out.append(char)
        index += 1
    return "".join(out).strip()
