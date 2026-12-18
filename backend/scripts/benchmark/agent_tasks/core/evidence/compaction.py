"""Whether a trial's compaction records are complete, judged by sources apart from the observer.

The host reports a compaction to an observer through a dispatch that it never
awaits. An observer that received nothing therefore proves nothing: the
dispatch can be late, lost or cancelled, and the trial still ends cleanly. The
count of records is confirmed only against what the trial keeps by other
means:

- the run journal writes one ``summary_result`` entry for each completed
  summarization pass, before the host dispatches the compaction;
- the conversation state holds the summary the last pass produced.

``compaction_sources`` reads both from a trial's events and state.
``reconcile_compactions`` compares the records with them and says what count
the sources establish and why the records are not confirmed, if they are not.
The trial worker uses the result to write the manifest entry, and offline
verification derives it again from the sealed files, so a manifest cannot
claim more than its own trial supports.

The journal entry is telemetry that the host writes on a best-effort basis.
When it is absent, the count is unconfirmed. It is never read as zero while
the state holds a summary.

``event_ownership_problems`` binds each record to the trial by the host's own
identifiers. A record is never attributed by its content hashes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict

from .contract import canonical_sha256
from .records import CompactionFacts, ObservationRecord

EVIDENCE = "context_compaction.v1"

# The sources a manifest entry can name in ``basis``. Each can be derived
# again from a sealed file of the trial.
SUMMARY_RESULT = "run_events.v1:summary_result"
SUMMARY_TEXT = "conversation_state.v1:summary_text"

_JOURNAL_EVENT = "middleware:summarize"
_JOURNAL_ACTION = "summary_result"


class CompactionPass(BaseModel):
    """One completed summarization pass as the run journal recorded it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    thread_id: str | None = None
    # ``None`` when the entry does not carry the count.
    summarized_message_count: int | None = None


class CompactionSources(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # In journal order.
    passes: tuple[CompactionPass, ...] = ()
    # The canonical hash of the state's ``summary_text``; ``None`` when the state holds none.
    summary_sha256: str | None = None
    # Why the sources cannot establish a count. Empty when they can.
    unreadable: tuple[str, ...] = ()


class CompactionReconciliation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # The record count the sources establish; ``None`` when they cannot.
    expected: int | None
    basis: tuple[str, ...] = ()
    # Why the records are not confirmed complete. Empty when they are.
    unconfirmed: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return self.expected is not None and not self.unconfirmed


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def compaction_sources(events: Iterable[Mapping[str, Any]] | None, state: Mapping[str, Any] | None) -> CompactionSources:
    """What the trial's run events and conversation state say about its compactions.

    ``events`` is the content of ``events.jsonl`` in order and ``state`` the
    content of ``state.json``; pass ``None`` for a file the trial lacks.
    """
    unreadable = []
    passes = []
    if events is None:
        unreadable.append("the run events are missing")
    else:
        for event in events:
            content = event.get("content")
            if event.get("event_type") != _JOURNAL_EVENT or not isinstance(content, Mapping) or content.get("action") != _JOURNAL_ACTION:
                continue
            changes = content.get("changes")
            thread = event.get("thread_id")
            passes.append(
                CompactionPass(
                    run_id=str(event.get("run_id") or ""),
                    thread_id=str(thread) if thread else None,
                    summarized_message_count=_count(changes.get("summarized_message_count")) if isinstance(changes, Mapping) else None,
                )
            )
    summary = None
    if state is None:
        unreadable.append("the conversation state is missing")
    else:
        values = state.get("values")
        text = (values if isinstance(values, Mapping) else state).get("summary_text")
        summary = canonical_sha256(text) if isinstance(text, str) else None
    return CompactionSources(passes=tuple(passes), summary_sha256=summary, unreadable=tuple(unreadable))


def reconcile_compactions(records: Sequence[ObservationRecord], sources: CompactionSources) -> CompactionReconciliation:
    """Compare the observer's records, in order, with what the sources establish."""
    if sources.unreadable:
        return CompactionReconciliation(expected=None, unconfirmed=sources.unreadable)
    expected = len(sources.passes)
    reasons = []
    if len(records) != expected:
        reasons.append(f"the run journal reports {expected} completed compaction passes and the observer recorded {len(records)}")
    for index, (record, journal) in enumerate(zip(records, sources.passes), start=1):
        if record.event is None or record.event.run_id != journal.run_id:
            reasons.append(f"record {index} names another run than compaction pass {index} of the run journal")
            continue
        counted = CompactionFacts.model_validate(record.facts).compacted_message_count
        if journal.summarized_message_count is not None and counted != journal.summarized_message_count:
            reasons.append(f"record {index} counts {counted} compacted messages and the run journal counts {journal.summarized_message_count}")
    if expected == 0:
        if sources.summary_sha256 is not None:
            reasons.append("the conversation state holds a summary and the run journal reports no compaction pass")
    elif sources.summary_sha256 is None:
        reasons.append("the run journal reports a compaction pass and the conversation state holds no summary")
    elif len(records) == expected and CompactionFacts.model_validate(records[-1].facts).output_content_hash != sources.summary_sha256:
        reasons.append("the last record's output hash is not the hash of the summary in the conversation state")
    return CompactionReconciliation(expected=expected, basis=(SUMMARY_RESULT, SUMMARY_TEXT), unconfirmed=tuple(reasons))


def event_ownership_problems(records: Sequence[ObservationRecord], *, run_ids: Sequence[str], thread_id: str | None, turns_required: bool = True) -> list[str]:
    """Why event records do not belong to the trial with these runs and this thread, or ``[]``.

    ``run_ids`` is the trial's runs in turn order. ``turns_required`` is false
    for records of a collector that never closed, which filled in no turn.
    """
    problems = []
    position = 0
    for index, record in enumerate(records, start=1):
        event = record.event
        if event is None:
            problems.append(f"record {index} identifies no host event")
            continue
        if event.run_id not in run_ids:
            problems.append(f"record {index} names a run that is not one of the trial's")
            continue
        turn = list(run_ids).index(event.run_id) + 1
        if event.turn is not None and event.turn != turn or event.turn is None and turns_required:
            problems.append(f"record {index} does not place its run at turn {turn}")
        if thread_id is not None and event.thread_id != thread_id:
            problems.append(f"record {index} names another thread than the trial's")
        if event.caller == "lead" and event.host_task_id != event.run_id:
            problems.append(f"record {index} names a host task that is not its lead run")
        if turn < position:
            problems.append(f"record {index} is out of run order")
        position = max(position, turn)
    return problems
