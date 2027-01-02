from __future__ import annotations

from copy import copy
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

MAX_INTERVAL_SECONDS = 30 * 24 * 60 * 60
UNSCHEDULABLE_ERROR_PREFIX = "schedule can no longer be computed: "


def should_advance_schedule_cursor(schedule_type: str, *, trigger: str) -> bool:
    """Recurring manual trials keep the scheduled cursor, even when overdue."""
    return trigger != "manual" or schedule_type == "once"


def resolve_timezone(timezone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, OSError, ValueError, TypeError):
        # A tzdata directory name such as "Europe" raises IsADirectoryError
        # (an OSError), malformed keys raise ValueError, and a non-string
        # stored value (e.g. a SQLite BLOB left by a manual edit) raises
        # TypeError; all mean the stored zone cannot be used.
        raise ValueError(f"Unknown timezone: {timezone_name}") from None


def validate_timezone(timezone_name: str) -> str:
    resolve_timezone(timezone_name)
    return timezone_name


def normalize_cron_expression(expr: str) -> str:
    parts = [part for part in expr.split() if part]
    if len(parts) != 5:
        raise ValueError("Cron expression must contain exactly 5 fields")
    return " ".join(parts)


def comparable_cron_spec(spec: object) -> object:
    """Ignore whitespace and zero padding of fixed times only for comparison."""
    if isinstance(spec, dict) and isinstance(expr := spec.get("cron"), str):
        try:
            cron = normalize_cron_expression(expr)
        except ValueError:
            # A valid edit can still replace a malformed stored expression.
            return spec
        if (clock := fixed_cron_time(spec)) is not None:
            cron = f"{clock.minute} {clock.hour} {cron.split(' ', 2)[2]}"
        return {**spec, "cron": cron}
    return spec


def canonical_once_run_at(value: object) -> object:
    """Serialize explicit instants in UTC and wall times without an offset."""
    if not isinstance(value, str):
        return value
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        # Admission reports invalid input. Keep malformed old rows readable.
        return value
    return parsed.isoformat()


def parse_interval_seconds(schedule_spec: dict[str, object]) -> int:
    raw = schedule_spec.get("every_seconds")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ValueError("interval schedule requires every_seconds as a positive integer")
    return raw


def _is_fixed_time_cron(cron_expr: str) -> bool:
    """Return whether a cron expression specifies a single fixed minute and hour.

    Expressions with wildcards ('*'), steps ('/'), ranges ('-'), or lists (',')
    in either the minute or hour field (e.g. '0 0-23 * * *' or '*/15 2 * * *')
    fire multiple times and should preserve all occurrences across repeated hours.
    """
    parts = cron_expr.strip().split()
    if len(parts) >= 2:
        minute, hour = parts[0], parts[1]
        special = ("*", "/", "-", ",")
        return not any(ch in minute or ch in hour for ch in special)
    return False


def _is_ambiguous_datetime(dt: datetime) -> bool:
    """Return whether a local datetime is ambiguous (e.g. during a DST fall-back)."""
    return dt.replace(fold=0).utcoffset() != dt.replace(fold=1).utcoffset()


def fixed_cron_time(schedule_spec: dict[str, object]) -> time | None:
    """Only literal hours and minutes identify one stable slot per matching day."""
    if not isinstance(schedule_spec, dict):
        return None
    fields = str(schedule_spec.get("cron", "")).split()
    if len(fields) == 5 and fields[0].isdecimal() and fields[1].isdecimal():
        try:
            return time(int(fields[1]), int(fields[0]))
        except (ValueError, OverflowError):
            # Leave invalid stored expressions to the normal pause path.
            return None
    return None


def _cron_day(local: datetime, clock: time) -> date:
    # croniter moves a missing wall time to the first valid minute, which
    # can be just after midnight on the following date.
    return local.date() if local.time() >= clock else local.date() - timedelta(days=1)


