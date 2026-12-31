"""Keep worker identities attached to their mentions during edit replay."""

from collections import Counter
from collections.abc import Collection
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.gateway.mention_edits import ends_mention_label, iter_mention_starts
from deerflow.coordination_references import MAX_WORKER_MENTION_SPANS, Span, read_worker_mention_spans, read_worker_references, utf16_offsets
from deerflow.coordination_runtime import MAX_WORKER_TITLE_LENGTH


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


def _scan_mentions(text: str, titles: list[str]) -> dict[str, list[Span]]:
    matches: dict[str, list[Span]] = {title: [] for title in titles}
    labels = [(title, f"@{title}") for title in sorted(titles, key=len, reverse=True) if title]
    cursor = 0
    for start, opening in iter_mention_starts(text):
        if start < cursor:
            continue
        for title, label in labels:
            end = start + len(label)
            if not text.startswith(label, start) or not ends_mention_label(text, end, opening):
                continue
            matches[title].append((start, end))
            cursor = end
            break
    return matches


def _label_prefix(short: str, long: str) -> bool:
    return bool(short) and long.startswith(short) and ends_mention_label(long, len(short), "")


def worker_mention_spans(text: str, raw: Any, selections: Counter[str], *, source_counts: Counter[str] | None = None) -> tuple[list[Span], Counter[str]]:
    """Reserve worker occurrences for counting, without assigning inferred positions to IDs."""
    refs = read_worker_references(raw)
    spans: list[Span] = []
    inline: Counter[str] = Counter()
    unplaced: Counter[str] = Counter()
    if not refs:
        return spans, inline
    indices = {offset: index for index, offset in enumerate(utf16_offsets(text))}
    for ref in refs:
        if not (title := ref.get("title")) or len(title) > MAX_WORKER_TITLE_LENGTH:
            continue
        if known := read_worker_mention_spans(ref, text, indices):
            spans.extend(known)
            inline[title] += 1
        else:
            unplaced[title] += 1
    if unplaced:
        matches = _scan_mentions(text, list(unplaced.keys() | selections.keys()))
        for title, count in unplaced.items():
            free = [(a, b) for a, b in matches[title] if not any(a < end and b > start for start, end in spans)]
            # A legacy worker can be detached. Only surplus source occurrences
            # establish inline ownership, even if a recipient is later deleted.
            available = len(free) - selections[title] if source_counts is None else source_counts[title] - inline[title]
            reserved = free[: min(count, max(0, available))]
            spans.extend(reserved)
            inline[title] += len(reserved)
    return spans, inline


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
    other_labels: Collection[str] = (),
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
    titles = list(groups)
    # A longer member label competes only with unplaced workers.
    for label in other_labels:
        competing = [ref for title, group in groups.items() if _label_prefix(title, label) for ref in group]
        if competing and not any(ref.get("mention_spans") for ref in competing):
            titles.append(label)
    old_matches = _scan_mentions(before, titles)
    new_matches = _scan_mentions(normalized, titles)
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
        elif len(group) == 1 and not (had_plain or has_extra) and (had_spans or title not in other_labels):
            spans_by_ref = [remaining]
        elif not had_spans and any(_label_prefix(label, title) for label in other_labels):
            # Preserve legacy IDs without promoting a competing label to a selection.
            spans_by_ref = known
        else:
            spans_by_ref = _surviving_spans(before, normalized, known, previous, remaining)
            # A plain label can survive a deletion or appear in a rewrite.
            # Never transfer a missing worker's identity to that label.
            if (had_plain or has_extra) and not all(spans_by_ref):
                raise AmbiguousWorkerMentions
        for ref, spans in zip(group, spans_by_ref, strict=True):
            resolved[ref["task_id"]] = _with_spans(ref, spans, replay_offsets)
    return [resolved[ref["task_id"]] for ref in refs if ref["task_id"] in resolved]
