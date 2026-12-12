"""Keep worker identities attached to their mentions during edit replay."""

import re
from collections.abc import Mapping
from itertools import accumulate
from typing import Annotated, Any, Self
from unicodedata import category

from pydantic import BaseModel, ConfigDict, Field, model_validator

from deerflow.coordination_references import extract_worker_reference_ids
from deerflow.coordination_runtime import MAX_WORKER_TITLE_LENGTH

Span = tuple[int, int]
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


def resolve_edit_worker_references(
    raw: Any,
    original_text: str,
    replacement_text: str,
    explicit: list[EditWorkerReference] | None,
    *,
    replay_text: str | None = None,
) -> list[dict[str, Any]]:
    normalized = replacement_text.strip()
    refs = _payloads(raw if explicit is None else [ref.model_dump(exclude_none=True) for ref in explicit])
    if not refs:
        return refs
    replay_text = normalized if replay_text is None else replay_text
    replay_leading = len(replay_text) - len(replay_text.lstrip())
    # Index by normalized characters and emit offsets into the replayed text.
    replay_offsets = _utf16_offsets(replay_text)[replay_leading:]
    unchanged = original_text.strip() == normalized
    indices = {}
    if explicit is not None or unchanged:
        span_source = replacement_text if explicit is not None else original_text
        leading = len(span_source) - len(span_source.lstrip())
        leading_units = _utf16_offsets(span_source[:leading])[-1]
        indices = {offset + leading_units: index for index, offset in enumerate(_utf16_offsets(normalized))}
    if explicit is not None:
        return [_with_spans(ref, _read_spans(ref, normalized, indices), replay_offsets) for ref in refs]

    groups: dict[str, list[dict]] = {}
    for ref in refs:
        groups.setdefault(ref.get("title", ""), []).append(ref)
    old_matches = _scan_mentions(original_text, list(groups))
    new_matches = _scan_mentions(normalized, list(groups))
    resolved = {}
    for title, group in groups.items():
        known = [_read_spans(ref, normalized, indices) if unchanged else [] for ref in group]
        remaining = new_matches[title]
        if all(known):
            spans_by_ref = known
        elif len(group) == 1:
            was_inline = bool(old_matches[title] or group[0].get("mention_spans"))
            if was_inline and not remaining:
                continue
            spans_by_ref = [remaining if was_inline else []]
        else:
            if not remaining:
                continue
            if len(remaining) < len(group):
                raise AmbiguousWorkerMentions
            # Rewritten text cannot identify which same-title worker owns a span.
            spans_by_ref = known
        for ref, spans in zip(group, spans_by_ref, strict=True):
            resolved[ref["task_id"]] = _with_spans(ref, spans, replay_offsets)
    return [resolved[ref["task_id"]] for ref in refs if ref["task_id"] in resolved]
