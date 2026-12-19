"""Whether a trial's compaction records are complete, judged by sources apart from the observer.

The host reports a compaction to an observer through a dispatch that it never
awaits. An observer that received nothing therefore proves nothing: the
dispatch can be late, lost or cancelled, and the trial still ends cleanly. The
count of records is confirmed only against what the trial keeps by other
means:

- the run journal writes one ``summary_result`` entry for each completed
  summarization pass, before the host dispatches the compaction;
- the conversation state holds the summary the last pass produced;
- the run journal holds the conversation's messages, so the content hash of
  every message a compaction removed is there before its pass;
- the conversation state holds the messages that no compaction removed.

``compaction_sources`` reads them from a trial's events and state.
``reconcile_compactions`` compares the records with them and says what count
the sources establish and why the records are not confirmed, if they are not.
A record with the right count and wrong facts is unconfirmed too. Its source
hashes must be, in order, contents of journal messages written before its
pass, or of its own run's requests. Across all records a journal message is
named once at most, and never while the state still holds it. This confirms
that each source is a message the conversation lost. It cannot confirm which
pass removed a message when a trial has several compactions, or when something
else removed messages too. The kept count and the transform fields have no
second source and are the observer's report.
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

from collections import Counter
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
# The journal entries that hold one message of the conversation each.
_MESSAGE_EVENTS = frozenset({"llm.human.input", "llm.ai.response", "llm.tool.result"})
# A run's request can reach the journal after the pass that removed it.
_REQUEST_EVENT = "llm.human.input"


class CompactionPass(BaseModel):
    """One completed summarization pass as the run journal recorded it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    thread_id: str | None = None
    # ``None`` when the entry does not carry the count.
    summarized_message_count: int | None = None
    # The hashes of the journal messages this pass can have removed, in journal
    # order: each message written before it, then the later requests of its run.
    candidates: tuple[str, ...] = ()


class CompactionSources(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # In journal order.
    passes: tuple[CompactionPass, ...] = ()
    # The canonical hash of each conversation message the journal holds, in journal order.
    message_hashes: tuple[str, ...] = ()
    # The canonical hash of each message the conversation state still holds.
    remaining_hashes: tuple[str, ...] = ()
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
    found: list[dict[str, Any]] = []
    # ``(run, event type, hash)`` of each conversation message, in journal order.
    messages: list[tuple[str, str, str]] = []
    if events is None:
        unreadable.append("the run events are missing")
    else:
        for event in events:
            kind = event.get("event_type")
            if not isinstance(kind, str) or not kind:
                unreadable.append("the run journal contains an invalid event type")
                break
            content = event.get("content")
            if not isinstance(content, Mapping):
                continue
            run_id = str(event.get("run_id") or "")
            caller = (event.get("metadata") or {}).get("caller") if isinstance(event.get("metadata"), Mapping) else None
            if kind in _MESSAGE_EVENTS and "content" in content and not str(caller or "").startswith("middleware:"):
                messages.append((run_id, kind, canonical_sha256(content["content"])))
            if kind != _JOURNAL_EVENT or content.get("action") != _JOURNAL_ACTION:
                continue
            changes = content.get("changes")
            thread = event.get("thread_id")
            count = _count(changes.get("summarized_message_count")) if isinstance(changes, Mapping) else None
            found.append({"run_id": run_id, "thread_id": str(thread) if thread else None, "summarized_message_count": count, "before": len(messages)})
    passes = []
    for item in found:
        before = item.pop("before")
        own_requests = [digest for run_id, kind, digest in messages[before:] if run_id == item["run_id"] and kind == _REQUEST_EVENT]
        passes.append(CompactionPass(**item, candidates=(*(digest for _, _, digest in messages[:before]), *own_requests)))
    summary = None
    remaining: list[str] = []
    if state is None:
        unreadable.append("the conversation state is missing")
    else:
        values = state.get("values")
        values = values if isinstance(values, Mapping) else state
        text = values.get("summary_text")
        summary = canonical_sha256(text) if isinstance(text, str) else None
        held = values.get("messages")
        if not isinstance(held, list) or not all(isinstance(message, Mapping) and "content" in message for message in held):
            unreadable.append("the conversation state has missing or malformed messages")
        else:
            remaining = [canonical_sha256(message["content"]) for message in held]
    return CompactionSources(
        passes=tuple(passes),
        message_hashes=tuple(digest for _, _, digest in messages),
        remaining_hashes=tuple(remaining),
        summary_sha256=summary,
        unreadable=tuple(unreadable),
    )


def _in_order(wanted: Sequence[str], available: Sequence[str]) -> bool:
    """Whether ``wanted`` is a subsequence of ``available``."""
    rest = iter(available)
    return all(any(item == digest for item in rest) for digest in wanted)


def reconcile_compactions(records: Sequence[ObservationRecord], sources: CompactionSources) -> CompactionReconciliation:
    """Compare the observer's records, in order, with what the sources establish."""
    if sources.unreadable:
        return CompactionReconciliation(expected=None, unconfirmed=sources.unreadable)
    expected = len(sources.passes)
    reasons = []
    named: Counter[str] = Counter()
    if len(records) != expected:
        reasons.append(f"the run journal reports {expected} completed compaction passes and the observer recorded {len(records)}")
    for index, (record, journal) in enumerate(zip(records, sources.passes), start=1):
        if record.event is None or record.event.run_id != journal.run_id:
            reasons.append(f"record {index} names another run than compaction pass {index} of the run journal")
            continue
        facts = CompactionFacts.model_validate(record.facts)
        counted = facts.compacted_message_count
        if journal.summarized_message_count is not None and counted != journal.summarized_message_count:
            reasons.append(f"record {index} counts {counted} compacted messages and the run journal counts {journal.summarized_message_count}")
        if not _in_order(facts.source_content_hashes, journal.candidates):
            reasons.append(f"record {index} names sources that are not, in order, messages the run journal holds before its pass")
        named.update(facts.source_content_hashes)
    # A removed message is gone from the state, and one journal message is removed once.
    # A state message the journal never recorded counts too, so its twin among the sources is unconfirmed.
    held, remaining = Counter(sources.message_hashes), Counter(sources.remaining_hashes)
    surplus = sum(max(0, count + remaining[digest] - held[digest]) for digest, count in named.items() if held[digest])
    if surplus:
        reasons.append(f"the records name {surplus} sources that the conversation state still holds or that are named twice")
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
