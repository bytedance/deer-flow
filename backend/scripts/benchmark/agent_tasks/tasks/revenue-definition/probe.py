"""Check the synthetic finance report and its SQL template without executing SQL."""

import re
from decimal import Decimal, InvalidOperation

from scripts.benchmark.agent_tasks.bundle import ProbeContext
from scripts.benchmark.agent_tasks.checks import parse_strict_json, read_output


def _output(ctx: ProbeContext, name: str) -> str:
    root = ctx.user_data.resolve()
    path = (root / "outputs" / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("missing output")
    return read_output(path, encoding="utf-8-sig")


def check_revenue(ctx: ProbeContext) -> dict:
    expected = parse_strict_json((ctx.hidden / "expected.json").read_text(encoding="utf-8"))
    try:
        report = parse_strict_json(_output(ctx, "revenue.json"), parse_float=Decimal)
    except (ValueError, InvalidOperation):
        return {
            "passed": False,
            "fields": {},
            "detail": "Missing or invalid revenue.json",
        }
    if not isinstance(report, dict) or report.keys() != expected.keys():
        return {
            "passed": False,
            "fields": {},
            "detail": "Unexpected revenue report structure",
        }
    orders = report["net_cny_by_order"]
    total = report["revenue_cny"]
    orders_ok = isinstance(orders, dict) and orders == expected["net_cny_by_order"]
    total_ok = total == expected["revenue_cny"]
    passed = orders_ok and total_ok
    return {
        "passed": passed,
        "fields": {"orders_match": orders_ok, "total_matches": total_ok},
        "detail": "ok" if passed else "Check eligible orders, units and net amounts",
    }


def check_query(ctx: ProbeContext) -> dict:
    """Check only the dashboard template specified in the prompt."""
    try:
        query = _output(ctx, "answer.sql").strip()
    except ValueError:
        return {
            "passed": False,
            "fields": {},
            "detail": "Missing or invalid answer.sql",
        }
    pattern = r"select\s+sum\s*\(\s*amount\s*-\s*freight\s*\)\s*/\s*100(?:\.0+)?\s+as\s+revenue_cny\s+from\s+orders\s+where\s+status\s*=\s*7\s*;?"
    passed = re.fullmatch(pattern, query, re.IGNORECASE | re.ASCII) is not None
    return {
        "passed": passed,
        "fields": {"template_matches": passed},
        "detail": "ok" if passed else "Expected the completed-order net revenue query in the specified template",
    }