def _wall_before(local: datetime) -> datetime:
    """Local wall time one real minute earlier, including across a gap."""
    before = local.astimezone(UTC) - timedelta(minutes=1)
    return before.astimezone(local.tzinfo).replace(tzinfo=None)


def _matches_clock(local: datetime, clock: time) -> bool:
    # A missing slot can land at the first valid minute of the next date.
    return local.time() == clock or _wall_before(local) < datetime.combine(_cron_day(local, clock), clock)


def cron_cursor_local(clock: time, timezone_name: str, due: datetime) -> str | None:
    """Bind the local date to its UTC cursor before the zone rules can change."""
    try:
        instant = due.replace(tzinfo=UTC) if due.tzinfo is None else due.astimezone(UTC)
        local = instant.astimezone(ZoneInfo(timezone_name))
        if _matches_clock(local, clock):
            return local.isoformat()
    except (ZoneInfoNotFoundError, OSError, ValueError, TypeError, OverflowError, AttributeError):
        # A legacy malformed schedule stays readable until normal pause handling.
        pass
    return None


def saved_cron_day(due: datetime, local: str | None, clock: time) -> date | None:
    """Read the nominal day only when the local and UTC cursors still agree."""
    if isinstance(local, str):
        try:
            saved = datetime.fromisoformat(local)
            # An older writer may have advanced just the UTC cursor.
            if due.tzinfo is None:
                due = due.replace(tzinfo=UTC)
            if saved.tzinfo is not None and saved.astimezone(UTC) == due:
                return _cron_day(saved, clock)
        except (ValueError, OverflowError):
            pass
    return None


def _consumed_cron_day(due: datetime, local: str | None, zone: ZoneInfo, clock: time) -> date | None:
    if (saved := saved_cron_day(due, local, clock)) is not None:
        return saved

    # Legacy rows have no offset. The nearest nominal wall date is unique
    # for a displacement of less than half a day, even across midnight.
    # At an exact tie leave the existing schedule alone.
    projected = due.astimezone(zone)
    if _matches_clock(projected, clock):
        return _cron_day(projected, clock)
    wall = projected.replace(tzinfo=None)
    delta = wall - datetime.combine(wall.date(), clock)
    if abs(delta) == timedelta(hours=12):
        return None
    if abs(delta) > timedelta(hours=12):
        return wall.date() + timedelta(days=1 if delta > timedelta() else -1)
    return wall.date()


def _next_cron_run(
    schedule_spec: dict[str, object],
    timezone_name: str,
    *,
    now: datetime,
    previous: datetime | str | None = None,
    previous_local: str | None = None,
    not_before_day: date | None = None,
) -> datetime:
    zone = resolve_timezone(timezone_name)
    expr = normalize_cron_expression(str(schedule_spec.get("cron", "")))
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    clock = fixed_cron_time(schedule_spec) if previous is not None or not_before_day is not None else None
    consumed = None
    if previous is not None:
        due = datetime.fromisoformat(previous) if isinstance(previous, str) else previous
        due = due.replace(tzinfo=UTC) if due.tzinfo is None else due.astimezone(UTC)
        # The durable launch clock can lag the scheduler. The admitted slot
        # is already consumed even if recovery reports an earlier start.
        now = max(now, due)
        if clock is not None:
            consumed = _consumed_cron_day(due, previous_local, zone, clock)
    elif clock is not None and not_before_day is not None and not_before_day > date.min:
        # A renewed or resumed task may need a new UTC instant, but its
        # first unconsumed date still bounds the search under today's rules.
        consumed = not_before_day - timedelta(days=1)
        # Even at the largest offset, this date cannot start before the
        # preceding UTC midnight. Avoid scanning years of earlier matches.
        now = max(now, datetime.combine(consumed, time.min, UTC))

    # Use a single expansion of the expression, including random day fields.
    it = croniter(expr, now.astimezone(zone))
    while True:
        candidate = it.get_next(datetime)
        if candidate.tzinfo is None:
            candidate = candidate.replace(tzinfo=zone)
        # Fixed times run once during a DST fold. Hourly schedules keep both.
        if candidate.fold == 1 and _is_fixed_time_cron(expr) and _is_ambiguous_datetime(candidate):
            continue
        # An offset change can put the same nominal date ahead of the launch
        # even when the local time is unambiguous.
        if clock is not None and consumed is not None:
            if candidate.date() <= consumed:
                continue
            slot = datetime.combine(consumed, clock)
            if _wall_before(candidate) < slot:
                # A skipped date can put yesterday's slot at today's midnight.
                # Check the same expanded calendar without the zone: a daily
                # midnight may also be due here, a monthly one may not.
                following = copy(it).get_next(datetime, start_time=slot)
                if following > candidate.replace(tzinfo=None):
                    continue
        return candidate.astimezone(UTC)


