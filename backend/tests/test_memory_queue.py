import json
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from deerflow.agents.memory.backends.deermem.deer_mem import DeerMem
from deerflow.agents.memory.backends.deermem.deermem.config import DeerMemConfig
from deerflow.agents.memory.backends.deermem.deermem.core.pending_extractions import PendingExtractionStore
from deerflow.agents.memory.backends.deermem.deermem.core.queue import ConversationContext, MemoryUpdateQueue


def _queue(updater: MagicMock | None = None) -> MemoryUpdateQueue:
    """A MemoryUpdateQueue with DI config + a (mock) updater; timer disabled."""
    return MemoryUpdateQueue(DeerMemConfig(), updater or MagicMock())


def test_queue_add_preserves_existing_correction_flag_for_same_thread() -> None:
    queue = _queue()
    with patch.object(queue, "_schedule_timer"):
        queue.add(thread_id="thread-1", messages=["first"], signals=frozenset({"correction"}))
        queue.add(thread_id="thread-1", messages=["second"], signals=frozenset())

    assert len(queue._items) == 1
    assert queue._items[0].messages == ["second"]
    assert "correction" in queue._items[0].signals


def test_process_queue_forwards_correction_flag_to_updater() -> None:
    mock_updater = MagicMock()
    mock_updater.update_memory.return_value = True
    queue = _queue(mock_updater)
    queue._items = [ConversationContext(thread_id="thread-1", messages=["conversation"], agent_name="lead_agent", signals=frozenset({"correction"}))]

    queue._process_queue()

    mock_updater.update_memory.assert_called_once_with(
        messages=["conversation"],
        thread_id="thread-1",
        agent_name="lead_agent",
        signals=frozenset({"correction"}),
        user_id=None,
        trace_id=None,
        bypass_watermark=False,
        judge=True,
    )


def test_queue_add_preserves_existing_reinforcement_flag_for_same_thread() -> None:
    queue = _queue()
    with patch.object(queue, "_schedule_timer"):
        queue.add(thread_id="thread-1", messages=["first"], signals=frozenset({"reinforcement"}))
        queue.add(thread_id="thread-1", messages=["second"], signals=frozenset())

    assert len(queue._items) == 1
    assert queue._items[0].messages == ["second"]
    assert "reinforcement" in queue._items[0].signals


def test_process_queue_forwards_reinforcement_flag_to_updater() -> None:
    mock_updater = MagicMock()
    mock_updater.update_memory.return_value = True
    queue = _queue(mock_updater)
    queue._items = [ConversationContext(thread_id="thread-1", messages=["conversation"], agent_name="lead_agent", signals=frozenset({"reinforcement"}))]

    queue._process_queue()

    mock_updater.update_memory.assert_called_once_with(
        messages=["conversation"],
        thread_id="thread-1",
        agent_name="lead_agent",
        signals=frozenset({"reinforcement"}),
        user_id=None,
        trace_id=None,
        bypass_watermark=False,
        judge=True,
    )


def test_flush_nowait_cancels_existing_timer_and_starts_immediate_timer() -> None:
    queue = _queue()
    existing_timer = MagicMock()
    queue._timer = existing_timer
    created_timer = MagicMock()

    with patch("deerflow.agents.memory.backends.deermem.deermem.core.queue.threading.Timer", return_value=created_timer) as timer_cls:
        queue.flush_nowait()

    existing_timer.cancel.assert_called_once_with()
    timer_cls.assert_called_once_with(0, queue._process_queue)
    assert created_timer.daemon is True
    created_timer.start.assert_called_once_with()
    assert queue._timer is created_timer


def test_add_nowait_cancels_existing_timer_and_starts_immediate_timer() -> None:
    queue = _queue()
    existing_timer = MagicMock()
    queue._timer = existing_timer
    created_timer = MagicMock()

    with patch("deerflow.agents.memory.backends.deermem.deermem.core.queue.threading.Timer", return_value=created_timer) as timer_cls:
        queue.add_nowait(thread_id="thread-1", messages=["conversation"], agent_name="lead-agent")

    existing_timer.cancel.assert_called_once_with()
    timer_cls.assert_called_once_with(0, queue._process_queue)
    assert queue.pending_count == 1
    assert queue._items[0].agent_name == "lead-agent"
    assert created_timer.daemon is True
    created_timer.start.assert_called_once_with()


def test_process_queue_defers_reprocess_when_already_processing() -> None:
    """When a timer fires while a worker is active, ``_process_queue`` must set the
    deferred-rerun flag instead of spinning up a tight 0-delay Timer chain.

    The old behavior re-scheduled a 0-delay Timer on every re-entry while busy,
    burning a fresh thread each time. The fix defers a single re-run via
    ``_reprocess_pending`` that the finishing worker honors once.
    """
    queue = _queue()
    queue._processing = True

    with patch("deerflow.agents.memory.backends.deermem.deermem.core.queue.threading.Timer") as timer_cls:
        queue._process_queue()

    timer_cls.assert_not_called()
    assert queue._reprocess_pending is True


def test_finishing_worker_reschedules_once_when_reprocess_pending() -> None:
    """A worker that finishes with ``_reprocess_pending`` set and work still queued
    schedules exactly one follow-up run (not a per-arrival timer spin)."""
    mock_updater = MagicMock()
    queue = _queue(mock_updater)
    queue._items = [ConversationContext(thread_id="thread-1", messages=["first"], agent_name="lead_agent")]
    queue._reprocess_pending = True
    created_timer = MagicMock()

    def _enqueue_more_while_processing(**_kwargs) -> bool:
        # Simulate a new update arriving mid-processing so the finally block sees
        # remaining work and reschedules exactly once.
        queue._items.append(ConversationContext(thread_id="thread-2", messages=["second"], agent_name="lead_agent"))
        return True

    mock_updater.update_memory.side_effect = _enqueue_more_while_processing

    with patch("deerflow.agents.memory.backends.deermem.deermem.core.queue.threading.Timer", return_value=created_timer) as timer_cls:
        queue._process_queue()

    timer_cls.assert_called_once_with(0.05, queue._process_queue)
    assert created_timer.daemon is True
    created_timer.start.assert_called_once_with()
    assert queue._reprocess_pending is False


def test_finishing_worker_does_not_reschedule_when_no_work_remains() -> None:
    """The deferred re-run is cleared even when nothing is left to process, so a
    stray flag never leaves a dangling ``_reprocess_pending``."""
    mock_updater = MagicMock()
    mock_updater.update_memory.return_value = True
    queue = _queue(mock_updater)
    queue._items = [ConversationContext(thread_id="thread-1", messages=["only"], agent_name="lead_agent")]
    queue._reprocess_pending = True

    with patch("deerflow.agents.memory.backends.deermem.deermem.core.queue.threading.Timer") as timer_cls:
        queue._process_queue()

    timer_cls.assert_not_called()
    assert queue._reprocess_pending is False


def test_flush_nowait_is_non_blocking() -> None:
    queue = _queue()
    started = threading.Event()
    finished = threading.Event()

    def _slow_process_queue() -> None:
        started.set()
        time.sleep(0.2)
        finished.set()

    queue._process_queue = _slow_process_queue

    start = time.perf_counter()
    queue.flush_nowait()
    elapsed = time.perf_counter() - start

    assert started.wait(0.1) is True
    assert elapsed < 0.1
    assert finished.is_set() is False
    assert finished.wait(1.0) is True


