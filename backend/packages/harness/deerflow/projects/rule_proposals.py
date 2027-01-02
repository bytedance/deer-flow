"""Bind project-rule drafts and withheld values to owner inputs in the native memory queue."""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_right
from datetime import date
from itertools import batched
from operator import itemgetter

from deerflow.agents.middlewares.message_utils import is_genuine_user_message
from deerflow.projects.rules import MATCHED_RULE_IDS
from deerflow.runtime.context_keys import PROJECT_CONTEXT_KEY
from deerflow.utils.messages import IMPORTED_HISTORY_KEY, message_to_text, restore_original_human_message, strip_injected_user_message_id_suffix

_CAPTURE_KEY = "deerflow_project_memory"


class _QueueCapture(dict):
    """Host-owned annotations on ephemeral queue copies, never trusted from JSON."""

    def __init__(self, *args, source: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.source = source


def _capture_scope(capture: dict) -> tuple:
    return capture.get("project_id"), capture.get("revision"), capture.get("source_thread_version")


def _visible_message_id(message) -> str | None:
    if not is_genuine_user_message(message) or message.additional_kwargs.get("hide_from_ui") or message.additional_kwargs.get(IMPORTED_HISTORY_KEY):
        return None
    mid = strip_injected_user_message_id_suffix(message.id)
    return mid if isinstance(mid, str) and 0 < len(mid) <= 512 else None


def merge_project_captures(previous: list, incoming: list) -> list:
    """Carry an unchanged user turn's original evidence through same-thread debounce."""
    latest = getattr(incoming[-1], "additional_kwargs", {}).get(_CAPTURE_KEY) if incoming else None
    if not isinstance(latest, _QueueCapture) or not latest.get("source_thread_version"):
        return incoming
    by_id = {strip_injected_user_message_id_suffix(m.id): m for m in previous if isinstance(mark := getattr(m, "additional_kwargs", {}).get(_CAPTURE_KEY), _QueueCapture) and mark.source and _capture_scope(mark) == _capture_scope(latest)}
    if not by_id:
        return incoming
    merged = []
    for message in incoming:
        kwargs = getattr(message, "additional_kwargs", {})
        current = kwargs.get(_CAPTURE_KEY)
        prior = by_id.get(_visible_message_id(message))
        if prior is not None and isinstance(current, _QueueCapture) and not current.source:
            original = prior.additional_kwargs[_CAPTURE_KEY]
            if _capture_scope(original) == _capture_scope(current) and message_to_text(restore_original_human_message(prior)) == message_to_text(restore_original_human_message(message)):
                message = message.model_copy(update={"additional_kwargs": {**kwargs, _CAPTURE_KEY: original}})
        merged.append(message)
    return merged


def with_project_memory(messages: list, context: object) -> list:
    """Pin scope on redacted queue copies, never on checkpoint messages."""
    snapshot = context.get(PROJECT_CONTEXT_KEY) if isinstance(context, dict) else None
    capture = None
    inbound_ids = set()
    if isinstance(snapshot, dict) and snapshot.get("project_id"):
        state = snapshot.get("memory") or {}
        if isinstance(state, dict) and state.get("enabled", True):
            capture = _QueueCapture(project_id=snapshot["project_id"], revision=state.get("revision", 0))
            if state.get(MATCHED_RULE_IDS):
                capture[MATCHED_RULE_IDS] = state[MATCHED_RULE_IDS]
            if snapshot.get("source_thread_version"):
                capture["source_thread_version"] = snapshot["source_thread_version"]
                inbound_ids = set(snapshot.get("source_message_ids") or ())
    captured = []
    for message in messages:
        kwargs = {k: v for k, v in message.additional_kwargs.items() if k != _CAPTURE_KEY}
        if capture is not None:
            is_source = bool(inbound_ids) and _visible_message_id(message) in inbound_ids
            kwargs[_CAPTURE_KEY] = _QueueCapture(capture, source=True) if is_source else capture
        # The type of the private capture distinguishes a freshly verified
        # source from the same dictionary supplied or persisted elsewhere.
        captured.append(message.model_copy(update={"additional_kwargs": kwargs}) if capture is not None or _CAPTURE_KEY in message.additional_kwargs else message)
    return captured


def queued_scope(messages: list) -> dict | None:
    capture = getattr(messages[-1], "additional_kwargs", {}).get(_CAPTURE_KEY)
    return capture if isinstance(capture, _QueueCapture) else None


def export_queue_capture(messages: list) -> dict | None:
    """Export host-owned queue captures separately from untrusted message dicts."""
    captures = []
    for index, message in enumerate(messages):
        capture = getattr(message, "additional_kwargs", {}).get(_CAPTURE_KEY)
        if isinstance(capture, _QueueCapture):
            captures.append({"index": index, "capture": dict(capture), "source": bool(getattr(capture, "source", False))})
    return {"version": 1, "captures": captures} if captures else None


def restore_queue_capture(messages: list, payload: object, *, thread_id: str | None = None, user_id: str | None = None) -> list:
    """Reattach only host-exported captures; strip inline captures from message dicts."""
    del thread_id, user_id
    stripped = []
    for message in messages:
        kwargs = getattr(message, "additional_kwargs", {})
        if _CAPTURE_KEY in kwargs:
            message = message.model_copy(update={"additional_kwargs": {key: value for key, value in kwargs.items() if key != _CAPTURE_KEY}})
        stripped.append(message)
    if not isinstance(payload, dict) or payload.get("version") != 1 or not isinstance(payload.get("captures"), list):
        return stripped
    restored = list(stripped)
    for item in payload["captures"]:
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        capture = item.get("capture")
        if not isinstance(index, int) or index < 0 or index >= len(restored) or not isinstance(capture, dict):
            continue
        project_id = capture.get("project_id")
        if not isinstance(project_id, str) or not project_id:
            continue
        safe = {"project_id": project_id, "revision": capture.get("revision", 0)}
        matched = capture.get(MATCHED_RULE_IDS)
        if isinstance(matched, list):
            safe[MATCHED_RULE_IDS] = [value for value in matched if isinstance(value, str)]
        source_version = capture.get("source_thread_version")
        if isinstance(source_version, str):
            safe["source_thread_version"] = source_version
        kwargs = {key: value for key, value in getattr(restored[index], "additional_kwargs", {}).items() if key != _CAPTURE_KEY}
        kwargs[_CAPTURE_KEY] = _QueueCapture(safe, source=bool(item.get("source")))
        restored[index] = restored[index].model_copy(update={"additional_kwargs": kwargs})
    return restored


def queued_sources(messages: list, capture: dict, tracked: bool) -> tuple[set, dict, dict]:
    matched = set(capture.get(MATCHED_RULE_IDS) or ())
    sources = {}
    all_sources = {}
    if tracked and capture.get("source_thread_version"):
        for message in messages:
            marker = getattr(message, "additional_kwargs", {}).get(_CAPTURE_KEY)
            mid = _visible_message_id(message)
            if not mid or not isinstance(marker, _QueueCapture) or _capture_scope(marker) != _capture_scope(capture):
                continue
            body = message_to_text(restore_original_human_message(message))
            all_sources[mid] = body
            if marker.source:
                ids = marker.get(MATCHED_RULE_IDS, [])
                matched.update(ids)
                sources[mid] = (body, ids)
    return matched, sources, all_sources


def source_key(thread_id: str, version: str, mid: str) -> str:
    return hashlib.sha256(json.dumps([thread_id, version, mid]).encode()).hexdigest()


def _occurrence_bounds(body: str, literal: str) -> list[int]:
    """Start/end offsets of each verbatim occurrence, including overlapping matches."""
    bounds = []
    start = body.find(literal)
    while start >= 0:
        bounds.extend((start, start + len(literal)))
        start = body.find(literal, start + 1)
    return bounds


def fact_sources(sources: dict, thread_id: str, version: str | None, updates: dict, *, limit: int) -> dict[int, dict | None]:
    """Associate each fact with its exact occurrences or its bounded set of possible sources."""
    if not sources or not version:
        return {}
    bodies = {source_key(thread_id, version, mid): body for mid, body in sources.items()}
    result = {}
    for index, item in enumerate(updates.get("newFacts", [])):
        content = item.get("content") if isinstance(item, dict) else None
        if not isinstance(content, str) or not (literal := content.strip()):
            continue
        observed = [[key, start, end] for key, body in bodies.items() for start, end in batched(_occurrence_bounds(body, literal), 2)]
        if observed:
            result[index] = {"observed": observed}
        elif len(bodies) == 1:
            result[index] = {"observed": [[next(iter(bodies)), -1, -1]]}
        else:
            result[index] = {"possible": list(bodies)} if len(bodies) <= limit else None
    return result


def disposition(proposal: dict) -> list:
    return [source_key(proposal["source_thread_id"], proposal["source_thread_version"], proposal["source_message_id"]), *proposal.get("source_span", [-1, -1])]


def ignored_disposition(entry: dict | list) -> list:
    """Earlier records stored only the source and span, without their tracked rule ID."""
    return entry["disposition"] if isinstance(entry, dict) else entry


def merge_spans(*groups: list[int]) -> list[int]:
    """Union of half-open ranges, stored as start/end pairs like the original single range."""
    merged = []
    for start, end in sorted(pair for bounds in groups for pair in batched(bounds, 2)):
        if start < 0:
            return [-1, -1]  # The old record covers an unspecified part of the message.
        if merged and start <= merged[-1]:
            merged[-1] = max(merged[-1], end)
        else:
            merged.extend((start, end))
    return merged


def decision_ranges(dispositions: list[list]) -> dict[str, list[tuple[int, int]]]:
    by_source = {}
    for key, *bounds in dispositions:
        by_source.setdefault(key, []).extend(bounds)
    return {key: list(batched(merge_spans(bounds), 2)) for key, bounds in by_source.items()}


def _possible_batches(origin: dict):
    if "possible" in origin:
        yield origin["possible"]
    yield from origin.get("possible_batches", ())


def has_support(origin: dict, decisions: dict[str, list], *, exact_only: bool = False) -> bool:
    """Accept a free observation or an inferred batch wholly outside the decisions."""
    for key, start, end in origin.get("observed", ()):
        if exact_only and start < 0:
            continue
        held = decisions.get(key, ())
        if not held:
            return True
        if start < 0 or held[0][0] < 0:
            continue
        # Earlier ranges end at or before start. Only the next one can overlap.
        following = bisect_right(held, start, key=itemgetter(1))
        if following == len(held) or end <= held[following][0]:
            return True
    return not exact_only and any(all(key not in decisions for key in batch) for batch in _possible_batches(origin))


def blocked(origin: dict, decisions: dict[str, list]) -> bool:
    return isinstance(origin, dict) and not has_support(origin, decisions)


def merge_sources(previous: dict, incoming: dict, *, limit: int) -> dict:
    origins = (previous, incoming)
    spans = {tuple(span): span for origin in origins for span in origin.get("observed", ())}
    # Bound inferred witnesses without displacing any verbatim occurrences.
    inferred = [span for span in spans if span[1] < 0]
    for span in inferred[:-limit]:
        del spans[span]
    batches = dict.fromkeys(tuple(sorted(batch)) for origin in origins for batch in _possible_batches(origin))
    result = {}
    if spans:
        result["observed"] = list(spans.values())
    if batches:
        # Each original batch is an independent alternative, with uncertain
        # attribution among its members. A held member invalidates that batch.
        result["possible_batches"] = [list(batch) for batch in list(batches)[-limit:]]
    return result


def draft_changes(sources: dict, version: str, thread_id: str, verified: set[str], removals: list, eligible: dict[int, str]) -> tuple[dict, dict[int, str]]:
    """Bind proposals to user excerpts and map each verified paired removal's position to its proposal ID."""
    if not isinstance(removals, list) or not removals:
        return {}, {}
    proposals = {}
    paired = {}
    for position, removal in enumerate(removals):
        if not isinstance(removal, dict):
            continue
        target = removal.get("id")
        if removal.get("scope") != "project" or not isinstance(target, str) or target not in verified or not removal.get("reason"):
            continue
        index = removal.get("replacementFactIndex")
        successor = eligible.get(index) if type(index) is int else None
        if "replacementFactIndex" in removal and successor is None:
            continue

        excerpt = removal.get("sourceQuote", successor)
        if not isinstance(excerpt, str) or not 0 < len(excerpt.strip()) <= 400:
            continue
        excerpt = excerpt.strip()
        matches = [(mid, text) for mid, (text, ids) in sources.items() if target in ids and excerpt in text]
        if len(matches) != 1:
            continue
        message_id, text = matches[0]
        # Legacy extractors may only supply a literal new fact. Show the actual
        # decision around it, provided the whole message fits the quote limit.
        quote = excerpt if "sourceQuote" in removal else text.strip()
        if len(quote) > 400:
            continue
        day = removal.get("effectiveOn")
        try:
            day = day if isinstance(day, str) and day in quote and date.fromisoformat(day).isoformat() == day else None
        except ValueError:
            day = None
        key = hashlib.sha256(json.dumps([target, thread_id, version, message_id]).encode()).hexdigest()
        proposal = {
            "fact_id": target,
            "source_thread_id": thread_id,
            "source_thread_version": version,
            "source_message_id": message_id,
            "source_quote": quote,
            "successor_text": successor if successor and successor in quote else None,
            "effective_on": day,
        }
        # A verified decision quarantines its wording and ambiguous paraphrases,
        # including updates that supplied no replacement index. A separate,
        # verbatim clause in the same input remains independently attributable.
        bounds = _occurrence_bounds(text, quote)
        if successor and successor != quote:
            # Repeating the paired successor in its decision message does not confirm it.
            bounds.extend(_occurrence_bounds(text, successor))
        record = proposals.setdefault(key, proposal)
        record["source_span"] = merge_spans(record.get("source_span", []), bounds)
        if proposal["successor_text"] is not None:
            paired[position] = key
    return proposals, paired
