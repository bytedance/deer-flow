"""Markdown and other text outputs preserve the shape of real DuckDB query results."""

import csv
import runpy
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("openpyxl")
SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "skills/public/data-analysis/scripts/analyze.py"
)


@pytest.mark.parametrize(
    "header, value, expected_header, expected_value",
    [
        ("left|right", "a|b", r"left\|right", r"a\|b"),
        ("notes", "first\nsecond", "notes", "first<br>second"),
        ("first\r\nsecond", "a\rb\r\nc", "first<br>second", "a<br>b<br>c"),
        ("path", r"a\|b", "path", r"a\\\|b"),
        ("数量", 12, "数量", "12"),
    ],
)
def test_query_markdown_export_keeps_each_cell_on_one_line(
    tmp_path, header, value, expected_header, expected_value
):
    analysis = runpy.run_path(str(SCRIPT))
    output = tmp_path / "result.md"
    with duckdb.connect() as con:
        con.execute('CREATE TABLE input ("' + header.replace('"', '""') + '" VARCHAR)')
        con.execute("INSERT INTO input VALUES (?)", [value])
        analysis["action_query"](con, "SELECT * FROM input", {}, str(output))
    assert output.read_text(encoding="utf-8").splitlines() == [
        f"| {expected_header} |",
        "| --- |",
        f"| {expected_value} |",
    ]


# A per-customer roll-up: NULL, a list of dates, a struct with a TIMESTAMP, a
# DECIMAL and a BLOB, a top-level BLOB, and a MAP keyed by DATE (histogram()).
NESTED_SQL = (
    "SELECT NULL::VARCHAR AS note, "
    "[DATE '2024-01-02', DATE '2024-01-03'] AS order_dates, "
    "{'last': TIMESTAMP '2024-01-03 10:30:00', 'total': 3.75::DECIMAL(10,2), 'sig': 'ab'::BLOB} AS summary, "
    "'ab'::BLOB AS raw, MAP([DATE '2024-01-02'], [1]) AS per_day"
)
NESTED_TEXT = [
    "",
    '["2024-01-02", "2024-01-03"]',
    '{"last": "2024-01-03 10:30:00", "total": 3.75, "sig": "6162"}',
    "6162",
    '{"2024-01-02": 1}',
]


@pytest.mark.parametrize("extension", ["csv", "md"])
def test_text_exports_write_nested_values_and_null_as_text(tmp_path, extension):
    analysis = runpy.run_path(str(SCRIPT))
    output = tmp_path / f"result.{extension}"
    with duckdb.connect() as con:
        analysis["action_query"](con, NESTED_SQL, {}, str(output))
    text = output.read_text(encoding="utf-8")
    if extension == "csv":
        cells = list(csv.reader(text.splitlines()))[1]
    else:
        cells = [cell.strip() for cell in text.splitlines()[2].strip("|").split("|")]
    assert cells == NESTED_TEXT


def test_console_table_writes_nested_values_as_text(capsys):
    analysis = runpy.run_path(str(SCRIPT))
    with duckdb.connect() as con:
        analysis["action_query"](con, NESTED_SQL, {}, None)
    row = capsys.readouterr().out.splitlines()[2]
    # The console table cuts each cell at 40 characters.
    expected = ["NULL", *(text[:40] for text in NESTED_TEXT[1:])]
    assert [cell.strip() for cell in row.split(" | ")] == expected