def test_queue_keeps_updates_for_different_agents_in_same_thread() -> None:
    queue = _queue()
    with patch.object(queue, "_rearm_timer_locked"):
        queue.add(thread_id="thread-1", messages=["agent-a"], agent_name="agent-a")
        queue.add(thread_id="thread-1", messages=["agent-b"], agent_name="agent-b")

    assert queue.pending_count == 2
    assert [context.agent_name for context in queue._items] == ["agent-a", "agent-b"]


def test_queue_still_coalesces_updates_for_same_agent_in_same_thread() -> None:
    queue = _queue()
    with patch.object(queue, "_schedule_timer"):
        queue.add(thread_id="thread-1", messages=["first"], agent_name="agent-a", signals=frozenset({"correction"}))
        queue.add(thread_id="thread-1", messages=["second"], agent_name="agent-a", signals=frozenset())

    assert queue.pending_count == 1
    assert queue._items[0].agent_name == "agent-a"
    assert queue._items[0].messages == ["second"]
    assert "correction" in queue._items[0].signals


def test_process_queue_updates_different_agents_in_same_thread_separately() -> None:
    queue = _queue()
    with patch.object(queue, "_rearm_timer_locked"):
        queue.add(thread_id="thread-1", messages=["agent-a"], agent_name="agent-a")
        queue.add(thread_id="thread-1", messages=["agent-b"], agent_name="agent-b")

    mock_updater = MagicMock()
    mock_updater.update_memory.return_value = True
    queue._updater = mock_updater

    with patch("deerflow.agents.memory.backends.deermem.deermem.core.queue.time.sleep"):
        queue.flush()

    assert mock_updater.update_memory.call_count == 2
    mock_updater.update_memory.assert_has_calls(
        [
            call(messages=["agent-a"], thread_id="thread-1", agent_name="agent-a", signals=frozenset(), user_id=None, trace_id=None, bypass_watermark=False, judge=True),
            call(messages=["agent-b"], thread_id="thread-1", agent_name="agent-b", signals=frozenset(), user_id=None, trace_id=None, bypass_watermark=False, judge=True),
        ]
    )


def test_process_queue_forwards_trace_id_to_updater() -> None:
    mock_updater = MagicMock()
    mock_updater.update_memory.return_value = True
    queue = _queue(mock_updater)
    queue._items = [ConversationContext(thread_id="thread-1", messages=["conversation"], agent_name="lead_agent", trace_id="trace-memory-1")]

    queue._process_queue()

    mock_updater.update_memory.assert_called_once_with(
        messages=["conversation"],
        thread_id="thread-1",
        agent_name="lead_agent",
        signals=frozenset(),
        user_id=None,
        trace_id="trace-memory-1",
        bypass_watermark=False,
        judge=True,
    )


# ---------------------------------------------------------------------------
# shutdown_flush / flush_sync (graceful-shutdown drain) — review carry-overs.
# The queue is a daemon-timer + in-memory buffer, so anything pending at
# process exit is lost. flush_sync drains it within a hard timeout, joining an
# in-flight worker first so contexts a debounce Timer already pulled out of the
# queue are not lost either.
# ---------------------------------------------------------------------------

_QUEUE_MODULE = "deerflow.agents.memory.backends.deermem.deermem.core.queue"


def test_flush_sync_noop_on_empty_queue() -> None:
    """flush_sync short-circuits and returns True when there is nothing to drain."""
    queue = _queue()
    assert queue.pending_count == 0
    assert queue.flush_sync(timeout=5.0) is True


def test_flush_sync_drains_pending_queue_and_returns_true() -> None:
    """flush_sync runs the synchronous flush() and waits for it to finish."""
    mock_updater = MagicMock()
    mock_updater.update_memory.return_value = True
    queue = _queue(mock_updater)
    queue._items = [ConversationContext(thread_id="thread-1", messages=["conversation"], agent_name="lead_agent")]

    with (
        patch(_QUEUE_MODULE + ".MemoryUpdater", create=True),
        patch(_QUEUE_MODULE + ".time.sleep"),
    ):
        completed = queue.flush_sync(timeout=5.0)

    assert completed is True
    assert queue.pending_count == 0
    mock_updater.update_memory.assert_called_once_with(
        messages=["conversation"],
        thread_id="thread-1",
        agent_name="lead_agent",
        signals=frozenset(),
        user_id=None,
        trace_id=None,
        bypass_watermark=False,
        judge=False,
    )


def test_flush_sync_returns_false_when_flush_exceeds_timeout() -> None:
    """flush_sync does not block past ``timeout``; a slow flush returns False."""
    queue = _queue()
    queue._items = [ConversationContext(thread_id="thread-1", messages=["conversation"], agent_name="lead_agent")]
    release = threading.Event()

    def _slow_flush() -> None:
        # Block until the test releases us (well past the flush_sync timeout).
        release.wait(timeout=5.0)

    with patch.object(queue, "flush", side_effect=_slow_flush):
        completed = queue.flush_sync(timeout=0.1)

    assert completed is False
    # The queue was not drained because flush() never returned.
    assert queue.pending_count == 1
    # Release the daemon thread so it does not linger past the test.
    release.set()


def _run_inflight_worker(queue: MemoryUpdateQueue, release: threading.Event) -> threading.Thread:
    """Start a thread that mimics _process_queue's "pulled contexts, mid-LLM" state.

    It claims ``_processing`` / ``_processing_thread`` (so the queue looks idle
    by ``pending_count`` but a worker is in flight), blocks on ``release``,
    then clears the flags on the way out.
    """

    def _inflight() -> None:
        with queue._lock:
            queue._processing = True
            queue._processing_thread = threading.current_thread()
        release.wait(timeout=5.0)
        with queue._lock:
            queue._processing = False
            queue._processing_thread = None

    thread = threading.Thread(target=_inflight, name="fake-inflight-worker", daemon=True)
    thread.start()
    # Wait until the fake worker has claimed _processing.
    while not queue.is_processing:
        time.sleep(0.005)
    return thread


def test_flush_sync_waits_for_inflight_worker_and_returns_false_if_unfinished() -> None:
    """flush_sync must not report success while an in-flight _process_queue is
    still mid-LLM-call — the contexts it already pulled out would be lost on
    exit. It joins the in-flight worker (bounded) and returns False when the
    worker does not finish within the budget (review comment #1)."""
    queue = _queue()
    release = threading.Event()
    inflight = _run_inflight_worker(queue, release)

    try:
        completed = queue.flush_sync(timeout=0.2)
    finally:
        release.set()
        inflight.join(timeout=5.0)

    assert completed is False


def test_flush_sync_returns_true_when_inflight_worker_finishes_in_budget() -> None:
    """When the in-flight worker finishes within the budget, flush_sync joins it
    and reports success (review comment #1, positive case)."""
    queue = _queue()
    release = threading.Event()
    inflight = _run_inflight_worker(queue, release)

    # Let the in-flight worker finish well within the budget.
    release.set()

    completed = queue.flush_sync(timeout=5.0)
    inflight.join(timeout=5.0)

    assert completed is True
    assert queue.is_processing is False
    assert queue._processing_thread is None


def test_flush_sync_returns_false_when_flush_raises() -> None:
    """flush_sync reports failure (not success) when flush() raises, so the
    caller never logs a contradictory 'completed' next to the exception
    (review comment #2)."""
    queue = _queue()
    queue._items = [ConversationContext(thread_id="thread-1", messages=["conversation"], agent_name="lead_agent")]

    with patch.object(queue, "flush", side_effect=RuntimeError("boom")):
        completed = queue.flush_sync(timeout=5.0)

    assert completed is False


