from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from deerflow.scheduler.schedules import (
    UNSCHEDULABLE_ERROR_PREFIX,
    advanced_next_run_at,
    next_run_at,
    normalize_cron_expression,
    parse_interval_seconds,
    pauses_unschedulable,
    stored_next_run_at,
    validate_timezone,
)


def test_validate_timezone_accepts_iana_name():
    assert validate_timezone("Asia/Shanghai") == "Asia/Shanghai"


def test_validate_timezone_rejects_unknown_name():
    with pytest.raises(ValueError):
        validate_timezone("Mars/Base")


def test_normalize_cron_accepts_five_fields():
    assert normalize_cron_expression("0 9 * * 1") == "0 9 * * 1"


def test_normalize_cron_rejects_seconds_field():
    with pytest.raises(ValueError):
        normalize_cron_expression("0 0 9 * * 1")


def test_next_run_at_for_once_returns_none_after_fire_time():
    now = datetime(2026, 7, 2, 2, 0, tzinfo=UTC)
    result = next_run_at(
        "once",
        {"run_at": "2026-07-02T01:00:00+00:00"},
        "UTC",
        now=now,
    )
    assert result is None


def test_next_run_at_for_once_normalizes_naive_run_at_to_utc():
    now = datetime(2026, 7, 31, 0, 0, tzinfo=UTC)
    result = next_run_at(
        "once",
        {"run_at": "2026-08-01T09:00:00"},
        "Asia/Shanghai",
        now=now,
    )
    assert result == datetime(2026, 8, 1, 1, 0, tzinfo=UTC)
    assert result.utcoffset() == timedelta(0)


def test_next_run_at_for_once_normalizes_aware_run_at_to_utc():
    now = datetime(2026, 7, 31, 0, 0, tzinfo=UTC)
    result = next_run_at(
        "once",
        {"run_at": "2026-08-01T09:00:00+08:00"},
        "UTC",
        now=now,
    )
    assert result == datetime(2026, 8, 1, 1, 0, tzinfo=UTC)
    assert result.utcoffset() == timedelta(0)


def test_next_run_at_for_cron_uses_timezone():
    now = datetime(2026, 7, 1, 0, 30, tzinfo=UTC)
    result = next_run_at(
        "cron",
        {"cron": "0 9 * * *"},
        "Asia/Shanghai",
        now=now,
    )
    assert result == datetime(2026, 7, 1, 1, 0, tzinfo=UTC)


def test_next_run_at_for_cron_skips_duplicate_fixed_hour_run_on_dst_fallback():
    """A fixed-hour task runs once per day on DST fall-back (Vixie cron contract)."""
    # Europe/Berlin fall-back: 2026-10-25 03:00 CEST turns back to 02:00 CET.
    # 02:30 is ambiguous and occurs twice.
    now = datetime(2026, 10, 24, 12, 0, tzinfo=UTC)
    first = next_run_at("cron", {"cron": "30 2 * * *"}, "Europe/Berlin", now=now)
    assert first == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)  # 02:30 CEST (+02:00)

    second = next_run_at("cron", {"cron": "30 2 * * *"}, "Europe/Berlin", now=first)
    assert second == datetime(2026, 10, 26, 1, 30, tzinfo=UTC)  # 02:30 CET (+01:00) next day

    # America/New_York fall-back: 2026-11-01 02:00 EDT turns back to 01:00 EST.
    # 01:30 is ambiguous and occurs twice.
    ny_now = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
    ny_first = next_run_at("cron", {"cron": "30 1 * * *"}, "America/New_York", now=ny_now)
    assert ny_first == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)  # 01:30 EDT (-04:00)

    ny_second = next_run_at("cron", {"cron": "30 1 * * *"}, "America/New_York", now=ny_first)
    assert ny_second == datetime(2026, 11, 2, 6, 30, tzinfo=UTC)  # 01:30 EST (-05:00) next day

    # Australia/Sydney fall-back (Southern Hemisphere): 2027-04-04 03:00 AEDT (+11:00) turns back to 02:00 AEST (+10:00).
    # 02:30 is ambiguous and occurs twice.
    syd_now = datetime(2027, 4, 3, 12, 0, tzinfo=UTC)
    syd_first = next_run_at("cron", {"cron": "30 2 * * *"}, "Australia/Sydney", now=syd_now)
    assert syd_first == datetime(2027, 4, 3, 15, 30, tzinfo=UTC)  # 02:30 AEDT (+11:00)

    syd_second = next_run_at("cron", {"cron": "30 2 * * *"}, "Australia/Sydney", now=syd_first)
    assert syd_second == datetime(2027, 4, 4, 16, 30, tzinfo=UTC)  # 02:30 AEST (+10:00) next day


