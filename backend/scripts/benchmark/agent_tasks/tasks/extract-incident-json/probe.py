"""Deterministic value probe for ``extract-incident-json``."""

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


def _values_match(actual: Any, expected: Any) -> bool:
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual is expected
    if isinstance(expected, int):
        return isinstance(actual, int) and not isinstance(actual, bool) and actual == expected
    if isinstance(expected, str):
        return isinstance(actual, str) and actual.strip() == expected
    return actual == expected


def check_incident(ctx: ProbeContext) -> dict[str, Any]:
    """Compare ``outputs/incident.json`` against ``hidden/expected.json``."""
    expected_data = json.loads((ctx.hidden / "expected.json").read_text(encoding="utf-8"))
    expected: dict[str, Any] = dict(expected_data["expected"])

    base = ctx.user_data.resolve()
    output_path = (base / "outputs" / "incident.json").resolve()
    if not output_path.is_relative_to(base) or not output_path.is_file():
        return {
            "passed": False,
            "fields": {
                "exists": False,
                "observed": None,
                "missing_keys": sorted(expected),
                "extra_keys": [],
                "wrong_fields": {},
            },
            "detail": "outputs/incident.json does not exist",
        }

    try:
        actual = _parse_strict_json(output_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        return {
            "passed": False,
            "fields": {
                "exists": True,
                "observed": None,
                "missing_keys": sorted(expected),
                "extra_keys": [],
                "wrong_fields": {},
            },
            "detail": f"invalid JSON: {exc}",
        }

    if not isinstance(actual, dict):
        return {
            "passed": False,
            "fields": {
                "exists": True,
                "observed": actual,
                "missing_keys": sorted(expected),
                "extra_keys": [],
                "wrong_fields": {},
            },
            "detail": f"expected JSON object, got {type(actual).__name__}",
        }

    missing_keys = sorted(set(expected) - set(actual))
    extra_keys = sorted(set(actual) - set(expected))
    wrong_fields: dict[str, dict[str, Any]] = {}
    for key, exp_val in sorted(expected.items()):
        if key not in actual:
            continue
        if not _values_match(actual[key], exp_val):
            wrong_fields[key] = {"actual": actual[key], "expected": exp_val}

    passed = not missing_keys and not extra_keys and not wrong_fields
    issues: list[str] = []
    if missing_keys:
        issues.append(f"missing keys: {', '.join(missing_keys)}")
    if extra_keys:
        issues.append(f"extra keys: {', '.join(extra_keys)}")
    if wrong_fields:
        issues.append(f"wrong values: {', '.join(sorted(wrong_fields))}")

    return {
        "passed": passed,
        "fields": {
            "exists": True,
            "observed": {k: actual.get(k) for k in expected if k in actual},
            "missing_keys": missing_keys,
            "extra_keys": extra_keys,
            "wrong_fields": wrong_fields,
        },
        "detail": "ok" if passed else "; ".join(issues),
    }
