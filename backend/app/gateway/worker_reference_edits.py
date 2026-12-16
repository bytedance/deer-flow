"""Keep worker identities attached to their mentions during edit replay."""

import re
from typing import Annotated, Any, Self
from unicodedata import category

from pydantic import BaseModel, ConfigDict, Field, model_validator

from deerflow.coordination_references import MAX_WORKER_MENTION_SPANS, Span, read_worker_mention_spans, read_worker_references, utf16_offsets
from deerflow.coordination_runtime import MAX_WORKER_TITLE_LENGTH

_MENTION_AT = re.compile(r"(?:^|(?<=[\s（(，,。:：]))([*_~`]*)@")


class WorkerMentionSpan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: Annotated[int, Field(strict=True, ge=0)]
    end: Annotated[int, Field(strict=True, ge=0)]

    @model_validator(mode="after")
    def check_order(self) -> Self:
        if self.start >= self.end:
            raise ValueError("A worker mention span must have start < end")
        return self


class EditWorkerReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=128)
    title: str | None = Field(default=None, max_length=MAX_WORKER_TITLE_LENGTH)
    worker_thread_id: str | None = Field(default=None, max_length=128)
    mention_spans: list[WorkerMentionSpan] | None = Field(default=None, max_length=MAX_WORKER_MENTION_SPANS)


class AmbiguousWorkerMentions(ValueError):
    pass


def _with_spans(ref: dict, spans: list[Span], offsets: list[int]) -> dict:
    result = {key: value for key, value in ref.items() if key != "mention_spans"}
    if spans:
        result["mention_spans"] = [{"start": offsets[start], "end": offsets[end]} for start, end in spans]
    return result


def _continues_label(text: str, end: int) -> bool:
    return end < len(text) and (text[end] in "_-" or category(text[end])[0] in "LMN")


def _scan_mentions(text: str, titles: list[str]) -> dict[str, list[Span]]:
    matches: dict[str, list[Span]] = {title: [] for title in titles}
    labels = [(title, f"@{title}") for title in sorted(titles, key=len, reverse=True) if title]
    cursor = 0
    for match in _MENTION_AT.finditer(text):
        start = match.end() - 1
        if start < cursor:
            continue
        closing = match[1][::-1]
        for title, label in labels:
            end = start + len(label)
            if not text.startswith(label, start):
                continue
            if _continues_label(text, end) and (not closing or not text.startswith(closing, end) or _continues_label(text, end + len(closing))):
                continue
            matches[title].append((start, end))
            cursor = end
            break
    return matches


def _stable_edges(before: str, after: str) -> tuple[int, int]:
    """Exclude overlapping prefix/suffix matches that allow two different deletions."""
    limit = min(len(before), len(after))
    prefix = 0
    while prefix < limit and before[prefix] == after[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit and before[-1 - suffix] == after[-1 - suffix]:
        suffix += 1
    return min(prefix, limit - suffix), len(before) - min(suffix, limit - prefix)


def _surviving_spans(before: str, after: str, known: list[list[Span]], previous: list[Span], remaining: list[Span]) -> list[list[Span]]:
    # Edits on both sides of an intact sequence preserve its placements.
    if len(previous) == len(remaining) and len(previous) > 1:
        start, end = previous[0][0], previous[-1][1]
        new_start, new_end = remaining[0][0], remaining[-1][1]
        if before[start:end] == after[new_start:new_end]:
            shift = new_start - start
            return [[(a + shift, b + shift) for a, b in spans if (a, b) in previous] for spans in known]

    prefix, suffix_start = _stable_edges(before, after)
    delta = len(after) - len(before)
    available = set(remaining)
    result = []
    for spans in known:
        kept = []
        for start, end in spans:
            if end <= prefix and any(char.isalnum() for char in before[:start] + before[end:prefix]):
                shift = 0
            elif start >= suffix_start and any(char.isalnum() for char in before[suffix_start:start] + before[end:]):
                shift = delta
            else:
                continue
            moved = (start + shift, end + shift)
            if moved in available:
                kept.append(moved)
        result.append(kept)
    return result


def resolve_edit_worker_references(
    raw: Any,
    original_text: str,
    replacement_text: str,
    explicit: list[EditWorkerReference] | None,
    *,
    replay_text: str | None = None,
) -> list[dict[str, Any]]:
    normalized = replacement_text.strip()
    refs = read_worker_references(raw if explicit is None else [ref.model_dump(exclude_none=True) for ref in explicit])
    if not refs:
        return refs
    replay_text = normalized if replay_text is None else replay_text
    replay_leading = len(replay_text) - len(replay_text.lstrip())
    # Index by normalized characters and emit offsets into the replayed text.
    replay_offsets = utf16_offsets(replay_text)[replay_leading:]
    before = original_text.strip()
    span_source = replacement_text if explicit is not None else original_text
    leading = len(span_source) - len(span_source.lstrip())
    leading_units = utf16_offsets(span_source[:leading])[-1]
    indices = {offset + leading_units: index for index, offset in enumerate(utf16_offsets(span_source.strip()))}
    if explicit is not None:
        return [_with_spans(ref, read_worker_mention_spans(ref, normalized, indices), replay_offsets) for ref in refs]

    groups: dict[str, list[dict]] = {}
    for ref in refs:
        groups.setdefault(ref.get("title", ""), []).append(ref)
    old_matches = _scan_mentions(before, list(groups))
    new_matches = _scan_mentions(normalized, list(groups))
    resolved = {}
    for title, group in groups.items():
        known = [read_worker_mention_spans(ref, before, indices) for ref in group]
        previous = old_matches[title]
        remaining = new_matches[title]
        claimed = {span for spans in known for span in spans}
        had_spans = any(ref.get("mention_spans") for ref in group)
        had_plain = not claimed.issuperset(previous) if had_spans else len(previous) > len(group)
        has_extra = len(remaining) > max(len(group), len(claimed))
        if before == normalized and all(known):
            spans_by_ref = known
        elif not previous and not had_spans:
            # Detached references have no inline position to infer.
            spans_by_ref = known
        elif not remaining:
            continue
        elif len(remaining) < len(group):
            raise AmbiguousWorkerMentions
        elif len(group) == 1 and not (had_plain or has_extra):
            spans_by_ref = [remaining]
        else:
            spans_by_ref = _surviving_spans(before, normalized, known, previous, remaining)
            # A plain label can survive a deletion or appear in a rewrite.
            # Never transfer a missing worker's identity to that label.
            if (had_plain or has_extra) and not all(spans_by_ref):
                raise AmbiguousWorkerMentions
        for ref, spans in zip(group, spans_by_ref, strict=True):
            resolved[ref["task_id"]] = _with_spans(ref, spans, replay_offsets)
    return [resolved[ref["task_id"]] for ref in refs if ref["task_id"] in resolved]
