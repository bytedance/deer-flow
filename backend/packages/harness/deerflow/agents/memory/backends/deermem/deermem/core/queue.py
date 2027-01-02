"""Memory update queue with debounce mechanism.

The queue collects normal conversation contexts and processes them after a
per-key debounce period; multiple normal contexts for the same
``(thread_id, user_id, agent_name)`` key are coalesced into one update. A
monotonic deadline caps debounce deferral at ``max_wait_seconds`` from the
first pending arrival. One timer wakes for the earliest deadline; the single
consumer processes only eligible items unless explicitly flushed. Emergency
pre-compaction snapshots stay separate and are immediately eligible.

The queue is a process-local in-memory list plus a debounce
:class:`~threading.Timer`. Items still pending at process exit are lost
(best-effort :meth:`MemoryUpdateQueue.flush_sync` drain softens this for
graceful shutdown). Memory updates are best-effort: a failed or lost normal update
is re-fed on the next conversation turn (the middleware passes the full
conversation each cycle, and the updater's watermark does not advance on
failure), so an in-memory queue covers the realistic graceful-deploy case
without a persistence layer. Emergency snapshots cannot rely on that re-feed
because compaction removes their messages, so the queue retries a failed one
itself: a bounded number of times, after a backoff, holding that conversation's
later updates behind it. They are still in-memory only and are lost on process
exit, or once every attempt has failed.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..config import DeerMemConfig

if TYPE_CHECKING:
    from .updater import MemoryUpdater

logger = logging.getLogger(__name__)

_EMERGENCY_BACKLOG_WARNING_DEPTH = 32
# Backoff before each retry of a failed emergency snapshot; the length bounds
# the retries. Normal updates need none: the next turn re-feeds them.
_EMERGENCY_RETRY_DELAYS_SECONDS = (5.0, 30.0)

# ``cancel_by_agent`` arguments ``(agent_name, user_id, all_agents)``; ``None`` is every context.
_CancelScope = tuple[str | None, str | None, bool] | None


class QueueFull(Exception):
    """Raised when a non-signal update is rejected under backpressure.

    Signal-bearing updates (any detected signal) are always admitted so that
    important memories are never shed; only non-signal updates are rejected
    once ``queue_max_depth`` is reached. Callers may catch this to degrade
    (e.g. fall back to a synchronous write on the emergency path).
    """


def queue_key(
    thread_id: str,
    user_id: str | None,
    agent_name: str | None,
) -> tuple[str, str | None, str | None]:
    """Return the debounce identity for a memory update target."""
    return (thread_id, user_id, agent_name)


@dataclass
class ConversationContext:
    """Context for a conversation to be processed for memory update."""

    thread_id: str
    messages: list[Any]
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    agent_name: str | None = None
    user_id: str | None = None
    trace_id: str | None = None
    signals: frozenset[str] = field(default_factory=frozenset)
    # Emergency (summarization) flushes bypass the updater's index watermark:
    # the subset they carry is a one-shot "extract before removal" snapshot whose
    # own length would otherwise regress the conversation watermark. Each stays
    # separate from other emergency snapshots and a pending normal update for the
    # same key, so no compacted partition or un-extracted normal tail is replaced. See
    # ``_enqueue_locked``'s match-key + backpressure handling.
    bypass_watermark: bool = False
    # Monotonic scheduling times; timestamp remains wall-clock metadata.
    first_at: float = field(default_factory=time.monotonic)
    due_at: float = 0.0
    # Failed extraction attempts so far. Only emergency snapshots are retried.
    attempts: int = 0


def _in_cancel_scope(context: ConversationContext, scope: _CancelScope) -> bool:
    """Return whether a ``cancel_by_agent`` scope covers ``context``."""
    if scope is None:
        return True
    agent_name, user_id, all_agents = scope
    # Scope matches storage: user_id=None is the legacy no-user root
    # only (None == None), never "every user".
    return (all_agents or context.agent_name == agent_name) and context.user_id == user_id


class MemoryUpdateQueue:
    """Queue for memory updates with debounce mechanism.

    This queue collects conversation contexts and processes them after
    a per-conversation debounce period. Conversations whose deadlines have
    elapsed are batched together; unrelated arrivals cannot postpone them.
    """

    def __init__(self, config: DeerMemConfig, updater: MemoryUpdater):
        """Initialize the memory update queue with injected config + updater."""
        self._config = config
        self._updater = updater
        self._items: list[ConversationContext] = []
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._timer_due_at: float | None = None
        self._processing = False
        # Thread currently running ``_process_queue`` (None when idle). ``flush_sync``
        # joins an in-flight worker instead of reporting a false-positive "completed"
        # while contexts it already pulled out of the queue are still being processed
        # (and would be lost on exit). See ``flush_sync``.
        self._processing_thread: threading.Thread | None = None
        self._reprocess_pending = False
        # Scopes cancelled while a worker holds contexts outside ``_items``. A
        # snapshot that fails there must not be re-queued behind the
        # cancellation; the finishing worker consumes the list.
        self._cancelled_in_flight: list[_CancelScope] = []

    def add(
        self,
        thread_id: str,
        messages: list[Any],
        agent_name: str | None = None,
        user_id: str | None = None,
        trace_id: str | None = None,
        signals: frozenset[str] | None = None,
    ) -> None:
        """Add a conversation to the update queue.

        Args:
            thread_id: The thread ID.
            messages: The conversation messages.
            agent_name: If provided, memory is stored per-agent. If None, uses global memory.
            user_id: The user ID captured at enqueue time. Stored in ConversationContext so it
                survives the threading.Timer boundary (ContextVar does not propagate across
                raw threads).
            trace_id: Request trace id captured at enqueue time so the
                later Timer thread can attach it to memory LLM tracing metadata.
            signals: Signal classes detected in the conversation (correction /
                reinforcement / preference / ...), used as extraction hints. Any
                signal is admitted under backpressure.
        """
        with self._lock:
            self._enqueue_locked(
                thread_id=thread_id,
                messages=messages,
                agent_name=agent_name,
                user_id=user_id,
                trace_id=trace_id,
                signals=frozenset(signals) if signals else frozenset(),
                bypass_watermark=False,
            )
            self._rearm_timer_locked()

        logger.info("Memory update queued for thread %s, queue size: %d", thread_id, len(self._items))

    def add_nowait(
        self,
        thread_id: str,
        messages: list[Any],
        agent_name: str | None = None,
        user_id: str | None = None,
        trace_id: str | None = None,
        signals: frozenset[str] | None = None,
    ) -> None:
        """Add a conversation and start processing immediately in the background."""
        with self._lock:
            self._enqueue_locked(
                thread_id=thread_id,
                messages=messages,
                agent_name=agent_name,
                user_id=user_id,
                trace_id=trace_id,
                signals=frozenset(signals) if signals else frozenset(),
                bypass_watermark=True,
            )
            if self._processing:
                # An active worker re-arms on exit; spawning a 0-delay Timer here
                # would only spin a redundant thread into the busy no-op path.
                self._reprocess_pending = True
            else:
                self._schedule_timer(0)
            queue_size = len(self._items)

        logger.info("Memory update queued for immediate processing on thread %s, queue size: %d", thread_id, queue_size)

    def _enqueue_locked(
        self,
        *,
        thread_id: str,
        messages: list[Any],
        agent_name: str | None,
        user_id: str | None,
        trace_id: str | None,
        signals: frozenset[str],
        bypass_watermark: bool = False,
    ) -> ConversationContext:
        key = queue_key(thread_id, user_id, agent_name)
        # Only normal updates carry cumulative history and can replace an older
        # normal update. Each emergency snapshot carries messages about to be
        # removed by one compaction: a later snapshot may be disjoint and must
        # not replace it. Keep emergency snapshots separate, in arrival order,
        # from each other and from the pending normal update for this key.
        existing = None
        if not bypass_watermark:
            existing = next(
                (c for c in self._items if queue_key(c.thread_id, c.user_id, c.agent_name) == key and not c.bypass_watermark),
                None,
            )
        # Backpressure: once depth reaches the cap, reject NEW non-signal normal
        # items. Same-key normal updates merge (do not grow depth); signal-bearing items
        # and emergency (bypass) flushes are always admitted. Signals capture
        # important memories, and the emergency path captures messages about to
        # be removed by summarization -- neither can be re-fed next turn, so
        # shedding them under load would lose data rather than merely defer it.
        max_depth = self._config.queue_max_depth
        if max_depth > 0 and not bypass_watermark and not signals and existing is None and len(self._items) >= max_depth:
            raise QueueFull(f"memory update queue is full (depth {len(self._items)} >= {max_depth}); non-signal update for thread {thread_id} rejected")

        # Merge by signal union: a signal seen on any update for this key stays.
        merged_signals = signals | (existing.signals if existing is not None else frozenset())
        now = time.monotonic()
        first_at = existing.first_at if existing is not None else now
        due_at = now if bypass_watermark else min(now + self._config.debounce_seconds, first_at + self._config.max_wait_seconds)
        # A forced flush's deadline must survive same-key coalescing.
        if existing is not None and existing.due_at <= now:
            due_at = existing.due_at
        # Extraction keeps one conversation in arrival order, so a new update
        # waits behind a snapshot that is backing off before a retry. For a
        # normal update this hold outlasts its debounce and max-wait deadlines.
        held_until = [c.due_at for c in self._items if c.bypass_watermark and queue_key(c.thread_id, c.user_id, c.agent_name) == key]
        due_at = max([due_at, *held_until])
        if existing is not None and callable(self._config.merge_queue_messages):
            messages = self._config.merge_queue_messages(existing.messages, messages)
        context = ConversationContext(
            thread_id=thread_id,
            messages=messages,
            agent_name=agent_name,
            user_id=user_id,
            trace_id=trace_id,
            signals=merged_signals,
            bypass_watermark=bypass_watermark,
            first_at=first_at,
            due_at=due_at,
        )
        if existing is not None:
            self._items = [c for c in self._items if not (queue_key(c.thread_id, c.user_id, c.agent_name) == key and c.bypass_watermark == bypass_watermark)]
        self._items.append(context)
        if bypass_watermark and len(self._items) >= _EMERGENCY_BACKLOG_WARNING_DEPTH:
            emergency_depth = sum(c.bypass_watermark and queue_key(c.thread_id, c.user_id, c.agent_name) == key for c in self._items)
            # Warn at 32, 64, 128, ... pending snapshots for this key. Deriving
            # the depth from pending items naturally resets after drain/cancel,
            # without retaining per-key warning state or warning on every arrival.
            if emergency_depth >= _EMERGENCY_BACKLOG_WARNING_DEPTH and emergency_depth & (emergency_depth - 1) == 0:
                logger.warning(
                    "Memory extraction backlog: %d pending emergency snapshots for thread %r (user_id=%r, agent_name=%r); retaining all snapshots in memory. Check extraction latency; pending snapshots can be lost on process exit.",
                    emergency_depth,
                    thread_id,
                    user_id,
                    agent_name,
                )
        return context

    def _rearm_timer_locked(self) -> None:
        """Wake for the earliest deadline. Caller must hold ``_lock``."""
        if not self._items:
            return
        if self._processing:
            self._reprocess_pending = True
            return
        now = time.monotonic()
        due_at = min(c.due_at for c in self._items)
        # Keep an already-armed earlier wakeup. Recreating it on every arrival
        # can itself starve a due item under sufficiently frequent traffic.
        if self._timer is not None and self._timer_due_at is not None and self._timer_due_at <= due_at:
            return
        self._schedule_timer(max(0.05, due_at - now))

    def _schedule_timer(self, delay_seconds: float) -> None:
        """Schedule queue processing after the provided delay."""
        # Cancel existing timer if any
        if self._timer is not None:
            self._timer.cancel()

        self._timer = threading.Timer(
            delay_seconds,
            self._process_queue,
        )
        # Track the logical deadline, not the rounded wakeup time. Otherwise
        # arrivals during the 50 ms rearm floor could keep restarting it.
        self._timer_due_at = min((c.due_at for c in self._items), default=time.monotonic() + delay_seconds)
        self._timer.daemon = True
        self._timer.start()

    def _process_queue(self, *, skip_inter_item_delay: bool = False, due_only: bool = True) -> None:
        """Process due contexts, or all pending contexts for an explicit flush.

        Args:
            due_only: Select only eligible contexts. Explicit flushes set
                this to False to drain even contexts still debouncing.
            skip_inter_item_delay: When set, skip the inter-item rate-limit
                ``time.sleep``. Intended for the shutdown-drain path
                (:meth:`flush_sync`), which races a bounded timeout and should
                not waste budget sleeping between items.
        """
        with self._lock:
            # A canceled callback may already be waiting for the lock. Cancel
            # the currently armed wakeup before selecting/rearming deadlines.
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
                self._timer_due_at = None
            if self._processing:
                # Another worker is already draining the queue. Instead of
                # spawning a tight timer spin (repeatedly re-scheduling a
                # 0-delay Timer thread while busy), defer a single re-run: the
                # active worker checks this flag in its finally block and
                # reschedules once if work remains.
                self._reprocess_pending = True
                return

            if not self._items:
                return

            now = time.monotonic()
            contexts_to_process = [c for c in self._items if not due_only or c.due_at <= now]
            if not contexts_to_process:
                self._rearm_timer_locked()
                return
            self._processing = True
            self._processing_thread = threading.current_thread()
            self._items = [c for c in self._items if due_only and c.due_at > now]

        logger.info("Processing %d queued memory updates", len(contexts_to_process))

        succeeded = 0
        failed = 0
        # Failed emergency snapshots to re-queue, each followed by the later
        # updates of its conversation that were held back behind it.
        requeue: list[ConversationContext] = []
        held_keys: set[tuple[str, str | None, str | None]] = set()
        try:
            for context in contexts_to_process:
                key = queue_key(context.thread_id, context.user_id, context.agent_name)
                # The shutdown drain holds nothing back: no retry follows it, so
                # every pending update gets its one attempt.
                if key in held_keys and not skip_inter_item_delay:
                    requeue.append(context)
                    continue
                success = False
                try:
                    logger.info("Updating memory for thread %s (trace_id=%s)", context.thread_id, context.trace_id)
                    success = self._updater.update_memory(
                        messages=context.messages,
                        thread_id=context.thread_id,
                        agent_name=context.agent_name,
                        signals=context.signals,
                        user_id=context.user_id,
                        trace_id=context.trace_id,
                        bypass_watermark=context.bypass_watermark,
                        # The shutdown drain never pre-screens (design L7): its
                        # budget belongs to persistence, and a judge request would
                        # spend part of a bounded shutdown window on a cost
                        # optimization instead of on saving queued work.
                        judge=not skip_inter_item_delay,
                    )
                    if success:
                        succeeded += 1
                        logger.info("Memory updated successfully for thread %s (trace_id=%s)", context.thread_id, context.trace_id)
                    else:
                        failed += 1
                        logger.warning("Memory update skipped/failed for thread %s (trace_id=%s)", context.thread_id, context.trace_id)
                except Exception as e:
                    failed += 1
                    logger.error("Error updating memory for thread %s (trace_id=%s): %s", context.thread_id, context.trace_id, e)
                if not success and context.bypass_watermark:
                    context.attempts += 1
                    if context.attempts <= len(_EMERGENCY_RETRY_DELAYS_SECONDS):
                        requeue.append(context)
                        held_keys.add(key)
                    else:
                        logger.warning(
                            "Dropping emergency memory snapshot for thread %r (user_id=%r, agent_name=%r) after %d failed extraction attempts; compaction already removed its messages, so they will not reach memory.",
                            context.thread_id,
                            context.user_id,
                            context.agent_name,
                            context.attempts,
                        )

                # Small delay between updates to avoid rate limiting.
                # Skipped on the shutdown-drain path, which races a bounded
                # timeout and should spend that budget on LLM calls, not on
                # sleeping between items.
                if not skip_inter_item_delay and len(contexts_to_process) > 1:
                    time.sleep(0.5)
        finally:
            # Summary count disambiguates "drained" (queue emptied) from "saved"
            # (every extraction persisted): per-item ``update_memory`` failures are
            # swallowed above, so without this an operator debugging missing
            # memories would see only the happy-path "Processing N" line.
            if succeeded or failed:
                logger.info("Memory update batch done: %d succeeded, %d failed", succeeded, failed)
            with self._lock:
                self._processing = False
                self._processing_thread = None
                self._requeue_locked(requeue)
                # Reschedule inside the lock: ``_schedule_timer`` read-cancels-
                # reassigns ``self._timer`` non-atomically, and a concurrent
                # ``add``'s ``_rearm_timer_locked`` (also under the lock) touches the
                # same field. Holding the lock makes the reschedule atomic w.r.t.
                # ``add``. ``_schedule_timer`` only calls ``Timer.start()`` (no
                # synchronous lock acquisition), so this cannot deadlock.
                self._reprocess_pending = False
                self._rearm_timer_locked()

    def _requeue_locked(self, contexts: list[ConversationContext]) -> None:
        """Put failed emergency snapshots back at the head. Caller must hold ``_lock``.

        ``contexts`` is in arrival order: each failed snapshot is followed by
        the later updates of its conversation that the worker held back.
        Those, and any that arrived meanwhile, wait for the same retry time so
        extraction keeps the conversation's arrival order. That includes its
        normal update: extracted before the retry, a correction in it would be
        followed by the older fact from the snapshot.
        """
        cancelled, self._cancelled_in_flight = self._cancelled_in_flight, []
        contexts = [context for context in contexts if not any(_in_cancel_scope(context, scope) for scope in cancelled)]
        if not contexts:
            return
        now = time.monotonic()
        arrived_normal = {queue_key(c.thread_id, c.user_id, c.agent_name): c for c in self._items if not c.bypass_watermark}
        retry_at: dict[tuple[str, str | None, str | None], float] = {}
        requeued: list[ConversationContext] = []
        for context in contexts:
            key = queue_key(context.thread_id, context.user_id, context.agent_name)
            if key not in retry_at:
                # The first context of a key is the snapshot that just failed.
                delay = _EMERGENCY_RETRY_DELAYS_SECONDS[context.attempts - 1]
                retry_at[key] = now + delay
                logger.info("Retrying emergency memory snapshot for thread %s in %.0fs (trace_id=%s)", context.thread_id, delay, context.trace_id)
            newer = None if context.bypass_watermark else arrived_normal.get(key)
            if newer is None:
                requeued.append(context)
            else:
                # A normal update that arrived meanwhile carries the cumulative
                # history, so it replaces the held one as coalescing would,
                # including the host's message merge: the held update was
                # outside ``_items`` when the newer one arrived, so ``add``
                # could not merge them.
                newer.signals |= context.signals
                newer.first_at = min(newer.first_at, context.first_at)
                if callable(self._config.merge_queue_messages):
                    newer.messages = self._config.merge_queue_messages(context.messages, newer.messages)
        self._items = requeued + self._items
        for context in self._items:
            hold_until = retry_at.get(queue_key(context.thread_id, context.user_id, context.agent_name))
            if hold_until is not None:
                context.due_at = max(context.due_at, hold_until)

    def flush(self, *, skip_inter_item_delay: bool = False) -> None:
        """Force immediate processing of the queue.

        This is useful for testing or graceful shutdown.

        Args:
            skip_inter_item_delay: Forwarded to :meth:`_process_queue`; skip the
                inter-item rate-limit sleep. Intended for the shutdown-drain
                path (:meth:`flush_sync`).
        """
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
                self._timer_due_at = None
            # If another worker is busy, its follow-up must still honor this
            # explicit drain even though ordinary deadlines are in the future.
            now = time.monotonic()
            for context in self._items:
                context.due_at = min(context.due_at, now)

        self._process_queue(skip_inter_item_delay=skip_inter_item_delay, due_only=False)

    def flush_sync(self, timeout: float) -> bool:
        """Best-effort synchronous flush bounded by ``timeout`` seconds.

        Unlike :meth:`flush_nowait` (which only schedules a daemon timer that
        is killed on process exit), this drains the queue on daemon thread(s)
        and waits up to ``timeout`` seconds for it to finish. Intended for
        graceful shutdown: without it, any updates enqueued since the last
        timer fire are lost on restart / rolling deploy / SIGTERM, because the
        queue is pure in-memory and the debounce Timer is a daemon thread.

        Drains in a loop until one atomic check under ``_lock`` sees the queue
        empty and no worker processing. Each iteration handles a race a naive
        ``flush()`` would miss:

        - **In-flight worker.** If the debounce Timer already fired, an
          ``_process_queue`` worker is mid-LLM-call holding contexts it already
          pulled out of the queue (``_processing=True``, queue empty). ``flush``
          alone would see ``_processing=True``, no-op, and report success while
          that worker is still running and likely killed on exit. So we join
          the in-flight worker (bounded by the remaining budget), then loop:
          the worker may have re-armed a follow-up that claimed newly enqueued
          contexts before our join returned.
        - **Late arrivals.** Contexts enqueued while the shutdown flush runs
          keep ``_items`` non-empty; the next iteration cancels their debounce
          timer and flushes again within the remaining budget. If the budget
          expires before that iteration, the timer stays armed so the item is
          not stranded with neither worker nor wakeup.
        - **Failed flush.** ``flush`` makes a synchronous LLM call that can
          raise; success is tracked on the happy path only, so the return value
          matches the docstring's "completed".

        All iterations share the same ``deadline`` budget. ``timeout`` must
        therefore cover every in-flight worker *and* the remaining queue
        (best-effort: any tail not drained in budget is dropped, same failure
        direction as no flush, scoped to the tail).

        Returns ``True`` only if the drain genuinely finished (queue empty, no
        worker still running, flush did not raise) within ``timeout``.
        """
        deadline = time.monotonic() + timeout

        while True:
            with self._lock:
                if not self._items and not self._processing:
                    return True
                if self._processing:
                    in_flight = self._processing_thread
                    if in_flight is None or in_flight is threading.current_thread():
                        return False
                else:
                    in_flight = None
                    # Check the budget before cancelling the timer: returning
                    # False after cancelling it would leave pending items with
                    # neither a worker nor a wakeup. Once cancelled, the
                    # worker below is launched unconditionally.
                    if deadline - time.monotonic() <= 0:
                        return False
                    if self._timer is not None:
                        self._timer.cancel()
                        self._timer = None
                        self._timer_due_at = None

            if in_flight is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                in_flight.join(timeout=remaining)
                if in_flight.is_alive():
                    return False
                continue

            # Drain the queue on a daemon thread so the timeout is a real hard
            # stop: flush() makes a synchronous LLM call that cannot be
            # interrupted, so we wait on Event.wait, not on Thread.join.
            success = False
            done = threading.Event()

            def _run() -> None:
                nonlocal success
                try:
                    self.flush(skip_inter_item_delay=True)
                    success = True
                except Exception:
                    logger.exception("Memory queue flush failed during shutdown drain")
                finally:
                    done.set()

            worker = threading.Thread(target=_run, name="memory-shutdown-flush", daemon=True)
            worker.start()
            finished = done.wait(timeout=max(0.0, deadline - time.monotonic()))
            if not finished or not success:
                return False

    def flush_nowait(self) -> None:
        """Start queue processing immediately in a background thread."""
        with self._lock:
            now = time.monotonic()
            for context in self._items:
                context.due_at = min(context.due_at, now)
            # Daemon thread: queued messages may be lost if the process exits
            # before _process_queue completes. Acceptable for best-effort memory updates.
            if self._processing:
                # An active worker re-arms on exit; spawning a 0-delay Timer here
                # would only spin a redundant thread into the busy no-op path.
                self._reprocess_pending = True
                return
            self._schedule_timer(0)

    def cancel_by_agent(
        self,
        agent_name: str | None = None,
        *,
        user_id: str | None = None,
        all_agents: bool = False,
    ) -> int:
        """Drop pending contexts for a scope without processing them.

        Matches ``(agent_name, user_id)`` against items still sitting in
        ``_items``. Contexts already pulled out by an in-flight
        :meth:`_process_queue` worker are deliberately left alone -- interrupting
        mid-LLM-call belongs to a durable outbox, not this in-memory debounce
        queue. An emergency snapshot that fails in flight is not re-queued for a
        scope cancelled meanwhile.

        Args:
            agent_name: Canonical agent bucket to cancel. Ignored when
                ``all_agents`` is True.
            user_id: When set, only that user's pending contexts are eligible.
                When omitted, only the legacy ``user_id is None`` root is
                cancelled (mirrors storage), whether ``all_agents`` is set or not.
            all_agents: When True, ignore ``agent_name`` and cancel every agent
                bucket in the matched user scope (used by ``clear_memory`` with
                ``agent_name=None``).

        Returns:
            Number of pending contexts removed.
        """
        scope = (agent_name, user_id, all_agents)
        with self._lock:
            before = len(self._items)
            self._items = [context for context in self._items if not _in_cancel_scope(context, scope)]
            if self._processing:
                self._cancelled_in_flight.append(scope)
            removed = before - len(self._items)
            if removed and not self._items and self._timer is not None:
                self._timer.cancel()
                self._timer = None
            return removed

    def clear(self) -> None:
        """Clear the queue without processing.

        This is useful for testing.
        """
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._items = []
            # A worker still in flight must not re-queue into the cleared queue.
            self._cancelled_in_flight = [None] if self._processing else []
            self._processing = False
            self._processing_thread = None
            self._reprocess_pending = False

    @property
    def pending_count(self) -> int:
        """Get the number of pending updates."""
        with self._lock:
            return len(self._items)

    @property
    def is_processing(self) -> bool:
        """Check if the queue is currently being processed."""
        with self._lock:
            return self._processing
