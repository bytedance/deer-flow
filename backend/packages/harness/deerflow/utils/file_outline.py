"""Shared document outline extraction.

Extracted from ``file_conversion.py`` and ``uploads_middleware.py`` so both
the middleware and the ``list_uploaded_files`` tool can use the same code.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from pathlib import Path

from deerflow.uploads.companions import resolve_companion

logger = logging.getLogger(__name__)

# Regex for bold structural headings produced by pymupdf4llm when it can't
# promote bold text to a Markdown # heading (common in SEC filings).
#
# Chinese headings (第三节...) are already captured as standard # headings
# by pymupdf4llm, so they don't need this pattern.
_BOLD_HEADING_RE = re.compile(r"^\*\*((ITEM|PART|SECTION|SCHEDULE|EXHIBIT|APPENDIX|ANNEX|CHAPTER)\b[A-Z0-9 .,\-]*)\*\*\s*$")

# Regex for split-bold headings produced by pymupdf4llm when a heading spans
# multiple text spans in the PDF (e.g. section number and title are separate spans).
# Matches lines like:  **1** **Introduction**  or  **3.2** **Multi-Head Attention**
# Requirements:
#   1. Entire line consists only of **...** blocks separated by whitespace (no prose)
#   2. First block is a section number (digits and dots, e.g. "1", "3.2", "A.1")
#   3. One to three title blocks (four total) with [^*]+ (no * inside) to keep
#      the regex linear and avoid ReDoS on attacker-controlled content
#   4. Every block after the section number must contain text beyond numbers,
#      whitespace, punctuation, currency, or math/sign symbols (checked by
#      _is_numeric_or_punctuation_block), except that a punctuation-only
#      connector span (such as "&", "・", or "/") is allowed when it sits
#      between two text-bearing spans — excludes financial table columns
#      including Unicode minus signs and fullwidth punctuation/currency while
#      allowing titles such as **1** **概述**, **3.2** **Research** **&**
#      **Development**, or accented words
_SPLIT_BOLD_HEADING_RE = re.compile(r"^\*\*[\dA-Z][\d\.]*\*\*(?:\s+\*\*[^*]+\*\*){1,3}\s*$")
_BOLD_BLOCK_RE = re.compile(r"\*\*([^*]+)\*\*")
_NUMERIC_BLOCK_CATEGORIES = frozenset({"Nd", "Nl", "No", "Sc", "Sm", "Cf"})

# Maximum number of outline entries injected into the agent context.
# Keeps prompt size bounded even for very long documents.
MAX_OUTLINE_ENTRIES = 50

_OUTLINE_PREVIEW_LINES = 5
_OUTLINE_TITLE_MAX_CHARS = 200
_OUTLINE_PREVIEW_MAX_CHARS = 2000
_TRUNCATION_MARKER = "… (truncated)"

# Root-level Markdown fences allow up to three leading spaces. The rest of
# the line is an info string when opening, or whitespace only when closing.
_CODE_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")

# HTML comment blocks end on the first line containing -->.
_HTML_COMMENT_START_RE = re.compile(r"^ {0,3}<!--")

# ATX headings require 1-6 hashes and a space/tab separator (or end of line).
# Match the original indentation so indented code cannot become a heading.
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+(.*))?$")

# Root-level indented code starts at four columns, including
# a tab after up to three spaces. Do not strip it into a heading.
_INDENTED_CODE_RE = re.compile(r"^( {4}| {0,3}\t)")


def _strip_atx_closing_hashes(raw: str) -> str:
    """Remove a whitespace-separated terminal hash run in linear time."""
    trimmed = raw.rstrip(" \t")
    prefix = trimmed.rstrip("#")
    if len(prefix) < len(trimmed) and (not prefix or prefix[-1] in " \t"):
        return prefix.rstrip(" \t")
    return trimmed


def _clean_bold_title(raw: str) -> str:
    """Normalise a title string that may contain pymupdf4llm bold artefacts.

    pymupdf4llm sometimes emits adjacent bold spans as ``**A** **B**`` instead
    of a single ``**A B**`` block.  This helper merges those fragments and then
    strips a whole-title ``**...**`` wrapper. Mixed bold/plain text keeps its
    delimiters rather than losing the ends of separate spans.

    Examples::

        "**Overview**"                       → "Overview"
        "**UNITED STATES** **SECURITIES**"   → "UNITED STATES SECURITIES"
        "plain text"                         → "plain text"  (unchanged)
    """
    # Merge adjacent bold spans: "** **" → " "
    merged = re.sub(r"\*\*\s*\*\*", " ", raw).strip()
    # Strip one whole-title wrapper, not the ends of separate bold spans.
    if m := re.fullmatch(r"\*\*(.+?)\*\*", merged, re.DOTALL):
        if "**" not in m.group(1):
            return m.group(1).strip()
    return merged


def _is_numeric_or_punctuation_block(block: str) -> bool:
    """Return True if *block* contains only numeric, punctuation, currency, math, or space chars.

    Uses Unicode general categories so Unicode minus signs (``−`` U+2212),
    typographic dashes, fullwidth punctuation/currency (``￥``, ``（``, ``）``),
    and other non-ASCII currency/math symbols are treated like their ASCII
    equivalents while preserving non-ASCII text headings such as ``概述`` or
    ``Évaluation``.
    """
    # Compose negated operators like ≠ only for classification. NFC leaves
    # U+2ADC (FORKING) decomposed, so restore that math symbol explicitly.
    normalized = unicodedata.normalize("NFC", block).replace("\u2add\u0338", "\u2adc")
    for ch in normalized:
        if ch.isspace():
            continue
        category = unicodedata.category(ch)
        if category in _NUMERIC_BLOCK_CATEGORIES or category[0] == "P":
            continue
        return False
    return True


def _is_punctuation_only_block(block: str) -> bool:
    """Return True if *block* contains at least one punctuation char and only punctuation or whitespace."""
    has_punctuation = False
    for ch in block:
        if ch.isspace():
            continue
        if unicodedata.category(ch)[0] == "P":
            has_punctuation = True
            continue
        return False
    return has_punctuation


def _is_valid_split_bold_title_blocks(title_blocks: list[str]) -> bool:
    """Return True if *title_blocks* form a valid split-bold heading title.

    Every block must be text-bearing (not numeric/punctuation-only), except that
    a punctuation-only connector span (such as ``&``, ``・``, or ``/``) is
    allowed when it sits directly between two text-bearing spans.
    """
    if not title_blocks:
        return False
    is_text = [not _is_numeric_or_punctuation_block(block) for block in title_blocks]
    for index, block in enumerate(title_blocks):
        if is_text[index]:
            continue
        if 0 < index < len(title_blocks) - 1 and _is_punctuation_only_block(block) and is_text[index - 1] and is_text[index + 1]:
            continue
        return False
    return True


def _extract_split_bold_title(stripped: str) -> str | None:
    """Return the combined heading title for a split-bold line, or None if excluded."""
    if not _SPLIT_BOLD_HEADING_RE.match(stripped):
        return None
    blocks = _BOLD_BLOCK_RE.findall(stripped)
    if not _is_valid_split_bold_title_blocks(blocks[1:]):
        return None
    return " ".join(blocks)


def _truncate_outline_text(text: str, max_chars: int) -> str:
    """Keep the omission marker inside the summary's character budget."""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_TRUNCATION_MARKER):
        return "…"[:max_chars]
    return text[: max_chars - len(_TRUNCATION_MARKER)].rstrip() + _TRUNCATION_MARKER


