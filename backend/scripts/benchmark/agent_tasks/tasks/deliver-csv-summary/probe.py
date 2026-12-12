"""Deterministic value probe for ``deliver-csv-summary``."""

from __future__ import annotations

import json
import math
from typing import Any

from scripts.benchmark.agent_tasks.bundle import ProbeContext


class _StrictJSONError(ValueError):
    pass


def _reject_constant(constant: str) -> Any:
    raise _StrictJSONError(f"non-JSON constant {constant!r} is not allowed")


def _parse_finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise _StrictJSONError(f"non-finite JSON number: {token[:40]!r}")
    return value


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _StrictJSONError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _parse_strict_json(text: str) -> Any:
    return json.loads(
        text,
        parse_constant=_reject_constant,
        parse_float=_parse_finite_float,
        object_pairs_hook=_unique_object_pairs,
    )


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        val = float(value)
    except OverflowError:
        return None
    return val if math.isfinite(val) else None


def _num_equal(actual: float | None, expected: float) -> bool:
    return actual is not None and math.isclose(actual, expected, rel_tol=0.0, abs_tol=1e-9)


def check_totals(ctx: ProbeContext) -> dict[str, Any]:
    """Compare ``outputs/summary.json`` against ``hidden/expected.json``."""
    expected_data = json.loads((ctx.hidden / "expected.json").read_text(encoding="utf-8"))
    expected_totals: dict[str, float] = {str(k): float(v) for k, v in expected_data["totals"].items()}
    expected_grand = float(expected_data["grand_total"])

    base = ctx.user_data.resolve()
    output_path = (base / "outputs" / "summary.json").resolve()
    if not output_path.is_relative_to(base) or not output_path.is_file():
        return {
            "passed": False,
            "fields": {
                "exists": False,
                "grand_total": None,
                "expected_grand_total": expected_grand,
                "totals": None,
                "missing_regions": sorted(expected_totals),
                "extra_regions": [],
                "extra_keys": [],
                "wrong_regions": {},
            },
            "detail": "outputs/summary.json does not exist",
        }

    try:
        actual = _parse_strict_json(output_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        return {
            "passed": False,
            "fields": {
                "exists": True,
                "grand_total": None,
                "expected_grand_total": expected_grand,
                "totals": None,
                "missing_regions": sorted(expected_totals),
                "extra_regions": [],
                "extra_keys": [],
                "wrong_regions": {},
            },
            "detail": f"invalid JSON: {exc}",
        }

    if not isinstance(actual, dict):
        return {
            "passed": False,
            "fields": {
                "exists": True,
                "grand_total": None,
                "expected_grand_total": expected_grand,
                "totals": None,
                "missing_regions": sorted(expected_totals),
                "extra_regions": [],
                "extra_keys": [],
                "wrong_regions": {},
            },
            "detail": f"expected JSON object, got {type(actual).__name__}",
        }

    extra_keys = sorted(set(actual) - {"totals", "grand_total"})
    raw_totals = actual.get("totals")
    actual_grand_raw = actual.get("grand_total")
    actual_grand = _as_number(actual_grand_raw)

    if not isinstance(raw_totals, dict):
        return {
            "passed": False,
            "fields": {
                "exists": True,
                "grand_total": actual_grand_raw,
                "expected_grand_total": expected_grand,
                "totals": raw_totals,
                "missing_regions": sorted(expected_totals),
                "extra_regions": [],
                "extra_keys": extra_keys,
                "wrong_regions": {},
            },
            "detail": "'totals' must be a JSON object",
        }

    missing_regions = sorted(set(expected_totals) - set(raw_totals))
    extra_regions = sorted(set(raw_totals) - set(expected_totals))
    wrong_regions: dict[str, dict[str, Any]] = {}
    for region, exp_val in sorted(expected_totals.items()):
        if region not in raw_totals:
            continue
        act_num = _as_number(raw_totals[region])
        if not _num_equal(act_num, exp_val):
            wrong_regions[region] = {"actual": raw_totals[region], "expected": exp_val}

    grand_ok = _num_equal(actual_grand, expected_grand)
    passed = grand_ok and not missing_regions and not extra_regions and not extra_keys and not wrong_regions

    issues: list[str] = []
    if extra_keys:
        issues.append(f"extra top-level keys: {', '.join(extra_keys)}")
    if missing_regions:
        issues.append(f"missing regions: {', '.join(missing_regions)}")
    if extra_regions:
        issues.append(f"extra regions: {', '.join(extra_regions)}")
    if wrong_regions:
        issues.append(f"wrong region totals: {', '.join(sorted(wrong_regions))}")
    if not grand_ok:
        issues.append(f"grand_total={actual_grand_raw!r}, expected {expected_grand:g}")

    return {
        "passed": passed,
        "fields": {
            "exists": True,
            "grand_total": actual_grand_raw,
            "expected_grand_total": expected_grand,
            "totals": dict(raw_totals),
            "missing_regions": missing_regions,
            "extra_regions": extra_regions,
            "extra_keys": extra_keys,
            "wrong_regions": wrong_regions,
        },
        "detail": "ok" if passed else "; ".join(issues),
    }
