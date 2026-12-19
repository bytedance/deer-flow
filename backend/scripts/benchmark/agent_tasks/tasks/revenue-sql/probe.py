"""Check the SQL and the actual DuckDB JSON export offline, without running submitted code."""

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


def _normalized(sql: str) -> str:
    text = " ".join(sql.strip().removesuffix(";").split()).casefold()
    # DuckDB's / performs true division for both integer and decimal operands.
    # Only canonicalize whole-number literals. Leave the query structure intact.
    text = re.sub(r"(?<![\w.])([0-9]+)\.0+(?![\w.])", r"\1", text)
    return re.sub(r"\s*([(),/=\-])\s*", r"\1", text)


def check_query(ctx: ProbeContext) -> dict:
    expected = (ctx.hidden / "expected.sql").read_text(encoding="utf-8")
    try:
        passed = _normalized(_output(ctx, "answer.sql")) == _normalized(expected)
    except ValueError:
        passed = False
    return {"passed": passed, "fields": {"template_matches": passed}, "detail": "ok" if passed else "Check the dashboard query and accounting rules"}


def check_rows(ctx: ProbeContext) -> dict:
    expected = parse_strict_json((ctx.hidden / "expected.json").read_text(encoding="utf-8"), parse_float=Decimal)
    try:
        rows = parse_strict_json(_output(ctx, "revenue.json"), parse_float=Decimal)
    except (ValueError, InvalidOperation):
        rows = None
    passed = rows == expected
    fields = {"row_count": len(rows) if isinstance(rows, list) else None, "rows_match": passed}
    return {"passed": passed, "fields": fields, "detail": "ok" if passed else "Expected the ordered DuckDB rows with per-order and total net revenue in yuan"}
