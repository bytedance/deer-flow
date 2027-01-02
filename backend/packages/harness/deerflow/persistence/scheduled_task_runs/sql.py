from __future__ import annotations

import logging
import operator
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, literal, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from deerflow.persistence.run import RunRepository
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.scheduled_task_runs.finalization import FinalizationObserver, end_condition_reached, finalize_occurrence, finish_task_at_end_condition, is_host_pause_marker, utc
from deerflow.persistence.scheduled_task_runs.model import ScheduledTaskRunRow
from deerflow.persistence.scheduled_task_runs.projection import (
    account_launch,
    advance_schedule,
    can_project,
    is_fixed_cron_occurrence,
    once_run_still_scheduled,
    pause_unschedulable,
    run_metadata_links_occurrence,
    run_metadata_matches_occurrence,
)
from deerflow.persistence.scheduled_tasks.model import (
    ACTIVE_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
    ScheduledTaskRow,
    ScheduledTaskRunStatus,
)
from deerflow.runtime.events.terminal import RecoveryTerminalPublisher, RecoveryTerminalTarget
from deerflow.scheduler.host_notes import RUN_ERROR_END_REACHED
from deerflow.scheduler.schedules import should_advance_schedule_cursor
from deerflow.utils.time import coerce_iso

logger = logging.getLogger(__name__)

EXECUTING_RUN_STATUSES: tuple[str, ...] = ("launching", "running")
_SCHEDULER_BUDGET_LOCK_KEY = 4694001


def _has_same_thread_blocker(candidate: type[ScheduledTaskRunRow], *, created_after: datetime | None):
    other = aliased(ScheduledTaskRunRow)
    queued_predecessor = and_(
        other.status == "queued",
        or_(other.created_at < candidate.created_at, and_(other.created_at == candidate.created_at, other.id < candidate.id)),
    )
    if created_after is not None:
        queued_predecessor = and_(queued_predecessor, other.created_at > created_after)
    return select(other.id).where(other.thread_id == candidate.thread_id, or_(other.status.in_(EXECUTING_RUN_STATUSES), queued_predecessor)).exists()


def _launch_lease_time(session: AsyncSession, *, seconds_from_now: int = 0):
    if session.get_bind().dialect.name == "postgresql":
        return func.clock_timestamp() + timedelta(seconds=seconds_from_now)
    # Match SQLAlchemy's six fractional digits for SQLite timestamp comparisons.
    return func.strftime("%Y-%m-%d %H:%M:%f000", "now", f"{seconds_from_now} seconds")


async def _launch_lease_is_alive(session: AsyncSession, expires_at: datetime | None) -> bool:
    if expires_at is None:
        return False
    # Read the database clock after acquiring the occurrence lock.
    return (await session.execute(select(literal(expires_at) >= _launch_lease_time(session)))).scalar_one()


def _lease_is_alive(lease_expires_at: datetime | None, *, now: datetime, grace_seconds: int) -> bool:
    if lease_expires_at is None:
        return False
    if lease_expires_at.tzinfo is None:
        lease_expires_at = lease_expires_at.replace(tzinfo=UTC)
    return lease_expires_at >= now - timedelta(seconds=grace_seconds)


_SUMMARY_MAX_CHARS = 160
_MARKDOWN_PREFIX = re.compile(r"^(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+[.)]\s+)+")
_MARKDOWN_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MARKDOWN_MARKERS = re.compile(r"(\*\*|__|~~|`+)")
# The label of a backtick fence cannot contain a backtick: ```word``` is inline code.
_CODE_FENCE = re.compile(r"^(?:`{3,}[^`]*|~{3,}.*)$")
# A reply inside one of these blocks is still prose. Any other label names code or data.
_PROSE_LABELS = frozenset({"", "markdown", "md"})
_QUOTE_PREFIX = re.compile(r"^(?:>\s*)+")
# Strings are matched whole, so that a bracket inside one does not count.
_JSON_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"?|[{}\[\]]')
_LIST_ITEM = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_TASK_CHECKBOX = re.compile(r"^\[[ xX]\]\s*")
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef]")


def _without_prefix(line: str) -> str:
    """The line without its list, heading or quote prefix and without a task checkbox."""
    return _TASK_CHECKBOX.sub("", _MARKDOWN_PREFIX.sub("", line.strip()))


def _fence_label(line: str) -> str | None:
    """The label of a code fence line ("" when it has none), or None for any other line."""
    text = _without_prefix(line)
    return text.lstrip("`~ ").partition(" ")[0].lower() if _CODE_FENCE.match(text) else None


def _summary_line(line: str) -> str:
    """One reply line as plain text: no list/heading/quote prefix, checkbox, links or emphasis markers.

    A code fence line gives an empty string, with or without a label.
    """
    if _fence_label(line) is not None:
        return ""
    text = _without_prefix(line)
    text = _MARKDOWN_MARKERS.sub("", _MARKDOWN_LINK.sub(r"\1", text)).strip()
    if text.startswith(("*", "_")) and text.endswith(("*", "_")) and len(text) > 2:
        text = text[1:-1].strip()
    return text


def _lead_in_items(lines: list[str]) -> list[str]:
    """The list that follows a lead-in line ("Two items are still open:"), as plain text.

    Blank lines before and between items are skipped; the first other line ends the list.
    """
    items: list[str] = []
    for line in lines:
        if not line.strip():
            continue
        if not _LIST_ITEM.match(line.strip()):
            break
        item = _summary_line(line)
        if item:
            items.append(item)
    return items


def _json_value(lines: list[str]) -> str:
    """The JSON value that opens ``lines``, on one line and with its text unchanged.

    It ends at its closing bracket. The stored reply can be cut off before that
    bracket, so the value is not parsed. It then ends at the next code fence or
    with the reply.
    """
    parts: list[str] = []
    depth = 0
    for line in lines:
        if _fence_label(line) is not None:
            break
        text = _QUOTE_PREFIX.sub("", line.strip())
        for token in _JSON_TOKEN.finditer(text):
            if token[0] in "{[":
                depth += 1
            elif token[0] in "}]":
                depth -= 1
                if depth == 0:
                    return " ".join([*parts, text[: token.end()]])
        if text:
            parts.append(text)
    return " ".join(parts)


