"""Persistent artifact handle registry for tool outputs (issue #4676).

MCP tools (and other tools) return file paths, URLs, task ids, and other
references in ``ToolMessage.content``. When context compaction summarizes the
conversation, those structured references are reduced to natural-language prose
and the LLM can no longer deterministically resolve them.

This module provides a short, deterministic ``handle`` for each artifact so the
model can reference it across turns, plus extraction helpers that turn a
``ToolMessage`` into ``ArtifactEntry`` records for ``ThreadState.tool_artifacts``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from langchain_core.messages import ToolMessage
from markdown_it.helpers import parseLinkDestination

from deerflow.agents.middlewares.tool_receipt import TOOL_RECEIPT_KEY, is_valid_receipt
from deerflow.agents.middlewares.tool_result_meta import (
    _SUBAGENT_FAILURE_STATUSES,
    TOOL_META_KEY,
    _http_error_category,
)
from deerflow.agents.thread_state import ArtifactEntry
from deerflow.subagents.status_contract import SUBAGENT_RESULT_BRIEF_KEY, SUBAGENT_STATUS_KEY
from deerflow.utils.bash_exit import BASH_TOOL_NAMES, bash_exit_status

_HANDLE_PREFIX = "art_"
_HANDLE_LENGTH = 8

# Virtual sandbox path prefix (used by local stdio MCP servers whose files live
# inside the mounted user-data tree).
_SANDBOX_PATH_PREFIX = "/mnt/user-data/"
_SANDBOX_PATH_PATTERN = re.compile(r"/mnt/user-data/\S+")
_LINK_LABEL_TOKEN = re.compile(r"\\.|[\[\]]|" + re.escape(_SANDBOX_PATH_PREFIX))
_LINK_TARGET_START = re.compile(r"\([ \t\r\n]*<?(?:/|https?://)", re.IGNORECASE)

# Delimiters a tool result may wrap a path in. A delimited span is one value, so a
# filename inside it keeps its spaces; the bare token scan below keeps its
# whitespace boundary, because nothing tells it where such a name would end.
_REF_QUOTE_DELIMITERS = {'"': '"', "'": "'", "`": "`", "“": "”", "‘": "’", "「": "」", "『": "』"}
_REF_LINE_BOUNDARY_PATTERN = re.compile(r"[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]")
_SPAN_BARE = "bare"
_SPAN_QUOTED = "quoted"
_SPAN_UNTERMINATED = "unterminated"

# Scan complete URLs before checking the path, so extensions in query strings
# cannot truncate a reference or turn a non-file URL into a file artifact.
# Require an authority for other schemes and protocol-relative URLs so a local
# file:/// path or consecutive slashes inside a path keep their local meaning.
_HTTP_URL_PREFIXES = ("http://", "https://")
_REMOTE_URL_PATTERN = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9+.-])(?i:https?)://"
    r"|(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*://(?=[^/?#])"
    r"|(?<![\w:/\\])//(?=[^/?#])"
    r")[^\s\"'`<>]+"
)
_REMOTE_FILE_EXTENSION_PATTERN = re.compile(
    r"\.(?:"
    r"png|jpg|jpeg|gif|webp|svg|bmp|tiff?|avif|heic"
    r"|html|pdf|csv|json|txt|log|md|zip"
    r"|xlsx?|pptx?|docx?|pptm|docm|xlsm"
    r"|odt|ods|odp|rtf|epub"
    r"|mp3|wav|m4a|ogg|flac|aac|opus"
    r"|mp4|m4v|mov|webm|mkv|avi"
    r")\Z",
    re.IGNORECASE,
)

# Structured-content keys whose string values are treated as concrete
# references (paths, URLs, remote task ids) rather than opaque payload.
# Deliberately excludes generic result keys such as `output`/`outputs`: their
# values are usually prose, and path-shaped refs inside them are already caught
# by the free-text scan over tool content.
_STRUCTURED_REF_KEYS = frozenset({"file", "files", "file_path", "path", "url", "urls"})
_STRUCTURED_TASK_KEYS = frozenset({"task_id", "job_id"})

# Characters stripped from detected refs: prose punctuation plus the closing
# quotes/brackets/backticks that markdown- and JSON-formatted tool output
# commonly wraps paths in, including CJK punctuation. `\S+` would otherwise
# consume them into `real_ref`.
_REF_TRAILING_NOISE_CHARS = ".,;:)]}\"'`\u3002\uff0c\uff1b\uff1a\u3001\uff09\u3011\u300b\u300d\u300f\u201d\u2019"
_REF_CLOSING_DELIMITERS = {")": "(", "]": "[", "}": "{", "）": "（", "】": "【", "》": "《", "」": "「", "』": "『", "”": "“", "’": "‘"}

# Content-block and structured-key refs are trusted only in these shapes.
# `data:`/`blob:` URIs can carry arbitrarily large embedded payloads (MCP
# embedded resources) that must never enter thread state, tool args, or crowd
# out the render budget; other schemes are equally unresolvable downstream.

_ARTIFACT_RENDER_CHAR_BUDGET = 3000
ARTIFACT_RENDER_HEADING = "## Available artifact handles"
ARTIFACT_RENDER_UPDATE_HEADING = "## Artifact handle changes"
_ARTIFACT_RENDER_PREAMBLE = (
    "These are persistent handles for tool-produced artifacts. Reference them by handle in tool arguments; they resolve automatically.",
    "Handles are local to this agent; task subagents do not share this registry. Return concrete references in delegated reports, not local handles.",
)
_ARTIFACT_RENDER_OMISSION_FRAGMENT = "more artifact handles not shown"
_ARTIFACT_RENDER_ROW = re.compile(r"^- `(?P<handle>[^`]+)` -> ")
# Same shape the resolution middleware recognizes: ``art_`` + 8 lowercase hex.
_ARTIFACT_HANDLE_RE = re.compile(r"art_[0-9a-f]{8}\Z")
ArtifactListingType = Literal["file", "image"]
ARTIFACT_LIST_RESULT_KEY = "deerflow_artifact_list_result"
_ARTIFACT_LIST_CURSOR_PREFIX = {None: "a", "file": "f", "image": "i"}
_ARTIFACT_LIST_CURSOR_RE = re.compile(r"[afi]\.[0-9a-f]{8}")
_ARTIFACT_LIST_MAX_ROWS = 20
_ARTIFACT_LIST_MAX_CHARS = 3000
_ARTIFACT_LIST_NAME_CHARS = 120
_ARTIFACT_LIST_TOOL_CHARS = 80
_STRUCTURED_DATA_MAX_BYTES = 4096
_STRUCTURED_MAX_NODES = 1024
_STRUCTURED_MAX_DEPTH = 32
_WINDOWS_ABSOLUTE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _is_referenceable_url(url: str) -> bool:
    """Accept http(s) URLs and absolute paths; reject any other URI scheme
    (including protocol-relative `//host` forms)."""
    if not url or len(url) > _STRUCTURED_DATA_MAX_BYTES or url.startswith("//"):
        return False
    try:
        if len(url.encode("utf-8")) > _STRUCTURED_DATA_MAX_BYTES:
            return False
    except UnicodeError:
        return False
    if url.startswith(_HTTP_URL_PREFIXES):
        try:
            return bool(urlsplit(url).netloc) and not any(char.isspace() for char in url)
        except ValueError:
            return False
    return url.startswith("/") or bool(_WINDOWS_ABSOLUTE_PATH_RE.match(url))


def _is_referenceable_task_id(value: str) -> bool:
    return bool(value) and len(value) <= 256 and not value.startswith(("data:", "blob:", "//")) and not any(char.isspace() for char in value)


def generate_handle(thread_id: str, tool_call_id: str, call_index: int, ref_ordinal: int = 0, *, occurrence_id: str | None = None) -> str:
    """Return a deterministic short handle for an artifact.

    Message IDs distinguish provider IDs reused across assistant turns and stay
    stable through checkpoint reload and compaction. ID-less standalone callers
    must supply an occurrence-specific ``call_index``. The ordinal distinguishes
    references within one result. Short hashes are identifiers, not credentials.
    """
    seed = f"{thread_id}:{tool_call_id}:{call_index}:{ref_ordinal}"
    if occurrence_id is not None:
        seed += f":{occurrence_id}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:_HANDLE_LENGTH]
    return f"{_HANDLE_PREFIX}{digest}"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _make_entry(
    *,
    handle: str,
    tool_name: str,
    tool_call_id: str,
    call_index: int,
    artifact_type: str,
    display_name: str,
    real_ref: str,
    created_at: str,
    mime_type: str | None = None,
) -> ArtifactEntry:
    entry: ArtifactEntry = {
        "handle": handle,
        "tool_name": tool_name,
        "tool_call_id": tool_call_id,
        "call_index": call_index,
        "artifact_type": artifact_type,
        "display_name": display_name,
        "real_ref": real_ref,
        "created_at": created_at,
    }
    if mime_type:
        entry["mime_type"] = mime_type
    return entry


def _strip_ref_trailing_noise(raw: str) -> str:
    """Strip prose closers while preserving paired ASCII/CJK delimiters inside a ref."""
    end = len(raw.rstrip(_REF_TRAILING_NOISE_CHARS))
    if end == len(raw):
        return raw

    unmatched_openers = dict.fromkeys(_REF_CLOSING_DELIMITERS.values(), 0)
    for index, char in enumerate(raw):
        if char in unmatched_openers:
            unmatched_openers[char] += 1
        elif (opener := _REF_CLOSING_DELIMITERS.get(char)) and unmatched_openers[opener]:
            unmatched_openers[opener] -= 1
            # An opener outside the detected token is prose; an opener inside
            # it makes this closer part of a literal directory name or URL.
            end = max(end, index + 1)
    return raw[:end]


def _classify_span(text: str, start: int, end: int | None = None) -> tuple[str, int | None]:
    """How the reference at ``start`` is delimited, and where a quoted span ends.

    ``bare`` paths keep the whitespace boundary. A ``quoted`` span ends at the matching
    delimiter on the same line, which is what keeps ``"report final.pdf"`` whole;
    ``unterminated`` is a span whose delimiter never closes on that line, and it produces
    no reference at all rather than a prefix of a filename that does not exist.
    """
    opener = text[start - 1] if start else ""
    if opener not in _REF_QUOTE_DELIMITERS:
        return _SPAN_BARE, None
    # URLs supply their token boundary; paths may extend through quoted spaces.
    end = len(text) if end is None else end
    line_break = _REF_LINE_BOUNDARY_PATTERN.search(text, start, end)
    line_end = line_break.start() if line_break else end
    # Odd backslash runs escape the wrapper; even runs leave it unescaped.
    # Exclude only the wrapper marker, without decoding backslashes in the path.
    escape_start = start - 1
    while escape_start and text[escape_start - 1] == "\\":
        escape_start -= 1
    escape_prefix = text[escape_start : start - 1]
    closer_marker = (escape_prefix if len(escape_prefix) % 2 else "") + _REF_QUOTE_DELIMITERS[opener]
    closer = text.find(closer_marker, start, line_end)
    if closer == -1:
        return _SPAN_UNTERMINATED, None
    return _SPAN_QUOTED, closer


def _is_referenceable_sandbox_path(raw: str) -> bool:
    """A sandbox path may contain spaces only when the tool delimited it.

    The size and single-line bounds still apply: a delimited span can carry prose, and an
    unbounded or multi-line value must not become a handle.
    """
    if not raw.startswith(_SANDBOX_PATH_PREFIX) or len(raw) == len(_SANDBOX_PATH_PREFIX):
        return False
    if _REF_LINE_BOUNDARY_PATTERN.search(raw) or "\t" in raw or raw != raw.strip():
        return False
    try:
        return len(raw.encode("utf-8")) <= _STRUCTURED_DATA_MAX_BYTES
    except UnicodeError:
        return False


def _is_markdown_destination(text: str, start: int) -> bool:
    while start and text[start - 1] in " \t\r\n":
        start -= 1
    return text.endswith("](", 0, start)


def _sandbox_link_destination(text: str, start: int, line_end: int) -> tuple[str, int] | None:
    # markdown-it needs the opening '<' to recognize a destination with spaces.
    if start and text[start - 1] == "<":
        start -= 1
    if not _is_markdown_destination(text, start):
        return None
    # A trailing backslash can otherwise escape the newline and consume the next path.
    destination = parseLinkDestination(text, start, line_end)
    # The closing '>' also delimits the path when a Markdown title follows.
    if not destination.ok or (text[start] != "<" and not text.startswith(")", destination.pos)):
        return None
    return destination.str, destination.pos


def _sandbox_link_labels(text: str) -> dict[int, int]:
    """Map a path in a Markdown label to the start of its link target."""
    labels: dict[int, int] = {}
    if "](" not in text or _SANDBOX_PATH_PREFIX not in text:
        return labels
    # Track the last path at each bracket depth in one pass. Escaped brackets are literal.
    paths: list[int | None] = []
    for token in _LINK_LABEL_TOKEN.finditer(text):
        if token[0] == "[":
            paths.append(None)
        elif token[0] == "]" and paths:
            path = paths.pop()
            if path is not None and _LINK_TARGET_START.match(text, token.end()):
                labels[path] = token.end() + 1
        elif token[0] == _SANDBOX_PATH_PREFIX and paths:
            paths[-1] = token.start()
    return labels


def _remote_url_spans(text: str) -> list[tuple[int, int]]:
    """Find complete URL tokens without swallowing an adjacent quoted or Markdown reference."""
    spans: list[tuple[int, int]] = []
    cursor = 0
    context_cursor = 0
    label_depth = 0
    escaped = False
    while (match := _REMOTE_URL_PATTERN.search(text, cursor)) is not None:
        start, end = match.span()
        # Track label context once, including text and earlier URLs in a label.
        # Rescanning the prefix for each URL would make long results quadratic.
        for char in text[context_cursor:start]:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == "[":
                label_depth += 1
            elif char == "]":
                label_depth = max(0, label_depth - 1)
        context_cursor = start
        kind, span_end = _classify_span(text, start, end + 1)
        if kind == _SPAN_QUOTED:
            assert span_end is not None
            end = min(end, span_end)
        else:
            if _is_markdown_destination(text, start):
                opener, closer = "(", ")"
            elif label_depth:
                opener, closer = "[", "]"
            else:
                opener = closer = ""
            if opener:
                # Keep Markdown labels and destinations separate, preserving
                # balanced brackets (including IPv6 hosts) inside the URL.
                depth = 0
                for index in range(start, end):
                    if text[index] == opener:
                        depth += 1
                    elif text[index] == closer:
                        if depth == 0:
                            end = index
                            break
                        depth -= 1
        spans.append((start, end))
        cursor = end
    return spans


def _detect_refs_in_text(text: str) -> list[dict[str, str]]:
    """Conservatively detect file paths and remote file URLs in free text."""
    refs: list[dict[str, str]] = []
    seen: set[str] = set()
    url_spans = _remote_url_spans(text)
    remaining_urls = iter(url_spans)
    url_start, url_end = next(remaining_urls, (len(text), len(text)))
    labels = _sandbox_link_labels(text)
    cursor = 0
    line_end = 0
    while (start := text.find(_SANDBOX_PATH_PREFIX, cursor)) != -1:
        while url_end <= start:
            url_start, url_end = next(remaining_urls, (len(text), len(text)))
        if url_start <= start < url_end:
            # A path inside a remote URL is not a separate sandbox reference,
            # including URLs that do not qualify as file artifacts themselves.
            cursor = url_end
            continue
        # Reuse the bound for every path on this line, including adjacent links.
        if start >= line_end:
            boundary = _REF_LINE_BOUNDARY_PATTERN.search(text, start)
            line_end = boundary.start() if boundary else len(text)
        cursor = start + 1
        kind, span_end = _classify_span(text, start)
        if kind == _SPAN_UNTERMINATED:
            # The opener says the path runs past this point or onto another line; a
            # whitespace-truncated prefix would name a file that does not exist.
            continue
        if kind == _SPAN_QUOTED:
            assert span_end is not None
            raw = text[start:span_end]
            cursor = span_end
        elif (destination := _sandbox_link_destination(text, start, line_end)) is not None:
            raw, cursor = destination
        elif (label_end := labels.get(start)) is not None and label_end <= line_end:
            cursor = label_end
            continue
        else:
            match = _SANDBOX_PATH_PATTERN.match(text, start)
            if match is None:
                continue
            cursor = match.end()
            raw = _strip_ref_trailing_noise(match.group(0))
        if raw in seen or not _is_referenceable_sandbox_path(raw):
            continue
        seen.add(raw)
        refs.append(
            {
                "type": "file",
                "ref": raw,
                "display": _display_name_for_ref(raw),
            }
        )
    for start, end in url_spans:
        raw = _strip_ref_trailing_noise(text[start:end])
        if raw in seen or not raw.startswith(_HTTP_URL_PREFIXES) or not _is_referenceable_url(raw):
            continue
        if not _REMOTE_FILE_EXTENSION_PATTERN.search(urlsplit(raw).path):
            continue
        seen.add(raw)
        refs.append(
            {
                "type": "file",
                "ref": raw,
                "display": raw.split("/")[-1],
            }
        )
    return refs


def _detect_tool_text_refs(tool_name: str, text: str) -> Iterator[dict[str, str]]:
    if tool_name != "grep" or not re.match(r"Found [0-9]+ matches under .+\n", text):
        yield from _detect_refs_in_text(text)
        return

    # _format_grep_results writes the search scope in the header, then
    # "path:line_number: text". Only the matched path identifies the file.
    for row in text.split("\n")[1:]:
        if row.startswith(_SANDBOX_PATH_PREFIX) and (marker := re.search(r":[0-9]+: ", row)):
            path = row[: marker.start()]
            if _is_referenceable_sandbox_path(path):
                yield {"type": "file", "ref": path, "display": _display_name_for_ref(path)}
            row = row[marker.end() :]
        yield from _detect_refs_in_text(row)


def _collect_structured_refs(value: Any, found: list[tuple[str, str]]) -> bool:
    """Collect reference keys with a bounded traversal; reject oversized shapes."""
    pending = [(None, value, 0)]
    visited = 0
    while pending:
        key, item, depth = pending.pop()
        visited += 1
        if visited > _STRUCTURED_MAX_NODES or depth > _STRUCTURED_MAX_DEPTH:
            return False
        if isinstance(item, (dict, list)) and len(item) + visited + len(pending) > _STRUCTURED_MAX_NODES:
            return False
        if isinstance(item, dict):
            pending.extend((child_key, child, depth + 1) for child_key, child in reversed(item.items()))
        elif isinstance(item, list):
            pending.extend((key, child, depth + 1) for child in reversed(item))
        elif isinstance(item, str) and (key in _STRUCTURED_REF_KEYS or key in _STRUCTURED_TASK_KEYS):
            found.append((key, item))
    return True


def _serialize_bounded_data(value: Any) -> str | None:
    """Keep complete JSON only when its shape and UTF-8 size fit the budget.

    Preflight strings and collection sizes before encoding, so an enormous
    unknown MCP payload cannot trigger unbounded json.dumps on the agent loop.
    """
    if not value:
        return None
    pending = [(value, 0)]
    visited = 0
    estimated_bytes = 0
    while pending:
        item, depth = pending.pop()
        visited += 1
        if visited > _STRUCTURED_MAX_NODES or depth > _STRUCTURED_MAX_DEPTH:
            return None
        if isinstance(item, str):
            if len(item) > _STRUCTURED_DATA_MAX_BYTES:
                return None
            try:
                estimated_bytes += len(item.encode("utf-8")) + 2
            except UnicodeError:
                return None
        elif isinstance(item, (dict, list)):
            if len(item) + visited + len(pending) > _STRUCTURED_MAX_NODES:
                return None
            estimated_bytes += 2 + len(item)
            if isinstance(item, dict):
                if any(not isinstance(key, str) for key in item):
                    return None
                pending.extend((child, depth + 1) for child in item.values())
                pending.extend((key, depth + 1) for key in item)
            else:
                pending.extend((child, depth + 1) for child in item)
        elif isinstance(item, int):
            if item.bit_length() > _STRUCTURED_DATA_MAX_BYTES:
                return None
        elif item is not None and not isinstance(item, float):
            return None
        if estimated_bytes > _STRUCTURED_DATA_MAX_BYTES:
            return None
    try:
        encoded = json.dumps(value, ensure_ascii=False)
        return encoded if len(encoded.encode("utf-8")) <= _STRUCTURED_DATA_MAX_BYTES else None
    except (ValueError, TypeError, UnicodeError):
        return None


def _display_name_for_ref(ref: str) -> str:
    return ref.replace("\\", "/").split("/")[-1] or ref


class _EntrySink:
    """Allocates sequential per-result ordinals so every extracted reference
    within one tool result gets a distinct handle."""

    def __init__(self, *, thread_id: str, tool_call_id: str, call_index: int, created_at: str, tool_name: str, occurrence_id: str | None):
        self._occurrence_id = occurrence_id
        self._thread_id = thread_id
        self._tool_call_id = tool_call_id
        self._call_index = call_index
        self._created_at = created_at
        self._tool_name = tool_name
        self._next_ordinal = 0

    def add(self, *, artifact_type: str, display_name: str, real_ref: str, mime_type: str | None = None) -> ArtifactEntry:
        entry = _make_entry(
            handle=generate_handle(self._thread_id, self._tool_call_id, self._call_index, self._next_ordinal, occurrence_id=self._occurrence_id),
            tool_name=self._tool_name,
            tool_call_id=self._tool_call_id,
            call_index=self._call_index,
            artifact_type=artifact_type,
            display_name=display_name,
            real_ref=real_ref,
            created_at=self._created_at,
            mime_type=mime_type,
        )
        self._next_ordinal += 1
        return entry


def _receipt_matches_result(receipt: object, result: ToolMessage) -> bool:
    """Return whether *receipt* is structurally valid and belongs to *result*."""
    if not is_valid_receipt(receipt):
        return False
    call_id = result.tool_call_id
    if not isinstance(call_id, str) or not call_id or receipt["tool_call_id"] != call_id:
        return False
    tool_name = result.name
    if tool_name is not None:
        if not isinstance(tool_name, str):
            return False
        if tool_name and receipt["tool_name"] != tool_name:
            return False
    return True


def _is_subagent_failure(kwargs: Mapping[str, Any]) -> bool:
    """Return whether persisted subagent metadata marks a failed delegation."""
    subagent_status = kwargs.get(SUBAGENT_STATUS_KEY)
    if not isinstance(subagent_status, str):
        return False
    if subagent_status in _SUBAGENT_FAILURE_STATUSES:
        return True
    if subagent_status == "max_turns_reached":
        result_brief = kwargs.get(SUBAGENT_RESULT_BRIEF_KEY)
        return not (isinstance(result_brief, str) and result_brief.strip())
    return False


def _is_error_tool_result(result: ToolMessage) -> bool:
    """Return whether *result* carries structured error status or failure metadata.

    ``ToolErrorHandlingMiddleware`` normalizes non-exception failures (``Error:``
    returns, JSON ``{"error": ...}`` payloads, non-zero ``bash`` exits, HTTP
    4xx/5xx responses, and non-completed ``task`` subagent runs) into
    ``additional_kwargs["deerflow_tool_meta"]`` while leaving
    ``ToolMessage.status`` at ``"success"``. Validate persisted metadata shapes
    defensively so untrusted checkpoints cannot raise during capture.
    """
    if result.status == "error":
        return True
    kwargs = result.additional_kwargs if isinstance(result.additional_kwargs, Mapping) else {}
    tool_meta = kwargs.get(TOOL_META_KEY)
    if isinstance(tool_meta, Mapping):
        meta_status = tool_meta.get("status")
        if meta_status == "error":
            return True
        if meta_status == "partial_success":
            return False
        if meta_status == "success" and tool_meta.get("source") != "content_analysis":
            return False
    receipt = kwargs.get(TOOL_RECEIPT_KEY)
    if _receipt_matches_result(receipt, result) and receipt["status"] == "error":
        return True
    if _is_subagent_failure(kwargs):
        return True
    artifact = result.artifact if isinstance(result.artifact, Mapping) else None
    if artifact is not None:
        response = artifact.get("deerflow_http_response")
        if isinstance(response, Mapping) and _http_error_category(response.get("status_code")) is not None:
            return True
    if isinstance(result.name, str) and result.name in BASH_TOOL_NAMES and isinstance(result.content, str):
        bash_status = bash_exit_status(result.content)
        if bash_status is not None and bash_status[0] == "error":
            return True
    return False


def extract_artifacts_from_result(
    result: ToolMessage,
    *,
    thread_id: str,
    call_index: int = 0,
    detect_refs_in_text: bool = True,
) -> list[ArtifactEntry]:
    """Extract artifact references from a ``ToolMessage``.

    Extraction sources, all combined (not mutually exclusive):

    1. ``ToolMessage.artifact["structured_content"]`` (MCP ``structuredContent``):
       string values under known keys (``file``/``path``/``url``/``task_id``/...)
       become concrete ``file``/``task`` entries; when no known key matches, the
       whole payload becomes a complete JSON ``data`` entry only within the
       4096-byte, 1024-node and 32-level limits. Empty/oversized payloads are skipped.
    2. ``artifact["resource_links"]`` — the ``{"name", "uri", "mime_type"}``
       entries the MCP conversion layer writes for downgraded ``ResourceLink``
       results — become ``file`` entries, subject to the same
       referenceability gate as every other ref source (``data:``/``blob:``
       and other unresolvable URIs are skipped).
    3. ``content`` blocks of type ``file`` / ``image`` with a top-level ``url``
       or legacy ``source.url`` become ``file`` / ``image`` entries. A present
       top-level URL takes precedence, with MIME metadata from the same shape.
       MCP image names are carried in the artifact, keyed by the block URL.
    4. ``content`` text blocks and plain-string results are scanned
       conservatively for sandbox paths and remote file URLs (gated by
       ``detect_refs_in_text``).

    Error results produce no entries. Every distinct reference from one
    result gets its own handle via a sequential ordinal; the same ``real_ref``
    surfaced by several sources (e.g. a ``resource_links`` entry and the
    placeholder text the conversion layer wrote for the same link) is kept
    only from the first source, so one resource never gets two handles. A
    typed ``file``/``image`` block that repeats a URL the free-text scan
    already found enriches that earlier entry with its type and MIME metadata
    in place, keeping its handle and position.
    """
    if _is_error_tool_result(result):
        return []

    now = _utc_now_iso()
    tool_name = result.name or "unknown"
    tool_call_id = result.tool_call_id or ""
    sink = _EntrySink(thread_id=thread_id, tool_call_id=tool_call_id, call_index=call_index, created_at=now, tool_name=tool_name, occurrence_id=result.id)
    entries: list[ArtifactEntry] = []
    entries_by_ref: dict[str, ArtifactEntry] = {}

    def _add_unique(*, from_text: bool = False, explicit_name: str | None = None, **fields: Any) -> None:
        # Several sources can surface the same ref for one result — e.g. the
        # conversion layer's ``resource_links`` channel plus the placeholder
        # text it wrote into a content block. Keep the first entry per ref so
        # one resource never gets two handles; earlier (typed) sources win.
        ref = fields["real_ref"]
        entry = entries_by_ref.get(ref)
        if entry is None:
            entry = sink.add(**fields)
            entries.append(entry)
            entries_by_ref[ref] = entry
        elif not from_text:
            # A typed block can follow the free-text scan for the same URL: the
            # text matched its suffix before the block supplied its MIME type.
            # Enrich the earlier entry in place so its handle and position stay.
            if entry["artifact_type"] == "file" and fields["artifact_type"] == "image":
                entry["artifact_type"] = "image"
            mime = fields.get("mime_type")
            if mime and not entry.get("mime_type"):
                entry["mime_type"] = mime
        # A ResourceLink can name a reference already found in structured content.
        if explicit_name and not entry.get("display_name_explicit"):
            entry["display_name"] = explicit_name
            entry["display_name_explicit"] = True

    artifact = result.artifact
    image_resource_names = {}
    if artifact is not None and isinstance(artifact, dict):
        names = artifact.get("image_resource_names")
        if isinstance(names, dict):
            image_resource_names = names
        structured = artifact.get("structured_content")
        if structured:
            found: list[tuple[str, str]] = []
            if _collect_structured_refs(structured, found):
                for key, value in found:
                    is_task = key in _STRUCTURED_TASK_KEYS
                    if not (_is_referenceable_task_id(value) if is_task else _is_referenceable_url(value)):
                        continue
                    _add_unique(artifact_type="task" if is_task else "file", display_name=_display_name_for_ref(value), real_ref=value)
                if not entries and not any(value.startswith(("data:", "blob:")) for _, value in found):
                    encoded = _serialize_bounded_data(structured)
                    if encoded is not None:
                        _add_unique(artifact_type="data", display_name=f"{tool_name} structured result", real_ref=encoded)

        resource_links = artifact.get("resource_links")
        if isinstance(resource_links, list):
            for link in resource_links:
                if not isinstance(link, dict):
                    continue
                uri = link.get("uri")
                if not isinstance(uri, str) or not _is_referenceable_url(uri):
                    continue
                name = link.get("name")
                mime = link.get("mime_type")
                _add_unique(
                    artifact_type="file",
                    display_name=_display_name_for_ref(uri),
                    explicit_name=name if isinstance(name, str) else None,
                    real_ref=uri,
                    mime_type=mime if isinstance(mime, str) and mime else None,
                )

    content = result.content
    if isinstance(content, str):
        if detect_refs_in_text and content:
            for ref in _detect_tool_text_refs(tool_name, content):
                _add_unique(artifact_type=ref["type"], display_name=ref["display"], real_ref=ref["ref"], from_text=True)
        return entries
    if not isinstance(content, list):
        return entries

    for block in content:
        if isinstance(block, str):
            block = {"type": "text", "text": block}
        elif not isinstance(block, dict):
            continue
        block_type = block.get("type", "")

        if block_type in {"file", "image"}:
            # Standard LangChain blocks keep URL/MIME at the top level. Select
            # one shape before validation so conflicting legacy fields cannot
            # replace an invalid standard URL or supply unrelated MIME metadata.
            source = block if "url" in block else block.get("source") or {}
            if not isinstance(source, dict):
                continue
            url = source.get("url")
            if isinstance(url, str) and url and _is_referenceable_url(url):
                name = image_resource_names.get(url) if block_type == "image" else None
                _add_unique(
                    artifact_type="file" if block_type == "file" else "image",
                    display_name=_display_name_for_ref(url),
                    explicit_name=name if isinstance(name, str) else None,
                    real_ref=url,
                    mime_type=source.get("mime_type") if isinstance(source.get("mime_type"), str) else None,
                )
            continue

        if block_type == "text" and detect_refs_in_text:
            text = block.get("text")
            if not isinstance(text, str):
                continue
            for ref in _detect_tool_text_refs(tool_name, text):
                _add_unique(artifact_type=ref["type"], display_name=ref["display"], real_ref=ref["ref"], from_text=True)
    return entries


def _is_displayable_artifact_entry(entry: object) -> bool:
    return isinstance(entry, dict) and isinstance(entry.get("handle"), str) and bool(entry["handle"]) and all(isinstance(entry.get(key, ""), str) for key in ("artifact_type", "display_name", "tool_name"))


def project_artifact_labels(entry: ArtifactEntry, redact: Callable[[str], str | None]) -> ArtifactEntry:
    """Copy a row and redact its presentation fields before rendering or encoding."""
    projected = entry.copy()
    for field in ("display_name", "artifact_type", "tool_name", "mime_type"):
        if isinstance(projected.get(field), str):
            projected[field] = redact(projected[field])
    return projected


def artifact_entries_by_handle(entries: list[ArtifactEntry] | None) -> dict[str, ArtifactEntry]:
    """Select the last row with a usable reference for each handle, in registry order."""
    by_handle: dict[str, ArtifactEntry] = {}
    for entry in entries if isinstance(entries, list) else ():
        if isinstance(entry, dict) and entry.get("handle") and isinstance(entry.get("real_ref"), str) and entry["real_ref"]:
            handle = str(entry["handle"])
            by_handle.pop(handle, None)
            by_handle[handle] = entry
    return by_handle


def _listing_name(label: str, *, legacy_path_label: bool = False) -> str:
    if "://" in label or label.startswith("//"):
        try:
            url = urlsplit(label)
        except ValueError:
            return ""
        if not (url.scheme or url.netloc):
            return ""
        label = unquote(url.path)
    elif legacy_path_label and ("/" in label or "\\" in label):
        # Older integrations can store a path-like label with a URL suffix.
        label = label.partition("?")[0]
    path = label.replace("\\", "/").rstrip("/")
    return path.rsplit("/", 1)[-1]


def _listing_display_name(entry: ArtifactEntry) -> str:
    ref = entry["real_ref"]
    label = entry.get("display_name", "")
    explicit = entry.get("display_name_explicit") is True
    # Both historical URL fallbacks took a tail of the full reference. The
    # free-text scan split on '/' alone, while typed results normalized '\\'.
    if not explicit and ref.startswith(_HTTP_URL_PREFIXES) and label in (ref.rsplit("/", 1)[-1], _display_name_for_ref(ref)):
        label = ref
    return _listing_name(label, legacy_path_label=not explicit and label != ref) or _listing_name(ref) or "artifact"


def _encode_listing_json(value: object) -> str:
    # Keep framework-looking HTML tags inert without changing the decoded fields.
    return json.dumps(value, separators=(",", ":")).replace("<", r"\u003c").replace(">", r"\u003e").replace("&", r"\u0026")


def _encode_artifact_page(rows: list[dict[str, str]], next_cursor: str | None) -> str:
    return _encode_listing_json({"artifacts": rows, "next_cursor": next_cursor})


def project_artifact_list_result(message: ToolMessage, redact: Callable[[str], str]) -> str | None:
    """Reapply the active policy to the decoded labels in a stored list result."""
    if not (isinstance(message.artifact, dict) and message.artifact.get(ARTIFACT_LIST_RESULT_KEY) is True and isinstance(message.content, str)):
        return None
    try:
        page = json.loads(message.content)
    except (ValueError, RecursionError):
        return None
    rows = page.get("artifacts") if isinstance(page, dict) else None
    if not isinstance(rows, list):
        return None
    changed = False
    for row in rows:
        if not isinstance(row, dict):
            continue
        for field in ("display_name", "source_tool"):
            label = row.get(field)
            if isinstance(label, str) and (redacted := redact(label)) != label:
                row[field] = redacted
                changed = True
    return _encode_listing_json(page) if changed else None


def _fit_listing_label(label: str, budget: int) -> str:
    """Use the longest prefix whose encoded content fits, excluding the quotes."""
    for index, char in enumerate(label):
        budget -= len(_encode_listing_json(char)) - 2
        if budget < 0:
            return label[:index]
    return label


def _listing_error(code: str, message: str, max_chars: int) -> str:
    for payload in ({"error": code, "message": message}, {"error": code}, {"error": "budget_too_small"}, {}):
        content = json.dumps(payload, separators=(",", ":"))
        if len(content) <= max_chars:
            return content
    return "0"


def list_artifact_page(
    entries: list[ArtifactEntry] | None,
    *,
    artifact_type: ArtifactListingType | None = None,
    cursor: str | None = None,
    redact: Callable[[str], str | None] = str,
    max_chars: int | None = None,
) -> str:
    """Encode a bounded page of current, referenceable file and image handles."""
    max_chars = _ARTIFACT_LIST_MAX_CHARS if max_chars is None else min(_ARTIFACT_LIST_MAX_CHARS, max(1, max_chars))
    prefix = _ARTIFACT_LIST_CURSOR_PREFIX[artifact_type]
    if cursor is not None and (_ARTIFACT_LIST_CURSOR_RE.fullmatch(cursor) is None or cursor[0] != prefix):
        return _listing_error("invalid_cursor", "Use the previous page's next_cursor with the same type filter, or omit cursor to restart.", max_chars)

    # Overwrite writes can leave duplicate handles. Select the resolver's row
    # before filtering so an older file cannot represent a newer image.
    by_handle = {
        handle: entry
        for handle, entry in artifact_entries_by_handle(entries).items()
        if _is_displayable_artifact_entry(entry)
        and _ARTIFACT_HANDLE_RE.fullmatch(handle)
        and entry.get("artifact_type") in ("file", "image")
        and (artifact_type is None or entry["artifact_type"] == artifact_type)
        and _is_referenceable_url(entry["real_ref"])
    }
    newest_first = list(reversed(by_handle))
    if cursor is not None:
        anchor = f"{_HANDLE_PREFIX}{cursor[2:]}"
        if anchor not in by_handle:
            return _listing_error("stale_cursor", "This position is no longer retained. Omit cursor to restart.", max_chars)
        newest_first = newest_first[newest_first.index(anchor) + 1 :]

    rows: list[dict[str, str]] = []
    content = _encode_artifact_page([], None)
    if len(content) > max_chars:
        return _listing_error("budget_too_small", "Increase the tool output budget to list artifacts.", max_chars)
    for index, handle in enumerate(newest_first[:_ARTIFACT_LIST_MAX_ROWS]):
        entry = by_handle[handle]
        projected = project_artifact_labels({**entry, "display_name": _listing_display_name(entry), "tool_name": _listing_name(entry.get("tool_name", ""))}, redact)
        row = {
            "handle": handle,
            "display_name": (projected["display_name"] or "")[:_ARTIFACT_LIST_NAME_CHARS],
            "type": entry["artifact_type"],
            "source_tool": (projected.get("tool_name") or "")[:_ARTIFACT_LIST_TOOL_CHARS],
            "status": "consumed" if entry.get("consumed_by") else "available",
        }
        rows.append(row)
        next_cursor = f"{prefix}.{handle[len(_HANDLE_PREFIX) :]}" if index + 1 < len(newest_first) else None
        candidate = _encode_artifact_page(rows, next_cursor)
        if len(candidate) > max_chars:
            if index > 0:
                break
            labels = {field: row[field] for field in ("display_name", "source_tool")}
            row.update(display_name="", source_tool="")
            budget = max_chars - len(_encode_artifact_page(rows, next_cursor))
            if budget < 0:
                return _listing_error("budget_too_small", "Increase the tool output budget to list artifacts.", max_chars)
            # Preserve as much of the name as possible before spending budget on the tool label.
            for field, label in labels.items():
                row[field] = _fit_listing_label(label, budget)
                budget -= len(_encode_listing_json(row[field])) - 2
            candidate = _encode_artifact_page(rows, next_cursor)
        content = candidate
    return content


def render_artifact_registry(entries: list[ArtifactEntry], *, max_chars: int = _ARTIFACT_RENDER_CHAR_BUDGET) -> str:
    """Render the artifact registry as model-visible context.

    Shows each handle with its type, display name, and availability. Consumed
    handles are marked so the model prefers unused artifacts. The output is
    escaped so untrusted tool-provided values cannot forge framework context.
    """
    # Checkpoints can contain legacy or integration-written presentation values.
    # Omit unusable rows from this projection without rewriting stored artifacts.
    entries = [entry for entry in entries if _is_displayable_artifact_entry(entry)]
    if not entries:
        return ""

    from html import escape

    lines = [ARTIFACT_RENDER_HEADING, *_ARTIFACT_RENDER_PREAMBLE]
    omitted_marker = f"... {len(entries)} more artifact handles not shown"
    if len("\n".join([*lines, omitted_marker])) > max_chars:
        return omitted_marker[: max(0, max_chars)]
    shown = 0
    for entry in reversed(entries):
        handle = escape(entry["handle"])
        artifact_type = escape(entry.get("artifact_type", ""))
        display_name = escape(entry.get("display_name", ""))
        consumed = bool(entry.get("consumed_by"))
        status = "consumed" if consumed else "available"
        mime = entry.get("mime_type")
        mime_suffix = f" ({escape(str(mime))})" if mime else ""
        tool_name = escape(entry.get("tool_name", ""))
        line = f"- `{handle}` -> {artifact_type}: {display_name}{mime_suffix} [{status}] (from {tool_name})"
        remaining = len(entries) - shown - 1
        marker = f"... {remaining} more artifact handles not shown"
        candidate = [*lines, line, *([marker] if remaining else [])]
        if len("\n".join(candidate)) > max_chars:
            break
        lines.append(line)
        shown += 1
    if shown < len(entries):
        lines.append(f"... {len(entries) - shown} more artifact handles not shown")
    return "\n".join(lines)


def parse_rendered_artifact_rows(section: str) -> dict[str, str] | None:
    """Return ``handle -> row line`` for a complete, untruncated full render.

    ``None`` means the text is not a verified full render of the registry: an
    omission marker (the display budget hid rows), an unexpected line, or a
    duplicate handle. Callers then fall back to a full list instead of emitting
    a partial update that could not be reconciled with the earlier value.
    """
    lines = section.split("\n")
    prefix = [ARTIFACT_RENDER_HEADING, *_ARTIFACT_RENDER_PREAMBLE]
    if lines[: len(prefix)] != prefix:
        return None
    rows: dict[str, str] = {}
    for line in lines[len(prefix) :]:
        if _ARTIFACT_RENDER_OMISSION_FRAGMENT in line:
            return None
        match = _ARTIFACT_RENDER_ROW.match(line)
        if match is None:
            return None
        handle = match.group("handle")
        if not handle or handle in rows or _ARTIFACT_HANDLE_RE.fullmatch(handle) is None:
            return None
        rows[handle] = line
    return rows


def render_artifact_registry_update(previous: str, current: str, *, max_chars: int = _ARTIFACT_RENDER_CHAR_BUDGET) -> str | None:
    """Render only the added or changed rows of *current* relative to *previous*.

    The replacement semantics are stated once in the authority contract, so the
    update itself carries only its heading and the changed rows.

    Returns ``None`` unless both sections are verified full renders, the change
    only adds or edits rows in place (no deletion, no reordering, no shift of
    the truncated display window), and the update body is strictly smaller than
    the full section. The caller then sends *current* unchanged.
    """
    previous_rows = parse_rendered_artifact_rows(previous)
    current_rows = parse_rendered_artifact_rows(current)
    if previous_rows is None or current_rows is None or not previous_rows or not current_rows:
        return None
    if any(handle not in current_rows for handle in previous_rows):
        return None
    # Every surviving previous handle is present in *current*, so the order of
    # the surviving rows changed when *current* does not otherwise start with
    # previous's rows in the same order.
    if [handle for handle in current_rows if handle in previous_rows] != list(previous_rows):
        return None
    changed = [row for handle, row in current_rows.items() if previous_rows.get(handle) != row]
    if not changed:
        return None
    text = "\n".join([ARTIFACT_RENDER_UPDATE_HEADING, *changed])
    if len(text) >= len(current) or len(text) > max_chars:
        return None
    return text
