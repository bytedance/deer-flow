from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

MAX_INTERVAL_SECONDS = 30 * 24 * 60 * 60
UNSCHEDULABLE_ERROR_PREFIX = "schedule can no longer be computed: "


def should_advance_schedule_cursor(schedule_type: str, *, trigger: str) -> bool:
    """Recurring manual trials keep the scheduled cursor, even when overdue."""
    return trigger != "manual" or schedule_type == "once"


def validate_timezone(timezone_name: str) -> str:
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, OSError, ValueError, TypeError):
        # A tzdata directory name such as "Europe" raises IsADirectoryError
        # (an OSError), malformed keys raise ValueError, and a non-string
        # stored value (e.g. a SQLite BLOB left by a manual edit) raises
        # TypeError; all mean the stored zone cannot be used.
        raise ValueError(f"Unknown timezone: {timezone_name}") from None
    return timezone_name


def normalize_cron_expression(expr: str) -> str:
    parts = [part for part in expr.split() if part]
    if len(parts) != 5:
        raise ValueError("Cron expression must contain exactly 5 fields")
    return " ".join(parts)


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


def next_run_at(
    schedule_type: str,
    schedule_spec: dict[str, object],
    timezone_name: str,
    *,
    now: datetime,
) -> datetime | None:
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

    if schedule_type == "cron":
        cron_expr = normalize_cron_expression(str(schedule_spec.get("cron", "")))
        zone = ZoneInfo(timezone_name)
        local_now = now.astimezone(zone)
        it = croniter(cron_expr, local_now)
        next_local = it.get_next(datetime)
        if next_local.tzinfo is None:
            next_local = next_local.replace(tzinfo=zone)

        # During a daylight-saving fall-back (e.g. 03:00 -> 02:00), an ambiguous
        # wall-clock hour repeats twice. croniter returns both occurrences (the
        # first with fold=0, the second with fold=1). For fixed-time tasks
        # (where neither minute nor hour contains '*'), running twice on the
        # same calendar day violates the cron contract (Vixie cron / POSIX
        # behavior). Skip the second occurrence (fold=1) to preserve once-per-day
        # semantics while letting wildcard schedules (e.g. '0 * * * *') fire each hour.
        if next_local.fold == 1 and _is_fixed_time_cron(cron_expr) and _is_ambiguous_datetime(next_local):
            next_local = it.get_next(datetime)
            if next_local.tzinfo is None:
                next_local = next_local.replace(tzinfo=zone)

        return next_local.astimezone(UTC)
    if schedule_type == "interval":
        every_seconds = parse_interval_seconds(schedule_spec)
        return now.astimezone(UTC) + timedelta(seconds=every_seconds)

    raise ValueError(f"Unsupported schedule_type: {schedule_type}")


def _parse_stored_instant(value: object) -> datetime | None:
    """Parse a persisted cursor the way the repository coerces it back.

    The SQL repository serializes task timestamps as ISO strings and treats
    a stored string without an offset as UTC (``_coerce_datetime``), so a
    cursor that lost its offset must not shift by the local offset. A value
    the repository could not have produced (None, non-string garbage) yields
    None and the caller falls back to the plain computation.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str):
        return None
    try:
        text = f"{value[:-1]}+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _next_fixed_time_after_consumed_date(
    cron_expr: str,
    zone: ZoneInfo,
    *,
    now: datetime,
    consumed_utc: datetime,
) -> datetime:
    """First fixed-time cron occurrence on a local date after the consumed one.

    The scan starts after 23:59 of the consumed local date, so the next
    occurrence is necessarily on the following local date: a five-field cron
    fires no later than 23:59. When that candidate is already behind ``now``
    (a cursor that stayed overdue for days), the schedule falls back to the
    plain anchor-at-now computation instead of firing every missed date in a
    burst — the same overdue semantics a launch from ``next_run_at`` uses.
    """
    consumed_local = consumed_utc.astimezone(zone)
    start = consumed_local.replace(hour=23, minute=59, second=59, microsecond=999999)
    candidate = croniter(cron_expr, start).get_next(datetime)
    if candidate.tzinfo is None:
        candidate = candidate.replace(tzinfo=zone)
    candidate = candidate.astimezone(UTC)
    if candidate > now:
        return candidate
    return next_run_at("cron", {"cron": cron_expr}, zone.key, now=now)


def advanced_next_run_at(
    schedule_type: str,
    schedule_spec: dict[str, object],
    timezone_name: str,
    *,
    now: datetime,
    consumed_run_at: object,
) -> tuple[datetime | None, str | None]:
    """``next_run_at`` for a scheduled launch that consumed the stored cursor.

    A timezone-rule update can move a fixed daily instant's UTC time between
    the moment the schedule was admitted and the moment the stored cursor
    fires. The cursor's occurrence has then already delivered the task's
    single run for its nominal local date, but recomputing from ``now``
    under the new rules can land on the same local date again and admit a
    second launch that day. For fixed-time cron schedules (one minute and
    one hour, one occurrence per local date), the next occurrence is taken
    from the local date after the consumed cursor instead of from ``now``.
    Wildcard schedules (hourly, step, range, list hours), ``interval`` and
    ``once`` keep the anchor-at-now behavior, and a manual trial never
    advances the cursor at all (``should_advance_schedule_cursor``).

    The consumed date is read with the currently installed rules, so a rule
    update that moves the stored instant across local midnight attributes it
    to the neighboring date. That still launches at most one fixed-time
    occurrence per local date, which is the contract the double launch
    broke.
    """
    try:
        validate_timezone(timezone_name)
        if schedule_type == "cron":
            cron_expr = normalize_cron_expression(str(schedule_spec.get("cron", "")))
            consumed = _parse_stored_instant(consumed_run_at)
            if consumed is not None and _is_fixed_time_cron(cron_expr):
                zone = ZoneInfo(timezone_name)
                return _next_fixed_time_after_consumed_date(cron_expr, zone, now=now, consumed_utc=consumed), None
        return next_run_at(schedule_type, schedule_spec, timezone_name, now=now), None
    except (ValueError, OverflowError, AttributeError) as exc:
        return None, f"{UNSCHEDULABLE_ERROR_PREFIX}{exc}"


def stored_next_run_at(
    schedule_type: str,
    schedule_spec: dict[str, object],
    timezone_name: str,
    *,
    now: datetime,
) -> tuple[datetime | None, str | None]:
    """``next_run_at`` for an admitted schedule, or why it no longer computes.

    Admission validates every schedule, but a stored one can stop computing
    later: a zone the installed tz database no longer has, a cron expression
    a newer croniter rejects, or a ``schedule_spec`` an operator edit or an old
    release left as JSON null, a list or a string. Runtime bookkeeping runs
    inside the shared scheduler poll, so it must not raise for one task;
    callers take the task off the schedule with :func:`pauses_unschedulable`
    instead.
    """
    try:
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