def test_flush_sync_skips_inter_item_delay_on_drain_path() -> None:
    """On the shutdown-drain path the per-item rate-limit sleep is skipped so
    the bounded timeout covers as many items as possible (review comment #5)."""
    mock_updater = MagicMock()
    mock_updater.update_memory.return_value = True
    queue = _queue(mock_updater)
    queue._items = [ConversationContext(thread_id=f"thread-{i}", messages=["conversation"], agent_name="lead_agent") for i in range(3)]

    with patch(_QUEUE_MODULE + ".time.sleep") as mock_sleep:
        completed = queue.flush_sync(timeout=5.0)

    assert completed is True
    assert queue.pending_count == 0
    # No inter-item rate-limit sleep on the drain path.
    mock_sleep.assert_not_called()
    assert mock_updater.update_memory.call_count == 3


def test_cancel_by_agent_drops_matching_pending_and_preserves_others() -> None:
    """#5037: deleting/clearing an agent must drop its debounce buffer only."""
    queue = _queue()
    with patch.object(queue, "_schedule_timer"):
        queue.add(thread_id="t1", messages=["keep"], agent_name="alice", user_id="u1")
        queue.add(thread_id="t2", messages=["drop"], agent_name="bob", user_id="u1")
        queue.add(thread_id="t3", messages=["other-user"], agent_name="bob", user_id="u2")

    existing_timer = MagicMock()
    queue._timer = existing_timer

    removed = queue.cancel_by_agent("bob", user_id="u1")

    assert removed == 1
    assert queue.pending_count == 2
    assert {(c.agent_name, c.user_id) for c in queue._items} == {("alice", "u1"), ("bob", "u2")}
    existing_timer.cancel.assert_not_called()


def test_cancel_by_agent_all_agents_for_user_cancels_timer_when_empty() -> None:
    queue = _queue()
    with patch.object(queue, "_schedule_timer"):
        queue.add(thread_id="t1", messages=["a"], agent_name="alice", user_id="u1")
        queue.add(thread_id="t2", messages=["b"], agent_name="bob", user_id="u1")
        queue.add(thread_id="t3", messages=["c"], agent_name="alice", user_id="u2")

    existing_timer = MagicMock()
    queue._timer = existing_timer

    removed = queue.cancel_by_agent(user_id="u1", all_agents=True)

    assert removed == 2
    assert queue.pending_count == 1
    assert queue._items[0].user_id == "u2"
    existing_timer.cancel.assert_not_called()

    removed_rest = queue.cancel_by_agent(user_id="u2", all_agents=True)
    assert removed_rest == 1
    assert queue.pending_count == 0
    existing_timer.cancel.assert_called_once_with()
    assert queue._timer is None


def test_cancel_by_agent_without_user_id_only_drops_legacy_scope() -> None:
    """user_id=None mirrors storage: legacy root only, not every user."""
    queue = _queue()
    with patch.object(queue, "_schedule_timer"):
        queue.add(thread_id="t1", messages=["legacy"], agent_name="bob", user_id=None)
        queue.add(thread_id="t2", messages=["alice"], agent_name="bob", user_id="u1")
        queue.add(thread_id="t3", messages=["other"], agent_name="alice", user_id=None)

    removed = queue.cancel_by_agent("bob", user_id=None)

    assert removed == 1
    assert {(c.agent_name, c.user_id) for c in queue._items} == {("bob", "u1"), ("alice", None)}


def test_cancel_all_agents_without_user_id_only_drops_legacy_scope() -> None:
    queue = _queue()
    with patch.object(queue, "_schedule_timer"):
        queue.add(thread_id="t1", messages=["legacy-a"], agent_name="a", user_id=None)
        queue.add(thread_id="t2", messages=["legacy-b"], agent_name="b", user_id=None)
        queue.add(thread_id="t3", messages=["named"], agent_name="a", user_id="u1")

    removed = queue.cancel_by_agent(user_id=None, all_agents=True)

    assert removed == 2
    assert queue.pending_count == 1
    assert queue._items[0].user_id == "u1"


def test_cancel_by_agent_does_not_touch_in_flight_batch() -> None:
    """Contexts already pulled out of `_items` keep running (#5037 residual)."""
    mock_updater = MagicMock()
    mock_updater.update_memory.return_value = True
    queue = _queue(mock_updater)
    with patch.object(queue, "_schedule_timer"):
        queue.add(thread_id="t1", messages=["in-flight"], agent_name="bob", user_id="u1")
        queue.add(thread_id="t2", messages=["still-pending"], agent_name="bob", user_id="u1")

    with queue._lock:
        in_flight = queue._items[:1]
        queue._items = queue._items[1:]
        queue._processing = True

    removed = queue.cancel_by_agent("bob", user_id="u1")
    assert removed == 1
    assert queue.pending_count == 0
    # Simulate the worker finishing the already-pulled context.
    mock_updater.update_memory(
        messages=in_flight[0].messages,
        thread_id=in_flight[0].thread_id,
        agent_name=in_flight[0].agent_name,
        signals=frozenset(),
        user_id=in_flight[0].user_id,
        trace_id=None,
        bypass_watermark=False,
        judge=True,
    )
    mock_updater.update_memory.assert_called_once()


def test_flush_sync_waits_for_rearmed_worker_that_races_shutdown_drain() -> None:
    """flush_sync must join a re-armed worker that claims queued work while it
    is still waiting for the previous in-flight worker to exit."""
    processed: list[str] = []
    item1_entered = threading.Event()
    item2_entered = threading.Event()
    release_item1 = threading.Event()
    release_item2 = threading.Event()

    mock_updater = MagicMock()

    def _update_memory(*, thread_id: str, **_kwargs) -> bool:
        if thread_id == "thread-1":
            item1_entered.set()
            release_item1.wait(timeout=5.0)
            processed.append("thread-1")
            return True
        if thread_id == "thread-2":
            item2_entered.set()
            release_item2.wait(timeout=5.0)
            processed.append("thread-2")
            return True
        return True

    mock_updater.update_memory.side_effect = _update_memory
    queue = _queue(mock_updater)

    orig_process = queue._process_queue
    process_calls = 0
    process_calls_lock = threading.Lock()

    def _wrapped_process_queue(*args, **kwargs) -> None:
        nonlocal process_calls
        with process_calls_lock:
            process_calls += 1
            is_first_call = process_calls == 1
        orig_process(*args, **kwargs)
        if is_first_call:
            # Keep worker-1 alive until worker-2 has claimed item2, so flush_sync's
            # join of worker-1 unblocks with _processing already True.
            item2_entered.wait(timeout=2.0)

    queue._process_queue = _wrapped_process_queue

    flush_thread: threading.Thread | None = None
    worker_1: threading.Thread | None = None
    release_timer: threading.Timer | None = None
    result: dict[str, bool] = {}

    def _run_flush() -> None:
        result["ok"] = queue.flush_sync(timeout=2.0)

    try:
        queue.add_nowait(thread_id="thread-1", messages=["turn-1"])
        assert item1_entered.wait(timeout=10)

        worker_1 = queue._processing_thread
        assert worker_1 is not None
        flush_joined_worker1 = threading.Event()
        orig_join = worker_1.join

        def _wrapped_join(timeout: float | None = None) -> None:
            flush_joined_worker1.set()
            orig_join(timeout=timeout)

        worker_1.join = _wrapped_join

        queue.add_nowait(thread_id="thread-2", messages=["pre-compaction"])

        flush_thread = threading.Thread(target=_run_flush, name="test-flush-sync", daemon=True)
        flush_thread.start()
        assert flush_joined_worker1.wait(timeout=10)

        release_item1.set()
        assert item2_entered.wait(timeout=10)
        release_timer = threading.Timer(0.1, release_item2.set)
        release_timer.daemon = True
        release_timer.start()

        flush_thread.join(timeout=5.0)
        assert not flush_thread.is_alive()
        assert result.get("ok") is True
        assert processed == ["thread-1", "thread-2"]
        assert queue.pending_count == 0
        assert queue.is_processing is False
    finally:
        if release_timer is not None:
            release_timer.cancel()
        release_item1.set()
        release_item2.set()
        if flush_thread is not None:
            flush_thread.join(timeout=5.0)
        if worker_1 is not None:
            worker_1.join(timeout=5.0)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            active = queue._processing_thread
            if active is None or active is threading.current_thread():
                break
            active.join(timeout=0.1)
        queue.clear()


