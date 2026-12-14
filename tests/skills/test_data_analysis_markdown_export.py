"""Markdown and other text outputs preserve the shape of real DuckDB query results."""

import csv
import html
import json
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
        ("*Product*", "_SALE_", "&#42;Product&#42;", "&#95;SALE&#95;"),
        (
            "[Quarter]",
            "[Q4](https://example.com)",
            "&#91;Quarter&#93;",
            "&#91;Q4&#93;(https&#58;//example.com)",
        ),
        (
            "`code`",
            "~~old~~ and $x$",
            "&#96;code&#96;",
            "&#126;&#126;old&#126;&#126; and &#36;x&#36;",
        ),
        (
            "A & B",
            "<br> &amp;\nnext",
            "A &amp; B",
            "&lt;br&gt; &amp;amp;<br>next",
        ),
        (
            "https://example.com/a_b",
            "https://example.com/a_b?first=1&second=2",
            "https&#58;//example.com/a&#95;b",
            "https&#58;//example.com/a&#95;b?first=1&amp;second=2",
        ),
        (
            "www.example.com/a_b",
            "first_last@example.com",
            "www&#46;example.com/a&#95;b",
            "first&#95;last&#64;example.com",
        ),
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
        # Markdown escapes inline markup as character references (#9108).
        cells = [html.unescape(cell.strip()) for cell in text.splitlines()[2].strip("|").split("|")]
    assert cells == NESTED_TEXT


def test_console_table_keeps_multiline_headers_and_values_on_one_line():
    analysis = runpy.run_path(str(SCRIPT))
    with duckdb.connect() as con:
        sql = "SELECT 'a\rb\nc\r\nd' AS \"order\nnotes\", 42 AS id"
        result = analysis["action_query"](con, sql, {})
    assert result.splitlines() == [
        r"order\nnotes | id",
        "-------------+---",
        r"a\rb\nc\r\nd | 42",
        "",
        "(1 rows)",
    ]


def test_console_clips_long_headers_to_the_same_width_as_values():
    analysis = runpy.run_path(str(SCRIPT))
    name = "a" * 52
    with duckdb.connect() as con:
        result = analysis["action_query"](con, f'SELECT 1 AS "{name}", 2 AS id', {})
    header, separator, row = result.splitlines()[:3]
    assert header == f"{name[:40]} | id"
    assert header.index("|") == separator.index("+") == row.index("|")


def test_console_table_writes_nested_values_as_text(capsys):
    analysis = runpy.run_path(str(SCRIPT))
    with duckdb.connect() as con:
        analysis["action_query"](con, NESTED_SQL, {}, None)
    row = capsys.readouterr().out.splitlines()[2]
    # The console table cuts each cell at 40 characters.
    expected = ["NULL", *(text[:40] for text in NESTED_TEXT[1:])]
    assert [cell.strip() for cell in row.split(" | ")] == expected


def _only_cell(text, extension):
    if extension == "csv":
        return list(csv.reader(text.splitlines()))[1][0]
    return html.unescape(text.splitlines()[2].strip().strip("|").strip())


@pytest.mark.parametrize("extension", ["csv", "md"])
@pytest.mark.parametrize(
    "sql, expected",
    [
        ("[1.0, 'NaN'::DOUBLE]", [1.0, "NaN"]),
        ("[1.0, 'Infinity'::DOUBLE, '-Infinity'::DOUBLE]", [1.0, "Infinity", "-Infinity"]),
        ("{'x': 'NaN'::DOUBLE, 'y': 2.0}", {"x": "NaN", "y": 2.0}),
    ],
    ids=["nan", "infinity", "struct"],
)
def test_text_exports_write_nested_non_finite_floats_as_json_strings(tmp_path, extension, sql, expected):
    analysis = runpy.run_path(str(SCRIPT))
    output = tmp_path / f"result.{extension}"
    with duckdb.connect() as con:
        analysis["action_query"](con, f"SELECT {sql} AS v", {}, str(output))
    # Bare NaN/Infinity are rejected by JSON.parse, so the cell must be strict JSON.
    cell = _only_cell(output.read_text(encoding="utf-8"), extension)
    assert json.loads(cell, parse_constant=lambda name: pytest.fail(f"bare {name}")) == expected


@pytest.mark.parametrize("extension", ["csv", "md"])
def test_text_exports_keep_top_level_non_finite_floats_as_plain_text(tmp_path, extension):
    # A top-level cell is plain text, not JSON, so it keeps DuckDB's own spelling.
    analysis = runpy.run_path(str(SCRIPT))
    output = tmp_path / f"result.{extension}"
    with duckdb.connect() as con:
        analysis["action_query"](con, "SELECT 'NaN'::DOUBLE AS v", {}, str(output))
    assert _only_cell(output.read_text(encoding="utf-8"), extension) == "nan"