def next_run_at(
    schedule_type: str,
    schedule_spec: dict[str, object],
    timezone_name: str,
    *,
    now: datetime,
    cron_not_before: date | None = None,
) -> datetime | None:
    if schedule_type == "cron":
        return _next_cron_run(schedule_spec, timezone_name, now=now, not_before_day=cron_not_before)

    validate_timezone(timezone_name)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    if schedule_type == "once":
        run_at_raw = schedule_spec.get("run_at")
        if not isinstance(run_at_raw, str):
            raise ValueError("once schedule requires run_at")
        run_at = datetime.fromisoformat(run_at_raw)
        if run_at.tzinfo is None:
            # A naive run_at means "wall-clock time in the task's declared
            # timezone", matching how cron schedules interpret it.
            run_at = run_at.replace(tzinfo=ZoneInfo(timezone_name))
        # Normalize to UTC like the cron branch: next_run_at is persisted to
        # timezone-discarding columns (SQLite), where a non-UTC offset shifts
        # the effective fire time by the whole offset.
        run_at = run_at.astimezone(UTC)
        return run_at if run_at > now else None

    if schedule_type == "interval":
        every_seconds = parse_interval_seconds(schedule_spec)
        return now.astimezone(UTC) + timedelta(seconds=every_seconds)

    raise ValueError(f"Unsupported schedule_type: {schedule_type}")


def stored_next_run_at(
    schedule_type: str,
    schedule_spec: dict[str, object],
    timezone_name: str,
    *,
    now: datetime,
    previous: datetime | str | None = None,
    previous_local: str | None = None,
) -> tuple[datetime | None, str | None]:
    """``next_run_at`` for an admitted schedule, or why it no longer computes.

    When advancing a cron schedule, ``previous`` is the UTC slot being
    consumed. For a fixed-time cron, ``previous_local`` also records its
    original local date and offset, when available.

    Admission validates every schedule, but a stored one can stop computing
    later: a zone the installed tz database no longer has, a cron expression
    a newer croniter rejects, or a ``schedule_spec`` an operator edit or an old
    release left as JSON null, a list or a string. Runtime bookkeeping runs
    inside the shared scheduler poll, so it must not raise for one task;
    callers take the task off the schedule with :func:`pauses_unschedulable`
    instead.
    """
    try:
        if schedule_type == "cron":
            return _next_cron_run(schedule_spec, timezone_name, now=now, previous=previous, previous_local=previous_local), None
        return next_run_at(schedule_type, schedule_spec, timezone_name, now=now), None
    except (ValueError, OverflowError, AttributeError) as exc:
        return None, f"{UNSCHEDULABLE_ERROR_PREFIX}{exc}"


def pauses_unschedulable(schedule_type: str, status: str | None, schedule_error: str | None) -> bool:
    """Whether a task whose schedule no longer computes is paused.

    Only a live recurring task changes: a once task has no later run to lose,
    and a paused or finished task keeps its status. Resuming re-validates the
    schedule, so it reports the problem until the schedule is fixed.
    """
    return schedule_error is not None and schedule_type != "once" and status in {"enabled", "running"}
