"""Task tool for delegating work to subagents."""

import asyncio
import concurrent.futures
import logging
import os
import threading
import time
import uuid
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from types import FunctionType
from typing import TYPE_CHECKING, Annotated, Any, Literal
from weakref import WeakKeyDictionary

from langchain.tools import InjectedToolCallId, tool
from langchain_core.callbacks import BaseCallbackManager
from langchain_core.messages import ToolMessage
from langgraph.config import get_stream_writer
from langgraph.types import Command
from pydantic import Field

from deerflow.agents.interaction_policy import resolve_run_interaction_policy
from deerflow.agents.middlewares.receipt_verification import verify_receipt_citations
from deerflow.authz.principal import normalize_authz_attributes
from deerflow.community.ragflow.sources import cited_source_artifact
from deerflow.config import get_app_config
from deerflow.config.app_config import AppConfig, peek_loaded_app_config
from deerflow.extensions import resolve_run_extensions
from deerflow.knowledge_scope import KNOWLEDGE_SCOPE_RUNTIME_KEY, execution_scope
from deerflow.mcp_scope import (
    THREAD_INCARNATION_CONTEXT_KEY,
    THREAD_INCARNATION_METADATA_GUARD_KEY,
    runtime_thread_incarnation,
)
from deerflow.models.selection import authorize_selected_model
from deerflow.runtime.user_context import DEFAULT_USER_ID, bind_embedded_user, get_authenticated_user_id, get_current_user, resolve_runtime_owner
from deerflow.sandbox.security import LOCAL_BASH_SUBAGENT_DISABLED_MESSAGE, is_host_bash_allowed
from deerflow.sandbox.skill_view import SharedThreadSkillViewSnapshot, resolve_shared_thread_skill_view_snapshot
from deerflow.subagents import SubagentExecutor, get_available_subagent_names, get_subagent_config
from deerflow.subagents.acceptance_checks import check_acceptance_criteria_async, render_acceptance_section
from deerflow.subagents.capacity import SubagentExecutionCapacity, configured_subagent_queue_timeout_seconds
from deerflow.subagents.config import SubagentConfig, resolve_subagent_model_name, resolve_subagent_skills
from deerflow.subagents.context_snapshot import ParentContextSnapshot
from deerflow.subagents.executor import (
    SubagentStatus,
    cleanup_background_task,
    force_cleanup_background_task,
    get_background_task_result,
    request_cancel_background_task,
    run_on_isolated_subagent_loop,
)
from deerflow.subagents.registry import get_task_mcp_plugins
from deerflow.subagents.report_contract import MAX_ACCEPTANCE_CRITERIA, MAX_CRITERION_CHARS
from deerflow.subagents.status_contract import (
    SubagentStatusValue,
    SubagentStopReasonValue,
    format_subagent_result_message,
    make_subagent_additional_kwargs,
)
from deerflow.tools.sync import make_sync_tool_wrapper
from deerflow.tools.types import Runtime
from deerflow.trace_context import DEERFLOW_TRACE_METADATA_KEY, resolve_trace_id
from deerflow.utils.assembly_io import run_assembly
from deerflow.utils.custom_events import aemit_custom_event
from deerflow.utils.file_io import await_drained, run_file_io
from deerflow.utils.messages import find_tool_dispatch_message_id

if TYPE_CHECKING:
    from deerflow.skills.projection import ThreadSkillViewPin

logger = logging.getLogger(__name__)

# Poll cadence for terminal-state waits in both the interrupted unwind and the
# deferred registry cleaner.
_SUBAGENT_POLL_INTERVAL_SECONDS = 5.0

# How long the generic-error unwind waits for a terminal result before
# re-raising. This is deliberately a short grace period, not the full
# ``max_poll_count`` budget: a subagent blocked inside a long model/tool call
# may not observe cooperative cancellation for the whole execution timeout
# (~31 minutes by default), and an unrelated poller failure must not stall
# the parent run that long. The remaining lifecycle is handed to the deferred
# cleaner on the persistent subagent loop.
_UNEXPECTED_EXIT_GRACE_SECONDS = 5.0

# A hard timeout returns to the lead immediately while cleanup stays owned on
# the isolated loop. Retain its terminal result for this bounded usage-tail
# window so callbacks emitted during cleanup are not lost.
_TERMINAL_USAGE_TAIL_POLLS = 12

# Completion margin for the main wait. The executor's execution timeout starts
# at admission, so the main wait covers queue wait plus execution time; the
# cancellation/deferred-cleanup unwinds run after admission and stay bounded by
# execution time alone.
_POLL_COMPLETION_MARGIN_SECONDS = 60

# Sentinel returned by ``_peek_subagent_result`` when the registry entry exists
# but cannot be read (persistent status-lookup / status-object failure).
_STATUS_UNREADABLE = object()

_explicit_execution_capacity: ContextVar[SubagentExecutionCapacity | None] = ContextVar(
    "deerflow_explicit_subagent_execution_capacity",
    default=None,
)


def _preflight_delegation_checks(
    *,
    subagent_type: str,
    context_mode: str,
    runtime_app_config: Any | None,
    allowed_subagents: Any | None,
) -> tuple[SubagentConfig, None] | tuple[None, str]:
    """Read-only preflight (validate-then-mutate).

    Runs every precondition check in one pass before any side-effecting
    delegation work (tool assembly, SubagentExecutor creation, background task
    registration) is triggered.

    This helper has zero side effects of its own:
    - Does not create a SubagentExecutor
    - Does not register background tasks
    - Does not assemble MCP/business tools
    - Does not snapshot the parent context
    - Does not preempt or cancel any source task

    Returns (config, None) when every check passes; returns (None, error_str)
    when rejected, and the caller should return the failure directly. The
    helper's internal state is unchanged, so callers can retry safely.
    Note: before this helper runs, the caller has already registered a child
    gateway entry on RunInputControl; that entry can be reused for benign
    retries and is not a side effect of this helper itself.

    If the recovery feature lands later, add read-only source-task
    recoverability checks here (type compatibility, extractable history,
    non-empty), and have the caller run supersede_and_claim_resumable_task only
    after all checks pass, so a rejected recovery request does not consume the
    source task (see issue #7633).
    """
    if context_mode not in {"isolated", "snapshot"}:
        return None, f"Unknown context_mode '{context_mode}'. Use isolated or snapshot."

    if subagent_type == "bash" and not is_host_bash_allowed(runtime_app_config):
        return None, LOCAL_BASH_SUBAGENT_DISABLED_MESSAGE

    # Catalog discovery only after the cheapest guards pass: an invalid
    # context_mode must not reach the managed-subagent store lookup.
    available_subagent_names = get_available_subagent_names(app_config=runtime_app_config, allowed_subagents=allowed_subagents)
    config = get_subagent_config(subagent_type, app_config=runtime_app_config)
    if config is None or subagent_type not in available_subagent_names:
        if available_subagent_names:
            available = ", ".join(available_subagent_names)
        elif allowed_subagents is not None:
            available = "none permitted by caller policy"
        else:
            available = "none"
        return None, f"Unknown subagent type '{subagent_type}'. Available: {available}"

    return config, None


def _record_middleware_on_parent_loop(journal: Any, kwargs: dict[str, Any]) -> None:
    """Run one subagent middleware-journal append on the journal owner's loop."""
    try:
        journal.record_middleware(**kwargs)
    except Exception:
        logger.warning("Failed to record subagent middleware event", exc_info=True)


class _ParentLoopMiddlewareRecorderProxy:
    """Forward narrowly scoped subagent middleware events to the parent loop.

    ``RunJournal`` owns parent-loop tasks and may wrap an event store backed by
    a loop-bound SQL pool. Subagents execute on a persistent isolated loop, so
    the journal object itself must never be called there.
    """

    def __init__(self, journal: Any, loop: asyncio.AbstractEventLoop) -> None:
        journal_owner_loop = getattr(journal, "_owner_loop", None)
        if isinstance(journal_owner_loop, asyncio.AbstractEventLoop) and journal_owner_loop is not loop:
            raise ValueError("subagent middleware recorder loop must match the RunJournal owner loop")
        self._journal = journal
        self._loop = loop
        self._state_lock = threading.Lock()
        self._closed = False
        self._claimed_tool_promotions: set[str] = set()

    def claim_tool_promotions(self, tool_names: list[str]) -> list[str]:
        """Atomically deduplicate promotions within this one child execution."""
        candidates = sorted(set(tool_names))
        with self._state_lock:
            if self._closed:
                return []
            claimed = [name for name in candidates if name not in self._claimed_tool_promotions]
            self._claimed_tool_promotions.update(claimed)
        return claimed

    def record_middleware(self, **kwargs: Any) -> None:
        with self._state_lock:
            if self._closed or self._loop.is_closed():
                logger.debug("Dropping subagent middleware event after parent loop shutdown")
                return
            try:
                self._loop.call_soon_threadsafe(
                    _record_middleware_on_parent_loop,
                    self._journal,
                    dict(kwargs),
                )
            except RuntimeError:
                # The loop may close between is_closed() and scheduling.
                logger.debug("Dropping subagent middleware event after parent loop shutdown")

    @property
    def is_closed(self) -> bool:
        """Whether the task-tool boundary has fenced new child events."""
        with self._state_lock:
            return self._closed

    async def aclose(self) -> None:
        """Fence late child events and drain every append accepted before it."""
        if asyncio.get_running_loop() is not self._loop:
            logger.warning("Cannot drain subagent middleware recorder from a non-owner loop")
            return
        with self._state_lock:
            self._closed = True
        if self._loop.is_closed():
            return
        # record_middleware holds _state_lock through call_soon_threadsafe, so
        # all accepted callbacks are already ahead of this continuation.
        await asyncio.sleep(0)