def extract_outline(md_path: Path) -> list[dict]:
    """Extract document outline (headings) from a Markdown file.

    Recognises three heading styles produced by pymupdf4llm:

    1. Standard ATX headings: up to three spaces, then 1-6 '#' characters
       followed by a space/tab or end of line. Optional closing hashes are removed.
       Inline ``**...**`` wrappers and adjacent bold spans (``** **``) are
       cleaned so the title is plain text.

    2. Bold-only structural headings: ``**ITEM 1. BUSINESS**``, ``**PART II**``,
       etc.  SEC filings use bold+caps for section headings with the same font
       size as body text, so pymupdf4llm cannot promote them to # headings.

    3. Split-bold headings: ``**1** **Introduction**``, ``**3.2** **Attention**``.
       pymupdf4llm emits these when the section number and title text are
       separate spans in the underlying PDF (common in academic papers).

    Args:
        md_path: Path to the .md file.

    Returns:
        List of dicts with keys: title (str, at most 200 characters), line (int, 1-based).
        When the outline is truncated at MAX_OUTLINE_ENTRIES, a sentinel entry
        ``{"truncated": True}`` is appended as the last element so callers can
        render a "showing first N headings" hint without re-scanning the file.
        Returns an empty list if the file cannot be read or has no headings.
    """
    outline: list[dict] = []
    fence_char = ""
    fence_length = 0
    in_html_comment = False
    try:
        with md_path.open(encoding="utf-8-sig") as f:
            for lineno, line in enumerate(f, 1):
                if in_html_comment:
                    in_html_comment = "-->" not in line
                    continue

                fence = _CODE_FENCE_RE.match(line.rstrip("\r\n"))
                if fence_char:
                    if fence:
                        marker, suffix = fence.groups()
                        if marker[0] == fence_char and len(marker) >= fence_length and not suffix.strip(" \t"):
                            fence_char = ""
                    continue
                if _HTML_COMMENT_START_RE.match(line):
                    in_html_comment = "-->" not in line
                    continue
                if fence:
                    marker, info = fence.groups()
                    # Backtick info strings cannot contain backticks; tilde
                    # info strings have no such restriction.
                    if marker[0] == "~" or "`" not in info:
                        fence_char = marker[0]
                        fence_length = len(marker)
                        continue

                if _INDENTED_CODE_RE.match(line):
                    continue

                stripped = line.strip()
                if not stripped:
                    continue

                # Style 1: standard Markdown heading
                if m := _ATX_HEADING_RE.fullmatch(line.rstrip("\r\n")):
                    title = _clean_bold_title(_strip_atx_closing_hashes(m.group(1) or "").strip())
                    if title:
                        outline.append({"title": _truncate_outline_text(title, _OUTLINE_TITLE_MAX_CHARS), "line": lineno})

                # Style 2: single bold block with SEC structural keyword
                elif m := _BOLD_HEADING_RE.match(stripped):
                    title = m.group(1).strip()
                    if title:
                        outline.append({"title": _truncate_outline_text(title, _OUTLINE_TITLE_MAX_CHARS), "line": lineno})

                # Style 3: split-bold heading — **<num>** **<title>**
                # Enforces max 4 blocks and rejects numeric/punctuation columns after the number.
                elif title := _extract_split_bold_title(stripped):
                    outline.append({"title": _truncate_outline_text(title, _OUTLINE_TITLE_MAX_CHARS), "line": lineno})

                if len(outline) > MAX_OUTLINE_ENTRIES:
                    outline.pop()
                    outline.append({"truncated": True})
                    break
    except Exception:
        return []

    return outline