def test_flush_sync_drains_items_arriving_during_shutdown_flush() -> None:
    """Items that arrive while a shutdown drain is running must not be left
    behind with a debounce timer armed."""
    processed: list[str] = []
    mock_updater = MagicMock()
    queue = _queue(mock_updater)

    def _update_memory(*, thread_id: str, **_kwargs) -> bool:
        processed.append(thread_id)
        if thread_id == "thread-1":
            queue.add(thread_id="thread-2", messages=["late-arrival"])
        return True

    mock_updater.update_memory.side_effect = _update_memory
    queue._items = [ConversationContext(thread_id="thread-1", messages=["conversation"], agent_name="lead_agent")]

    try:
        completed = queue.flush_sync(timeout=2.0)
        assert completed is True
        assert processed == ["thread-1", "thread-2"]
        assert queue.pending_count == 0
        assert queue.is_processing is False
    finally:
        queue.clear()


def test_flush_sync_enforces_timeout_without_false_positive_on_followup() -> None:
    """flush_sync must loop to drain a follow-up item but still honor the hard
    timeout instead of reporting success while that item is still in flight."""
    item1_done = threading.Event()
    item2_started = threading.Event()
    release_item2 = threading.Event()
    mock_updater = MagicMock()
    queue = _queue(mock_updater)

    def _update_memory(*, thread_id: str, **_kwargs) -> bool:
        if thread_id == "thread-1":
            queue.add(thread_id="thread-2", messages=["slow-followup"])
            item1_done.set()
            return True
        if thread_id == "thread-2":
            item2_started.set()
            release_item2.wait(timeout=5.0)
            return True
        return True

    mock_updater.update_memory.side_effect = _update_memory
    queue._items = [ConversationContext(thread_id="thread-1", messages=["conversation"], agent_name="lead_agent")]

    timeout = 5.0
    start_now = 100.0
    deadline = start_now + timeout
    spawned: list[threading.Thread] = []
    real_thread = threading.Thread

    class _HookedThread(real_thread):
        def start(self) -> None:
            # Decide before spawning: worker-1 can finish item-1 and set
            # item1_done before this frame resumes on another core.
            is_followup = self.name == "memory-shutdown-flush" and item1_done.is_set()
            super().start()
            spawned.append(self)
            if is_followup:
                # Park the follow-up drain until item-2 is actually in flight,
                # then expire the deadline so done.wait(0.0) returns immediately.
                assert item2_started.wait(timeout=5.0)
                clock.return_value = deadline + 1.0

    try:
        with (
            patch(_QUEUE_MODULE + ".time.monotonic", return_value=start_now) as clock,
            patch(_QUEUE_MODULE + ".threading.Thread", _HookedThread),
        ):
            completed = queue.flush_sync(timeout=timeout)
        assert item2_started.is_set() is True
        assert completed is False
    finally:
        release_item2.set()
        queue.flush_sync(timeout=timeout)
        for worker in spawned:
            worker.join(timeout=5.0)
        queue.clear()


def test_flush_sync_preserves_pending_timer_when_budget_expires_before_followup() -> None:
    """If the shutdown budget expires as the first flush finishes, flush_sync
    must leave the late arrival's re-armed debounce timer armed instead of
    cancelling it and returning False with no worker or timer left."""
    processed: list[str] = []
    mock_updater = MagicMock()
    queue = _queue(mock_updater)

    def _update_memory(*, thread_id: str, **_kwargs) -> bool:
        processed.append(thread_id)
        if thread_id == "thread-1":
            queue.add(thread_id="thread-2", messages=["late-arrival"])
        return True

    mock_updater.update_memory.side_effect = _update_memory
    queue._items = [ConversationContext(thread_id="thread-1", messages=["conversation"], agent_name="lead_agent")]

    timeout = 5.0
    start_now = 100.0
    deadline = start_now + timeout
    created_timer = MagicMock()
    timer_rearmed = threading.Event()
    created_timer.start.side_effect = timer_rearmed.set

    real_event = threading.Event
    clock: MagicMock | None = None

    class _DeadlineAdvancingEvent(real_event):
        def wait(self, timeout: float | None = None) -> bool:
            # Advance the clock on the main thread right after the wait
            # observes completion, so iteration 2 always sees an expired
            # deadline with no cross-thread race.
            finished = super().wait(timeout=timeout)
            if finished and timer_rearmed.is_set() and clock is not None:
                clock.return_value = deadline + 1.0
            return finished

    spawned: list[threading.Thread] = []
    real_thread = threading.Thread

    class _RecordingThread(real_thread):
        def start(self) -> None:
            super().start()
            spawned.append(self)

    try:
        with (
            patch(_QUEUE_MODULE + ".time.monotonic", return_value=start_now) as mock_clock,
            patch(_QUEUE_MODULE + ".threading.Timer", return_value=created_timer),
            patch(_QUEUE_MODULE + ".threading.Event", _DeadlineAdvancingEvent),
            patch(_QUEUE_MODULE + ".threading.Thread", _RecordingThread),
        ):
            clock = mock_clock
            completed = queue.flush_sync(timeout=timeout)

        assert completed is False
        assert processed == ["thread-1"]
        assert queue.pending_count == 1
        assert queue._timer is created_timer
        created_timer.cancel.assert_not_called()
    finally:
        for worker in spawned:
            worker.join(timeout=5.0)
        queue.clear()


def test_add_nowait_and_flush_nowait_defer_without_spawning_timer_while_processing() -> None:
    """While a worker is active, add_nowait and flush_nowait must defer to it
    instead of spawning a redundant 0-delay timer thread."""
    processed: list[str] = []
    mock_updater = MagicMock()
    queue = _queue(mock_updater)
    queue._items = [ConversationContext(thread_id="thread-1", messages=["conversation"], agent_name="lead_agent")]
    created_timer = MagicMock()
    observations: dict[str, object] = {}

    with patch(_QUEUE_MODULE + ".threading.Timer", return_value=created_timer) as timer_cls:

        def _update_memory(*, thread_id: str, **_kwargs) -> bool:
            processed.append(thread_id)
            if thread_id == "thread-1":
                observations["processing_during_thread1"] = queue._processing
                queue.add_nowait(thread_id="thread-2", messages=["pre-compaction"])
                observations["timer_calls_after_add_nowait"] = timer_cls.call_count
                observations["reprocess_after_add_nowait"] = queue._reprocess_pending

                queue._reprocess_pending = False
                queue.flush_nowait()
                observations["timer_calls_after_flush_nowait"] = timer_cls.call_count
                observations["reprocess_after_flush_nowait"] = queue._reprocess_pending
            return True

        mock_updater.update_memory.side_effect = _update_memory

        queue._process_queue()

        # _process_queue swallows updater exceptions, so assert what the
        # callback observed only after it returns.
        assert observations["processing_during_thread1"] is True
        assert observations["timer_calls_after_add_nowait"] == 0
        assert observations["reprocess_after_add_nowait"] is True
        assert observations["timer_calls_after_flush_nowait"] == 0
        assert observations["reprocess_after_flush_nowait"] is True
        assert queue._reprocess_pending is False
        timer_cls.assert_called_once_with(0.05, queue._process_queue)
        created_timer.start.assert_called_once_with()

        queue._process_queue()

    assert processed == ["thread-1", "thread-2"]
    assert queue.pending_count == 0