def run_summary(last_ai_message: str | None, *, include_code: bool = False) -> str | None:
    """One readable line from the agent's final reply, without markdown markers.

    It is the reply's first non-empty line, not counting code fences. When that
    line only introduces a list (it ends with ":" or "："), the list items follow
    it, joined with "；" for CJK text and "; " otherwise, so the line still says
    something. The result is capped at ``_SUMMARY_MAX_CHARS`` with an ellipsis.

    A reply can also open with code: a block whose label is not in
    ``_PROSE_LABELS``, or pretty-printed JSON. It has a summary only with
    ``include_code``. The text is then kept as it is, and of JSON only the
    first value is used. The run history sets the flag. IM notices do not,
    because their redaction still misses keys such as ``"password"`` and
    ``DB_PASSWORD`` (issue #9606).
    """
    if not isinstance(last_ai_message, str):
        return None
    lines = last_ai_message.splitlines()
    is_code = False
    for index, line in enumerate(lines):
        if (label := _fence_label(line)) is not None:
            is_code = label not in _PROSE_LABELS
            continue
        text = _QUOTE_PREFIX.sub("", line.strip()) if is_code else _summary_line(line)
        if not (text and set(text) - set("-*_=|: ")):
            continue
        if not set(text) - set("{["):
            # Pretty-printed JSON: the opening bracket alone says nothing.
            is_code = True
            text = _json_value([text, *lines[index + 1 :]])
        elif text.endswith((":", "：")) and not is_code:
            items = _lead_in_items(lines[index + 1 :])
            if items:
                if _CJK.search(text):
                    # "：" needs no space after it; an ASCII ":" does.
                    text = f"{text}{' ' if text.endswith(':') else ''}{'；'.join(items)}"
                else:
                    text = f"{text} {'; '.join(items)}"
        if is_code and not include_code:
            return None
        return text if len(text) <= _SUMMARY_MAX_CHARS else text[: _SUMMARY_MAX_CHARS - 1].rstrip() + "…"
    return None


def run_number_expression(outer: Any):
    """SQL expression numbering automatic runs exactly like the safety cap counts them.

    A launch-accounted scheduled row is number N when N accounted scheduled
    rows of its task have ``occurrence_seq <=`` its own. A launching/running
    row not yet accounted gets the number it will have (accounted-before + 1),
    so the launch-time number and the history number agree. Manual,
    unsequenced and never-launched rows have no number.
    """
    inner = aliased(ScheduledTaskRunRow)

    def accounted(compare):
        condition = and_(inner.task_id == outer.task_id, inner.trigger == "scheduled", inner.launch_accounted.is_(True), compare(inner.occurrence_seq, outer.occurrence_seq))
        return select(func.count()).select_from(inner).where(condition).correlate(outer).scalar_subquery()

    sequenced = and_(outer.trigger == "scheduled", outer.occurrence_seq.is_not(None))
    return case(
        (and_(sequenced, outer.launch_accounted.is_(True)), accounted(operator.le)),
        (and_(sequenced, outer.status.in_(("launching", "running"))), accounted(operator.lt) + 1),
        else_=None,
    )


class ActiveScheduledRunConflict(Exception):
    """A concurrent dispatch already holds the task's active-occurrence slot.

    Coordinated admission serializes on the parent task before inserting the
    queue row. The partial unique index remains the database backstop for
    direct repository callers and legacy interleavings. Both paths surface the
    same domain exception without coupling the service to SQLAlchemy errors.
    """

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        super().__init__(f"scheduled task {task_id!r} already has an active run")


class ScheduledTaskAdmissionRejected(Exception):
    """The parent task changed or disappeared before queue admission."""

    def __init__(self, task_id: str, *, reason: str) -> None:
        self.task_id = task_id
        self.reason = reason
        super().__init__(f"scheduled task {task_id!r} admission rejected: {reason}")


