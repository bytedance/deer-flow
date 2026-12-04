"""Keep worker identities attached to their mentions during edit replay."""

from collections.abc import Mapping
from itertools import accumulate
from typing import Annotated, Any, Self
from unicodedata import category

from pydantic import BaseModel, ConfigDict, Field, model_validator

from deerflow.coordination_references import extract_worker_reference_ids

Span = tuple[int, int]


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
    title: str | None = None
    worker_thread_id: str | None = None
    mention_spans: list[WorkerMentionSpan] | None = None


class AmbiguousWorkerMentions(ValueError):
    pass


def _payloads(raw: Any) -> list[dict[str, Any]]:
    ids = set(extract_worker_reference_ids({"worker_references": raw}))
    if not ids:
        return []
    result = []
    for ref in raw:
        task_id = ref.get("task_id") if isinstance(ref, Mapping) else None
        if not isinstance(task_id, str) or task_id not in ids:
            continue
        ids.remove(task_id)
        result.append(
            {
                "task_id": task_id,
                **{key: ref[key] for key in ("title", "worker_thread_id") if isinstance(ref.get(key), str)},
                **({"mention_spans": ref["mention_spans"]} if isinstance(ref.get("mention_spans"), list) else {}),
            }
        )
        if not ids:
            break
    return result


def _utf16_offsets(text: str) -> list[int]:
    return list(accumulate((1 + (ord(char) > 0xFFFF) for char in text), initial=0))


def _read_spans(ref: dict, text: str, indices: dict[int, int]) -> list[Span]:
    title = ref.get("title")
    if not title:
        return []
    spans: set[Span] = set()
    for span in ref.get("mention_spans", []):
        if not isinstance(span, Mapping):
            continue
        start, end = span.get("start"), span.get("end")
        if type(start) is int and type(end) is int and start in indices and end in indices:
            start, end = indices[start], indices[end]
            if text[start:end] == f"@{title}":
                spans.add((start, end))
    return sorted(spans)


def _with_spans(ref: dict, spans: list[Span], offsets: list[int]) -> dict:
    result = {key: value for key, value in ref.items() if key != "mention_spans"}
    if spans:
        result["mention_spans"] = [{"start": offsets[start], "end": offsets[end]} for start, end in spans]
    return result


def _overlaps(span: Span, other: Span) -> bool:
    return span[0] < other[1] and other[0] < span[1]


def _scan_mentions(text: str, titles: list[str]) -> dict[str, list[Span]]:
    matches: dict[str, list[Span]] = {title: [] for title in titles}
    labels = [(title, f"@{title}") for title in sorted(titles, key=len, reverse=True) if title]
    cursor = 0
    while (start := text.find("@", cursor)) != -1:
        cursor = start + 1
        for title, label in labels:
            end = start + len(label)
            if not text.startswith(label, start):
                continue
            if end < len(text) and (text[end] in "_-" or category(text[end])[0] in "LMN"):
                continue
            matches[title].append((start, end))
            cursor = end
            break
    return matches


def _unchanged_edges(before: str, after: str) -> tuple[int, int]:
    prefix = 0
    for left, right in zip(before, after):
        if left != right:
            break
        prefix += 1
    suffix = 0
    for left, right in zip(reversed(before), reversed(after)):
        if left != right:
            break
        suffix += 1
    return prefix, suffix


def _shift_span(span: Span, before: str, after: str, edges: tuple[int, int], *, require_anchor: bool) -> Span | None:
    start, end = span
    prefix, suffix = edges
    if require_anchor:
        # Two deletions can yield the same text when the shared ends overlap.
        limit = min(len(before), len(after))
        prefix, suffix = min(prefix, limit - suffix), min(suffix, limit - prefix)
    if end <= prefix and (not require_anchor or any(char.isalnum() for char in before[:start] + before[end:prefix])):
        return span
    suffix_start = len(before) - suffix
    if start >= suffix_start and (not require_anchor or any(char.isalnum() for char in before[suffix_start:start] + before[end:])):
        shift = len(after) - len(before)
        return start + shift, end + shift
    return None


