"""Deterministic value probe for ``join-inventory-csv``."""

from __future__ import annotations

import csv
import io
import json
import math
from typing import Any

from scripts.benchmark.agent_tasks.bundle import ProbeContext


def _parse_number(raw: str) -> float | None:
    try:
        val = float(raw.strip())
    except (ValueError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def _num_equal(actual: float | None, expected: float) -> bool:
    return actual is not None and math.isclose(actual, expected, rel_tol=0.0, abs_tol=1e-9)


def check_inventory(ctx: ProbeContext) -> dict[str, Any]:
    """Verify ``outputs/inventory_value.csv`` against ``hidden/expected.json``."""
    expected_data = json.loads((ctx.hidden / "expected.json").read_text(encoding="utf-8"))
    expected_header: list[str] = list(expected_data["header"])
    expected_rows: list[dict[str, Any]] = list(expected_data["rows"])
    expected_by_sku = {row["sku"]: row for row in expected_rows}
    expected_order = [row["sku"] for row in expected_rows]

    base = ctx.user_data.resolve()
    output_path = (base / "outputs" / "inventory_value.csv").resolve()
    if not output_path.is_relative_to(base) or not output_path.is_file():
        return {
            "passed": False,
            "fields": {
                "exists": False,
                "header": None,
                "row_count": 0,
                "skus": [],
                "duplicate_skus": [],
                "missing_skus": expected_order,
                "extra_skus": [],
                "wrong_rows": {},
                "sorted": False,
            },
            "detail": "outputs/inventory_value.csv does not exist",
        }

    try:
        text = output_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return {
            "passed": False,
            "fields": {
                "exists": True,
                "header": None,
                "row_count": 0,
                "skus": [],
                "duplicate_skus": [],
                "missing_skus": expected_order,
                "extra_skus": [],
                "wrong_rows": {},
                "sorted": False,
            },
            "detail": f"could not decode CSV as UTF-8: {exc}",
        }

    try:
        raw_rows = list(csv.reader(io.StringIO(text, newline=""), strict=True))
    except csv.Error as exc:
        return {
            "passed": False,
            "fields": {
                "exists": True,
                "header": None,
                "row_count": 0,
                "skus": [],
                "duplicate_skus": [],
                "missing_skus": expected_order,
                "extra_skus": [],
                "wrong_rows": {},
                "sorted": False,
            },
            "detail": f"invalid CSV: {exc}",
        }

    if not raw_rows:
        return {
            "passed": False,
            "fields": {
                "exists": True,
                "header": [],
                "row_count": 0,
                "skus": [],
                "duplicate_skus": [],
                "missing_skus": expected_order,
                "extra_skus": [],
                "wrong_rows": {},
                "sorted": False,
            },
            "detail": "CSV file is empty",
        }

    header = list(raw_rows[0])
    data_rows = raw_rows[1:]
    if header != expected_header:
        return {
            "passed": False,
            "fields": {
                "exists": True,
                "header": header,
                "row_count": len(data_rows),
                "skus": [],
                "duplicate_skus": [],
                "missing_skus": expected_order,
                "extra_skus": [],
                "wrong_rows": {},
                "sorted": False,
            },
            "detail": f"header mismatch: got {header!r}, expected {expected_header!r}",
        }

    malformed_rows: list[int] = []
    skus: list[str] = []
    seen_skus: set[str] = set()
    duplicate_skus: list[str] = []
    wrong_rows: dict[str, dict[str, Any]] = {}

    for index, row in enumerate(data_rows, start=1):
        if len(row) != len(expected_header):
            malformed_rows.append(index)
            continue
        sku, name, qty_raw, val_raw = (cell.strip() for cell in row)
        skus.append(sku)
        if sku in seen_skus:
            if sku not in duplicate_skus:
                duplicate_skus.append(sku)
            continue
        seen_skus.add(sku)

        exp = expected_by_sku.get(sku)
        if exp is None:
            continue
        qty = _parse_number(qty_raw)
        val = _parse_number(val_raw)
        diffs: dict[str, Any] = {}
        if name != exp["name"]:
            diffs["name"] = {"actual": name, "expected": exp["name"]}
        if not _num_equal(qty, float(exp["total_qty"])):
            diffs["total_qty"] = {"actual": qty_raw, "expected": exp["total_qty"]}
        if not _num_equal(val, float(exp["stock_value"])):
            diffs["stock_value"] = {"actual": val_raw, "expected": exp["stock_value"]}
        if diffs:
            wrong_rows[sku] = diffs

    missing_skus = [sku for sku in expected_order if sku not in seen_skus]
    extra_skus = sorted(sku for sku in seen_skus if sku not in expected_by_sku)
    is_sorted = skus == sorted(skus)

    passed = not malformed_rows and not duplicate_skus and not missing_skus and not extra_skus and not wrong_rows and is_sorted and len(data_rows) == len(expected_rows)

    issues: list[str] = []
    if malformed_rows:
        issues.append(f"malformed row count at rows {malformed_rows}")
    if duplicate_skus:
        issues.append(f"duplicate skus: {', '.join(duplicate_skus)}")
    if missing_skus:
        issues.append(f"missing skus: {', '.join(missing_skus)}")
    if extra_skus:
        issues.append(f"extra skus: {', '.join(extra_skus)}")
    if wrong_rows:
        issues.append(f"wrong values for skus: {', '.join(sorted(wrong_rows))}")
    if not is_sorted:
        issues.append(f"rows not sorted by sku ascending: {skus}")
    if len(data_rows) != len(expected_rows) and not issues:
        issues.append(f"row count mismatch: got {len(data_rows)}, expected {len(expected_rows)}")

    return {
        "passed": passed,
        "fields": {
            "exists": True,
            "header": header,
            "row_count": len(data_rows),
            "skus": skus,
            "duplicate_skus": duplicate_skus,
            "missing_skus": missing_skus,
            "extra_skus": extra_skus,
            "wrong_rows": wrong_rows,
            "sorted": is_sorted,
        },
        "detail": "ok" if passed else "; ".join(issues),
    }
