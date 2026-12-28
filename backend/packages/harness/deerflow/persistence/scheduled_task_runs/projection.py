"""Parent projection and launch accounting under the scheduled-task row lock."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from sqlalchemy.orm.attributes import flag_modified

from deerflow.scheduler.schedules import cron_cursor_local, fixed_cron_time, pauses_unschedulable, saved_cron_day, stored_next_run_at
from deerflow.utils.time import coerce_iso

if TYPE_CHECKING:
    from deerflow.persistence.scheduled_task_runs.model import ScheduledTaskRunRow
    from deerflow.persistence.scheduled_tasks.model import ScheduledTaskRow

logger = logging.getLogger(__name__)


async def set_next_run(task: ScheduledTaskRow, next_at: datetime | None, *, rescheduled: bool = False, protect_terminal: bool = False) -> None:
    """Write both halves of the cursor together, preserving a trial or no-op edit."""
    # A manual trial on a completed task echoes None. Its renewal date
    # must survive that no-op just like an active task's pending instant.
    if not rescheduled and coerce_iso(next_at) == coerce_iso(task.next_run_at):
        return
    local = None
    if next_at is not None and task.schedule_type == "cron":
        clock = fixed_cron_time(task.schedule_spec)
        if clock is not None:
            # A fast completion can exhaust the limit before the launch returns.
            if protect_terminal and task.status == "completed":
                return
            # A cold ZoneInfo lookup reads from disk. Keep the ORM row on the event loop.
            local = await asyncio.to_thread(cron_cursor_local, clock, task.timezone, next_at)
    task.next_run_at = next_at
    task.cron_cursor_local = local


def cron_resume_day(task: ScheduledTaskRow) -> date | None:
    """Earliest eligible local day, even if a paused cursor is now overdue."""
    if task.schedule_type != "cron" or (clock := fixed_cron_time(task.schedule_spec)) is None:
        return None
    if task.next_run_at is not None:
        return saved_cron_day(task.next_run_at, task.cron_cursor_local, clock)
    # A limit leaves just a date. An older writer may have cleared the
    # UTC instant and left a stale timestamp, which cannot prove the day.
    value = task.cron_cursor_local
    if isinstance(value, str) and len(value) == 10:
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def finish_schedule(task: ScheduledTaskRow) -> None:
    """Clear the instant at a limit, retaining the first eligible day for renewal."""
    if task.next_run_at is None:
        return
    day = cron_resume_day(task)
    task.next_run_at = None
    task.cron_cursor_local = day.isoformat() if day is not None else None


def is_fixed_cron_occurrence(task: ScheduledTaskRow | None, occurrence: ScheduledTaskRunRow) -> bool:
    return task is not None and occurrence.trigger == "scheduled" and task.schedule_type == "cron" and fixed_cron_time(task.schedule_spec) is not None


def has_later_cron_cursor(task: ScheduledTaskRow, occurrence: ScheduledTaskRunRow) -> bool:
    """A scheduled launch could only claim a cursor due by scheduled_for.

    Queue expiry may have advanced it under different zone rules. Neither
    recovery nor the original launch response owns that next occurrence,
    even if it has since become overdue.
    """
    due = task.next_run_at
    if due is None or not is_fixed_cron_occurrence(task, occurrence):
        return False
    admitted = occurrence.scheduled_for
    if due.tzinfo is None:
        due = due.replace(tzinfo=UTC)
    if admitted.tzinfo is None:
        admitted = admitted.replace(tzinfo=UTC)
    return due > admitted


async def advance_schedule(task: ScheduledTaskRow, occurrence: ScheduledTaskRunRow, *, now: datetime) -> str | None:
    """Apply the same cursor transition as a launch when projecting a stored occurrence."""
    if has_later_cron_cursor(task, occurrence):
        return None
    next_at, error = await asyncio.to_thread(
        stored_next_run_at,
        task.schedule_type,
        task.schedule_spec,
        task.timezone,
        now=now,
        previous=task.next_run_at,
        previous_local=task.cron_cursor_local,
    )
    await set_next_run(task, next_at)
    return error


def can_project(task: ScheduledTaskRow, occurrence: ScheduledTaskRunRow) -> bool:
    """Keep unsequenced history best-effort until a sequenced run is admitted."""
    if occurrence.occurrence_seq is None:
        return task.last_occurrence_seq == 0
    return occurrence.occurrence_seq == task.last_occurrence_seq


def run_metadata_matches_occurrence(metadata: object, occurrence_id: str) -> bool:
    """Whether stored run metadata links to this occurrence or carries no link.

    The column is JSON: a manual or legacy write can leave a non-object value.
    Treat that as no link so the caller's status and lease checks still decide;
    it must never fail every recovery pass on the row. This is only enough for
    a run id recorded directly on the occurrence; a parent hint needs
    ``run_metadata_links_occurrence``.
    """
    linked = metadata.get("scheduled_task_run_id") if isinstance(metadata, dict) else None
    return linked is None or linked == occurrence_id


def run_metadata_links_occurrence(metadata: object, occurrence_id: str) -> bool:
    """Whether stored run metadata explicitly names this occurrence.

    A parent ``last_run_id`` is a hint from an earlier launch. Malformed or
    unlinked metadata cannot prove the run belongs to the occurrence, so using
    it would finalize a new occurrence from the previous run's outcome.
    """
    return isinstance(metadata, dict) and metadata.get("scheduled_task_run_id") == occurrence_id


def once_run_still_scheduled(task: ScheduledTaskRow, occurrence: ScheduledTaskRunRow) -> bool:
    """Whether a ``once`` task's own run is still ahead of this trial.

    A manual trigger is a trial ("Run once now"): launched before the run
    time it must not consume that run, so the parent keeps its status rather
    than taking the once outcome. ``next_run_at`` holds the run time only
    while it was still ahead at the trial's launch; the launch write (or the
    projection repairing it) clears it otherwise. Always False for a recurring
    task, whose ``next_run_at`` is set between runs. The launch path, which
    has no occurrence row yet, encodes the same rule in
    ``ScheduledTaskService._task_status_for_launch``.
    """
    return task.schedule_type == "once" and occurrence.trigger == "manual" and task.next_run_at is not None


def account_launch(task: ScheduledTaskRow, occurrence: ScheduledTaskRunRow, run_id: str) -> bool:
    """Count a proven launch once, in the same transaction as its marker.

    Migrated NULL markers retain the old last_run_id inference for their first
    repair; historical accounting cannot be reconstructed from occurrence times.
    """
    if occurrence.launch_accounted is True:
        return False
    legacy = occurrence.launch_accounted is None
    occurrence.launch_accounted = True
    if legacy and task.last_run_id == run_id:
        return False
    task.run_count += 1
    # A stale occurrence may change the count, but not the current projection's
    # timestamp. Callers that also project a result explicitly set updated_at.
    flag_modified(task, "updated_at")
    return True


def pause_unschedulable(task: ScheduledTaskRow, schedule_error: str | None) -> None:
    """Pause a recurring task whose stored schedule no longer computes.

    Its cursor is already cleared, so nothing would claim it again; the pause
    and ``last_error`` say why. See ``stored_next_run_at``.
    """
    if not pauses_unschedulable(task.schedule_type, task.status, schedule_error):
        return
    logger.warning("Paused scheduled task %s: %s", task.id, schedule_error)
    task.status = "paused"
    task.last_error = schedule_error