def extract_outline_for_file(file_path: Path) -> tuple[list[dict], list[str]]:
    """Return the document outline and fallback preview for *file_path*.

    Uses a server-owned conversion record for non-Markdown uploads.

    Returns:
        (outline, preview) where:
        - outline: list of ``{title, line}`` dicts (plus optional sentinel).
          Empty when no headings are found or no .md exists.
        - preview: first few non-empty lines of the .md, used as a content
          anchor when outline is empty, capped at 2000 characters across all lines.
          Empty when outline is non-empty (no fallback needed).
    """
    md_path = file_path if file_path.suffix.lower() == ".md" else resolve_companion(file_path)
    if md_path is None or not md_path.is_file():
        return [], []

    outline = extract_outline(md_path)
    if outline:
        logger.debug("Extracted %d outline entries from %s", len(outline), file_path.name)
        return outline, []

    # outline is empty — read the first few non-empty lines as a content preview
    preview: list[str] = []
    remaining_chars = _OUTLINE_PREVIEW_MAX_CHARS
    try:
        with md_path.open(encoding="utf-8-sig") as f:
            for line in f:
                stripped = line.strip()
                if stripped:
                    text = _truncate_outline_text(stripped, remaining_chars)
                    preview.append(text)
                    remaining_chars -= len(text)
                    if len(stripped) > len(text):
                        break
                if len(preview) >= _OUTLINE_PREVIEW_LINES or remaining_chars == 0:
                    break
    except Exception:
        logger.debug("Failed to read preview lines from %s", md_path, exc_info=True)
    return [], preview