def test_next_run_at_for_cron_spring_forward_does_not_skip_day():
    """Europe/Berlin spring-forward: 2027-03-28 02:00 CET jumps to 03:00 CEST.
    02:30 does not exist and resolves to 03:00 with fold=0; must not be skipped."""
    b_now = datetime(2027, 3, 27, 13, 0, tzinfo=UTC)
    first = next_run_at("cron", {"cron": "30 2 * * *"}, "Europe/Berlin", now=b_now)
    assert first == datetime(2027, 3, 28, 1, 0, tzinfo=UTC)  # 03:00 CEST (+02:00)

    second = next_run_at("cron", {"cron": "30 2 * * *"}, "Europe/Berlin", now=first)
    assert second == datetime(2027, 3, 29, 0, 30, tzinfo=UTC)  # 02:30 CEST next day


def test_next_run_at_for_cron_wildcards_fire_in_repeated_dst_hour():
    """Wildcard schedules (e.g. hourly) fire in both occurrences of the repeated hour."""
    now = datetime(2026, 10, 24, 23, 0, tzinfo=UTC)
    # 02:00 CEST (+02:00) -> 00:00 UTC
    dt1 = next_run_at("cron", {"cron": "0 * * * *"}, "Europe/Berlin", now=now)
    assert dt1 == datetime(2026, 10, 25, 0, 0, tzinfo=UTC)

    # 02:00 CET (+01:00) -> 01:00 UTC
    dt2 = next_run_at("cron", {"cron": "0 * * * *"}, "Europe/Berlin", now=dt1)
    assert dt2 == datetime(2026, 10, 25, 1, 0, tzinfo=UTC)

    # 03:00 CET (+01:00) -> 02:00 UTC
    dt3 = next_run_at("cron", {"cron": "0 * * * *"}, "Europe/Berlin", now=dt2)
    assert dt3 == datetime(2026, 10, 25, 2, 0, tzinfo=UTC)

    # Step-minute schedule (*/15 2 * * *) fires in both occurrences of the repeated hour
    now_step = datetime(2026, 10, 24, 23, 45, tzinfo=UTC)
    step_first = next_run_at("cron", {"cron": "*/15 2 * * *"}, "Europe/Berlin", now=now_step)
    assert step_first == datetime(2026, 10, 25, 0, 0, tzinfo=UTC)  # 02:00 CEST

    # Hour range schedule (0 0-23 * * *) is semantically hourly and fires in both occurrences
    range_dt1 = next_run_at("cron", {"cron": "0 0-23 * * *"}, "Europe/Berlin", now=now)
    assert range_dt1 == datetime(2026, 10, 25, 0, 0, tzinfo=UTC)  # 02:00 CEST (+02:00)

    range_dt2 = next_run_at("cron", {"cron": "0 0-23 * * *"}, "Europe/Berlin", now=range_dt1)
    assert range_dt2 == datetime(2026, 10, 25, 1, 0, tzinfo=UTC)  # 02:00 CET (+01:00)

    range_dt3 = next_run_at("cron", {"cron": "0 0-23 * * *"}, "Europe/Berlin", now=range_dt2)
    assert range_dt3 == datetime(2026, 10, 25, 2, 0, tzinfo=UTC)  # 03:00 CET (+01:00)

    # Hour list schedule (0 1,2,3 * * *) also fires in both occurrences of hour 2
    list_dt1 = next_run_at("cron", {"cron": "0 1,2,3 * * *"}, "Europe/Berlin", now=now)
    assert list_dt1 == datetime(2026, 10, 25, 0, 0, tzinfo=UTC)  # 02:00 CEST

    list_dt2 = next_run_at("cron", {"cron": "0 1,2,3 * * *"}, "Europe/Berlin", now=list_dt1)
    assert list_dt2 == datetime(2026, 10, 25, 1, 0, tzinfo=UTC)  # 02:00 CET