def _is_subagent_terminal(result: Any) -> bool:
    """Return whether a background subagent result is safe to clean up."""
    status = result.status
    terminal = getattr(status, "is_terminal", None)
    if isinstance(terminal, bool):
        return terminal
    return (
        getattr(status, "value", status)
        in {
            "completed",
            "failed",
            "cancelled",
            "timed_out",
        }
        or getattr(result, "completed_at", None) is not None
    )


def _peek_subagent_result(execution_id: str, *, trace_id: str) -> Any:
    """Read a registry entry without letting a broken status object raise.

    The generic-error unwind exists to handle poller failures caused by
    persistent status-lookup/status-object errors; finalization re-reading
    through the same failing accessor must not abort the unwind. Returns the
    entry when readable, ``None`` when it is gone (nothing left to clean),
    and ``_STATUS_UNREADABLE`` when it exists but cannot be read.
    """
    try:
        result = get_background_task_result(execution_id)
    except Exception:
        logger.warning(
            f"[trace={trace_id}] Background status lookup failed for execution {execution_id}",
            exc_info=True,
        )
        return _STATUS_UNREADABLE
    if result is None:
        return None
    try:
        _is_subagent_terminal(result)
    except Exception:
        logger.warning(
            f"[trace={trace_id}] Background status object unreadable for execution {execution_id}",
            exc_info=True,
        )
        return _STATUS_UNREADABLE
    return result


async def _await_subagent_terminal(execution_id: str, max_polls: int, *, trace_id: str = "", grace_seconds: float | None = None) -> Any:
    """Poll until the background subagent reaches a terminal status.

    Without ``grace_seconds`` the wait is bounded by ``max_polls`` polls (the
    cancellation unwind's contract). With it, the wait is additionally bounded
    by wall-clock time — the generic-error unwind must re-raise promptly
    instead of stalling the parent run for the full execution timeout. Never
    raises through a broken status accessor; propagates ``_STATUS_UNREADABLE``
    to the caller instead.
    """
    polls = 0
    deadline = None if grace_seconds is None else time.monotonic() + grace_seconds
    while True:
        result = _peek_subagent_result(execution_id, trace_id=trace_id)
        if result is None or result is _STATUS_UNREADABLE:
            return result
        if _is_subagent_terminal(result):
            return result
        if polls >= max_polls - 1:
            return None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(_SUBAGENT_POLL_INTERVAL_SECONDS, remaining))
        else:
            await asyncio.sleep(_SUBAGENT_POLL_INTERVAL_SECONDS)
        polls += 1


def _task_view_pin_ttl_seconds(config: SubagentConfig, capacity: SubagentExecutionCapacity | None) -> float:
    """Cover queue wait plus execution, like the poller's own budget."""
    queue_timeout_seconds = getattr(capacity, "queue_timeout_seconds", None)
    if queue_timeout_seconds is None:
        queue_timeout_seconds = configured_subagent_queue_timeout_seconds()
    return float(queue_timeout_seconds + config.timeout_seconds + _POLL_COMPLETION_MARGIN_SECONDS * 2)


async def _pin_resumed_shared_skill_view(
    snapshot: SharedThreadSkillViewSnapshot,
    *,
    config: SubagentConfig,
    thread_id: str,
    user_id: str,
    app_config: "AppConfig | None",
    tool_call_id: str,
    capacity: SubagentExecutionCapacity | None,
) -> "ThreadSkillViewPin | None":
    """Verify and pin a checkpointed view before a resumed task reuses it.

    The pin both checks the revision against the current projection and the
    provider's copy, and keeps that view from being rebuilt while the
    subagent runs. Any failure keeps the task on its own isolated view.
    """
    from deerflow.subagents.batch_service import pin_parent_sandbox_skill_view

    revision = snapshot.revision
    if revision is None:
        return None
    pin: ThreadSkillViewPin | None = None

    async def reserve() -> None:
        nonlocal pin
        pin_app_config = app_config if app_config is not None else await run_assembly(get_app_config)
        pin = await run_assembly(
            pin_parent_sandbox_skill_view,
            {"skills": list(snapshot.skills), "revision": revision.to_json()},
            item_skills=config.skills,
            thread_id=thread_id,
            user_id=user_id,
            app_config=pin_app_config,
            owner=f"task:{tool_call_id}:{uuid.uuid4().hex}",
            holder=f"task {tool_call_id}",
            ttl_seconds=_task_view_pin_ttl_seconds(config, capacity),
        )

    try:
        await await_drained(reserve())
    except asyncio.CancelledError:
        # The offloaded write can create a pin after the caller is cancelled.
        await _release_task_view_pin(pin)
        raise
    except Exception:
        logger.warning("Could not verify the checkpointed skill view of thread %s; the task keeps its own view", thread_id, exc_info=True)
        return None
    return pin


async def _release_task_view_pin(pin: "ThreadSkillViewPin | None", *, execution_id: str | None = None, result: object | None = None) -> None:
    if pin is None:
        return
    if execution_id is not None:
        if result is None or result is _STATUS_UNREADABLE:
            logger.warning("Could not confirm teardown of execution %s; its skill view pin will expire", execution_id)
            return
        execution_done = getattr(result, "execution_done_event", None)
        if isinstance(execution_done, threading.Event) and not execution_done.is_set():
            from deerflow.subagents.batch_service import defer_parent_skill_view_pin_release

            defer_parent_skill_view_pin_release(execution_id, result, pin, poll_seconds=_SUBAGENT_POLL_INTERVAL_SECONDS, max_wait_seconds=pin.ttl_seconds)
            return
    try:
        await await_drained(run_file_io(pin.release))
    except Exception:
        logger.warning("Could not release a task skill view pin; it expires on its own", exc_info=True)


