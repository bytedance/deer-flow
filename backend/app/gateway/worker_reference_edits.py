"""Keep worker identities attached to their mentions during edit replay."""

from collections.abc import Mapping
from itertools import accumulate
from typing import Annotated, Any, Self
from unicodedata import category

from pydantic import BaseModel, ConfigDict, Field, model_validator

from deerflow.coordination_references import extract_worker_reference_ids
from deerflow.coordination_runtime import MAX_WORKER_TITLE_LENGTH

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
    title: str | None = Field(default=None, max_length=MAX_WORKER_TITLE_LENGTH)
    worker_thread_id: str | None = Field(default=None, max_length=128)
    mention_spans: list[WorkerMentionSpan] | None = Field(default=None, max_length=32)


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


def resolve_edit_worker_references(raw: Any, original_text: str, replacement_text: str, explicit: list[EditWorkerReference] | None) -> list[dict[str, Any]]:
    normalized = replacement_text.strip()
    refs = _payloads(raw if explicit is None else [ref.model_dump(exclude_none=True) for ref in explicit])
    if not refs:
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
    unchanged = original_text == normalized
    indices = {offset: index for index, offset in enumerate(offsets)} if unchanged else {}
    resolved = {}
    for title, group in groups.items():
        remaining = new_matches[title]
        if len(group) == 1:
            ref = group[0]
            was_inline = bool(old_matches[title] or ref.get("mention_spans"))
            if not was_inline or remaining:
                resolved[ref["task_id"]] = _with_spans(ref, remaining if was_inline else [], offsets)
        elif remaining:
            if len(remaining) < len(group):
                raise AmbiguousWorkerMentions
            for ref in group:
                # Rewritten text cannot identify which same-title worker owns a span.
                spans = _read_spans(ref, normalized, indices) if unchanged else []
                resolved[ref["task_id"]] = _with_spans(ref, spans, offsets)
    return [resolved[ref["task_id"]] for ref in refs if ref["task_id"] in resolved]
