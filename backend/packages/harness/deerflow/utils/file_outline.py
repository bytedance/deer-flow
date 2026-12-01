"""Shared document outline extraction.

Extracted from ``file_conversion.py`` and ``uploads_middleware.py`` so both
the middleware and the ``list_uploaded_files`` tool can use the same code.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from deerflow.uploads.companions import resolve_companion

logger = logging.getLogger(__name__)

# Regex for bold structural headings produced by pymupdf4llm when it can't
# promote bold text to a Markdown # heading (common in SEC filings).
#
# Chinese headings (第三节...) are already captured as standard # headings
# by pymupdf4llm, so they don't need this pattern.
# Allow 0-3 leading spaces (real headings), but not 4+ (indented code).
_BOLD_HEADING_RE = re.compile(r"^ {0,3}\*\*((ITEM|PART|SECTION|SCHEDULE|EXHIBIT|APPENDIX|ANNEX|CHAPTER)\b[A-Z0-9 .,\-]*)\*\*\s*$", re.MULTILINE)

# Regex for split-bold headings produced by pymupdf4llm when a heading spans
# multiple text spans in the PDF (e.g. section number and title are separate spans).
# Matches lines like:  **1** **Introduction**  or  **3.2** **Multi-Head Attention**
# Requirements:
#   1. Entire line consists only of **...** blocks separated by whitespace (no prose)
#   2. First block is a section number (digits and dots, e.g. "1", "3.2", "A.1")
#   2. Every block after the section number must contain more than numbers, punctuation,
#      or currency symbols — excludes financial table columns while allowing titles such as
#      **1** **概述** or accented words (negative lookahead instead of [A-Za-z])
#   3. One to three title blocks (four total) with [^*]+ (no * inside) to keep
#      the regex linear and avoid ReDoS on attacker-controlled content
# Allow 0-3 leading spaces (real headings), but not 4+ (indented code).
_SPLIT_BOLD_HEADING_RE = re.compile(r"^ {0,3}\*\*[\dA-Z][\d\.]*\*\*(?:\s+\*\*(?![\d\s.,+\-–—/:()%$€£¥]+\*\*)[^*]+\*\*){1,3}\s*$", re.MULTILINE)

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
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+(.*))?$", re.MULTILINE)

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


def _truncate_outline_text(text: str, max_chars: int) -> str:
    """Keep the omission marker inside the summary's character budget."""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_TRUNCATION_MARKER):
        return "…"[:max_chars]
    return text[: max_chars - len(_TRUNCATION_MARKER)].rstrip() + _TRUNCATION_MARKER


def _normalize_with_mapping(content: str) -> tuple[str, list[int]]:
    """Normalize line endings to LF and return (normalized, position_map).

    Position map gives the original character index for each normalized index.
    Handles CRLF -> LF (2->1 char) and bare CR -> LF (1->1 char).
    """
    normalized_chars: list[str] = []
    pos_map: list[int] = []
    orig_idx = 0
    i = 0
    while i < len(content):
        ch = content[i]
        if ch == "\r":
            if i + 1 < len(content) and content[i + 1] == "\n":
                # CRLF -> LF
                normalized_chars.append("\n")
                pos_map.append(orig_idx)
                orig_idx += 2
                i += 2
            else:
                # bare CR -> LF
                normalized_chars.append("\n")
                pos_map.append(orig_idx)
                orig_idx += 1
                i += 1
        else:
            normalized_chars.append(ch)
            pos_map.append(orig_idx)
            orig_idx += 1
            i += 1
    return "".join(normalized_chars), pos_map