# ── Durable pre-compaction snapshots (#9464) ─────────────────────────────


def _pending_sidecar(root: Path, user_id: str, agent_name: str) -> Path:
    return root / "users" / user_id / "agents" / agent_name / ".metadata" / "pending-extractions.json"


def _durable_config(root: Path) -> DeerMemConfig:
    return DeerMemConfig(storage_path=str(root), retrieval_adapter="", token_counting="char")


def _snapshot_messages() -> list[HumanMessage | AIMessage]:
    return [HumanMessage(content="My favorite beverage is oolong tea.", id="h1"), AIMessage(content="Noted.", id="a1")]


class _FakeExtractionLLM:
    def __init__(self, payload: str) -> None:
        self._payload = payload
        self.calls = 0

    def invoke(self, prompt, config=None):
        del prompt, config
        self.calls += 1
        return type("Response", (), {"content": self._payload})()


def _extraction_payload(fact: str) -> str:
    return json.dumps(
        {
            "user": {},
            "history": {},
            "newFacts": [
                {
                    "content": fact,
                    "category": "preference",
                    "confidence": 0.9,
                    "scope": "user",
                    "durability": "durable",
                    "authority": "descriptive",
                }
            ],
            "factsToRemove": [],
        }
    )


def test_add_nowait_persists_snapshot_and_fresh_queue_replays_it(tmp_path: Path, monkeypatch) -> None:
    config = _durable_config(tmp_path)
    messages = _snapshot_messages()
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)

    first_updater = MagicMock(update_memory=MagicMock(return_value=True))
    queue = MemoryUpdateQueue(config, first_updater, pending_store=PendingExtractionStore(config))
    queue.add_nowait("thread-1", messages, agent_name="researcher", user_id="alice", trace_id="trace-1", signals=frozenset({"preference"}))

    sidecar = _pending_sidecar(tmp_path, "alice", "researcher")
    assert sidecar.is_file()
    # Simulate a process crash before background extraction commits: the first
    # queue never processed its item and never ran a shutdown drain.
    restarted_updater = MagicMock(update_memory=MagicMock(return_value=True))
    restarted = MemoryUpdateQueue(config, restarted_updater, pending_store=PendingExtractionStore(config))

    assert restarted.pending_count == 1
    context = restarted._items[0]
    assert context.messages == messages
    assert (context.thread_id, context.user_id, context.agent_name, context.trace_id) == ("thread-1", "alice", "researcher", "trace-1")
    assert context.signals == frozenset({"preference"})
    assert context.bypass_watermark is True
    assert context.snapshot_id is not None

    restarted._process_queue()

    restarted_updater.update_memory.assert_called_once()
    kwargs = restarted_updater.update_memory.call_args.kwargs
    assert kwargs["messages"] == messages
    assert kwargs["bypass_watermark"] is True
    assert restarted.pending_count == 0
    assert not sidecar.exists()


def test_failed_extraction_keeps_snapshot_for_next_restart(tmp_path: Path, monkeypatch) -> None:
    config = _durable_config(tmp_path)
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    failing_updater = MagicMock(update_memory=MagicMock(return_value=False))
    queue = MemoryUpdateQueue(config, failing_updater, pending_store=PendingExtractionStore(config))
    queue.add_nowait("thread-1", _snapshot_messages(), agent_name="researcher", user_id="alice")

    queue._process_queue()

    sidecar = _pending_sidecar(tmp_path, "alice", "researcher")
    assert sidecar.is_file()

    restarted_updater = MagicMock(update_memory=MagicMock(return_value=True))
    restarted = MemoryUpdateQueue(config, restarted_updater, pending_store=PendingExtractionStore(config))
    assert restarted.pending_count == 1
    restarted._process_queue()
    assert restarted_updater.update_memory.call_count == 1
    assert not sidecar.exists()


def test_cancel_by_agent_discards_persisted_snapshots_only_for_its_scope(tmp_path: Path, monkeypatch) -> None:
    config = _durable_config(tmp_path)
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    queue = MemoryUpdateQueue(config, MagicMock(), pending_store=PendingExtractionStore(config))
    queue.add_nowait("t1", _snapshot_messages(), agent_name="researcher", user_id="alice")
    queue.add_nowait("t2", _snapshot_messages(), agent_name="researcher", user_id="bob")
    queue.add_nowait("t3", _snapshot_messages(), agent_name="writer", user_id="bob")

    assert queue.cancel_by_agent("researcher", user_id="alice") == 1
    assert not _pending_sidecar(tmp_path, "alice", "researcher").exists()
    assert _pending_sidecar(tmp_path, "bob", "researcher").is_file()

    restarted = MemoryUpdateQueue(config, MagicMock(), pending_store=PendingExtractionStore(config))
    assert sorted((context.user_id, context.agent_name) for context in restarted._items) == [("bob", "researcher"), ("bob", "writer")]

    assert queue.cancel_by_agent(user_id="bob", all_agents=True) == 2
    assert not _pending_sidecar(tmp_path, "bob", "researcher").exists()
    assert not _pending_sidecar(tmp_path, "bob", "writer").exists()
    after_clear = MemoryUpdateQueue(config, MagicMock(), pending_store=PendingExtractionStore(config))
    assert after_clear.pending_count == 0


def test_clear_memory_discards_persisted_snapshot_so_restart_cannot_restore_facts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"})
    manager.add_nowait("thread-1", _snapshot_messages(), agent_name="researcher", user_id="alice")
    sidecar = _pending_sidecar(tmp_path, "alice", "researcher")
    assert sidecar.is_file()

    manager.clear_memory(agent_name="researcher", user_id="alice")

    assert not sidecar.exists()
    restarted = DeerMem(backend_config={"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"})
    assert restarted._queue.pending_count == 0


def test_pre_compaction_snapshot_is_extracted_on_startup_after_crash(tmp_path: Path, monkeypatch) -> None:
    config = {"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"}
    fact = "My favorite beverage is oolong tea."
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)

    first = DeerMem(backend_config=config)
    first._llm = _FakeExtractionLLM(_extraction_payload(fact))
    first._updater._llm = first._llm
    first.add_nowait("thread-1", _snapshot_messages(), agent_name="researcher", user_id="alice")
    # Crash: the process exits before the background extraction commits.

    restarted = DeerMem(backend_config=config)
    fake = _FakeExtractionLLM(_extraction_payload(fact))
    restarted._llm = fake
    restarted._updater._llm = fake

    assert restarted._queue.pending_count == 1
    restarted._queue._process_queue(skip_inter_item_delay=True)

    assert fake.calls == 1
    facts = restarted.get_memory(agent_name="researcher", user_id="alice")["facts"]
    assert [stored["content"] for stored in facts] == [fact]
    assert not _pending_sidecar(tmp_path, "alice", "researcher").exists()


