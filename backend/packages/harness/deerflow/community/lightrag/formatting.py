"""Compact, citation-friendly formatting for LightRAG retrieval results."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Mapping
from typing import Any

from deerflow.knowledge import KnowledgeCapabilities, KnowledgeSource, RetrievalHit, RetrievalResult
from deerflow.knowledge.sources import truncate as _truncate

CAPABILITIES = KnowledgeCapabilities(operations=frozenset({"search", "sources"}))
_ELLIPSIS = "…"
_CJK_RUN = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+")
# Words, numbers and codes such as "kf-240" or "4.38.18"; CJK runs are removed first.
_TERM = re.compile(r"[^\W_](?:[\w.-]*[^\W_])?")
_STOPWORDS = frozenset(
    "the and for are was were what which who whom whose how when where why does did from with that this these those about into than then there their they them have has had not you your can could would should will shall may might".split()
)
# CJK bigrams that come from the question's wording rather than its subject.
_CJK_STOP_BIGRAMS = frozenset("多少 什么 哪些 哪个 是否 如何 怎么 为何 几个 请问".split())
_CJK_FUNCTION_CHARS = frozenset("的是了吗呢么和与及或在为")
# Where an excerpt may open: after a line break or a sentence end.
_BOUNDARY = re.compile(r"\n|[.!?;](?=\s)|[。！？；]")


def _query_terms(query: str) -> set[str]:
    terms: set[str] = set()
    for run in _CJK_RUN.findall(query):
        terms.update(bigram for bigram in (run[i : i + 2] for i in range(len(run) - 1)) if bigram not in _CJK_STOP_BIGRAMS and not _CJK_FUNCTION_CHARS.intersection(bigram))
        if len(run) == 1:
            terms.add(run)
    for token in _TERM.findall(_CJK_RUN.sub(" ", query).lower()):
        if any(char.isdigit() for char in token) or (len(token) >= 3 and token not in _STOPWORDS):
            terms.add(token)
    return terms


def query_excerpt(content: str, query: str, max_chars: int) -> str:
    """Return at most ``max_chars`` of ``content`` around the query terms.

    LightRAG chunks default to 1200 tokens (about 6000 characters of English),
    several times the per-chunk budget, so keeping only the head drops most
    retrieved evidence. The excerpt is the verbatim slice that covers the most distinct
    query terms, marked with an ellipsis on each elided side. Without a
    matching term it is exactly the head ``truncate`` keeps.
    """
    if len(content) <= max_chars:
        return content
    size = max_chars - 2 * len(_ELLIPSIS)
    # Search the original text case-insensitively: lowercasing first can change
    # the length of some characters and shift every offset after them.
    hits = sorted((match.start(), match.end(), term) for term in _query_terms(query) if len(term) <= size for match in re.finditer(re.escape(term), content, re.IGNORECASE))
    if size <= 0 or not hits:
        return _truncate(content, max_chars)
    # Shortest run of hits that covers the most distinct terms within one
    # window: slide the right end, drop left hits that overflow the window or
    # whose term recurs later in the run, and track the run's furthest end.
    best: tuple[int, int] | None = None
    counts: dict[str, int] = {}
    furthest: deque[int] = deque()
    left = 0
    for right, (_, end, term) in enumerate(hits):
        counts[term] = counts.get(term, 0) + 1
        while furthest and hits[furthest[-1]][1] <= end:
            furthest.pop()
        furthest.append(right)
        while hits[furthest[0]][1] - hits[left][0] > size or counts[hits[left][2]] > 1:
            dropped = hits[left][2]
            counts[dropped] -= 1
            if not counts[dropped]:
                del counts[dropped]
            if furthest[0] == left:
                furthest.popleft()
            left += 1
        score = (len(counts), hits[left][0] - hits[furthest[0]][1])
        if best is None or score > best:
            best, covered_start, covered_end = score, hits[left][0], hits[furthest[0]][1]
    # Keep a little context before the first term; most of the room follows it.
    slack = size - (covered_end - covered_start)
    start = max(0, min(covered_start - slack // 4, len(content) - size))
    # Open at a line or sentence boundary when one keeps every covered term.
    lowest = max(0, covered_end - size, start - size // 8)
    boundaries = [match.end() for match in _BOUNDARY.finditer(content, lowest, covered_start)]
    if boundaries:
        start = min(boundaries, key=lambda position: abs(position - start))
    end = min(len(content), start + size)
    excerpt = content[start:end].strip()
    return f"{_ELLIPSIS if start else ''}{excerpt}{_ELLIPSIS if end < len(content) else ''}"


def normalize_retrieval_result(result: Mapping[str, Any], *, query: str | None = None, excerpt_chars: int | None = None) -> RetrievalResult:
    """Use /query/data chunks and joined references, never graph summaries.

    With ``query`` and ``excerpt_chars``, a chunk longer than the budget is
    reduced to the query-relevant slice instead of being cut at its head.
    """
    references = _reference_file_paths(result.get("references"))
    hits = []
    for chunk in _chunks(result.get("chunks")):
        content = chunk.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        content = content.strip()[:100_000]
        if query and excerpt_chars:
            content = query_excerpt(content, query, excerpt_chars)
        title = chunk.get("file_path")
        if not isinstance(title, str) or not title.strip():
            title = references.get(str(chunk.get("reference_id")))
        source = None
        if isinstance(title, str) and title.strip() and title.strip().lower() not in {"unknown", "unknown_source", "unknown document"}:
            source = KnowledgeSource(provider="lightrag", title=title.strip()[:500], excerpt=content)
        hits.append(RetrievalHit(content=content, source=source))
    return RetrievalResult(hits=hits)


def _chunks(value: object) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [chunk for chunk in value if isinstance(chunk, Mapping)]


def _reference_file_paths(value: object) -> dict[str, str]:
    if not isinstance(value, list):
        return {}
    file_paths: dict[str, str] = {}
    for reference in value:
        if not isinstance(reference, Mapping):
            continue
        reference_id = reference.get("reference_id")
        file_path = reference.get("file_path")
        if isinstance(reference_id, str) and isinstance(file_path, str) and file_path.strip():
            file_paths.setdefault(reference_id, file_path.strip())
    return file_paths


def format_retrieval_result(
    result: Mapping[str, Any],
    *,
    max_chars_per_chunk: int = 800,
    max_total_chars: int = 8000,
    query: str | None = None,
) -> str:
    """Format one LightRAG ``/query/data`` payload into compact cited text.

    The consumed field names (``chunks[].content/file_path/chunk_id/reference_id``
    and ``references[].reference_id/file_path``) are cross-checked against the
    LightRAG v1.5.7 source tree; the endpoint shipped in v1.4.8 but only
    v1.4.9 introduced the status/data envelope and these citation fields. Opaque
    internal identifiers (``chunk_id`` and the response-local
    ``reference_id``) are never emitted; the operator-readable ``file_path``
    labels each citation instead. Entities and relationships are deliberately
    dropped: the chunks are the document text the selected query mode already
    ranked as relevant, and keeping the output compact preserves the citation
    shape shared with the RAGFlow provider.
    """
    raw_chunks = _chunks(result.get("chunks"))
    if not raw_chunks:
        return "No relevant content found."

    file_paths_by_reference = _reference_file_paths(result.get("references"))

    entries: list[str] = []
    matched_documents: list[str] = []
    counts_by_document: dict[str, int] = {}
    for index, chunk in enumerate(raw_chunks, start=1):
        file_path = chunk.get("file_path")
        if not isinstance(file_path, str) or not file_path.strip():
            reference_id = chunk.get("reference_id")
            file_path = file_paths_by_reference.get(str(reference_id)) if reference_id is not None else None
        document_name = str(file_path).strip() if file_path and str(file_path).strip() else "Unknown document"

        counts_by_document[document_name] = counts_by_document.get(document_name, 0) + 1
        content = str(chunk.get("content") or "").strip()
        content = query_excerpt(content, query, max_chars_per_chunk) if query else _truncate(content, max_chars_per_chunk)
        entries.append(f"[{index}] {document_name}\n{content}")

    for document_name, count in counts_by_document.items():
        unit = "chunk" if count == 1 else "chunks"
        matched_documents.append(f"{document_name} ({count} {unit})")
    entries.append(f"Matched documents: {', '.join(matched_documents)}")

    formatted = "\n\n".join(entries)
    truncation_marker = "… (response truncated)"
    if len(formatted) <= max_total_chars:
        return formatted
    if max_total_chars <= len(truncation_marker):
        return truncation_marker[:max_total_chars]
    prefix_length = max_total_chars - len(truncation_marker)
    return f"{formatted[:prefix_length].rstrip()}{truncation_marker}"