def _main_wait_poll_budget(timeout_seconds: int, queue_timeout_seconds: int | None = None) -> int:
    """Polls the tool waits for a queued execution and its execution.

    A subagent can wait in the capacity queue before its execution clock
    starts; ``queue_timeout_seconds`` bounds that stage separately. Waiting only
    ``timeout_seconds`` would report a healthy queued subagent as
    ``polling_timed_out`` before it ran a turn.

    The bound comes from the injected capacity when there is one, because the
    SDK runtime builds its own controller and never installs a process-wide
    snapshot. Without an injected capacity the startup snapshot applies.
    """
    if queue_timeout_seconds is None:
        queue_timeout_seconds = configured_subagent_queue_timeout_seconds()
    return int((queue_timeout_seconds + timeout_seconds + _POLL_COMPLETION_MARGIN_SECONDS) // _SUBAGENT_POLL_INTERVAL_SECONDS)


def _cleanup_poll_budget(timeout_seconds: int) -> int:
    """Polls available to cancellation and deferred cleanup.

    These paths run after admission, so they wait for execution teardown only
    and must not inherit the queue-wait allowance.
    """
    return int((timeout_seconds + _POLL_COMPLETION_MARGIN_SECONDS) // _SUBAGENT_POLL_INTERVAL_SECONDS)


async def _finalize_interrupted_subagent(
    runtime: Runtime,
    execution_id: str,
    trace_id: str,
    max_polls: int,
    *,
    grace_seconds: float | None = None,
) -> None:
    """Shared unwind for interrupted polling (cancellation or unexpected error).

    Wait (shielded, bounded by ``max_polls`` or ``grace_seconds``) for the
    subagent to reach a terminal state so the final token usage snapshot is
    reported to the parent RunJournal, then remove the registry entry.
    Terminal results are removed synchronously before re-raising; non-terminal
    and unreadable ones defer removal to the process-owned persistent subagent
    loop, which survives teardown of a short-lived caller loop (``asyncio.run``
    cancels caller-loop tasks — including any detached cleanup task — on exit).

    This function must never raise: it runs while an exception (the original
    poller failure or cancellation) is already in flight, and any error it
    raised would replace that exception and skip the cleanup attachment. A
    persistently unreadable status object therefore falls through to the
    deferred cleaner rather than propagating.
    """
    try:
        unreadable = False
        terminal_result = None
        try:
            waited = await asyncio.shield(_await_subagent_terminal(execution_id, max_polls, trace_id=trace_id, grace_seconds=grace_seconds))
            if waited is _STATUS_UNREADABLE:
                unreadable = True
            else:
                terminal_result = waited
        except asyncio.CancelledError:
            # The shielded wait surfaces an outer cancellation here. The
            # cancellation branch REQUIRES this absorb — re-raising would
            # abort the unwind before the deferred-cleanup attachment. The
            # generic-error branch shares this helper, so a cancellation
            # landing inside its grace wait is absorbed too; that branch
            # re-checks task.cancelling() after the unwind and re-raises
            # CancelledError so the node still ends as an interrupted run
            # (see the unwind call site in task_tool).
            pass

        # Report whatever the subagent collected (even if we timed out).
        final_result = terminal_result
        final_terminal = False
        if final_result is not None:
            final_terminal = _is_subagent_terminal(final_result)
        else:
            peek = _peek_subagent_result(execution_id, trace_id=trace_id)
            if peek is _STATUS_UNREADABLE:
                unreadable = True
            elif peek is not None:
                final_result = peek
                final_terminal = _is_subagent_terminal(peek)

        if unreadable:
            # The entry exists but cannot be read; the terminal-gated sync
            # cleanup cannot be trusted here. Attach the deferred cleaner,
            # whose last resort force-removes unreadable entries.
            _schedule_deferred_subagent_cleanup(runtime, execution_id, trace_id, max_polls)
            return

        if final_result is not None:
            _report_subagent_usage(runtime, final_result)
        if final_terminal:
            _supervise_terminal_usage_tail(
                runtime,
                execution_id,
                trace_id,
                max_polls,
                final_result,
            )
            cleanup_background_task(execution_id)
        else:
            _schedule_deferred_subagent_cleanup(runtime, execution_id, trace_id, max_polls)
    except Exception:
        logger.error(
            f"[trace={trace_id}] Interrupted-subagent finalization failed for execution {execution_id}",
            exc_info=True,
        )


def _deliver_final_usage_report(
    usage_recorder: Any,
    result: Any,
    report_loop: asyncio.AbstractEventLoop | None,
    *,
    execution_id: str,
) -> None:
    """Schedule the FINAL usage report onto the loop that owns the RunJournal.

    ``RunJournal`` is deliberately ``deerflow_loop_bound``: its accumulators
    are unlocked read-modify-write fields and ``_tokens_by_model`` is iterated
    by ``get_completion_data()``, so reporting from any other thread races the
    parent run's own journal writes (lost token updates, ``dictionary changed
    size during iteration``). ``report_loop`` is captured at unwind time, when
    the unwind paths still run on the parent run's loop. That loop is alive in
    every path that continues the run — the polling-timeout branch returns
    normally and a generic poller error becomes an error ``ToolMessage``, both
    handing control back to the lead agent — so ``call_soon_threadsafe``
    delivers the report on the journal's own loop, serialized with every other
    journal access. ``usage_recorder`` is likewise resolved at unwind time:
    the deferred cleaner must retain only the handler, not the whole
    ``runtime`` (whose journal and event store belong to the parent run and
    would be pinned for the cleaner's whole poll budget otherwise).

    A ``None`` recorder means this run has no journal at all — skip without
    touching any loop.

    On the synchronous ``asyncio.run`` path the loop may already be closed by
    the time the deferred cleaner reaches a terminal result. The report is
    then dropped on purpose: the run has finished and persisted its completion
    data, so nothing reads those counters back — recording into a dead run's
    journal would account nothing. This is the one path where a subagent's
    tail usage goes permanently unaccounted (the registry entry is removed
    right after, so the records exist nowhere else), so the drop is logged at
    info with the execution id and the record count. The report bypasses the
    snapshot's ``usage_reported`` flag so records accumulated after the
    snapshot are counted; the journal itself dedupes by ``source_run_id``.
    """
    if usage_recorder is None:
        logger.debug("Deferred final usage report for execution %s skipped: no usage recorder on this run", execution_id)
        return
    if report_loop is None:
        logger.info(
            "Dropping deferred final usage report for execution %s: no parent loop captured (%d usage records unaccounted)",
            execution_id,
            len(getattr(result, "token_usage_records", None) or []),
        )
        return
    try:
        # A lambda, not plain arguments: call_soon_threadsafe forwards keyword
        # arguments to the loop machinery (only ``context`` is its own), so
        # passing ``final=True`` through it raises TypeError.
        report_loop.call_soon_threadsafe(lambda: _report_usage_records(usage_recorder, result, final=True))
    except Exception:
        # Loop closed between the capture and this call, or scheduling was
        # rejected — same drop rationale and same info-level visibility.
        # Never-raise by contract: delivery problems must not block the
        # caller's registry removal.
        logger.info(
            "Dropping deferred final usage report for execution %s: parent loop closed before delivery (%d usage records unaccounted)",
            execution_id,
            len(getattr(result, "token_usage_records", None) or []),
        )


async def _deferred_cleanup_subagent_task(
    usage_recorder: Any,
    execution_id: str,
    trace_id: str,
    max_polls: int,
    *,
    report_loop: asyncio.AbstractEventLoop | None = None,
    terminal_result: Any | None = None,
) -> None:
    """Keep polling an interrupted subagent until it can be safely removed.

    Only the resolved usage recorder is retained (plus ids, the captured report
    loop, and an optional already-terminal result) — never the whole ``runtime``:
    the strongly-referenced cleanup task lives for up to the full poll budget,
    and through ``runtime`` it would pin the parent run's journal and event store
    for that entire window.

    On a terminal result, schedule the subagent's FINAL usage report (deltas
    since the unwind snapshot included) onto the parent run's loop BEFORE
    removing the entry, so the parent RunJournal sees everything the subagent
    collected — the scheduled callback holds its own reference to the result,
    so removal does not invalidate the pending report. When the entry exists
    but stays unreadable through the whole poll budget, force-remove it:
    cooperative cancellation was already requested, and a broken status
    object must not leak the entry forever.
    """
    cleanup_poll_count = 0
    while True:
        result = terminal_result
        if result is None:
            result = _peek_subagent_result(execution_id, trace_id=trace_id)
        if result is None:
            return
        if result is _STATUS_UNREADABLE:
            if cleanup_poll_count >= max_polls:
                logger.warning(f"[trace={trace_id}] Deferred cleanup for execution {execution_id}: status stayed unreadable after {cleanup_poll_count} polls, force-removing")
                force_cleanup_background_task(execution_id)
                return
        elif _is_subagent_terminal(result):
            execution_done = getattr(result, "execution_done_event", None)
            if isinstance(execution_done, threading.Event) and not execution_done.is_set():
                if cleanup_poll_count >= max_polls:
                    # Non-pinned callers have not requested registry removal
                    # yet. The supervisor must reap it when the fence opens.
                    cleanup_background_task(execution_id)
                    logger.warning(f"[trace={trace_id}] Deferred cleanup for terminal execution {execution_id} timed out after {cleanup_poll_count} polls")
                    return
                await asyncio.sleep(_SUBAGENT_POLL_INTERVAL_SECONDS)
                cleanup_poll_count += 1
                continue
            # Never-raise by contract: delivery problems (closed parent loop)
            # are logged inside and must not block the registry removal.
            _deliver_final_usage_report(usage_recorder, result, report_loop, execution_id=execution_id)
            cleanup_background_task(execution_id)
            return
        if cleanup_poll_count >= max_polls:
            logger.warning(f"[trace={trace_id}] Deferred cleanup for execution {execution_id} timed out after {cleanup_poll_count} polls")
            return
        await asyncio.sleep(_SUBAGENT_POLL_INTERVAL_SECONDS)
        cleanup_poll_count += 1


def _log_cleanup_failure(cleanup_task: asyncio.Task[None] | concurrent.futures.Future, *, trace_id: str, execution_id: str) -> None:
    if cleanup_task.cancelled():
        return

    exc = cleanup_task.exception()
    if exc is not None:
        logger.error(f"[trace={trace_id}] Deferred cleanup failed for execution {execution_id}: {exc}")


# Strong references to scheduled deferred cleanups. The event loop only keeps
# weak references to tasks, so an unreferenced cleanup could be garbage
# collected mid-poll; entries hold either an asyncio task (caller-loop
# fallback) or a concurrent future (persistent subagent loop).
_deferred_cleanup_tasks: set[asyncio.Task[None] | concurrent.futures.Future] = set()


@dataclass(frozen=True)
class _TaskBinding:
    coroutine: FunctionType
    app_config: AppConfig | None
    explicit_runtime: bool


# A schema-only copy (e.g. a selected child model) retains the same callables.
# Keep the pair only while its sync adapter is alive. The coroutine does not
# reference the adapter, so a retired graph releases its configuration.
_bound_tasks: WeakKeyDictionary[FunctionType, _TaskBinding] = WeakKeyDictionary()


def is_host_task_tool(tool: Any) -> bool:
    """Recognize the actual host implementations on both execution paths."""
    func = getattr(tool, "func", None)
    coroutine = getattr(tool, "coroutine", None)
    if type(tool) is not type(task_tool) or coroutine is None:
        return False
    if coroutine is task_tool.coroutine:
        return func is None or func is task_tool.func
    return _task_binding(tool) is not None


def _task_binding(tool: Any) -> _TaskBinding | None:
    func = getattr(tool, "func", None)
    binding = _bound_tasks.get(func) if isinstance(func, FunctionType) else None
    if binding is None or type(tool) is not type(task_tool) or binding.coroutine is not tool.coroutine:
        return None
    return binding


def assembled_task_config(tool: Any) -> AppConfig | None:
    """Only ordinary tool assembly pins a snapshot without binding an SDK runtime."""
    binding = _task_binding(tool)
    return binding.app_config if binding is not None and not binding.explicit_runtime else None


def bind_task_tool(
    execution_capacity: SubagentExecutionCapacity | None = None,
    *,
    app_config: "AppConfig | None" = None,
):
    """Bind a task tool to a host configuration or explicit SDK capacity.

    The copy retains the original name, description, and argument schema.
    Both call paths use the same dispatch. Only capacity is shared with
    nested tasks. A tool in the worker may invoke a separate SDK graph
    with its own configuration.
    """

    async def bound_coroutine(**kwargs):
        # A config-only wrapper inside a worker still shares the SDK slot pool.
        capacity_token = _explicit_execution_capacity.set(execution_capacity or _explicit_execution_capacity.get())
        try:
            return await _run_task(app_config=app_config, **kwargs)
        finally:
            _explicit_execution_capacity.reset(capacity_token)

    # Both invocations of the copy must use its bound coroutine.
    sync = make_sync_tool_wrapper(bound_coroutine, task_tool.name)
    _bound_tasks[sync] = _TaskBinding(bound_coroutine, app_config, explicit_runtime=execution_capacity is not None)
    return task_tool.model_copy(update={"coroutine": bound_coroutine, "func": sync})


def _schedule_deferred_subagent_cleanup(
    runtime: Runtime,
    execution_id: str,
    trace_id: str,
    max_polls: int,
    *,
    terminal_result: Any | None = None,
) -> asyncio.Task[None] | concurrent.futures.Future:
    """Schedule the deferred registry cleanup on the process-owned subagent loop.

    The persistent loop outlives the poller's own event loop, so the cleanup
    still runs when the poller exits under synchronous tool invocation, where
    ``asyncio.run()`` cancels caller-loop tasks at teardown before a detached
    ``asyncio.create_task`` could execute. If the persistent loop cannot be
    obtained, fall back to the caller loop rather than raising out of an
    unwind path that is already handling an error.
    """
    logger.debug(f"[trace={trace_id}] Scheduling deferred cleanup for execution {execution_id}")
    # Resolve both cross-loop dependencies here, on the unwind path's loop:
    # the parent run's loop, so the deferred final usage report can be
    # delivered back onto the loop that owns the RunJournal (see
    # ``_deliver_final_usage_report``), and the usage recorder itself, so the
    # cleaner retains only the handler instead of pinning the whole
    # ``runtime`` (journal + event store) for its whole poll budget.
    try:
        report_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        report_loop = None
    usage_recorder = _find_usage_recorder(runtime)
    coro = _deferred_cleanup_subagent_task(
        usage_recorder,
        execution_id,
        trace_id,
        max_polls,
        report_loop=report_loop,
        terminal_result=terminal_result,
    )
    try:
        cleanup_handle = run_on_isolated_subagent_loop(coro)
    except Exception:
        # The persistent loop can be temporarily fenced while retained
        # shutdown ownership is still exiting; keep cleanup on the caller loop.
        logger.warning(
            f"[trace={trace_id}] Persistent subagent loop unavailable for deferred cleanup of {execution_id}; falling back to the caller loop",
            exc_info=True,
        )
        try:
            cleanup_handle = asyncio.create_task(coro)
        except Exception:
            # No caller loop either — close the coroutine so it is not left
            # un-awaited, and let the unwind's error handling take over.
            coro.close()
            raise
    _deferred_cleanup_tasks.add(cleanup_handle)
    cleanup_handle.add_done_callback(_deferred_cleanup_tasks.discard)
    cleanup_handle.add_done_callback(lambda task: _log_cleanup_failure(task, trace_id=trace_id, execution_id=execution_id))
    return cleanup_handle


def _find_usage_recorder(runtime: Any) -> Any | None:
    """Find a callback handler with ``record_external_llm_usage_records`` in the runtime config.

    LangChain may pass ``config["callbacks"]`` in three different shapes:

    - ``None`` (no callbacks registered): no recorder.
    - A plain ``list[BaseCallbackHandler]``: iterate it directly.
    - A ``BaseCallbackManager`` instance (e.g. ``AsyncCallbackManager`` on async
      tool runs): managers are not iterable, so we unwrap ``.handlers`` first.

    Any other shape (e.g. a single handler object accidentally passed without a
    list wrapper) cannot be iterated safely; treat it as "no recorder" rather
    than raise.
    """
    if runtime is None:
        return None
    config = getattr(runtime, "config", None)
    if not isinstance(config, dict):
        return None
    callbacks = config.get("callbacks")
    if isinstance(callbacks, BaseCallbackManager):
        callbacks = callbacks.handlers
    if not callbacks:
        return None
    if not isinstance(callbacks, list):
        return None
    for cb in callbacks:
        if hasattr(cb, "record_external_llm_usage_records"):
            return cb
    return None


def _summarize_usage(records: list[dict] | None) -> dict | None:
    """Summarize token usage records into a compact dict for SSE events."""
    if not records:
        return None
    usage = {
        "input_tokens": sum(r.get("input_tokens", 0) or 0 for r in records),
        "output_tokens": sum(r.get("output_tokens", 0) or 0 for r in records),
        "total_tokens": sum(r.get("total_tokens", 0) or 0 for r in records),
    }
    return usage if any(usage.values()) else None


def _report_usage_records(recorder: Any, result: Any, *, final: bool = False) -> None:
    """Deliver usage records to a resolved recorder (flag-gated, never raises).

    Shared core of both report paths: the unwind reports directly with a
    runtime (resolving the recorder on the parent loop), while the deferred
    cleaner delivers onto the parent loop with the recorder resolved at
    unwind time — retaining only the handler, never the whole ``runtime``
    (which pins the run's journal and event store for the cleaner's whole
    poll budget otherwise).
    """
    if not final and getattr(result, "usage_reported", True):
        return
    records = getattr(result, "token_usage_records", None) or []
    if not records:
        return
    if recorder is None:
        logger.debug("No usage recorder found in runtime callbacks — subagent token usage not recorded")
        return
    try:
        recorder.record_external_llm_usage_records(records)
        result.usage_reported = True
    except Exception:
        logger.warning("Failed to report subagent token usage", exc_info=True)


def _report_subagent_usage(runtime: Any, result: Any, *, final: bool = False) -> None:
    """Report subagent token usage to the parent RunJournal, if available.

    Each subagent task's snapshot must be reported only once (guarded by
    usage_reported). The deferred cleaner's final report bypasses that flag
    via ``final=True``: records accumulated after the snapshot are still
    delivered, and the journal dedupes per ``source_run_id`` so nothing is
    double-counted. Both call sites run on the parent run's loop — directly
    from the poller, or via ``call_soon_threadsafe`` from the deferred
    cleaner — preserving the journal's ``deerflow_loop_bound`` contract.
    """
    _report_usage_records(_find_usage_recorder(runtime), result, final=final)


def _supervise_terminal_usage_tail(
    runtime: Any,
    execution_id: str,
    trace_id: str,
    max_polls: int,
    result: Any,
) -> None:
    """Deliver usage collected after a terminal outcome was published."""
    execution_done = getattr(result, "execution_done_event", None)
    if not isinstance(execution_done, threading.Event):
        return
    if execution_done.is_set():
        _report_subagent_usage(runtime, result, final=True)
        return
    _schedule_deferred_subagent_cleanup(
        runtime,
        execution_id,
        trace_id,
        max_polls,
        terminal_result=result,
    )


def task_context(runtime: Any) -> dict[str, Any]:
    """Read SDK mappings the same way for approval and direct execution."""
    context = getattr(runtime, "context", None)
    if isinstance(context, dict):
        return context
    return dict(context) if isinstance(context, Mapping) else {}


async def resolve_task_app_config(context: dict[str, Any], *, tool: Any = None) -> AppConfig | None:
    """Resolve the same host snapshot before approval and at native dispatch."""
    binding = _task_binding(tool)
    if binding is not None and binding.app_config is not None:
        return binding.app_config
    runtime_app_config = context.get("app_config")
    if runtime_app_config is None and not context.get("is_subagent"):
        # Direct SDK graphs can inject the unbound tool. Resolve once for
        # registry lookup, MCP selection, model resolution and child execution.
        try:
            runtime_app_config = await run_assembly(get_app_config)
        except FileNotFoundError:
            # Config-less hosts can still perform registry preflight. Tool
            # assembly retains its normal requirement for a usable config.
            if peek_loaded_app_config() is not None or os.getenv("DEER_FLOW_CONFIG_PATH") or os.getenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH"):
                raise
    return runtime_app_config


def task_mcp_selection(name: str, app_config: AppConfig | None, context: dict, metadata: dict) -> tuple[list[str] | None, bool]:
    """Return the effective installation IDs and whether the worker selected them independently."""
    if not context.get("is_subagent") and isinstance(app_config, AppConfig):
        selection = get_task_mcp_plugins(name, app_config.subagents)
        if selection is not None:
            return selection, True
    return metadata.get("mcp_plugins"), False


def _acceptance_criteria_bounds_error(acceptance_criteria: list[str] | None) -> str | None:
    """Return an actionable error when the criteria exceed the documented bounds.

    The bounds are the same ones ``report_contract`` applies when it normalizes
    criteria, and the same ones the batch item schema declares. Normalizing
    would truncate a long criterion and drop the ones past the limit without a
    signal, so an over-long list is rejected instead: the model can shorten the
    wording or split the delegation and retry.
    """
    if not acceptance_criteria:
        return None
    if len(acceptance_criteria) > MAX_ACCEPTANCE_CRITERIA:
        return f"acceptance_criteria has {len(acceptance_criteria)} criteria; at most {MAX_ACCEPTANCE_CRITERIA} are allowed. Shorten the list or split the delegation."
    for index, criterion in enumerate(acceptance_criteria):
        if len(criterion) > MAX_CRITERION_CHARS:
            return f"acceptance_criteria[{index}] is {len(criterion)} characters; each criterion is limited to {MAX_CRITERION_CHARS} characters. Shorten it or split the delegation."
    return None


def _task_result_command(
    *,
    tool_call_id: str,
    message_id: str | None = None,
    status: SubagentStatusValue,
    result: str | None = None,
    error: str | None = None,
    stop_reason: SubagentStopReasonValue | None = None,
    model_name: str | None = None,
    usage: dict[str, int] | None = None,
    tool_receipts: list[dict] | None = None,
    source_messages: list[dict] | None = None,
    receipt_verdict: dict | None = None,
    acceptance_verdict: dict | None = None,
    knowledge_sources: list[dict] | None = None,
) -> Command:
    content, metadata_error = format_subagent_result_message(status, result=result, error=error, stop_reason=stop_reason)
    if acceptance_verdict is not None:
        # RFC #4651 PR4: the rendered checklist rides the model-visible result
        # text; metadata carries the structured verdict for the ledger/judge.
        content = f"{content}\n\n{render_acceptance_section(acceptance_verdict)}"
    artifact = cited_source_artifact(source_messages or [], content, include_omissions=True)
    if knowledge_sources:
        from deerflow.knowledge.sources import forward_sources

        content, unified_artifact = forward_sources(content, knowledge_sources)
        if artifact is None:
            artifact = unified_artifact
        else:
            # Preserve the native RAGFlow envelope for existing history and batch readers.
            artifact = {**artifact, "retrieval_sources": unified_artifact["knowledge_sources"], "knowledge_sources_version": 1}
    return Command(
        update={
            "messages": [
                ToolMessage(
                    id=message_id,
                    content=content,
                    tool_call_id=tool_call_id,
                    name="task",
                    artifact=artifact,
                    additional_kwargs=make_subagent_additional_kwargs(
                        status,
                        result=result,
                        error=metadata_error,
                        stop_reason=stop_reason,
                        model_name=model_name,
                        token_usage=usage,
                        tool_receipts=tool_receipts,
                        receipt_verdict=receipt_verdict,
                        acceptance_verdict=acceptance_verdict,
                    ),
                )
            ]
        }
    )


@tool("task", parse_docstring=True)
async def task_tool(
    runtime: Runtime,
    prompt: str,
    subagent_type: str,
    tool_call_id: Annotated[str, InjectedToolCallId],
    *,
    acceptance_criteria: Annotated[list[Annotated[str, Field(max_length=MAX_CRITERION_CHARS)]] | None, Field(max_length=MAX_ACCEPTANCE_CRITERIA)] = None,
    description: str = "",
    context_mode: Literal["isolated", "snapshot"] = "isolated",
    model_name: str | None = None,
) -> str | Command:
    """Delegate a bounded task to a specialized subagent in its own context.

    Delegate only when expected benefit clearly exceeds delegation overhead.
    Useful benefits are:
    - Material wall-clock savings from independent parallel work
    - Specialist tools, skills, models, or domain instructions
    - Context isolation for a bounded, unusually context-heavy investigation

    Built-in subagent types:
    - **general-purpose**: A capable agent for bounded exploration and action. Use
      when the assignment has clear specialist or context-isolation benefit, or is
      one of several independent, non-overlapping tasks that can actually run in
      parallel.
    - **bash**: Command execution specialist that requires an isolated sandbox provider
      such as `AioSandboxProvider`. Use it only for a bounded shell workflow
      with clear context-isolation or independent-parallel benefit.
      Routine git, build, test, or deploy operations are not sufficient reason to delegate.

    Additional custom subagent types may be defined in config.yaml under
    `subagents.custom_agents`. Each custom type can have its own system prompt,
    tools, skills, model, and timeout configuration. If an unknown subagent_type
    is provided, the error message will list all available types.

    When to use this tool:
    - Independent tasks that materially reduce wall-clock time when run in parallel
    - A specialist subagent provides capability unavailable on the direct path
    - Bounded exploration that would otherwise displace important parent context

    When NOT to use this tool:
    - Merely because a task is complex, multi-step, verbose, or touches a large repo
    - Splitting dependent steps across parallel subagents; keep the chain together
      and delegate it as one bounded task only when specialist or context-isolation
      benefit clearly wins
    - Parallel work with overlapping files, shared mutable state, or external side effects
    - Tasks requiring user interaction or clarification

    Costs to include in the delegation decision:
    - Repeating the same repository discovery in multiple contexts
    - Coordination, verification, and synthesis of returned results
    - Any task the parent can complete more cheaply with direct tools

    Reading the result (subagent reports are SELF-REPORTS, not verified facts):
    - While receipt verification is enabled (the default; `verification.receipts_enabled`
      in config), the subagent is instructed to cite receipt ids `[rN]` from its
      execution record for every action claim and to attach a verifiable handle
      (absolute path, URL, ID, HTTP status) to every deliverable. In that
      configuration the delegation ledger cross-checks those citations; a
      completed report whose action claims carry no citation is flagged UNVERIFIED.
      When receipt verification is disabled, reports carry no receipt citations
      and no citation verdict — judge them by their verifiable handles alone.
    - A resolved citation means the cited call happened with the recorded status
      — it does not validate that the adjacent claim is correct. Before relying
      on a load-bearing claim, spot-check its verifiable handle yourself.
    - When you attach `acceptance_criteria`, the result includes a deterministic
      acceptance checklist: decidable criteria (`file:<path> exists|non-empty`,
      `file_written:<path>`, `tests_passed:<command>`) are checked in code
      against the shared thread workspace and the recorded bash executions, and
      every criterion that cannot be checked deterministically is marked
      UNVERIFIED — never silently passed. A `holds` leaf is execution evidence,
      not a guarantee that the deliverable is correct.
    - JSON deliverables can opt into `file:<path> json-valid`: validate complete UTF-8 JSON
      syntax up to 50,000 bytes, rejecting NaN/Infinity. Oversize files, incomplete reads,
      or parser resource limits return UNVERIFIED. No schema or business validation;
      .json files are not checked automatically.
    - JSON objects can opt into `file:<path> json-keys:["summary","expectations"]`
      to require exact top-level names using the same complete-read limits.
      Extra keys and any values are allowed.
    - CSV deliverables can opt into `file:<path> csv-columns:["id","name"]`: check the
      first UTF-8 header record (optional BOM), with exact required names and extra columns
      allowed. Empty/duplicate headers fail; incomplete or oversized headers are UNVERIFIED.
      The header budget is 50,000 bytes; data rows are not validated.
    - Markdown deliverables can opt into `file:<path> markdown-headings:["Summary","Risks"]`
      to require exact, case-sensitive ATX heading text in a complete
      UTF-8 file up to 50,000 bytes. The check skips fenced code blocks, HTML blocks,
      and opening YAML frontmatter.
      Invalid lists, oversize files, or incomplete reads return UNVERIFIED.
    - `completed` means execution ended, not task acceptance. Read each criterion
      and retain useful work. For `does not hold`, inspect the reason and repair
      or recheck only the unmet condition, reusing unaffected outputs.
      `UNVERIFIED` is missing evidence, not a failed condition: verify load-bearing
      criteria against actual artifacts or primary evidence; when confirmation
      is unavailable, preserve uncertainty. Handle both kinds in mixed results.
    - Reuse outputs with `holds` checks while spot-checking load-bearing claims
      beyond their scope. Without a checklist, inspect the self-report's handles.
      Any further delegation must name the missing condition and cover only
      remaining work. Do not repeat an unchanged attempt or restart the whole
      task. Stay within the remaining delegation and execution budget; when
      exhausted, deliver confirmed results with explicit gaps and uncertainty.

    Args:
        prompt: The task description for the subagent. Be specific and clear about what needs to be done.
        subagent_type: The type of subagent to use.
        acceptance_criteria: Optional list of completion requirements, handed to
            the subagent as untrusted data appended to its task input (never as
            system-prompt authority) and addressed one by one in its final
            report. Attach them when
            the outcome is objectively checkable; prefer the canonical forms
            `file:<path> exists`, `file:<path> non-empty`, `file_written:<path>`,
            and `tests_passed:<command>` — these are checked deterministically
            against the shared thread workspace and the recorded execution
            evidence when the subagent completes, while any other wording comes
            back marked UNVERIFIED. Example for a report-writing delegation:
            ["file:../outputs/report.md non-empty"]. Omit for open-ended
            exploration where no crisp acceptance condition exists.
            JSON example: ["file:../outputs/report.json json-valid"].
            The checklist is bounded: at most 20 criteria, each at most 500
            characters. A longer list is rejected instead of truncated, so
            shorten the wording or split the delegation.
        description: Optional short (3-5 word) description of the task for logging/display.
        context_mode: Defaults to isolated (only the delegated prompt). Choose
            snapshot when relevant requirements or failed approaches are spread
            across the parent conversation: it adds retained history and its
            summary as background at dispatch time, increasing input tokens.
            The child keeps its own role/tools; later parent turns are not synced.
            Historical tool actions are not evidence of child completion.
        model_name: Optional configured model name for this child only. Omit to
            keep the subagent's configured/inherited model. Does not change the
            parent conversation or the saved subagent configuration.
    """
    return await _run_task(runtime, prompt=prompt, subagent_type=subagent_type, tool_call_id=tool_call_id, acceptance_criteria=acceptance_criteria, description=description, context_mode=context_mode, model_name=model_name)


# The SDK factory also exposes this tool directly, bypassing tool assembly.
if task_tool.coroutine is not None:
    task_tool.func = make_sync_tool_wrapper(task_tool.coroutine, task_tool.name)


async def _run_task(runtime: Runtime, *, app_config: AppConfig | None = None, **kwargs: Any) -> str | Command:
    # Standalone ToolNodes do not go through the SDK's per-step binding.
    # Scope assembly and the context copied to the child loop together.
    owner = resolve_runtime_owner(runtime)
    with bind_embedded_user(get_current_user(), owner, get_authenticated_user_id()):
        return await _delegate_task(runtime, user_id=owner, app_config=app_config, **kwargs)


async def _delegate_task(
    runtime: Runtime,
    prompt: str,
    subagent_type: str,
    tool_call_id: str,
    *,
    user_id: str | None,
    app_config: AppConfig | None,
    acceptance_criteria: list[str] | None = None,
    description: str = "",
    context_mode: Literal["isolated", "snapshot"] = "isolated",
    model_name: str | None = None,
) -> str | Command:
    from deerflow.runtime.runs.input_control import run_input_control

    # The declared schema bounds the criteria, but a tool call can also reach
    # this coroutine through a path that skips schema validation. Reject an
    # over-long list here as well, so the model gets a message it can act on
    # instead of a silently truncated checklist.
    criteria_error = _acceptance_criteria_bounds_error(acceptance_criteria)
    if criteria_error is not None:
        return _task_result_command(tool_call_id=tool_call_id, status="failed", error=criteria_error)

    event_identity = {"task_id": tool_call_id}
    dispatch_message_id = find_tool_dispatch_message_id(getattr(runtime, "state", None), tool_call_id)
    if dispatch_message_id is not None:
        event_identity["dispatch_message_id"] = dispatch_message_id

    parent_context = task_context(runtime)
    input_control = run_input_control(parent_context)
    input_gate = input_control.child(tool_call_id, dispatch_message_id=dispatch_message_id) if input_control is not None else None
    result_command = partial(_task_result_command, message_id=input_gate.result_id) if input_gate is not None else _task_result_command
    runtime_app_config = app_config if app_config is not None else await resolve_task_app_config(parent_context)
    metadata: dict = runtime.config.get("metadata", {}) if runtime is not None else {}
    allowed_subagents = metadata.get("allowed_subagents")
    mcp_plugins, independent_mcp = task_mcp_selection(subagent_type, runtime_app_config, parent_context, metadata)

    # Preflight: read-only checks with zero side effects. Complete every
    # precondition check in one pass before any side-effecting delegation work
    # (tool assembly, executor creation, background task registration). Return
    # immediately on failure; the helper's internal state is unchanged, so the
    # caller can retry safely. The context_mode guard is the first branch
    # executed inside the helper, and catalog discovery was moved after the
    # guard so an invalid mode never triggers a managed-subagent store access.
    # The helper sweeps the managed-definition store for its signature (file
    # stats, or a SQL query) on every TTL miss, and the sandbox-policy check
    # may read config files, so it resolves on the assembly pool like every
    # other blocking hop below (issue #5172).
    preflight_config, preflight_error = await run_assembly(
        _preflight_delegation_checks,
        subagent_type=subagent_type,
        context_mode=context_mode,
        runtime_app_config=runtime_app_config,
        allowed_subagents=allowed_subagents,
    )
    if preflight_error is not None:
        return result_command(
            tool_call_id=tool_call_id,
            status="failed",
            error=preflight_error,
        )
    assert preflight_config is not None
    config = preflight_config
    # Rejected delegations must not serialize the retained history. Capture
    # after delegation validation, before child setup (including tool loading).
    context_snapshot = ParentContextSnapshot.from_state(runtime.state) if context_mode == "snapshot" and runtime is not None else None

    # Build config overrides
    overrides: dict = {}

    # Skills are loaded by SubagentExecutor per-session (aligned with Codex's pattern:
    # each subagent loads its own skills based on config, injected as conversation items).
    # No longer appended to system_prompt here.

    # Extract parent context from runtime
    sandbox_state = None
    thread_data = None
    uploaded_files = None
    upload_state_available = False
    thread_id = None
    parent_model = None
    trace_id = None
    deerflow_trace_id = None
    if runtime is not None:
        sandbox_state = runtime.state.get("sandbox")
        thread_data = runtime.state.get("thread_data")
        parent_uploaded_files = runtime.state.get("uploaded_files")
        if isinstance(parent_uploaded_files, list) and all(
            isinstance(entry, dict) and isinstance(entry.get("filename"), str) and bool(entry["filename"]) and Path(entry["filename"]).name == entry["filename"] for entry in parent_uploaded_files
        ):
            # Only a complete, validated boundary can safely exclude same-run
            # files. SubagentExecutor snapshots it synchronously before work
            # crosses to the isolated event loop.
            uploaded_files = parent_uploaded_files
            upload_state_available = True
        thread_id = parent_context.get("thread_id")
        if thread_id is None:
            thread_id = runtime.config.get("configurable", {}).get("thread_id")

        # Try to get parent model from configurable
        parent_model = metadata.get("model_name")

        # Get or generate trace_id for distributed tracing
        trace_id = metadata.get("trace_id") or str(uuid.uuid4())[:8]

    # Propagate the authenticated runtime context so delegated tool calls are
    # evaluated by GuardrailMiddleware with the same identity/attribution as
    # the lead agent. Sourced from the server-side context written by
    # inject_authenticated_user_context (and run_id by the run worker); stays
    # None when absent (e.g. internal-auth runs) so guardrail behavior is
    # unchanged. Without this, role-aware policy silently mis-attributes any
    # tool call delegated to a subagent (user_role=None).
    requested_model = parent_context.get("subagent_model_name")
    if model_name is not None and requested_model is not None and model_name != requested_model:
        return result_command(tool_call_id=tool_call_id, status="failed", error="The child model conflicts with the user's selection.")
    selected_model = model_name if model_name is not None else requested_model
    if selected_model is not None:
        resolved_config = runtime_app_config or await run_assembly(get_app_config)
        try:
            if not isinstance(selected_model, str) or not selected_model.strip():
                raise ValueError("A configured model name is required.")
            await run_assembly(authorize_selected_model, selected_model, context={**parent_context, "user_id": user_id}, app_config=resolved_config)
        except ValueError as exc:
            return result_command(tool_call_id=tool_call_id, status="failed", error=str(exc))
        runtime_app_config = resolved_config
        config = replace(config, model=selected_model)
    if parent_context.get(THREAD_INCARNATION_METADATA_GUARD_KEY) is True:
        runtime_thread_incarnation(runtime)
    user_role = parent_context.get("user_role")
    oauth_provider = parent_context.get("oauth_provider")
    oauth_id = parent_context.get("oauth_id")
    run_id = parent_context.get("run_id")
    # IM-channel sender identity: group chats share one thread across senders,
    # so delegated bash commands need the dispatching turn's channel_user_id.
    channel_user_id = parent_context.get("channel_user_id")
    # Propagate authorization identity: is_internal (strict bool) and
    # authz_attributes (validated Mapping, copied). These follow the same
    # server-side provenance as user_role/oauth — see inject_authenticated_user_context.
    is_internal = parent_context.get("is_internal") is True
    authz_attributes = normalize_authz_attributes(parent_context.get("authz_attributes"))
    # The run's immutable extension snapshot, published by the run worker. Stays
    # None outside that path (embedded client, standalone LangGraph Server), where
    # the executor keeps its process-singleton fallback.
    run_extensions = resolve_run_extensions(parent_context)
    # Request-level correlation id, distinct from the short ``trace_id`` above
    # that labels this one subagent execution in log prefixes. The parent
    # runtime context is authoritative (worker._bind_trace_id always fills it);
    # the ambient fallback covers tools invoked outside a Gateway run.
    deerflow_trace_id = resolve_trace_id(parent_context.get(DEERFLOW_TRACE_METADATA_KEY))
    knowledge_scope = None
    if KNOWLEDGE_SCOPE_RUNTIME_KEY in parent_context:
        knowledge_scope = execution_scope(parent_context[KNOWLEDGE_SCOPE_RUNTIME_KEY])

    resolved_skills = resolve_subagent_skills(config, metadata.get("available_skills"))
    if resolved_skills != config.skills:
        overrides["skills"] = resolved_skills

    if overrides:
        config = replace(config, **overrides)

    interaction_policy = resolve_run_interaction_policy({"configurable": runtime.config.get("configurable", {}) if runtime is not None else {}, "context": parent_context})
    config = interaction_policy.apply_to_subagent(config)

    # Get available tools (excluding task tool to prevent nesting)
    # Lazy import to avoid circular dependency
    from deerflow.tools import get_available_tools

    # Inherit parent agent's tool_groups so subagents respect the same restrictions
    parent_tool_groups = metadata.get("tool_groups")
    resolved_app_config = runtime_app_config
    if config.model == "inherit" and parent_model is None and resolved_app_config is None:
        # get_app_config() reads config/extension files (and may fully reload
        # them) on every miss. Resolve it on the assembly pool like every other
        # fallback above so the inherit path cannot stall the calling event
        # loop (issue #5172).
        resolved_app_config = await run_assembly(get_app_config)
    effective_model = resolve_subagent_model_name(config, parent_model, app_config=resolved_app_config)

    # Subagents should not have subagent tools enabled (prevent recursive
    # nesting). Ordinary task subagents receive a snapshot of the parent's
    # current-run uploads below, so historical upload discovery is safe when
    # that state channel is present. Non-standard callers without the channel
    # remain fail-closed instead of misclassifying current uploads as history.
    available_tools_kwargs = {
        "app_config": resolved_app_config,
        "model_name": effective_model,
        "groups": parent_tool_groups,
        "subagent_enabled": False,
        "include_upload_tool": upload_state_available,
        "mcp_user_id": user_id,
    }
    if mcp_plugins is not None:
        available_tools_kwargs["mcp_plugins"] = mcp_plugins
    if independent_mcp and mcp_plugins:
        # The lead cannot retry failed discovery for a server only the worker selects.
        available_tools_kwargs["retry_missing_mcp"] = True
    # Assemble off-loop: tool assembly may block on MCP cache initialization,
    # which must not stall the calling event loop (issue #5172).
    if run_extensions is not None:
        available_tools_kwargs["extensions"] = run_extensions
    tools = await run_assembly(get_available_tools, **available_tools_kwargs)

    # Create executor
    from deerflow.mcp.agent_auth import runtime_agent_authority

    executor_kwargs = {
        "config": config,
        "tools": tools,
        "app_config": resolved_app_config,
        "parent_model": parent_model,
        "sandbox_state": sandbox_state,
        "thread_data": thread_data,
        "uploaded_files": uploaded_files,
        "thread_id": thread_id,
        "trace_id": trace_id,
        "user_id": user_id,
        "user_role": user_role,
        "oauth_provider": oauth_provider,
        "oauth_id": oauth_id,
        "run_id": run_id,
        "channel_user_id": channel_user_id,
        "is_internal": is_internal,
        "authz_attributes": authz_attributes,
        "deerflow_trace_id": deerflow_trace_id,
        "knowledge_scope": knowledge_scope,
        "agent_mcp_authority": runtime_agent_authority(runtime),
        # RFC #4651 PR3: lead-supplied acceptance criteria are handed to the
        # executor, which appends them to the subagent's task HumanMessage as
        # untrusted data (sanitized and boundary-framed by
        # InputSanitizationMiddleware). The subagent's SystemMessage carries
        # only a framework-owned pointer note, so criterion text can never gain
        # system-channel authority over framework instructions.
        "acceptance_criteria": acceptance_criteria,
    }
    explicit_capacity = _explicit_execution_capacity.get()
    approval_runtime = parent_context.get("__tool_approval_runtime")
    if approval_runtime is not None:
        executor_kwargs["approval_runtime"] = approval_runtime.child()
    # Carry the host-captured lifecycle, including legacy None, without
    # inventing a legacy scope for missing context or re-reading thread state.
    if THREAD_INCARNATION_CONTEXT_KEY in parent_context:
        executor_kwargs["thread_incarnation"] = parent_context[THREAD_INCARNATION_CONTEXT_KEY]
    if context_snapshot is not None:
        executor_kwargs["context_snapshot"] = context_snapshot
    middleware_recorder = None
    parent_journal = parent_context.get("__run_journal")
    if parent_journal is not None:
        # The task tool runs on the parent run's loop. Pass only a proxy across
        # the isolated-subagent boundary so middleware persistence is delivered
        # on the loop that owns the RunJournal and its event store.
        middleware_recorder = _ParentLoopMiddlewareRecorderProxy(
            parent_journal,
            asyncio.get_running_loop(),
        )
        executor_kwargs["loop_detection_recorder"] = middleware_recorder
        executor_kwargs["tool_promotion_recorder"] = middleware_recorder
        executor_kwargs["tool_progress_recorder"] = middleware_recorder
        executor_kwargs["guardrail_recorder"] = middleware_recorder
    if run_extensions is not None:
        executor_kwargs["extensions"] = run_extensions
    if explicit_capacity is not None:
        executor_kwargs["execution_capacity"] = explicit_capacity
    if input_gate is not None:
        executor_kwargs["input_gate"] = input_gate
    # Poll for task completion in backend (removes need for LLM to poll)
    poll_count = 0
    last_status = None
    last_message_count = 0  # Track how many AI messages we've already sent
    # Polling timeout: queue wait + execution timeout + 60s buffer, checked every 5s
    max_poll_count = _main_wait_poll_budget(
        config.timeout_seconds,
        getattr(explicit_capacity, "queue_timeout_seconds", None),
    )

    view_pin = None
    try:
        # Checkpoint continuations skip before_agent. Saved names may outlive
        # their projection, so reuse requires a verified revision.
        view_snapshot = resolve_shared_thread_skill_view_snapshot(parent_context, getattr(runtime, "state", None))
        if view_snapshot is not None:
            if not view_snapshot.from_checkpoint:
                executor_kwargs["parent_sandbox_skills"] = view_snapshot.skills
            elif thread_id is not None:
                view_pin = await _pin_resumed_shared_skill_view(
                    view_snapshot,
                    config=config,
                    thread_id=str(thread_id),
                    user_id=user_id or DEFAULT_USER_ID,
                    app_config=resolved_app_config or runtime_app_config,
                    tool_call_id=tool_call_id,
                    capacity=explicit_capacity,
                )
                if view_pin is not None and not view_pin.is_live():
                    await _release_task_view_pin(view_pin)
                    view_pin = None
                if view_pin is not None:
                    executor_kwargs["parent_sandbox_skills"] = view_pin.skills
        executor = SubagentExecutor(**executor_kwargs)
        # Keep the provider tool-call ID for correlation and use the server's
        # execution ID for process-wide background task control.
        execution_id = executor.execute_async(prompt, task_id=tool_call_id)
    except BaseException:
        try:
            await _release_task_view_pin(view_pin)
        finally:
            if middleware_recorder is not None:
                await middleware_recorder.aclose()
        raise

    logger.info(f"[trace={trace_id}] Started background task {tool_call_id} (execution_id={execution_id}, subagent={subagent_type}, timeout={config.timeout_seconds}s, polling_limit={max_poll_count} polls)")

    # Keep the teardown fence even if registry cleanup removes the result.
    pinned_result = _peek_subagent_result(execution_id, trace_id=trace_id) if view_pin is not None else None

    # A pinned view can be rebuilt while the subagent runs: refresh the pin on
    # the same cadence the durable batch workers use, and stop the child when
    # the pin is lost so it never keeps running on a view that was revoked.
    pin_heartbeat: asyncio.Future[None] | None = None
    if view_pin is not None:
        from deerflow.subagents.batch_service import _keep_view_pin, _pin_refresh_seconds

        def pin_lost() -> None:
            logger.warning(f"[trace={trace_id}] Resumed task {tool_call_id} lost its skill view pin; cancelling it")
            request_cancel_background_task(execution_id)

        pin_heartbeat = asyncio.ensure_future(
            _keep_view_pin(
                view_pin,
                every=_pin_refresh_seconds(view_pin.ttl_seconds / 2),
                on_lost=pin_lost,
            )
        )

    try:
        if input_control is not None:
            input_control.bind_execution(tool_call_id, execution_id, dispatch_message_id=dispatch_message_id)
        writer = get_stream_writer()
        # Send Task Started message. This is a real await point (registered
        # handlers run here), so it belongs inside the guarded region: an emit
        # failure must take the same cooperative-cancel + deferred-cleanup
        # path as any other unexpected exit, not leak the background entry.
        await aemit_custom_event(
            {
                "type": "task_started",
                **event_identity,
                "description": description or prompt,
                "model_name": effective_model,
            },
            writer=writer,
        )

        while True:
            result = get_background_task_result(execution_id)

            if result is None:
                logger.error(f"[trace={trace_id}] Task {tool_call_id} execution {execution_id} not found in background tasks")
                await aemit_custom_event(
                    {"type": "task_failed", **event_identity, "error": "Task disappeared from background tasks"},
                    writer=writer,
                )
                cleanup_background_task(execution_id)
                error = f"Task {tool_call_id} disappeared from background tasks"
                return result_command(
                    tool_call_id=tool_call_id,
                    status="failed",
                    error=error,
                )

            # Log status changes for debugging
            if result.status != last_status:
                logger.info(f"[trace={trace_id}] Task {tool_call_id} execution {execution_id} status: {result.status.value}")
                last_status = result.status

            # The collector publishes cumulative records. Reuse one snapshot for
            # both live progress and the terminal event so the frontend can
            # replace, rather than add, its per-task total.
            usage = _summarize_usage(getattr(result, "token_usage_records", None))

            # Check for new AI messages and send task_running events
            ai_messages = result.ai_messages or []
            current_message_count = len(ai_messages)
            if current_message_count > last_message_count:
                # Send task_running event for each new message
                for i in range(last_message_count, current_message_count):
                    message = ai_messages[i]
                    await aemit_custom_event(
                        {
                            "type": "task_running",
                            **event_identity,
                            "message": message,
                            "message_index": i + 1,  # 1-based index for display
                            "total_messages": current_message_count,
                            "usage": usage,
                            "model_name": effective_model,
                        },
                        writer=writer,
                    )
                    logger.info(f"[trace={trace_id}] Task {tool_call_id} sent message #{i + 1}/{current_message_count}")
                last_message_count = current_message_count

            # Check if task completed, failed, or timed out
            if result.status == SubagentStatus.COMPLETED:
                _report_subagent_usage(runtime, result)
                await aemit_custom_event(
                    {
                        "type": "task_completed",
                        **event_identity,
                        "result": result.result,
                        "usage": usage,
                        "model_name": effective_model,
                    },
                    writer=writer,
                )
                logger.info(f"[trace={trace_id}] Task {tool_call_id} completed after {poll_count} polls")
                cleanup_background_task(execution_id)
                # stop_reason carries a guardrail cap (token_capped / turn_capped)
                # when the run was ended early but still produced a final answer
                # — the work survives on result_brief like a clean success.
                # RFC #4651 PR2: cross-check the report's [rN] citations
                # against the harvested receipts once, here — the only point
                # holding the full (untruncated) report text. receipts=None
                # means no harvest happened (receipts_enabled=false, or the
                # run ended before streaming): skip, keeping disabled
                # deployments exactly pre-PR2. An empty list is a real
                # harvest (zero stamped calls) and still gets a verdict.
                receipts = getattr(result, "tool_receipts", None)
                receipt_verdict = verify_receipt_citations(result.result or "", receipts) if receipts is not None else None
                # RFC #4651 PR4: deterministic acceptance checklist. Runs only
                # when the delegation carried criteria; offloaded because the
                # file leaves perform sandbox IO. Failure-isolated like the
                # citation check — a checker error never changes the outcome,
                # the result just flows back without a checklist verdict.
                acceptance_verdict = None
                if acceptance_criteria:
                    try:
                        # The async entry point decides sandbox:execute on this
                        # event loop (loop-affine providers must be constructed
                        # here) and offloads the checklist itself.
                        acceptance_verdict = await check_acceptance_criteria_async(
                            acceptance_criteria,
                            runtime=runtime,
                            thread_data=thread_data,
                            bash_executions=getattr(result, "bash_executions", None),
                        )
                    except Exception:
                        logger.warning(f"[trace={trace_id}] Acceptance checklist failed for task {tool_call_id}; result flows back unchecked", exc_info=True)
                return result_command(
                    tool_call_id=tool_call_id,
                    status="completed",
                    result=result.result,
                    stop_reason=result.stop_reason,
                    model_name=effective_model,
                    usage=usage,
                    tool_receipts=receipts,
                    source_messages=getattr(result, "ai_messages", None),
                    receipt_verdict=receipt_verdict,
                    acceptance_verdict=acceptance_verdict,
                    knowledge_sources=getattr(result, "knowledge_sources", None),
                )
            elif result.status == SubagentStatus.FAILED:
                _report_subagent_usage(runtime, result)
                await aemit_custom_event(
                    {
                        "type": "task_failed",
                        **event_identity,
                        "error": result.error,
                        "usage": usage,
                        "model_name": effective_model,
                    },
                    writer=writer,
                )
                logger.error(f"[trace={trace_id}] Task {tool_call_id} failed: {result.error}")
                cleanup_background_task(execution_id)
                # A turn-capped run with no usable output surfaces as failed +
                # stop_reason=turn_capped; the cap note lets the lead tell "out
                # of budget" from "broken subagent".
                return result_command(
                    tool_call_id=tool_call_id,
                    status="failed",
                    error=result.error,
                    stop_reason=result.stop_reason,
                    model_name=effective_model,
                    usage=usage,
                    tool_receipts=getattr(result, "tool_receipts", None),
                    source_messages=getattr(result, "ai_messages", None),
                )
            elif result.status == SubagentStatus.CANCELLED:
                _report_subagent_usage(runtime, result)
                await aemit_custom_event(
                    {
                        "type": "task_cancelled",
                        **event_identity,
                        "error": result.error,
                        "usage": usage,
                        "model_name": effective_model,
                    },
                    writer=writer,
                )
                logger.info(f"[trace={trace_id}] Task {tool_call_id} cancelled: {result.error}")
                cleanup_background_task(execution_id)
                return result_command(
                    tool_call_id=tool_call_id,
                    status="cancelled",
                    error=result.error,
                    model_name=effective_model,
                    usage=usage,
                    tool_receipts=getattr(result, "tool_receipts", None),
                    source_messages=getattr(result, "ai_messages", None),
                )
            elif result.status == SubagentStatus.TIMED_OUT:
                _report_subagent_usage(runtime, result)
                await aemit_custom_event(
                    {
                        "type": "task_timed_out",
                        **event_identity,
                        "error": result.error,
                        "usage": usage,
                        "model_name": effective_model,
                    },
                    writer=writer,
                )
                logger.warning(f"[trace={trace_id}] Task {tool_call_id} timed out: {result.error}")
                _supervise_terminal_usage_tail(
                    runtime,
                    execution_id,
                    trace_id,
                    _TERMINAL_USAGE_TAIL_POLLS,
                    result,
                )
                cleanup_background_task(execution_id)
                return result_command(
                    tool_call_id=tool_call_id,
                    status="timed_out",
                    error=result.error,
                    model_name=effective_model,
                    usage=usage,
                    tool_receipts=getattr(result, "tool_receipts", None),
                    source_messages=getattr(result, "ai_messages", None),
                )

            # Still running, wait before next poll
            await asyncio.sleep(_SUBAGENT_POLL_INTERVAL_SECONDS)
            poll_count += 1

            # Polling timeout as a safety net (in case thread pool timeout doesn't work)
            # Set to queue wait + execution timeout + 60s buffer, in 5s poll intervals
            # This catches edge cases where the background task gets stuck
            if poll_count > max_poll_count:
                result = get_background_task_result(execution_id)
                if result is None:
                    continue
                # Report the window this poller actually waited: the execution
                # timeout alone understates it by the whole queue allowance.
                timeout_minutes = int(max_poll_count * _SUBAGENT_POLL_INTERVAL_SECONDS // 60)
                message = f"Task polling timed out after {timeout_minutes} minutes. This may indicate the background task is stuck. Status: {result.status.value}"
                # Use the executor's terminal write to decide the race before
                # emitting an event. If it already finished, handle its result.
                if not result.try_set_terminal(SubagentStatus.TIMED_OUT, error=message):
                    continue
                request_cancel_background_task(execution_id)
                logger.error(f"[trace={trace_id}] Task {tool_call_id} polling timed out after {poll_count} polls (should have been caught by thread pool timeout)")
                _report_subagent_usage(runtime, result)
                usage = _summarize_usage(getattr(result, "token_usage_records", None))
                await aemit_custom_event(
                    {
                        "type": "task_timed_out",
                        **event_identity,
                        "usage": usage,
                        "model_name": effective_model,
                    },
                    writer=writer,
                )
                # Keep the entry until the background execution settles and
                # deferred cleanup can report its final usage.
                _schedule_deferred_subagent_cleanup(runtime, execution_id, trace_id, _cleanup_poll_budget(config.timeout_seconds))
                return result_command(
                    tool_call_id=tool_call_id,
                    status="polling_timed_out",
                    error=message,
                    model_name=effective_model,
                    usage=usage,
                    tool_receipts=getattr(result, "tool_receipts", None),
                    source_messages=getattr(result, "ai_messages", None),
                )
    except asyncio.CancelledError:
        # Signal the background subagent thread to stop cooperatively, then
        # wait for the terminal result so the final token usage snapshot is
        # reported to the parent RunJournal before the parent worker persists
        # get_completion_data(). A failure here must not replace the
        # CancelledError that is already in flight.
        try:
            request_cancel_background_task(execution_id)
        except Exception:
            logger.warning(
                f"[trace={trace_id}] Failed to request cancellation for background task {execution_id} during unwind",
                exc_info=True,
            )
        await _finalize_interrupted_subagent(runtime, execution_id, trace_id, _cleanup_poll_budget(config.timeout_seconds))
        raise
    except Exception:
        # Unexpected poller failure (emit error, status-lookup bug, writer
        # failure, ...). Mirror the cancellation unwind: stop the subagent
        # cooperatively, report its final usage, and remove the registry entry —
        # synchronously when it already reached terminal, otherwise via
        # deferred cleanup pinned to the process-owned subagent loop so it
        # survives asyncio.run() teardown on the synchronous tool path. The
        # unwind is bounded by a short grace period (not the full execution
        # timeout) and never lets a failing status accessor or cancellation
        # request replace the original exception.
        try:
            request_cancel_background_task(execution_id)
        except Exception:
            logger.warning(
                f"[trace={trace_id}] Failed to request cancellation for background task {execution_id} during unwind",
                exc_info=True,
            )
        await _finalize_interrupted_subagent(runtime, execution_id, trace_id, _cleanup_poll_budget(config.timeout_seconds), grace_seconds=_UNEXPECTED_EXIT_GRACE_SECONDS)
        current_task = asyncio.current_task()
        if current_task is not None and current_task.cancelling():
            # A graph-node cancellation landed inside the grace wait and was
            # absorbed by the shared unwind (its never-raise contract catches
            # CancelledError so the deferred-cleanup attachment still runs).
            # Honour it here rather than reporting a tool failure: the node
            # must end as an interrupted run, not a failed tool call.
            raise asyncio.CancelledError
        raise
    finally:
        try:
            if pin_heartbeat is not None:
                from deerflow.subagents.batch_service import _stop_pin_heartbeat

                _stop_pin_heartbeat(pin_heartbeat)
            await _release_task_view_pin(view_pin, execution_id=execution_id, result=pinned_result)
        finally:
            if middleware_recorder is not None:
                await middleware_recorder.aclose()