@pytest.mark.parametrize("override", [{}, {"memory_enabled": True}])
def test_disabled_restart_leaves_pending_snapshot_unreplayed(tmp_path: Path, monkeypatch, override) -> None:
    from deerflow.agents.memory.manager import get_memory_manager, reset_memory_manager
    from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config

    backend_config = {"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"}
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    seeder = DeerMem(backend_config=backend_config)
    seeder.add_nowait("thread-1", _snapshot_messages(), agent_name="researcher", user_id="alice")
    sidecar = _pending_sidecar(tmp_path, "alice", "researcher")
    assert sidecar.is_file()

    fact = "My favorite beverage is oolong tea."
    fake = _FakeExtractionLLM(_extraction_payload(fact))
    monkeypatch.setattr("deerflow.agents.memory.manager._host_default_llm", lambda: fake)
    previous = get_memory_config()
    reset_memory_manager()
    try:
        set_memory_config(MemoryConfig(enabled=False, manager_class="deermem", backend_config={**backend_config, **override}))
        disabled = get_memory_manager()
        disabled._queue._process_queue(skip_inter_item_delay=True)

        assert disabled._queue.pending_count == 0
        assert fake.calls == 0
        assert sidecar.is_file()
        assert disabled.get_memory(agent_name="researcher", user_id="alice")["facts"] == []

        reset_memory_manager()
        set_memory_config(MemoryConfig(enabled=True, manager_class="deermem", backend_config=backend_config))
        enabled = get_memory_manager()
        assert enabled._queue.pending_count == 1
        enabled._queue._process_queue(skip_inter_item_delay=True)

        assert fake.calls == 1
        facts = enabled.get_memory(agent_name="researcher", user_id="alice")["facts"]
        assert [stored["content"] for stored in facts] == [fact]
        assert not sidecar.exists()
    finally:
        set_memory_config(previous)
        reset_memory_manager()


def test_restored_snapshot_cleared_during_earlier_extraction_is_skipped(tmp_path: Path, monkeypatch) -> None:
    config = _durable_config(tmp_path)
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    seeder = MemoryUpdateQueue(config, MagicMock(), pending_store=PendingExtractionStore(config))
    seeder.add_nowait("thread-a", _snapshot_messages(), agent_name="researcher", user_id="alice")
    seeder.add_nowait("thread-b", _snapshot_messages(), agent_name="researcher", user_id="bob")

    seen: list[str] = []
    updater = MagicMock()

    def _update(messages, **kwargs):
        del messages
        if kwargs["user_id"] == "alice":
            seen.append("alice")
            restarted.cancel_by_agent("researcher", user_id="bob")
        else:
            seen.append(str(kwargs["user_id"]))
        return True

    updater.update_memory.side_effect = _update
    restarted = MemoryUpdateQueue(config, updater, pending_store=PendingExtractionStore(config))
    assert [context.user_id for context in restarted._items] == ["alice", "bob"]

    restarted._process_queue(skip_inter_item_delay=True)

    assert seen == ["alice"]
    assert updater.update_memory.call_count == 1
    assert not _pending_sidecar(tmp_path, "alice", "researcher").exists()
    assert not _pending_sidecar(tmp_path, "bob", "researcher").exists()
    after_restart = MemoryUpdateQueue(config, MagicMock(), pending_store=PendingExtractionStore(config))
    assert after_restart.pending_count == 0


def test_cancel_does_not_wait_on_unrelated_user_scope_lock(tmp_path: Path, monkeypatch) -> None:
    from deerflow.agents.memory.backends.deermem.deermem.core.storage import _process_file_lock

    config = DeerMemConfig(storage_path=str(tmp_path), retrieval_adapter="", token_counting="char", file_lock_timeout_seconds=1)
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    queue = MemoryUpdateQueue(config, MagicMock(), pending_store=PendingExtractionStore(config))
    queue.add_nowait("thread-alice", _snapshot_messages(), agent_name="researcher", user_id="alice")
    queue.add_nowait("thread-bob", _snapshot_messages(), agent_name="researcher", user_id="bob")

    alice_lock = tmp_path / "users" / "alice" / ".memory.lock"
    acquired = threading.Event()
    release = threading.Event()

    def _hold() -> None:
        with _process_file_lock(alice_lock, 2):
            acquired.set()
            release.wait(5)

    holder = threading.Thread(target=_hold, daemon=True)
    holder.start()
    assert acquired.wait(2)
    try:
        assert queue.cancel_by_agent("researcher", user_id="bob") == 1
        assert not _pending_sidecar(tmp_path, "bob", "researcher").exists()
        assert _pending_sidecar(tmp_path, "alice", "researcher").is_file()

        restarted = MemoryUpdateQueue(config, MagicMock(), pending_store=PendingExtractionStore(config))
        assert [context.user_id for context in restarted._items] == ["alice"]
    finally:
        release.set()
        holder.join(timeout=2)


class _BlockingExtractionLLM(_FakeExtractionLLM):
    def __init__(self, payload: str) -> None:
        super().__init__(payload)
        self.started = threading.Event()
        self.release = threading.Event()

    def invoke(self, prompt, config=None):
        self.started.set()
        if not self.release.wait(10):
            raise TimeoutError("test extraction model was not released")
        return super().invoke(prompt, config=config)


def test_clear_while_replayed_extraction_is_in_flight_does_not_write_fact(tmp_path: Path, monkeypatch) -> None:
    backend_config = {"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"}
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    seeded = DeerMem(backend_config=backend_config)
    seeded.add_nowait("thread-1", _snapshot_messages(), agent_name="researcher", user_id="alice")
    sidecar = _pending_sidecar(tmp_path, "alice", "researcher")
    assert sidecar.is_file()

    fact = "My favorite beverage is oolong tea."
    restarted = DeerMem(backend_config=backend_config)
    fake = _BlockingExtractionLLM(_extraction_payload(fact))
    restarted._llm = fake
    restarted._updater._llm = fake
    assert restarted._queue.pending_count == 1

    worker = threading.Thread(
        target=restarted._queue._process_queue,
        kwargs={"skip_inter_item_delay": True},
        daemon=True,
    )
    worker.start()
    try:
        assert fake.started.wait(10)
        restarted.clear_memory(agent_name="researcher", user_id="alice")
        assert not sidecar.exists()
    finally:
        fake.release.set()
        worker.join(timeout=10)
    assert not worker.is_alive()

    assert fake.calls == 1
    assert restarted.get_memory(agent_name="researcher", user_id="alice")["facts"] == []
    fresh = DeerMem(backend_config=backend_config)
    assert fresh.get_memory(agent_name="researcher", user_id="alice")["facts"] == []
    assert not sidecar.exists()