def test_next_run_at_for_interval_adds_seconds_in_utc():
    now = datetime(2026, 7, 1, 0, 0, tzinfo=UTC)
    result = next_run_at(
        "interval",
        {"every_seconds": 90},
        "UTC",
        now=now,
    )
    assert result == datetime(2026, 7, 1, 0, 1, 30, tzinfo=UTC)
    assert result.utcoffset() == timedelta(0)


def test_next_run_at_for_interval_ignores_timezone():
    now = datetime(2026, 7, 1, 0, 0, tzinfo=UTC)
    shanghai = next_run_at(
        "interval",
        {"every_seconds": 5400},
        "Asia/Shanghai",
        now=now,
    )
    utc = next_run_at(
        "interval",
        {"every_seconds": 5400},
        "UTC",
        now=now,
    )
    assert shanghai == utc == datetime(2026, 7, 1, 1, 30, tzinfo=UTC)


def test_next_run_at_for_interval_does_not_catch_up_from_a_stale_now():
    # A late poller must schedule from the compute instant, not fill missed beats.
    now = datetime(2026, 7, 1, 0, 10, tzinfo=UTC)
    result = next_run_at(
        "interval",
        {"every_seconds": 60},
        "UTC",
        now=now,
    )
    assert result == datetime(2026, 7, 1, 0, 11, tzinfo=UTC)


@pytest.mark.parametrize(
    "spec",
    [
        {},
        {"every_seconds": "90"},
        {"every_seconds": 90.0},
        {"every_seconds": True},
        {"every_seconds": 0},
        {"every_seconds": -30},
    ],
)
def test_parse_interval_seconds_rejects_invalid_spec(spec):
    with pytest.raises(ValueError, match="every_seconds"):
        parse_interval_seconds(spec)


def test_stored_next_run_at_reports_instead_of_raising():
    now = datetime(2026, 11, 8, tzinfo=UTC)

    assert stored_next_run_at("interval", {"every_seconds": 60}, "UTC", now=now) == (now + timedelta(seconds=60), None)
    assert stored_next_run_at("interval", {"every_seconds": 60}, "Mars/Base", now=now) == (None, f"{UNSCHEDULABLE_ERROR_PREFIX}Unknown timezone: Mars/Base")
    next_at, error = stored_next_run_at("cron", {"cron": "61 * * * *"}, "UTC", now=now)
    assert next_at is None
    assert error.startswith(UNSCHEDULABLE_ERROR_PREFIX)


@pytest.mark.parametrize(
    ("schedule_type", "status", "schedule_error", "expected"),
    [
        ("interval", "enabled", "broken", True),
        ("cron", "running", "broken", True),
        ("cron", "enabled", None, False),
        ("once", "running", "broken", False),
        ("cron", "paused", "broken", False),
        ("cron", "completed", "broken", False),
    ],
)
def test_only_a_live_recurring_task_is_paused(schedule_type, status, schedule_error, expected):
    assert pauses_unschedulable(schedule_type, status, schedule_error) is expected


def _wall(name: str, *args: int) -> datetime:
    return datetime(*args, tzinfo=ZoneInfo(name)).astimezone(UTC)


def test_advanced_next_run_at_skips_consumed_date_after_timezone_rule_update():
    """A rule update that moves the fixed instant must not readmit the same date.

    Reports the #9842 shape: a daily 09:30 Africa/Casablanca task admitted
    under one tz database fired its stored instant (08:30Z). The next
    computation ran with updated rules, under which the same local date's
    09:30 sits at 09:30Z — still ahead of the dispatch clock — so the
    scheduler readmitted the occurrence and launched a second run that day.
    The cursor is consumed: the next occurrence comes from the following
    local date, not from the dispatch clock.
    """
    cursor = datetime(2027, 7, 15, 8, 30, tzinfo=UTC)
    now = datetime(2027, 7, 15, 8, 30, 5, tzinfo=UTC)

    # The plain anchor-at-now computation reproduces the double admission.
    plain, _ = stored_next_run_at("cron", {"cron": "30 9 * * *"}, "Africa/Casablanca", now=now)
    assert plain is not None and plain.date() == now.astimezone(ZoneInfo("Africa/Casablanca")).date()

    next_at, error = advanced_next_run_at(
        "cron",
        {"cron": "30 9 * * *"},
        "Africa/Casablanca",
        now=now,
        consumed_run_at=cursor,
    )
    assert error is None
    assert next_at == _wall("Africa/Casablanca", 2027, 7, 16, 9, 30)