class ScheduledTaskRunRepository:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        run_repository: RunRepository | None = None,
        recovery_terminal_publisher: RecoveryTerminalPublisher | None = None,
    ) -> None:
        self._sf = session_factory
        self._run_repository = run_repository or RunRepository(session_factory)
        self._recovery_terminal_publisher = recovery_terminal_publisher
        self._finalization_observer: FinalizationObserver | None = None
        # Occurrences whose startup repair failed, with the launch-claim
        # generation observed at the scan. Nothing later in a single-instance
        # poll revisits a ``running`` occurrence whose durable run is missing,
        # so the service retries these exact identities while the generation
        # still matches.
        self._startup_recovery_pending: list[tuple[str, str, int]] = []

    def set_finalization_observer(self, callback: FinalizationObserver | None) -> None:
        self._finalization_observer = callback

    @staticmethod
    def _row_to_dict(row: ScheduledTaskRunRow) -> dict[str, Any]:
        data = row.to_dict(exclude={"occurrence_seq", "launch_accounted"})
        if row.status == "launching" and row.run_id is None:
            # A claim's tentative start is not yet proof of a launch.
            data["started_at"] = None
        for key in (
            "scheduled_for",
            "lease_expires_at",
            "started_at",
            "finished_at",
            "created_at",
        ):
            if data.get(key) is not None:
                data[key] = coerce_iso(data[key])
        return data

    @staticmethod
    async def _lock_task(session: AsyncSession, task_id: str) -> ScheduledTaskRow | None:
        # SQLite ignores SELECT ... FOR UPDATE. Touch the parent first so its
        # single-writer lock provides the same serialization point used by
        # Postgres row locking for admission, mutation, pause, and delete.
        if session.get_bind().dialect.name == "sqlite":
            await session.execute(update(ScheduledTaskRow).where(ScheduledTaskRow.id == task_id).values(updated_at=ScheduledTaskRow.updated_at))
        return await session.get(ScheduledTaskRow, task_id, with_for_update=True)

    @staticmethod
    def _associate_scheduled_run(
        row: ScheduledTaskRunRow,
        candidate: RunRow,
    ) -> None:
        """Fill launch bookkeeping that the durable run already proves."""
        row.run_id = candidate.run_id
        if row.started_at is None:
            row.started_at = candidate.created_at

    @staticmethod
    async def _associate_task_with_run(
        task: ScheduledTaskRow | None,
        row: ScheduledTaskRunRow,
        candidate: RunRow,
    ) -> None:
        """Repair the parent update if launch committed before bookkeeping."""
        if task is None:
            return
        account_launch(task, row, candidate.run_id)
        if task.last_run_id == candidate.run_id or not can_project(task, row):
            return
        # Match completion's projection even if the run store's clock falls
        # on the other side of a cron slot from the recorded launch attempt.
        launched_at = utc(row.started_at if row.started_at is not None and is_fixed_cron_occurrence(task, row) else candidate.created_at)
        task.last_run_at = launched_at
        task.last_run_id = candidate.run_id
        task.last_thread_id = row.thread_id
        # A manual recurring run is an extra trial. Keep the task's existing
        # cadence while repairing launch bookkeeping after a crash.
        schedule_error = None
        if should_advance_schedule_cursor(task.schedule_type, trigger=row.trigger):
            schedule_error = await advance_schedule(task, row, now=launched_at)
        task.lease_owner = None
        task.lease_expires_at = None
        task.updated_at = datetime.now(UTC)
        # A trial ahead of a once task's run time is projected like a
        # recurring task's run, so the once run stays scheduled.
        if task.schedule_type == "once" and not once_run_still_scheduled(task, row):
            if candidate.status == "success":
                task.status = "completed"
                task.last_error = None
            elif candidate.status in {"error", "timeout"}:
                task.status = "failed"
                task.last_error = candidate.error
            elif candidate.status == "interrupted":
                task.status = "cancelled"
                task.last_error = candidate.error
            else:
                task.status = "running"
                task.last_error = None
        elif not (row.trigger == "manual" and task.status == "paused"):
            task.status = "enabled"
            task.last_error = candidate.error if candidate.status in {"error", "timeout", "interrupted"} else None
        pause_unschedulable(task, schedule_error)

    async def create(
        self,
        *,
        run_record_id: str,
        task_id: str,
        thread_id: str,
        scheduled_for: datetime,
        trigger: str,
        status: str,
        coordinate_with_task: bool = False,
        expected_task_user_id: str | None = None,
        expected_task_status: str | None = None,
        expected_task_updated_at: datetime | str | None = None,
        expected_task_lease_owner: str | None = None,
        release_task_lease_status: str | None = None,
    ) -> dict[str, Any]:
        row = ScheduledTaskRunRow(
            id=run_record_id,
            task_id=task_id,
            thread_id=thread_id,
            scheduled_for=scheduled_for,
            trigger=trigger,
            status=status,
            launch_accounted=False,
            created_at=datetime.now(UTC),
        )
        async with self._sf() as session:
            # Every occurrence with a parent participates in the same DB
            # ordering, including terminal records and uncoordinated callers.
            task = await self._lock_task(session, task_id)
            if coordinate_with_task:
                if task is None or (expected_task_user_id is not None and task.user_id != expected_task_user_id):
                    await session.rollback()
                    raise ScheduledTaskAdmissionRejected(task_id, reason="not_found")
                if expected_task_lease_owner is not None:
                    if task.lease_owner != expected_task_lease_owner:
                        await session.rollback()
                        raise ScheduledTaskAdmissionRejected(task_id, reason="stale")
                else:
                    if expected_task_status is not None and task.status != expected_task_status:
                        await session.rollback()
                        raise ScheduledTaskAdmissionRejected(task_id, reason="stale")
                    if expected_task_updated_at is not None and coerce_iso(task.updated_at) != coerce_iso(expected_task_updated_at):
                        await session.rollback()
                        raise ScheduledTaskAdmissionRejected(task_id, reason="stale")
                if trigger == "scheduled" and await end_condition_reached(session, task, now=scheduled_for):
                    # The row being admitted is never persisted, so this is an
                    # idle finish (no occurrence anchor).
                    await finish_task_at_end_condition(session, task, occurrence=None, now=scheduled_for, observer=self._finalization_observer)
                    await session.commit()
                    raise ScheduledTaskAdmissionRejected(task_id, reason="ended")
                active_status = await session.scalar(
                    select(ScheduledTaskRunRow.status)
                    .where(
                        ScheduledTaskRunRow.task_id == task_id,
                        ScheduledTaskRunRow.status.in_(ACTIVE_RUN_STATUSES),
                    )
                    .limit(1)
                )
                if active_status is not None:
                    await session.rollback()
                    raise ActiveScheduledRunConflict(task_id)
            if task is not None:
                row.goal_objective = task.goal_objective
                row.occurrence_seq = await session.scalar(
                    update(ScheduledTaskRow)
                    .where(ScheduledTaskRow.id == task_id)
                    .values(
                        last_occurrence_seq=ScheduledTaskRow.last_occurrence_seq + 1,
                        # Sequence allocation is not a user-visible task edit.
                        updated_at=ScheduledTaskRow.updated_at,
                    )
                    .returning(ScheduledTaskRow.last_occurrence_seq)
                )
            session.add(row)
            if coordinate_with_task and task is not None and release_task_lease_status is not None:
                task.status = release_task_lease_status
                task.lease_owner = None
                task.lease_expires_at = None
                task.updated_at = datetime.now(UTC)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                # A primary-key/sequence conflict is not necessarily an active
                # slot conflict. Preserve the database error unless an active
                # occurrence actually exists after rollback.
                if status in ACTIVE_RUN_STATUSES and await session.scalar(select(ScheduledTaskRunRow.id).where(ScheduledTaskRunRow.task_id == task_id, ScheduledTaskRunRow.status.in_(ACTIVE_RUN_STATUSES)).limit(1)):
                    raise ActiveScheduledRunConflict(task_id) from None
                raise
            await session.refresh(row)
            return self._row_to_dict(row)

    async def request_stop(self, task_run_id: str, *, task_id: str, run_id: str, user_id: str) -> bool:
        async with self._sf() as session:
            task = await self._lock_task(session, task_id)
            row = await session.get(ScheduledTaskRunRow, task_run_id, with_for_update=True)
            if task is None or task.user_id != user_id or row is None or row.task_id != task_id or row.status not in {"launching", "running"} or row.run_id not in (None, run_id):
                return False
            durable = await session.get(RunRow, run_id)
            metadata = durable.metadata_json if durable is not None else {}
            if (
                durable is None
                or durable.user_id != user_id
                or durable.thread_id != row.thread_id
                or durable.status not in {"pending", "running"}
                or metadata.get("scheduled_task_id") != task_id
                or metadata.get("scheduled_task_run_id") != task_run_id
            ):
                return False
            row.stop_requested_run_id = run_id
            await session.commit()
            return True

    async def previous_occurrence(self, task_id: str, *, before_task_run_id: str) -> dict[str, Any] | None:
        async with self._sf() as session:
            current = await session.get(ScheduledTaskRunRow, before_task_run_id)
            if current is None or current.task_id != task_id:
                return None
            query = select(ScheduledTaskRunRow).where(ScheduledTaskRunRow.task_id == task_id, ScheduledTaskRunRow.id != before_task_run_id, ScheduledTaskRunRow.run_id.is_not(None))
            if current.occurrence_seq is not None:
                query = query.where(ScheduledTaskRunRow.occurrence_seq < current.occurrence_seq).order_by(ScheduledTaskRunRow.occurrence_seq.desc())
            else:
                sequenced = await session.scalar(select(ScheduledTaskRunRow.id).where(ScheduledTaskRunRow.task_id == task_id, ScheduledTaskRunRow.occurrence_seq.is_not(None)).limit(1))
                if sequenced is not None:
                    return None
                query = query.where(ScheduledTaskRunRow.created_at <= current.created_at).order_by(ScheduledTaskRunRow.created_at.desc(), ScheduledTaskRunRow.scheduled_for.desc(), ScheduledTaskRunRow.id.desc())
            previous = await session.scalar(query.limit(1))
            return self._row_to_dict(previous) if previous is not None else None

    async def _finalize_recovered(self, session: AsyncSession, task: ScheduledTaskRow | None, row: ScheduledTaskRunRow, candidate: RunRow | None, *, error: str, now: datetime) -> bool:
        if candidate is not None:
            self._associate_scheduled_run(row, candidate)
        if candidate is not None and candidate.status == "success":
            status, outcome_error = "success", None
        elif candidate is not None and candidate.status in {"error", "timeout"}:
            status, outcome_error = "failed", candidate.error
        else:
            status, outcome_error = "interrupted", candidate.error if candidate is not None else None
            outcome_error = outcome_error or error
        return await finalize_occurrence(
            session,
            task,
            row,
            status=status,
            error=outcome_error,
            finished_at=now,
            run_id=candidate.run_id if candidate is not None else row.run_id,
            goal_verdict=candidate.goal_verdict if candidate is not None else None,
            observer=self._finalization_observer,
        )

    async def list_by_task(
        self,
        task_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
        status: ScheduledTaskRunStatus | None = None,
    ) -> list[dict[str, Any]]:
        """Page of a task's occurrences, newest first.

        Each row adds ``run_number`` (see ``run_number_expression``),
        ``total_tokens`` of the launched run (None when nothing launched) and
        ``summary``: the first line of the agent's final reply. The goal
        evaluator's reason is deliberately not the summary; it stays in
        ``goal_verdict``.
        """
        # Pick the page before counting launches for each row. Otherwise SQLite
        # can run the correlated count for every occurrence it considers while sorting.
        order = (ScheduledTaskRunRow.created_at.desc(), ScheduledTaskRunRow.id.desc())
        ids = select(ScheduledTaskRunRow.id).where(ScheduledTaskRunRow.task_id == task_id)
        if status is not None:
            ids = ids.where(ScheduledTaskRunRow.status == status)
        page = ids.order_by(*order).limit(limit).offset(offset).subquery()
        number = run_number_expression(ScheduledTaskRunRow).label("run_number")
        stmt = select(ScheduledTaskRunRow, number, RunRow.total_tokens, RunRow.last_ai_message).join(page, page.c.id == ScheduledTaskRunRow.id)
        stmt = stmt.outerjoin(RunRow, RunRow.run_id == ScheduledTaskRunRow.run_id).order_by(*order)
        async with self._sf() as session:
            result = await session.execute(stmt)
            rows = []
            for row, run_number, total_tokens, last_ai_message in result.all():
                data = self._row_to_dict(row)
                data["run_number"] = int(run_number) if run_number is not None else None
                data["total_tokens"] = int(total_tokens) if total_tokens is not None else None
                data["summary"] = run_summary(last_ai_message, include_code=True)
                rows.append(data)
            return rows

    async def run_number(self, task_run_id: str) -> int | None:
        """The automatic-run number of one occurrence (None for trials and never-launched rows)."""
        stmt = select(run_number_expression(ScheduledTaskRunRow)).where(ScheduledTaskRunRow.id == task_run_id)
        async with self._sf() as session:
            value = (await session.execute(stmt)).scalar()
        return int(value) if value is not None else None

    async def task_ids_for_thread(self, thread_id: str, *, user_id: str) -> list[str]:
        """Ids of the owner's tasks that ran an occurrence in this conversation."""
        stmt = select(ScheduledTaskRunRow.task_id).join(ScheduledTaskRow, ScheduledTaskRow.id == ScheduledTaskRunRow.task_id).where(ScheduledTaskRunRow.thread_id == thread_id, ScheduledTaskRow.user_id == user_id).distinct()
        async with self._sf() as session:
            return sorted((await session.execute(stmt)).scalars())

    async def count_active_runs(self) -> int:
        """Count launch claims and live runs; waiting rows do not consume slots."""
        stmt = select(func.count()).select_from(ScheduledTaskRunRow).where(ScheduledTaskRunRow.status.in_(EXECUTING_RUN_STATUSES))
        async with self._sf() as session:
            result = await session.execute(stmt)
            return int(result.scalar() or 0)

    async def list_queued_runs(
        self,
        *,
        limit: int,
        per_user_max_concurrent_runs: int = 0,
        created_after: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """The next bounded drain batch, fair to task owners (see ``_fair_queue_statement``)."""
        stmt = self._fair_queue_statement(
            limit=limit,
            per_user_max_concurrent_runs=per_user_max_concurrent_runs,
            created_after=created_after,
        )
        async with self._sf() as session:
            result = await session.execute(stmt)
            return [self._row_to_dict(row) for row in result.scalars()]

    @staticmethod
    def _fair_queue_statement(
        *,
        limit: int,
        per_user_max_concurrent_runs: int = 0,
        created_after: datetime | None = None,
    ):
        """SELECT for the next bounded drain batch, fair to task owners.

        Only same-thread FIFO heads are eligible. Any running or launching
        occurrence on the thread blocks all waiting rows. Queued rows
        at or before ``created_after`` are due for timeout and are excluded before
        FIFO checks, owner ranking, and the batch limit.
        Eligible rows are ranked within their owner by
        ``attempt_count, created_at, id`` and the batch is ordered by that rank
        first, so every owner's head comes before any owner's second row: one
        owner's backlog cannot fill the batch. With a per-owner cap, an owner
        only contributes as many rows as it has free slots
        (``cap - executing``), and owners already at the cap drop out before
        the limit is applied. With a single owner the order equals the plain
        ``attempt_count, created_at, id`` order.

        Rows whose task is gone (deleted while queued) have no owner. They are
        never launched (the drain marks them interrupted), so the cap does not
        hold them back.
        """
        candidate = aliased(ScheduledTaskRunRow)
        same_thread_blocker = _has_same_thread_blocker(candidate, created_after=created_after)
        executing_run = aliased(ScheduledTaskRunRow)
        executing_task = aliased(ScheduledTaskRow)
        executing = (
            select(executing_task.user_id.label("owner"), func.count().label("n"))
            .select_from(executing_run)
            .join(executing_task, executing_task.id == executing_run.task_id)
            .where(executing_run.status.in_(EXECUTING_RUN_STATUSES))
            .group_by(executing_task.user_id)
            .subquery("executing")
        )
        owner_task = aliased(ScheduledTaskRow)
        eligible_conditions = [candidate.status == "queued", ~same_thread_blocker]
        if created_after is not None:
            eligible_conditions.append(candidate.created_at > created_after)
        eligible = (
            select(
                candidate.id.label("id"),
                candidate.attempt_count.label("attempt_count"),
                candidate.created_at.label("created_at"),
                owner_task.user_id.label("owner"),
                func.coalesce(executing.c.n, 0).label("owner_executing"),
                func.row_number()
                .over(
                    partition_by=owner_task.user_id,
                    order_by=(candidate.attempt_count.asc(), candidate.created_at.asc(), candidate.id.asc()),
                )
                .label("owner_rank"),
            )
            .select_from(candidate)
            .outerjoin(owner_task, owner_task.id == candidate.task_id)
            .outerjoin(executing, executing.c.owner == owner_task.user_id)
            .where(*eligible_conditions)
            .subquery("eligible")
        )
        stmt = select(ScheduledTaskRunRow).join(eligible, eligible.c.id == ScheduledTaskRunRow.id)
        if per_user_max_concurrent_runs > 0:
            stmt = stmt.where(
                or_(
                    eligible.c.owner.is_(None),
                    eligible.c.owner_rank <= per_user_max_concurrent_runs - eligible.c.owner_executing,
                )
            )
        # Prefer rows that have had fewer launch attempts within an owner. A
        # permanently busy thread therefore cannot monopolize the bounded drain
        # batch, while created_at/id preserve FIFO order among equal attempts.
        return stmt.order_by(
            eligible.c.owner_rank.asc(),
            eligible.c.attempt_count.asc(),
            eligible.c.created_at.asc(),
            eligible.c.id.asc(),
        ).limit(limit)

    async def get_active_run(self, task_id: str) -> dict[str, Any] | None:
        stmt = (
            select(ScheduledTaskRunRow)
            .where(
                ScheduledTaskRunRow.task_id == task_id,
                ScheduledTaskRunRow.status.in_(ACTIVE_RUN_STATUSES),
            )
            .order_by(ScheduledTaskRunRow.created_at.asc(), ScheduledTaskRunRow.id.asc())
            .limit(1)
        )
        async with self._sf() as session:
            row = (await session.execute(stmt)).scalars().first()
            return self._row_to_dict(row) if row is not None else None

    async def claim_queued_run(
        self,
        run_record_id: str,
        *,
        lease_owner: str,
        now: datetime,
        lease_seconds: int,
        global_max_concurrent_runs: int,
        per_user_max_concurrent_runs: int = 0,
        created_after: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Atomically move one waiting row into the lease-fenced launch phase.

        Both budgets are checked under the same database-wide budget lock, so
        the per-owner cap is as atomic across workers and instances as the
        global one. A row rejected by either budget stays ``queued``.

        ``created_after`` is the queue-age cutoff. Rows at or before it are
        due for timeout and must stay waiting even if the timeout sweep failed.
        """
        async with self._sf() as session:
            dialect = session.get_bind().dialect.name
            if dialect == "postgresql":
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_key)"),
                    {"lock_key": _SCHEDULER_BUDGET_LOCK_KEY},
                )
            elif dialect == "sqlite":
                # The budget count below is only meaningful if no peer can
                # claim between it and the UPDATE. A deferred SQLite
                # transaction does not reserve the writer until that UPDATE,
                # which is too late: every claimer would read the same stale
                # count and pass. BEGIN IMMEDIATE takes the writer first, the
                # same reservation _lock_task makes for a parent row, and it
                # serializes claimers in other processes sharing the file too.
                # The claim targets one row, but the budget is global, so this
                # has to be the database-wide writer rather than a row lock.
                await session.execute(text("BEGIN IMMEDIATE"))
            row = await session.get(ScheduledTaskRunRow, run_record_id)
            if row is None:
                return None
            task = await self._lock_task(session, row.task_id)
            row = await session.get(ScheduledTaskRunRow, run_record_id, with_for_update=True, populate_existing=True)
            if row is None or row.status != "queued":
                return None
            if task is not None and row.trigger == "scheduled" and await end_condition_reached(session, task, now=now):
                await finalize_occurrence(session, task, row, status="skipped", error=RUN_ERROR_END_REACHED, finished_at=now, run_id=None, observer=self._finalization_observer)
                # finalize_occurrence already finished a live recurring task
                # (and emitted); this only clears the lease and covers rows
                # that could not project, without emitting twice.
                await finish_task_at_end_condition(session, task, occurrence=row, now=now, observer=self._finalization_observer)
                await session.commit()
                return None
            executing = await session.scalar(select(func.count()).select_from(ScheduledTaskRunRow).where(ScheduledTaskRunRow.status.in_(EXECUTING_RUN_STATUSES)))
            if int(executing or 0) >= global_max_concurrent_runs:
                await session.rollback()
                return None
            if per_user_max_concurrent_runs > 0 and task is not None:
                owner_executing = await session.scalar(
                    select(func.count())
                    .select_from(ScheduledTaskRunRow)
                    .join(ScheduledTaskRow, ScheduledTaskRow.id == ScheduledTaskRunRow.task_id)
                    .where(
                        ScheduledTaskRunRow.status.in_(EXECUTING_RUN_STATUSES),
                        ScheduledTaskRow.user_id == task.user_id,
                    )
                )
                if int(owner_executing or 0) >= per_user_max_concurrent_runs:
                    await session.rollback()
                    return None
            claim_conditions = [
                ScheduledTaskRunRow.id == run_record_id,
                ScheduledTaskRunRow.status == "queued",
                ~_has_same_thread_blocker(ScheduledTaskRunRow, created_after=created_after),
            ]
            if created_after is not None:
                claim_conditions.append(ScheduledTaskRunRow.created_at > created_after)
            # A queued retry can cross another cron slot. If completion wins
            # the race with launch bookkeeping, it needs this attempt's clock
            # before it releases the active slot. Keep scheduled_for as the
            # admission time for queue expiry and late launch reconciliation.
            delayed_cron = is_fixed_cron_occurrence(task, row) and utc(row.scheduled_for) < utc(now)
            # Start the lease in the UPDATE, after any wait for the claim locks.
            claimed = await session.scalar(
                update(ScheduledTaskRunRow)
                .where(*claim_conditions)
                .values(
                    status="launching",
                    started_at=now if delayed_cron else None,
                    lease_owner=lease_owner,
                    lease_expires_at=_launch_lease_time(session, seconds_from_now=lease_seconds),
                    # attempt_count doubles as the launch-claim generation:
                    # late bookkeeping passes it back so a reclaim cannot be
                    # overwritten by an older attempt with the same owner.
                    attempt_count=ScheduledTaskRunRow.attempt_count + 1,
                )
                .returning(ScheduledTaskRunRow)
                .execution_options(populate_existing=True)
            )
            if claimed is None:
                await session.rollback()
                return None
            # Return the generation issued by this UPDATE, even if a peer immediately reclaims it.
            snapshot = self._row_to_dict(claimed)
            await session.commit()
            return snapshot

    async def requeue_claimed_run(
        self,
        run_record_id: str,
        *,
        lease_owner: str,
        error: str | None = None,
        expected_attempt_count: int | None = None,
    ) -> bool:
        async with self._sf() as session:
            conditions = [
                ScheduledTaskRunRow.id == run_record_id,
                ScheduledTaskRunRow.status == "launching",
                ScheduledTaskRunRow.lease_owner == lease_owner,
            ]
            if expected_attempt_count is not None:
                conditions.append(ScheduledTaskRunRow.attempt_count == expected_attempt_count)
            result = await session.execute(
                update(ScheduledTaskRunRow)
                .where(*conditions)
                .values(
                    status="queued",
                    started_at=None,
                    lease_owner=None,
                    lease_expires_at=None,
                    error=error,
                )
            )
            await session.commit()
            return result.rowcount == 1

    async def expire_queued_runs(
        self,
        *,
        created_before: datetime,
        error: str,
        now: datetime,
    ) -> list[dict[str, Any]]:
        """Expire waiting rows and update each parent in one transaction.

        The queued child keeps the task unclaimable until the parent lock is
        held.  Releasing the child slot and advancing the parent in the same
        transaction prevents a peer scheduler from taking a stale due-task
        lease between those two writes.
        """
        async with self._sf() as session:
            candidate_keys = list(
                (
                    await session.execute(
                        select(
                            ScheduledTaskRunRow.id,
                            ScheduledTaskRunRow.task_id,
                        )
                        .where(
                            ScheduledTaskRunRow.status == "queued",
                            ScheduledTaskRunRow.created_at <= created_before,
                        )
                        .order_by(
                            ScheduledTaskRunRow.task_id.asc(),
                            ScheduledTaskRunRow.id.asc(),
                        )
                    )
                ).all()
            )

        expired: list[dict[str, Any]] = []
        for row_id, task_id in candidate_keys:
            try:
                async with self._sf() as session:
                    task = await self._lock_task(session, task_id)
                    row = await session.get(ScheduledTaskRunRow, row_id, with_for_update=True)
                    if row is None or row.status != "queued":
                        await session.rollback()
                        continue

                    row.status = "failed"
                    row.error = error
                    row.finished_at = now
                    row.lease_owner = None
                    row.lease_expires_at = None

                    if task is not None and can_project(task, row):
                        if task.status == "paused":
                            # A concurrent/later pause owns the parent presentation.
                            task.lease_owner = None
                            task.lease_expires_at = None
                        else:
                            schedule_error = None
                            if row.trigger == "manual":
                                task_status = task.status or "enabled"
                            else:
                                schedule_error = await advance_schedule(task, row, now=now)
                                task_status = "failed" if task.schedule_type == "once" else "enabled"
                            task.status = task_status
                            task.last_thread_id = row.thread_id
                            task.last_error = error
                            task.lease_owner = None
                            task.lease_expires_at = None
                            pause_unschedulable(task, schedule_error)
                        task.updated_at = datetime.now(UTC)

                    await session.commit()
                    expired.append(self._row_to_dict(row))
            except Exception:
                # The session above rolls back this row's uncommitted changes.
                # Keep the remaining candidates eligible for this pass instead
                # of letting one damaged parent block every queue-timeout write.
                logger.exception(
                    "Failed to expire queued scheduled occurrence %s; continuing with the remaining queue",
                    row_id,
                )
        return expired

    async def fail_launching_run(
        self,
        run_record_id: str,
        *,
        task_id: str,
        lease_owner: str,
        error: str,
        now: datetime,
        expected_attempt_count: int | None = None,
    ) -> bool:
        """Fail a claimed launch and update its parent without a release gap."""
        async with self._sf() as session:
            task = await self._lock_task(session, task_id)
            row = await session.get(ScheduledTaskRunRow, run_record_id, with_for_update=True)
            if row is None or row.task_id != task_id or row.status != "launching" or row.lease_owner != lease_owner:
                await session.rollback()
                return False
            if expected_attempt_count is not None and int(row.attempt_count or 0) != expected_attempt_count:
                # A newer claim generation owns this row. The caller's launch
                # already lost the race; do not terminalize or release the
                # fresh claim's lease.
                await session.rollback()
                return False

            row.status = "failed"
            row.error = error
            row.started_at = now
            row.finished_at = now
            row.lease_owner = None
            row.lease_expires_at = None

            if task is not None and can_project(task, row):
                schedule_error = None
                if row.trigger == "manual":
                    task_status = task.status or "enabled"
                else:
                    task_status = "failed" if task.schedule_type == "once" else "enabled"
                    schedule_error = await advance_schedule(task, row, now=now)
                task.status = task_status
                task.last_run_at = now
                task.last_run_id = None
                task.last_thread_id = row.thread_id
                # A failed trial on a task the host paused keeps its pause reason.
                if not (row.trigger == "manual" and task.status == "paused" and is_host_pause_marker(task.last_error)):
                    task.last_error = error
                task.lease_owner = None
                task.lease_expires_at = None
                task.updated_at = datetime.now(UTC)
                pause_unschedulable(task, schedule_error)

            await session.commit()
            return True

    async def reconcile_launched_run(
        self,
        run_record_id: str,
        *,
        task_id: str,
        run_id: str,
        started_at: datetime,
    ) -> bool:
        """Associate a run that committed after its short claim was recovered.

        The Gateway launch path is idempotent per scheduled occurrence, so a
        peer that already reclaimed this row resolves to the same durable run.
        Parent-first locking restores the active slot before later parent
        bookkeeping can make the task due again.
        """
        async with self._sf() as session:
            await self._lock_task(session, task_id)
            row = await session.get(ScheduledTaskRunRow, run_record_id, with_for_update=True)
            if row is None or row.task_id != task_id:
                await session.rollback()
                return False
            if row.status in TERMINAL_RUN_STATUSES:
                if row.run_id is None:
                    # A newer occurrence may already own the active slot when
                    # this late launch returns. Reviving this terminal row in
                    # that case would violate uq_scheduled_task_run_active and
                    # abort the launch path; preserve the terminal outcome but
                    # attach the durable run for completion and later fencing.
                    newer_active = await session.scalar(
                        select(ScheduledTaskRunRow.id)
                        .where(
                            ScheduledTaskRunRow.task_id == task_id,
                            ScheduledTaskRunRow.id != run_record_id,
                            ScheduledTaskRunRow.status.in_(ACTIVE_RUN_STATUSES),
                        )
                        .limit(1)
                    )
                    if newer_active is not None:
                        # The terminal occurrence never started; its durable
                        # run row carries the real start. Backfilling
                        # started_at here would place it after finished_at.
                        row.run_id = run_id
                        await session.commit()
                        logger.warning(
                            "Scheduled task-run %s launched durable run %s while occurrence %s holds the active slot; keeping the terminal status",
                            run_record_id,
                            run_id,
                            newer_active,
                        )
                        return True
                    # Timeout/pause can terminalize a claim that recovery
                    # briefly returned to ``queued`` while Gateway admission
                    # was still completing.  A returned durable run is the
                    # stronger fact; completion-owned terminal rows already
                    # carry this exact run_id and stay terminal below.
                    row.status = "running"
                    row.run_id = run_id
                    row.error = None
                    row.finished_at = None
                    row.started_at = row.started_at or started_at
                elif row.run_id != run_id:
                    await session.rollback()
                    return False
                elif row.started_at is None:
                    row.started_at = started_at
            else:
                row.status = "running"
                row.run_id = run_id
                row.error = None
                row.started_at = row.started_at or started_at
                row.lease_owner = None
                row.lease_expires_at = None
            await session.commit()
            return True

    async def recover_expired_launch_claims(self, *, error: str, now: datetime) -> int:
        """Recover single-instance claims that outlived their short lease.

        Each candidate commits in its own transaction. A damaged occurrence
        rolls back only its own writes, is logged, and stays eligible for the
        next pass; it cannot withhold recovery from the remaining occurrences
        (see ``app/scheduler/guide/failure-isolation.md``).
        """
        async with self._sf() as session:
            stmt = (
                select(ScheduledTaskRunRow.id, ScheduledTaskRunRow.task_id)
                .where(
                    ScheduledTaskRunRow.status == "launching",
                    or_(ScheduledTaskRunRow.lease_expires_at.is_(None), ScheduledTaskRunRow.lease_expires_at < _launch_lease_time(session)),
                )
                .order_by(ScheduledTaskRunRow.task_id.asc(), ScheduledTaskRunRow.id.asc())
            )
            row_keys = list((await session.execute(stmt)).all())
        recovered = 0
        for row_id, task_id in row_keys:
            try:
                async with self._sf() as session:
                    task = await self._lock_task(session, task_id)
                    row = await session.get(ScheduledTaskRunRow, row_id, with_for_update=True)
                    if row is None or row.status != "launching":
                        await session.rollback()
                        continue
                    # The scan only identifies candidates. While waiting for the
                    # parent lock, the old launch can requeue and a manual trigger
                    # can claim this same occurrence again, even under the same
                    # lease owner. Revalidate expiry under the write lock before
                    # clearing any claim or reconciling its underlying run.
                    if await _launch_lease_is_alive(session, row.lease_expires_at):
                        await session.rollback()
                        continue
                    candidate = await self._find_underlying_run(session, row, task)
                    row.lease_owner = None
                    row.lease_expires_at = None
                    if candidate is None:
                        row.status = "queued"
                        row.started_at = None
                    elif candidate.status in {"pending", "running"}:
                        self._associate_scheduled_run(row, candidate)
                        await self._associate_task_with_run(task, row, candidate)
                        row.status = "running"
                        row.error = None
                    else:
                        await self._finalize_recovered(session, task, row, candidate, error=error, now=now)
                    await session.commit()
                    recovered += 1
            except Exception:
                # The per-row session above rolls back this occurrence only.
                # Keep the remaining candidates eligible for this pass instead
                # of letting one damaged row block every expired claim.
                logger.exception(
                    "Failed to recover expired scheduled launch %s; continuing with the remaining occurrences",
                    row_id,
                )
        return recovered

    async def update_status(
        self,
        run_record_id: str,
        *,
        status: str,
        run_id: str | None = None,
        error: str | None = None,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        protect_terminal: bool = False,
        expected_lease_owner: str | None = None,
    ) -> bool:
        async with self._sf() as session:
            row = await session.get(ScheduledTaskRunRow, run_record_id)
            if row is None:
                return False
            # The lease-owner / terminal guards are only as fresh as the row
            # they read: on SQLite a plain SELECT sees a snapshot that a
            # concurrent requeue + re-claim can invalidate before this session
            # commits (the same staleness #5777 fixed for the parent task's
            # lease release). Take the parent's writer first — the same
            # task -> run lock order every other mutating path uses — and
            # re-read the row under it (populate_existing: the identity map
            # would otherwise serve the pre-lock row back untouched).
            await self._lock_task(session, row.task_id)
            row = await session.get(ScheduledTaskRunRow, run_record_id, with_for_update=True, populate_existing=True)
            if row is None:
                return False
            if protect_terminal and row.status in TERMINAL_RUN_STATUSES:
                # The launch-path "running" write lost the race against the
                # completion hook; keep the terminal status/error and only
                # backfill bookkeeping the completion write could not know.
                # Completion clears the short launch lease, so allow that
                # backfill after an owner mismatch only when the terminal row
                # already identifies the exact same durable run.  A stale
                # launcher for another run remains fenced.
                same_run = run_id is not None and row.run_id == run_id
                if expected_lease_owner is not None and row.lease_owner != expected_lease_owner and not same_run:
                    await session.rollback()
                    return False
                if row.run_id is None and run_id is not None:
                    row.run_id = run_id
                if row.started_at is None and started_at is not None:
                    row.started_at = started_at
                await session.commit()
                return True
            if expected_lease_owner is not None and row.lease_owner != expected_lease_owner:
                await session.rollback()
                return False
            row.status = status
            row.run_id = run_id
            row.error = error
            if status != "launching":
                row.lease_owner = None
                row.lease_expires_at = None
            if started_at is not None:
                row.started_at = started_at
            if finished_at is not None:
                row.finished_at = finished_at
            await session.commit()
            return True

    async def has_active_runs(self, task_id: str) -> bool:
        stmt = (
            select(ScheduledTaskRunRow.id)
            .where(
                ScheduledTaskRunRow.task_id == task_id,
                ScheduledTaskRunRow.status.in_(ACTIVE_RUN_STATUSES),
            )
            .limit(1)
        )
        async with self._sf() as session:
            result = await session.execute(stmt)
            return result.scalars().first() is not None

    async def mark_stale_active_runs(self, *, error: str) -> int:
        """Recover single-instance launch claims and fail orphaned live runs.

        Waiting rows are durable queue entries and survive restart. A
        ``launching`` row without a committed live run is safe to retry; a
        ``running`` row belonged to the dead in-process runtime.

        Each candidate commits in its own transaction, so one damaged
        occurrence cannot abort the startup sweep or leave the remaining
        occurrences unrecovered. Failed identities are retained for
        ``retry_pending_startup_recovery`` because no later single-instance
        poll revisits a ``running`` occurrence whose durable run is missing.
        """
        stmt = (
            select(
                ScheduledTaskRunRow.id,
                ScheduledTaskRunRow.task_id,
                ScheduledTaskRunRow.attempt_count,
            )
            .where(ScheduledTaskRunRow.status.in_(EXECUTING_RUN_STATUSES))
            .order_by(
                ScheduledTaskRunRow.task_id.asc(),
                ScheduledTaskRunRow.id.asc(),
            )
        )
        now = datetime.now(UTC)
        async with self._sf() as session:
            row_keys = list((await session.execute(stmt)).all())
        recovered, failed = await self._recover_stale_occurrences(row_keys, error=error, now=now, phase="at startup")
        self._startup_recovery_pending = failed
        return recovered

    async def retry_pending_startup_recovery(self, *, error: str, now: datetime) -> int:
        """Retry the startup occurrences whose repair failed, one poll at a time.

        Only identities that failed at startup are revisited, and each carries
        the launch-claim generation observed at that time. Under the row lock
        the retry skips a row whose ``attempt_count`` advanced, so a queue
        reclaim that started the occurrence again is never mistaken for the
        dead attempt and cannot release its slot or interrupt its live run.
        """
        pending = list(self._startup_recovery_pending)
        if not pending:
            return 0
        recovered, failed = await self._recover_stale_occurrences(pending, error=error, now=now, phase="on startup retry")
        self._startup_recovery_pending = failed
        return recovered

    async def _recover_stale_occurrences(self, row_keys: list[tuple[str, str, int]], *, error: str, now: datetime, phase: str) -> tuple[int, list[tuple[str, str, int]]]:
        recovered = 0
        failed: list[tuple[str, str, int]] = []
        for row_id, task_id, attempt_count in row_keys:
            try:
                async with self._sf() as session:
                    task = await self._lock_task(session, task_id)
                    row = await session.get(ScheduledTaskRunRow, row_id, with_for_update=True)
                    if row is None or row.status not in EXECUTING_RUN_STATUSES:
                        await session.rollback()
                        continue
                    # The scan only identified a candidate. A queue reclaim can
                    # requeue and start this same occurrence while a retry is
                    # outstanding, so the recorded generation must still match
                    # under the lock before this pass changes its lease/status.
                    if int(row.attempt_count or 0) != attempt_count:
                        await session.rollback()
                        continue
                    row.lease_owner = None
                    row.lease_expires_at = None
                    candidate = await self._find_underlying_run(session, row, task)
                    if row.status == "launching" and candidate is None:
                        row.status = "queued"
                        row.started_at = None
                    else:
                        await self._finalize_recovered(session, task, row, candidate, error=error, now=now)
                    await session.commit()
                    recovered += 1
            except Exception:
                # The per-row session above rolls back this occurrence only;
                # the remaining candidates of the pass still finish.
                failed.append((row_id, task_id, attempt_count))
                logger.exception(
                    "Failed to reconcile stale scheduled occurrence %s %s; continuing with the remaining occurrences",
                    row_id,
                    phase,
                )
        return recovered, failed

    async def reconcile_active_runs(
        self,
        *,
        error: str,
        now: datetime,
        lease_grace_seconds: int = 10,
    ) -> int:
        """Reconcile only rows whose underlying owner is no longer live.

        ``RunManager`` owns the durable run lease. A scheduled row with a live
        underlying run, or a queued row whose parent task still has a dispatch
        lease, belongs to another process and must survive this startup.
        """
        recovery_targets: list[RecoveryTerminalTarget] = []
        try:
            return await self._reconcile_active_runs(
                error=error,
                now=now,
                lease_grace_seconds=lease_grace_seconds,
                recovery_targets=recovery_targets,
            )
        finally:
            if self._recovery_terminal_publisher is not None:
                for target in recovery_targets:
                    confirmation = await self._recovery_terminal_publisher.publish(target)
                    if not confirmation.confirmed:
                        logger.warning(
                            "Scheduled recovery terminal publication for run %s returned %s",
                            target.run_id,
                            confirmation.value,
                            extra={"run_id": target.run_id, "recovery_path": "reconcile_active_runs", "confirmation": confirmation.value},
                        )

    async def _reconcile_active_runs(
        self,
        *,
        error: str,
        now: datetime,
        lease_grace_seconds: int,
        recovery_targets: list[RecoveryTerminalTarget],
    ) -> int:
        async with self._sf() as session:
            result = await session.execute(
                select(
                    ScheduledTaskRunRow.id,
                    ScheduledTaskRunRow.task_id,
                )
                .where(ScheduledTaskRunRow.status.in_(EXECUTING_RUN_STATUSES))
                .order_by(
                    ScheduledTaskRunRow.task_id.asc(),
                    ScheduledTaskRunRow.id.asc(),
                )
            )
            row_keys = list(result.all())
        stale = 0
        for row_id, task_id in row_keys:
            try:
                async with self._sf() as session:
                    # Keep the same task -> scheduled-run lock order used by
                    # pause/delete. Reversing these two locks lets a user action
                    # and a peer reconciliation deadlock each other on Postgres.
                    # Multi-instance reconciliation is Postgres-only. Keep this a
                    # row lock without SQLite's writer-lock emulation because the
                    # SQLite regression path performs durable-run takeover in a
                    # separate short transaction below.
                    task = await session.get(ScheduledTaskRow, task_id, with_for_update=True)
                    row = await session.get(ScheduledTaskRunRow, row_id, with_for_update=True)
                    if row is None or row.status not in EXECUTING_RUN_STATUSES:
                        await session.rollback()
                        continue
                    candidate = await self._find_underlying_run(session, row, task)
                    if candidate is not None:
                        self._associate_scheduled_run(row, candidate)
                    if candidate is not None and candidate.status not in {"pending", "running"}:
                        await self._finalize_recovered(session, task, row, candidate, error=error, now=now)
                        await session.commit()
                        stale += 1
                        continue
                    if candidate is not None and candidate.status in {"pending", "running"}:
                        if _lease_is_alive(candidate.lease_expires_at, now=now, grace_seconds=lease_grace_seconds):
                            # A peer can observe the committed durable run before
                            # the launcher writes its scheduled-run bookkeeping.
                            # Once reconciliation releases the short launch claim,
                            # that owner-fenced write must be allowed to fail
                            # without leaving incomplete or stale history behind.
                            row.error = None
                            if row.status == "launching":
                                row.status = "running"
                                row.lease_owner = None
                                row.lease_expires_at = None
                            await self._associate_task_with_run(task, row, candidate)
                            await session.commit()
                            continue
                        # Run takeover commits in its own short transaction. The
                        # occurrence bookkeeping below commits separately, so a
                        # failure here leaves the run safely terminal and lets the
                        # next poll finish this row.
                        claimed = await self._run_repository.claim_for_takeover(
                            candidate.run_id,
                            grace_seconds=lease_grace_seconds,
                            error=error,
                            stop_reason="scheduled_task_orphan_recovered",
                        )
                        if claimed and self._recovery_terminal_publisher is not None:
                            target = self._recovery_terminal_publisher.authorize_takeover(
                                claimed=claimed,
                                thread_id=candidate.thread_id,
                                run_id=candidate.run_id,
                                user_id=candidate.user_id,
                                operation_kind=candidate.operation_kind,
                                run_incarnation=candidate.run_incarnation,
                                retention_revision=candidate.evidence_retention_revision,
                            )
                            if target is not None:
                                recovery_targets.append(target)
                        if not claimed:
                            refreshed = await self._run_repository.get(candidate.run_id, user_id=None)
                            if refreshed is not None and refreshed.get("status") in {"pending", "running"}:
                                await self._associate_task_with_run(task, row, candidate)
                                await session.commit()
                                continue
                            if refreshed is not None:
                                # Completion can beat takeover. Its committed
                                # terminal outcome/verdict is stronger than the
                                # active snapshot read above. Keep this detached:
                                # recovery must not write a stale ORM RunRow back.
                                candidate = RunRow(
                                    run_id=candidate.run_id,
                                    thread_id=candidate.thread_id,
                                    user_id=candidate.user_id,
                                    created_at=candidate.created_at,
                                    status=refreshed["status"],
                                    error=refreshed.get("error"),
                                    goal_verdict=refreshed.get("goal_verdict"),
                                )
                    if row.status == "launching" and row.run_id is None:
                        if await _launch_lease_is_alive(session, row.lease_expires_at):
                            await session.rollback()
                            continue
                        row.status = "queued"
                        row.started_at = None
                        row.lease_owner = None
                        row.lease_expires_at = None
                        await session.commit()
                        stale += 1
                        continue
                    await self._finalize_recovered(session, task, row, candidate, error=error, now=now)
                    await session.commit()
                    stale += 1
            except Exception:
                # The per-row session above rolls back this occurrence only.
                # Keep the remaining candidates eligible for this pass instead
                # of letting one damaged row block active-run reconciliation.
                logger.exception(
                    "Failed to reconcile scheduled occurrence %s; continuing with the remaining occurrences",
                    row_id,
                )
        return stale

    @staticmethod
    async def _find_underlying_run(session: AsyncSession, row: ScheduledTaskRunRow, task: ScheduledTaskRow | None) -> RunRow | None:
        # A run recorded directly on the occurrence is authoritative when its
        # stored link agrees with this occurrence.
        if row.run_id:
            candidate = await session.get(RunRow, row.run_id)
            if candidate is not None and run_metadata_matches_occurrence(candidate.metadata_json, row.id):
                return candidate
        # A parent ``last_run_id`` is a hint: a recurring task can still carry
        # the previous occurrence's run while the new occurrence's durable run
        # is committed but not yet recorded. The exact occurrence match must
        # outrank that unverified fallback.
        result = await session.execute(select(RunRow).where(RunRow.metadata_json["scheduled_task_run_id"].as_string() == row.id).order_by(RunRow.created_at.desc()).limit(1))
        exact = result.scalars().first()
        if exact is not None:
            return exact
        # ``last_run_id`` predates this launch, so it is only usable when its
        # metadata names this occurrence. An unverifiable hint (unlinked or a
        # malformed JSON value) must not finalize the occurrence from the
        # previous run's outcome; a launching row stays queued for a new launch.
        if task is not None and task.last_run_id and task.last_run_id != row.run_id:
            candidate = await session.get(RunRow, task.last_run_id)
            if candidate is not None and run_metadata_links_occurrence(candidate.metadata_json, row.id):
                return candidate
        return None