def test_cancel_named_agent_while_disabled_discards_only_that_snapshot(tmp_path: Path, monkeypatch) -> None:
    from deerflow.agents.memory.manager import get_memory_manager, reset_memory_manager
    from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config

    backend_config = {"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"}
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    seeded = DeerMem(backend_config=backend_config)
    seeded.add_nowait("thread-r", _snapshot_messages(), agent_name="researcher", user_id="alice")
    seeded.add_nowait("thread-w", _snapshot_messages(), agent_name="writer", user_id="alice")
    researcher_sidecar = _pending_sidecar(tmp_path, "alice", "researcher")
    writer_sidecar = _pending_sidecar(tmp_path, "alice", "writer")
    assert researcher_sidecar.is_file()
    assert writer_sidecar.is_file()

    fact = "My favorite beverage is oolong tea."
    fake = _FakeExtractionLLM(_extraction_payload(fact))
    monkeypatch.setattr("deerflow.agents.memory.manager._host_default_llm", lambda: fake)
    previous = get_memory_config()
    reset_memory_manager()
    try:
        set_memory_config(MemoryConfig(enabled=False, manager_class="deermem", backend_config=backend_config))
        disabled = get_memory_manager()
        assert disabled._queue.pending_count == 0
        assert disabled.cancel_by_agent("Researcher", user_id="alice") == 0
        assert not researcher_sidecar.exists()
        assert writer_sidecar.is_file()
        assert fake.calls == 0

        # New snapshots are not persisted while memory is disabled.
        disabled._queue.add_nowait("thread-new", _snapshot_messages(), agent_name="new-agent", user_id="alice")
        assert not _pending_sidecar(tmp_path, "alice", "new-agent").exists()
        disabled.cancel_by_agent("new-agent", user_id="alice")
        assert disabled._queue.pending_count == 0

        reset_memory_manager()
        set_memory_config(MemoryConfig(enabled=True, manager_class="deermem", backend_config=backend_config))
        enabled = get_memory_manager()
        assert [(context.user_id, context.agent_name) for context in enabled._queue._items] == [("alice", "writer")]
        enabled._queue._process_queue(skip_inter_item_delay=True)
        assert fake.calls == 1
        assert enabled.get_memory(agent_name="writer", user_id="alice")["facts"][0]["content"] == fact
        assert enabled.get_memory(agent_name="researcher", user_id="alice")["facts"] == []
        assert not writer_sidecar.exists()
    finally:
        set_memory_config(previous)
        reset_memory_manager()