def test_advanced_next_run_at_monthly_rule_update_skips_consumed_date():
    # The monthly variant from the report: 30 9 15 * * fired its old-rules
    # instant on the 15th; the new rules' 15th 09:30 must not run again.
    next_at, error = advanced_next_run_at(
        "cron",
        {"cron": "30 9 15 * *"},
        "Africa/Casablanca",
        now=datetime(2027, 7, 15, 8, 30, 5, tzinfo=UTC),
        consumed_run_at=datetime(2027, 7, 15, 8, 30, tzinfo=UTC),
    )
    assert error is None
    assert next_at == _wall("Africa/Casablanca", 2027, 8, 15, 9, 30)


def test_advanced_next_run_at_keeps_plain_result_without_a_rule_update():
    """Consistent rules: a launch consumed the cursor, next is the ordinary cadence."""
    zone = "Asia/Shanghai"
    fired = datetime(2027, 7, 15, 1, 30, tzinfo=UTC)  # 09:30 +08:00
    now = datetime(2027, 7, 15, 1, 30, 5, tzinfo=UTC)

    next_at, error = advanced_next_run_at("cron", {"cron": "30 9 * * *"}, zone, now=now, consumed_run_at=fired)
    assert error is None
    assert next_at == next_run_at("cron", {"cron": "30 9 * * *"}, zone, now=now)
    assert next_at == datetime(2027, 7, 16, 1, 30, tzinfo=UTC)

    utc_fired = datetime(2026, 7, 15, 9, 30, tzinfo=UTC)
    next_at, _ = advanced_next_run_at("cron", {"cron": "30 9 * * *"}, "UTC", now=utc_fired, consumed_run_at=utc_fired)
    assert next_at == datetime(2026, 7, 16, 9, 30, tzinfo=UTC)


def test_advanced_next_run_at_midnight_cron_does_not_skip_the_consumed_day_boundary():
    fired = datetime(2026, 7, 15, 0, 0, tzinfo=UTC)
    next_at, _ = advanced_next_run_at("cron", {"cron": "0 0 * * *"}, "UTC", now=fired, consumed_run_at=fired)
    assert next_at == datetime(2026, 7, 16, 0, 0, tzinfo=UTC)


def test_advanced_next_run_at_dst_fallback_and_spring_forward_dates():
    """DST transition days keep the #6066 one-run-per-day outcome."""
    # Berlin fall-back: 02:30 fired as CEST (fold=0); the repeated CET
    # occurrence must stay skipped and the next run is the following day.
    fired = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    next_at, _ = advanced_next_run_at("cron", {"cron": "30 2 * * *"}, "Europe/Berlin", now=fired, consumed_run_at=fired)
    assert next_at == datetime(2026, 10, 26, 1, 30, tzinfo=UTC)

    # Berlin spring-forward: 02:30 resolved to 03:00 CEST; the next run is
    # the following day, not a same-day repeat.
    fired = datetime(2027, 3, 28, 1, 0, tzinfo=UTC)
    next_at, _ = advanced_next_run_at("cron", {"cron": "30 2 * * *"}, "Europe/Berlin", now=fired, consumed_run_at=fired)
    assert next_at == datetime(2027, 3, 29, 0, 30, tzinfo=UTC)