def _physical_line_at(content: str, orig_pos: int) -> int:
    """Return the 1-based physical line number (by LF count) at orig_pos in content."""
    return content[:orig_pos].count("\n") + 1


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

    Line numbers in the returned outline match the physical line numbering used
    by LocalSandbox.read_file and count_file_lines (LF-only boundaries).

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
    try:
        content = md_path.read_text(encoding="utf-8-sig")
    except Exception:
        return []

    # Track state for code fences and HTML comments using physical lines
    fence_char = ""
    fence_length = 0
    in_html_comment = False
    # Track physical line numbers that are inside code fences or HTML comments
    code_fence_lines: set[int] = set()
    html_comment_lines: set[int] = set()

    physical_lines = content.split("\n")
    physical_line_no = 0
    in_code_fence = False
    for physical_line in physical_lines:
        physical_line_no += 1
        line = physical_line

        if in_html_comment:
            html_comment_lines.add(physical_line_no)
            in_html_comment = "-->" not in line
            continue

        fence = _CODE_FENCE_RE.match(line.rstrip("\r"))
        if in_code_fence:
            code_fence_lines.add(physical_line_no)
            if fence:
                marker, suffix = fence.groups()
                if marker[0] == fence_char and len(marker) >= fence_length and not suffix.strip(" \t"):
                    fence_char = ""
                    in_code_fence = False
            continue
        if _HTML_COMMENT_START_RE.match(line):
            in_html_comment = "-->" not in line
            html_comment_lines.add(physical_line_no)
            continue
        if fence:
            marker, info = fence.groups()
            if marker[0] == "~" or "`" not in info:
                fence_char = marker[0]
                fence_length = len(marker)
                in_code_fence = True
                code_fence_lines.add(physical_line_no)
                continue

        if _INDENTED_CODE_RE.match(line):
            continue

    # Normalize for heading detection and map positions
    normalized, pos_map = _normalize_with_mapping(content)

    # Style 1: ATX headings
    for m in _ATX_HEADING_RE.finditer(normalized):
        title = _clean_bold_title(_strip_atx_closing_hashes(m.group(1) or "").strip())
        if title:
            orig_pos = pos_map[m.start()]
            line_no = _physical_line_at(content, orig_pos)
            if line_no in code_fence_lines or line_no in html_comment_lines:
                continue
            outline.append({"title": _truncate_outline_text(title, _OUTLINE_TITLE_MAX_CHARS), "line": line_no, "_pos": m.start()})

    # Style 2: bold structural headings
    for m in _BOLD_HEADING_RE.finditer(normalized):
        title = m.group(1).strip()
        if title:
            orig_pos = pos_map[m.start()]
            line_no = _physical_line_at(content, orig_pos)
            if line_no in code_fence_lines or line_no in html_comment_lines:
                continue
            outline.append({"title": _truncate_outline_text(title, _OUTLINE_TITLE_MAX_CHARS), "line": line_no, "_pos": m.start()})

    # Style 3: split-bold headings
    for m in _SPLIT_BOLD_HEADING_RE.finditer(normalized):
        title = " ".join(re.findall(r"\*\*([^*]+)\*\*", m.group(0)))
        if title:
            orig_pos = pos_map[m.start()]
            line_no = _physical_line_at(content, orig_pos)
            if line_no in code_fence_lines or line_no in html_comment_lines:
                continue
            outline.append({"title": _truncate_outline_text(title, _OUTLINE_TITLE_MAX_CHARS), "line": line_no, "_pos": m.start()})

    # Sort by line number, then by position in file
    outline.sort(key=lambda e: (e["line"], e.get("_pos", 0)))

    # Remove duplicates (same line, similar title)
    deduped: list[dict] = []
    seen = set()
    for entry in outline:
        key = (entry["line"], entry["title"][:50])
        if key not in seen:
            seen.add(key)
            deduped.append(entry)

    if len(deduped) > MAX_OUTLINE_ENTRIES:
        deduped = deduped[:MAX_OUTLINE_ENTRIES]
        deduped.append({"truncated": True})

    # Strip internal _pos field
    for entry in deduped:
        entry.pop("_pos", None)

    return deduped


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
        with md_path.open(encoding="utf-8-sig", newline="\n") as f:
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