def test_restart_after_commit_before_ack_replays_identical_fact_once(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    config = {"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"}
    scope = {"agent_name": "researcher", "user_id": "alice"}
    fact = "My favorite beverage is oolong tea."
    fake = _FakeExtractionLLM(_extraction_payload(fact))
    first = DeerMem(backend_config=config)
    first._updater._llm = fake
    first.add_nowait("thread-1", _snapshot_messages(), **scope)
    monkeypatch.setattr(first._queue, "_acknowledge_persisted", lambda context: None)
    first._queue._process_queue(skip_inter_item_delay=True)
    assert [item["content"] for item in first.get_memory(**scope)["facts"]] == [fact]

    restarted = DeerMem(backend_config=config)
    restarted._updater._llm = fake
    restarted._queue._process_queue(skip_inter_item_delay=True)
    assert fake.calls == 2
    assert [item["content"] for item in restarted.get_memory(**scope)["facts"]] == [fact]
    assert not _pending_sidecar(tmp_path, "alice", "researcher").exists()


def test_retrieval_callback_can_enqueue_during_snapshot_commit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"})
    manager._updater._llm = _FakeExtractionLLM(_extraction_payload("My favorite beverage is oolong tea."))
    scope = {"agent_name": "researcher", "user_id": "alice"}
    manager.add_nowait("first", _snapshot_messages(), **scope)

    def enqueue_from_index(*args, **kwargs):
        manager.add_nowait("second", _snapshot_messages(), **scope)

    adapter = MagicMock()
    adapter.upsert.side_effect = enqueue_from_index
    monkeypatch.setattr(manager._storage, "_retrieval", adapter)
    worker = threading.Thread(target=manager._queue._process_queue, kwargs={"skip_inter_item_delay": True}, daemon=True)
    worker.start()
    worker.join(5)
    adapter.upsert.assert_called_once()
    assert not worker.is_alive(), "retrieval callback blocked re-entering the pending store"
    assert manager._queue.pending_count == 1
    assert [item.thread_id for item in manager._queue._pending_store.load_all()] == ["second"]


@pytest.mark.parametrize("handoff", ["write_error", "serialization_error"])
def test_clear_while_fallback_extraction_is_in_flight_does_not_write_fact(tmp_path: Path, monkeypatch, handoff) -> None:
    backend_config = {"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"}
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    manager = DeerMem(backend_config=backend_config)
    messages = _snapshot_messages()
    if handoff == "write_error":
        monkeypatch.setattr(manager._queue._pending_store, "_write_entries", MagicMock(side_effect=OSError("disk full")))
    else:
        messages[0].additional_kwargs["opaque"] = object()
    manager.add_nowait("thread-1", messages, agent_name="researcher", user_id="alice")
    sidecar = _pending_sidecar(tmp_path, "alice", "researcher")
    assert not sidecar.exists()
    assert manager._queue.pending_count == 1

    fact = "My favorite beverage is oolong tea."
    fake = _BlockingExtractionLLM(_extraction_payload(fact))
    manager._llm = fake
    manager._updater._llm = fake
    worker = threading.Thread(
        target=manager._queue._process_queue,
        kwargs={"skip_inter_item_delay": True},
        daemon=True,
    )
    worker.start()
    try:
        assert fake.started.wait(10)
        manager.clear_memory(agent_name="researcher", user_id="alice")
    finally:
        fake.release.set()
        worker.join(timeout=10)
    assert not worker.is_alive()

    assert fake.calls == 1
    assert manager.get_memory(agent_name="researcher", user_id="alice")["facts"] == []
    fresh = DeerMem(backend_config=backend_config)
    assert fresh.get_memory(agent_name="researcher", user_id="alice")["facts"] == []
    assert not sidecar.exists()


def test_cross_instance_clear_cancels_in_flight_fallback_commit(tmp_path: Path, monkeypatch) -> None:
    backend_config = {"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"}
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    manager_a = DeerMem(backend_config=backend_config)
    monkeypatch.setattr(manager_a._queue._pending_store, "persist", lambda **kwargs: None)
    manager_a.add_nowait("thread-1", _snapshot_messages(), agent_name="researcher", user_id="alice")
    assert manager_a._queue.pending_count == 1

    fact = "My favorite beverage is oolong tea."
    fake = _BlockingExtractionLLM(_extraction_payload(fact))
    manager_a._llm = fake
    manager_a._updater._llm = fake
    worker = threading.Thread(
        target=manager_a._queue._process_queue,
        kwargs={"skip_inter_item_delay": True},
        daemon=True,
    )
    worker.start()
    try:
        assert fake.started.wait(10)
        manager_b = DeerMem(backend_config=backend_config)
        manager_b.clear_memory(agent_name="researcher", user_id="alice")
    finally:
        fake.release.set()
        worker.join(timeout=10)
    assert not worker.is_alive()

    assert fake.calls == 1
    assert manager_a.get_memory(agent_name="researcher", user_id="alice")["facts"] == []
    fresh = DeerMem(backend_config=backend_config)
    assert fresh.get_memory(agent_name="researcher", user_id="alice")["facts"] == []


@pytest.mark.parametrize("write_succeeds", [True, False])
def test_cancel_during_snapshot_handoff(tmp_path: Path, monkeypatch, write_succeeds) -> None:
    config = _durable_config(tmp_path)
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    store = PendingExtractionStore(config)
    queue = MemoryUpdateQueue(config, MagicMock(), pending_store=store)
    persist = store.persist

    def cancel_before_write(**kwargs):
        queue.cancel_by_agent("researcher", user_id="alice")
        return persist(**kwargs) if write_succeeds else None

    monkeypatch.setattr(store, "persist", cancel_before_write)
    queue.add_nowait("first", _snapshot_messages(), agent_name="researcher", user_id="alice")
    assert queue.pending_count == 0
    assert store.load_all() == []
    fresh = MemoryUpdateQueue(config, MagicMock(), pending_store=PendingExtractionStore(config))
    assert fresh.pending_count == 0


def test_persist_tracks_snapshot_when_replace_succeeds_but_sync_fails(tmp_path: Path, monkeypatch) -> None:
    import deerflow.agents.memory.backends.deermem.deermem.core.pending_extractions as pending_module

    config = _durable_config(tmp_path)
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    real_atomic_write = pending_module._atomic_write

    def fail_after_replace(path: Path, raw: bytes) -> None:
        if path.name == "pending-extractions.json":
            path.write_bytes(raw)
            raise OSError("directory fsync failed")
        real_atomic_write(path, raw)

    monkeypatch.setattr(pending_module, "_atomic_write", fail_after_replace)
    store = PendingExtractionStore(config)
    queue = MemoryUpdateQueue(config, MagicMock(), pending_store=store)
    queue.add_nowait("first", _snapshot_messages(), agent_name="researcher", user_id="alice")
    sidecar = _pending_sidecar(tmp_path, "alice", "researcher")
    assert sidecar.is_file()
    assert queue.pending_count == 1
    context = queue._items[0]
    assert context.snapshot_id is not None
    assert context.handoff_epoch is not None
    restarted = MemoryUpdateQueue(config, MagicMock(), pending_store=PendingExtractionStore(config))
    assert restarted.pending_count == 1


@pytest.mark.parametrize("damaged", [b'{"entries":[', b"[]", b'{"entries":[{}]}', b"\xff"])
def test_append_preserves_damaged_sidecar(tmp_path: Path, monkeypatch, damaged) -> None:
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    config = _durable_config(tmp_path)
    store = PendingExtractionStore(config)
    queue = MemoryUpdateQueue(config, MagicMock(), pending_store=store)
    sidecar = _pending_sidecar(tmp_path, "alice", "researcher")
    sidecar.parent.mkdir(parents=True)
    sidecar.write_bytes(damaged)
    queue.add_nowait("next", _snapshot_messages(), agent_name="researcher", user_id="alice")
    assert [item.thread_id for item in store.load_all()] == ["next"]
    assert [path.read_bytes() for path in sidecar.parent.glob("pending-extractions.json.*.corrupt")] == [damaged]
    manager = DeerMem(backend_config={"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"})
    manager.clear_memory(agent_name="researcher", user_id="alice")
    assert not list(sidecar.parent.glob("pending-extractions.json.*.corrupt"))


def test_repeated_failed_write_reuses_damaged_backup(tmp_path: Path, monkeypatch) -> None:
    import deerflow.agents.memory.backends.deermem.deermem.core.pending_extractions as pending_module

    config = _durable_config(tmp_path)
    store = PendingExtractionStore(config)
    sidecar = _pending_sidecar(tmp_path, "alice", "researcher")
    sidecar.parent.mkdir(parents=True)
    damaged = b'{"entries":['
    sidecar.write_bytes(damaged)
    real_atomic_write = pending_module._atomic_write

    def fail_sidecar_replace(path: Path, raw: bytes) -> None:
        if path.name == "pending-extractions.json":
            raise OSError("disk full")
        real_atomic_write(path, raw)

    monkeypatch.setattr(pending_module, "_atomic_write", fail_sidecar_replace)
    for _ in range(3):
        assert store.persist(thread_id="t", messages=_snapshot_messages(), agent_name="researcher", user_id="alice", trace_id=None, signals=frozenset()) is None
    backups = list(sidecar.parent.glob("pending-extractions.json.*.corrupt"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == damaged
    assert sidecar.read_bytes() == damaged


def test_acknowledge_preserves_malformed_entries_before_rewrite(tmp_path: Path) -> None:
    config = _durable_config(tmp_path)
    store = PendingExtractionStore(config)
    sidecar = _pending_sidecar(tmp_path, "alice", "researcher")
    sidecar.parent.mkdir(parents=True)
    damaged = json.dumps({"version": 1, "entries": [{"id": "snap-1"}, {"oops": True}]}).encode()
    sidecar.write_bytes(damaged)

    assert store.acknowledge("snap-1", agent_name="researcher", user_id="alice") is True
    backups = list(sidecar.parent.glob("pending-extractions.json.*.corrupt"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == damaged
    assert not sidecar.exists()


def test_handoff_without_cancellation_epoch_blocks_commit(tmp_path: Path, monkeypatch) -> None:
    import deerflow.agents.memory.backends.deermem.deermem.core.pending_extractions as pending_module

    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"})

    def fail_atomic_write(path: Path, raw: bytes) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr(pending_module, "_atomic_write", fail_atomic_write)
    manager.add_nowait("thread-1", _snapshot_messages(), agent_name="researcher", user_id="alice")
    assert manager._queue.pending_count == 1
    context = manager._queue._items[0]
    assert context.snapshot_id is None
    assert context.handoff_epoch is None
    guard = manager._queue._commit_guard(context)
    assert guard is not None
    assert guard() is False


def test_startup_restore_isolates_unreadable_scope(tmp_path: Path, monkeypatch) -> None:
    config = _durable_config(tmp_path)
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    seeded = MemoryUpdateQueue(config, MagicMock(), pending_store=PendingExtractionStore(config))
    seeded.add_nowait("thread-a", _snapshot_messages(), agent_name="researcher", user_id="alice")
    seeded.add_nowait("thread-b", _snapshot_messages(), agent_name="researcher", user_id="bob")
    original_read_entries = PendingExtractionStore._read_entries

    def read_entries(cls, path: Path, *, preserve_damage: bool = False):
        if "alice" in path.parts:
            raise PermissionError("unreadable scope")
        return original_read_entries(path, preserve_damage=preserve_damage)

    monkeypatch.setattr(PendingExtractionStore, "_read_entries", classmethod(read_entries))
    restored = MemoryUpdateQueue(config, MagicMock(), pending_store=PendingExtractionStore(config))
    assert [context.user_id for context in restored._items] == ["bob"]
    assert _pending_sidecar(tmp_path, "alice", "researcher").is_file()


def test_hot_enable_refreshes_gate_and_resumes_pending_replay(tmp_path: Path, monkeypatch) -> None:
    from deerflow.agents.memory.manager import get_memory_manager, reset_memory_manager
    from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config

    backend_config = {"storage_path": str(tmp_path), "retrieval_adapter": "", "token_counting": "char"}
    monkeypatch.setattr(MemoryUpdateQueue, "_schedule_timer", lambda self, delay: None)
    seeder = DeerMem(backend_config=backend_config)
    seeder.add_nowait("thread-1", _snapshot_messages(), agent_name="researcher", user_id="alice")
    assert _pending_sidecar(tmp_path, "alice", "researcher").is_file()

    previous = get_memory_config()
    reset_memory_manager()
    try:
        set_memory_config(MemoryConfig(enabled=False, manager_class="deermem", backend_config=backend_config))
        manager = get_memory_manager()
        assert manager._queue.pending_count == 0

        set_memory_config(MemoryConfig(enabled=True, manager_class="deermem", backend_config=backend_config))
        refreshed = get_memory_manager()
        assert refreshed is manager
        assert refreshed._config.memory_enabled is True
        assert refreshed._queue.pending_count == 1

        refreshed.add_nowait("thread-2", _snapshot_messages(), agent_name="writer", user_id="alice")
        assert _pending_sidecar(tmp_path, "alice", "writer").is_file()
    finally:
        set_memory_config(previous)
        reset_memory_manager()
