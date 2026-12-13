"""Deterministic value probe for ``deliver-csv-summary``."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from scripts.benchmark.agent_tasks.bundle import ProbeContext
from scripts.benchmark.agent_tasks.checks import parse_strict_json, read_output


def _plain_decimal(token: str) -> Decimal:
    if "e" in token.lower():
        raise ValueError("write totals in plain decimal notation")
    return Decimal(token)


def _matches(value: Any, expected: int) -> bool:
    return type(value) in (int, Decimal) and value == expected


def check_totals(ctx: ProbeContext) -> dict[str, Any]:
    """Compare sums without rounding the answer through a binary float."""
    expected = json.loads((ctx.hidden / "expected.json").read_text(encoding="utf-8"))
    totals = expected["totals"]
    base = ctx.user_data.resolve()
    path = (base / "outputs" / "summary.json").resolve()
    if not path.is_relative_to(base) or not path.is_file():
        return {"passed": False, "fields": {"exists": False}, "detail": "outputs/summary.json does not exist"}
    try:
        actual = parse_strict_json(read_output(path), parse_float=_plain_decimal)
    except ValueError as exc:
        return {"passed": False, "fields": {"exists": True}, "detail": f"invalid summary: {exc}"}
    if not isinstance(actual, dict) or not isinstance(actual.get("totals"), dict):
        return {"passed": False, "fields": {"exists": True}, "detail": "expected a JSON object with a 'totals' object"}

    observed = actual["totals"]
    missing = sorted(totals.keys() - observed.keys())
    extra = sorted(observed.keys() - totals.keys())
    extra_keys = sorted(actual.keys() - {"totals", "grand_total"})
    wrong = sorted(region for region in totals.keys() & observed.keys() if not _matches(observed[region], totals[region]))
    grand_ok = _matches(actual.get("grand_total"), expected["grand_total"])
    passed = grand_ok and not missing and not extra and not extra_keys and not wrong

    issues = []
    if missing:
        issues.append(f"missing regions: {', '.join(missing)}")
    if extra:
        issues.append(f"{len(extra)} extra regions")
    if extra_keys:
        issues.append(f"{len(extra_keys)} extra top-level keys")
    if wrong:
        issues.append(f"wrong region totals: {', '.join(wrong)}")
    if not grand_ok:
        issues.append("wrong grand_total")

    return {
        "passed": passed,
        "fields": {"exists": True, "grand_total_correct": grand_ok, "missing_regions": missing, "extra_regions": extra, "extra_keys": extra_keys, "wrong_regions": wrong},
        "detail": "ok" if passed else "; ".join(issues),
    }