def _shifted_mentions(spans: list[Span], title: str, before: str, after: str, edges: tuple[int, int], old_matches: list[Span], new_matches: list[Span], *, require_anchor: bool) -> list[Span]:
    result = []
    for span in spans:
        shifted = _shift_span(span, before, after, edges, require_anchor=require_anchor)
        if shifted is None:
            continue
        if shifted in new_matches or (
            # Authored tokens may sit next to plain text that looks like part of their label.
            span not in old_matches and after[shifted[0] : shifted[1]] == f"@{title}" and before[span[1] : span[1] + 1] == after[shifted[1] : shifted[1] + 1]
        ):
            result.append(shifted)
    return sorted(set(result))


def resolve_edit_worker_references(raw: Any, original_text: str, replacement_text: str, explicit: list[EditWorkerReference] | None) -> list[dict[str, Any]]:
    normalized = replacement_text.strip()
    refs = _payloads(raw if explicit is None else [ref.model_dump(exclude_none=True) for ref in explicit])
    if not refs or (explicit is None and original_text == normalized):
        return refs
    offsets = _utf16_offsets(normalized)
    if explicit is not None:
        leading = len(replacement_text) - len(replacement_text.lstrip())
        leading_units = _utf16_offsets(replacement_text[:leading])[-1]
        indices = {offset + leading_units: index for index, offset in enumerate(offsets)}
        return [_with_spans(ref, _read_spans(ref, normalized, indices), offsets) for ref in refs]

    groups: dict[str, list[dict]] = {}
    for ref in refs:
        groups.setdefault(ref.get("title", ""), []).append(ref)
    old_matches = _scan_mentions(original_text, list(groups))
    new_matches = _scan_mentions(normalized, list(groups))
    old_indices = {offset: index for index, offset in enumerate(_utf16_offsets(original_text))}
    stored = {ref["task_id"]: _read_spans(ref, original_text, old_indices) for ref in refs}
    claims = sorted(span for spans in stored.values() for span in spans)
    exclusive = set()
    max_end = 0
    for index, (start, end) in enumerate(claims):
        if start >= max_end and (index + 1 == len(claims) or end <= claims[index + 1][0]):
            exclusive.add((start, end))
        max_end = max(max_end, end)
    edges = _unchanged_edges(original_text, normalized)
    resolved = {}
    for title, group in groups.items():
        exact = {ref["task_id"]: [span for span in stored[ref["task_id"]] if span in exclusive] for ref in group}
        if not old_matches[title] and not any(exact.values()):
            resolved.update((ref["task_id"], _with_spans(ref, [], offsets)) for ref in group)
            continue
        tracked = {}
        for ref in group:
            task_id = ref["task_id"]
            spans = exact[task_id]
            if spans:
                shifted = _shifted_mentions(spans, title, original_text, normalized, edges, old_matches[title], new_matches[title], require_anchor=len(group) > 1)
                if shifted:
                    tracked[task_id] = shifted
        remaining = [span for span in new_matches[title] if not any(_overlaps(span, kept) for spans in tracked.values() for kept in spans)]
        missing = [ref for ref in group if ref["task_id"] not in tracked]
        if remaining and missing:
            if len(group) == 1 and not any(exact.values()):
                tracked[missing[0]["task_id"]] = remaining
            elif len(group) > 1:
                if any(exact.values()) or len(remaining) < len(missing):
                    raise AmbiguousWorkerMentions
                tracked.update((ref["task_id"], []) for ref in missing)
        resolved.update((ref["task_id"], _with_spans(ref, tracked[ref["task_id"]], offsets)) for ref in group if ref["task_id"] in tracked)
    return [resolved[ref["task_id"]] for ref in refs if ref["task_id"] in resolved]
