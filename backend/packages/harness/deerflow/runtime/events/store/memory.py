"""In-memory RunEventStore. Used when run_events.backend=memory (default) and in tests.

Thread-safe for single-process async usage (no threading locks needed
since all mutations happen within the same event loop).
"""

from __future__ import annotations

import asyncio
import bisect
import weakref
from copy import deepcopy
from datetime import UTC, datetime

from deerflow.runtime.events.message_identity import message_identity
from deerflow.runtime.events.store.base import RunEventLifecycleRejected, RunEventStore
from deerflow.runtime.events.summary_marker import is_conversation_history_event
from deerflow.runtime.user_context import AUTO, _AutoSentinel


class MemoryRunEventStore(RunEventStore):
    def __init__(self) -> None:
        self._events: dict[str, list[dict]] = {}  # thread_id -> seq-sorted event list
        # Messages-only projection of ``_events`` (same dict objects, no copies),
        # kept in seq order so message pagination is O(log m + page) via bisect
        # instead of re-scanning every event on each request.
        self._messages: dict[str, list[dict]] = {}  # thread_id -> seq-sorted message list
        # Run-keyed projections of the two lists above (same dict objects, no
        # copies), kept in seq order. Per-run reads then cost O(events-in-run)
        # instead of O(events-in-thread): without these, ``list_events`` and
        # ``list_messages_by_run`` re-scan the whole thread's event log on every
        # request even though one run holds only a handful of events. This is
        # the per-run analogue of the thread-wide ``_messages`` projection.
        self._events_by_run: dict[str, dict[str, list[dict]]] = {}  # thread_id -> run_id -> seq-sorted events
        self._messages_by_run: dict[str, dict[str, list[dict]]] = {}  # thread_id -> run_id -> seq-sorted messages
        self._seq_counters: dict[str, int] = {}  # thread_id -> last assigned seq
        # Guarded singleton writes may await a lifecycle callback, so deletion
        # needs an explicit fence rather than relying on no-await atomicity.
        self._mutation_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    def _get_mutation_lock(self, thread_id: str) -> asyncio.Lock:
        lock = self._mutation_locks.get(thread_id)
        if lock is None:
            lock = asyncio.Lock()
            self._mutation_locks[thread_id] = lock
        return lock

    def _next_seq(self, thread_id: str) -> int:
        current = self._seq_counters.get(thread_id, 0)
        next_val = current + 1
        self._seq_counters[thread_id] = next_val
        return next_val

    def _put_one(
        self,
        *,
        thread_id: str,
        run_id: str,
        event_type: str,
        category: str,
        content: str | dict = "",
        metadata: dict | None = None,
        created_at: str | None = None,
    ) -> dict:
        seq = self._next_seq(thread_id)
        record = {
            "thread_id": thread_id,
            "run_id": run_id,
            "event_type": event_type,
            "category": category,
            "content": deepcopy(content),
            "metadata": deepcopy(metadata) if metadata is not None else {},
            "seq": seq,
            "created_at": created_at or datetime.now(UTC).isoformat(),
        }
        self._events.setdefault(thread_id, []).append(record)
        self._events_by_run.setdefault(thread_id, {}).setdefault(run_id, []).append(record)
        if category == "message":
            self._messages.setdefault(thread_id, []).append(record)
            self._messages_by_run.setdefault(thread_id, {}).setdefault(run_id, []).append(record)
        return record

    async def put(
        self,
        *,
        thread_id,
        run_id,
        event_type,
        category,
        content="",
        metadata=None,
        created_at=None,
    ):
        return deepcopy(
            self._put_one(
                thread_id=thread_id,
                run_id=run_id,
                event_type=event_type,
                category=category,
                content=content,
                metadata=metadata,
                created_at=created_at,
            )
        )

    async def put_batch(self, events):
        results = []
        for ev in events:
            record = self._put_one(**ev)
            results.append(deepcopy(record))
        return results

    async def put_if_absent(
        self,
        *,
        thread_id,
        run_id,
        event_type,
        category,
        content="",
        metadata=None,
        created_at=None,
        user_id: str | None | _AutoSentinel = AUTO,
        lifecycle_guard=None,
    ):
        async with self._get_mutation_lock(thread_id):
            if lifecycle_guard is not None and not await lifecycle_guard():
                raise RunEventLifecycleRejected(f"Run lifecycle no longer admits terminal evidence for {thread_id}/{run_id}")
            for event in self._events_by_run.get(thread_id, {}).get(run_id, []):
                if event["event_type"] == event_type:
                    return deepcopy(event), False
            return (
                deepcopy(
                    self._put_one(
                        thread_id=thread_id,
                        run_id=run_id,
                        event_type=event_type,
                        category=category,
                        content=content,
                        metadata=metadata,
                        created_at=created_at,
                    )
                ),
                True,
            )

    async def list_messages(self, thread_id, *, limit=50, before_seq=None, after_seq=None, user_id: str | None | _AutoSentinel = AUTO):
        # ``messages`` is messages-only and seq-sorted, so the seq window is a
        # contiguous slice located with bisect (O(log m)) rather than a full scan.
        messages = self._messages.get(thread_id, [])

        if after_seq is not None:
            # Page forward within both exclusive bounds, without copying the
            # whole window before applying the limit.
            lo = bisect.bisect_right(messages, after_seq, key=lambda e: e["seq"])
            hi = len(messages) if before_seq is None else bisect.bisect_left(messages, before_seq, key=lambda e: e["seq"])
            return deepcopy(messages[lo : min(hi, lo + limit)])
        elif before_seq is not None:
            # Records with seq < before_seq, then the last `limit` of them.
            hi = bisect.bisect_left(messages, before_seq, key=lambda e: e["seq"])
            return deepcopy(messages[max(0, hi - limit) : hi])
        else:
            # Return the latest `limit` records, ascending.
            return deepcopy(messages[-limit:])

    async def list_history_events(self, thread_id, *, limit=50, before_seq=None, after_seq=None, user_id: str | None | _AutoSentinel = AUTO):
        events = self._events.get(thread_id, [])
        lo = 0 if after_seq is None else bisect.bisect_right(events, after_seq, key=lambda event: event["seq"])
        hi = len(events) if before_seq is None else bisect.bisect_left(events, before_seq, key=lambda event: event["seq"])
        window = [event for event in events[lo:hi] if is_conversation_history_event(event)]
        return deepcopy(window[:limit] if after_seq is not None else window[-limit:])

    async def list_events(
        self,
        thread_id,
        run_id,
        *,
        event_types=None,
        task_id=None,
        dispatch_message_id=None,
        limit=500,
        after_seq=None,
        user_id: str | None | _AutoSentinel = AUTO,
    ):
        # ``_events_by_run`` is already scoped to this run and seq-ordered, so we
        # touch only this run's events instead of scanning the whole thread.
        run_events = self._events_by_run.get(thread_id, {}).get(run_id, [])
        if event_types is not None:
            run_events = [e for e in run_events if e["event_type"] in event_types]
        if task_id is not None:
            run_events = [e for e in run_events if (e.get("metadata") or {}).get("task_id") == task_id]
        if dispatch_message_id is not None:
            run_events = [e for e in run_events if (e.get("metadata") or {}).get("dispatch_message_id") == dispatch_message_id]
        if after_seq is not None:
            run_events = [e for e in run_events if e.get("seq", 0) > after_seq]
        return deepcopy(run_events[:limit])

    async def list_messages_by_run(self, thread_id, run_id, *, limit=50, before_seq=None, after_seq=None, user_id: str | None | _AutoSentinel = AUTO):
        # Per-run, messages-only, seq-sorted: the seq window is a contiguous
        # slice located with bisect (O(log m_run)) over only this run's
        # messages, instead of re-scanning the whole thread's event log.
        messages = self._messages_by_run.get(thread_id, {}).get(run_id, [])
        lo = 0 if after_seq is None else bisect.bisect_right(messages, after_seq, key=lambda e: e["seq"])
        hi = len(messages) if before_seq is None else bisect.bisect_left(messages, before_seq, key=lambda e: e["seq"])
        window = messages[lo:hi]
        # An ``after_seq`` cursor pages forward (first ``limit``); otherwise
        # return the last ``limit`` (the latest page, or the page ending just
        # before ``before_seq``). Matches the prior filter-based semantics.
        if after_seq is not None:
            return deepcopy(window[:limit])
        return deepcopy(window[-limit:])

    async def get_last_visible_ai_seq_by_run(self, thread_id, run_ids, *, user_id: str | None | _AutoSentinel = AUTO):
        result: dict[str, int] = {}
        messages_by_run = self._messages_by_run.get(thread_id, {})
        for run_id in run_ids:
            for event in reversed(messages_by_run.get(run_id, [])):
                caller = str((event.get("metadata") or {}).get("caller", ""))
                if event.get("category") == "message" and event.get("event_type") in {"llm.ai.response", "ai_message"} and not caller.startswith("middleware:"):
                    result[run_id] = event["seq"]
                    break
        return result

    async def count_messages(self, thread_id):
        return len(self._messages.get(thread_id, []))

    async def get_message_seqs(self, thread_id, identities, *, user_id: str | None | _AutoSentinel = AUTO):
        wanted = set(identities)
        if not wanted:
            return {}
        found: dict[str, int] = {}
        for record in self._messages.get(thread_id, []):
            content = record.get("content")
            if not isinstance(content, dict):
                continue
            identity = message_identity(content)
            # Earliest seq wins: a message replaced later in the same thread
            # keeps the position it first occupied in the feed.
            if identity in wanted and identity not in found:
                found[identity] = record["seq"]
                # Later rows can only be re-persisted copies that already lose
                # that tiebreak, so the scan ends with the last wanted seq.
                if len(found) == len(wanted):
                    break
        return found

    async def delete_by_thread(self, thread_id, *, user_id: str | None | _AutoSentinel = AUTO):
        """Delete every event of a thread.

        Events live in process memory without an owner column, so ``user_id`` is
        accepted for interface parity with the user-scoped backends and ignored
        — the same convention as this store's read methods.
        """
        async with self._get_mutation_lock(thread_id):
            events = self._events.pop(thread_id, [])
            self._messages.pop(thread_id, None)
            self._events_by_run.pop(thread_id, None)
            self._messages_by_run.pop(thread_id, None)
            self._seq_counters.pop(thread_id, None)
            return len(events)

    async def delete_by_run(self, thread_id, run_id, *, user_id: str | None | _AutoSentinel = AUTO):
        """Delete one run's events; ``user_id`` is accepted for parity only."""
        async with self._get_mutation_lock(thread_id):
            events_by_run = self._events_by_run.get(thread_id)
            if not events_by_run or run_id not in events_by_run:
                return 0
            removed = len(events_by_run.pop(run_id))
            if not events_by_run:
                # Drop the projections but retain the thread's seq watermark.
                self._events.pop(thread_id, None)
                self._events_by_run.pop(thread_id, None)
                self._messages.pop(thread_id, None)
                self._messages_by_run.pop(thread_id, None)
                return removed

            self._events[thread_id] = [e for e in self._events[thread_id] if e["run_id"] != run_id]
            messages_by_run = self._messages_by_run.get(thread_id, {})
            if messages_by_run.pop(run_id, None):
                self._messages[thread_id] = [e for e in self._messages[thread_id] if e["run_id"] != run_id]
            return removed