def test_advanced_next_run_at_overdue_cursor_falls_back_to_anchor_at_now():
    """A cursor overdue by days must not fire every missed date in a burst."""
    now = datetime(2026, 7, 15, 10, 0, tzinfo=UTC)
    next_at, error = advanced_next_run_at(
        "cron",
        {"cron": "30 9 * * *"},
        "UTC",
        now=now,
        consumed_run_at=datetime(2026, 7, 13, 9, 30, tzinfo=UTC),
    )
    assert error is None
    assert next_at == next_run_at("cron", {"cron": "30 9 * * *"}, "UTC", now=now)
    assert next_at == datetime(2026, 7, 16, 9, 30, tzinfo=UTC)


def test_advanced_next_run_at_wildcard_cron_keeps_anchor_at_now():
    """Schedules that legitimately repeat within a date are not date-skipped."""
    now = datetime(2026, 7, 15, 5, 5, tzinfo=UTC)
    next_at, _ = advanced_next_run_at(
        "cron",
        {"cron": "0 * * * *"},
        "UTC",
        now=now,
        consumed_run_at=datetime(2026, 7, 15, 5, 0, tzinfo=UTC),
    )
    assert next_at == datetime(2026, 7, 15, 6, 0, tzinfo=UTC)


def test_advanced_next_run_at_interval_and_once_keep_boundary_semantics():
    now = datetime(2026, 7, 15, 5, 0, tzinfo=UTC)
    # Interval cadence is elapsed-time based: the cursor is irrelevant.
    next_at, _ = advanced_next_run_at(
        "interval",
        {"every_seconds": 60},
        "UTC",
        now=now,
        consumed_run_at=datetime(2026, 7, 15, 4, 0, tzinfo=UTC),
    )
    assert next_at == now + timedelta(seconds=60)

    # A past once run_at has no later occurrence; a future one keeps its instant.
    next_at, _ = advanced_next_run_at(
        "once",
        {"run_at": "2026-07-15T04:00:00+00:00"},
        "UTC",
        now=now,
        consumed_run_at=datetime(2026, 7, 15, 4, 0, tzinfo=UTC),
    )
    assert next_at is None
    next_at, _ = advanced_next_run_at(
        "once",
        {"run_at": "2026-07-15T06:00:00+00:00"},
        "UTC",
        now=now,
        consumed_run_at=datetime(2026, 7, 15, 4, 0, tzinfo=UTC),
    )
    assert next_at == datetime(2026, 7, 15, 6, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "cursor",
    [
        datetime(2027, 7, 15, 8, 30, tzinfo=UTC),
        "2027-07-15T08:30:00+00:00",
        "2027-07-15T08:30:00Z",
        # The repository coerces an offset-less stored timestamp as UTC.
        "2027-07-15T08:30:00",
    ],
)
def test_advanced_next_run_at_parses_stored_cursor_forms(cursor):
    now = datetime(2027, 7, 15, 8, 30, 5, tzinfo=UTC)
    next_at, error = advanced_next_run_at("cron", {"cron": "30 9 * * *"}, "Africa/Casablanca", now=now, consumed_run_at=cursor)
    assert error is None
    assert next_at == _wall("Africa/Casablanca", 2027, 7, 16, 9, 30)


@pytest.mark.parametrize("cursor", [None, 123, "not-a-date"])
def test_advanced_next_run_at_unusable_cursor_falls_back_to_plain_computation(cursor):
    now = datetime(2026, 7, 15, 5, 5, tzinfo=UTC)
    next_at, error = advanced_next_run_at("cron", {"cron": "30 9 * * *"}, "UTC", now=now, consumed_run_at=cursor)
    assert error is None
    assert next_at == next_run_at("cron", {"cron": "30 9 * * *"}, "UTC", now=now)


def test_advanced_next_run_at_reports_instead_of_raising():
    now = datetime(2026, 11, 8, tzinfo=UTC)

    next_at, error = advanced_next_run_at("cron", {"cron": "61 * * * *"}, "UTC", now=now, consumed_run_at=now)
    assert next_at is None
    assert error.startswith(UNSCHEDULABLE_ERROR_PREFIX)

    next_at, error = advanced_next_run_at(
        "cron",
        {"cron": "30 9 * * *"},
        "Mars/Base",
        now=now,
        consumed_run_at=now,
    )
    assert next_at is None
    assert error.startswith(UNSCHEDULABLE_ERROR_PREFIX)
