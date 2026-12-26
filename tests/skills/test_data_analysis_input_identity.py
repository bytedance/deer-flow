"""Real DuckDB regressions for multi-file loading, lookup, and cache identity."""

import os
import runpy
from pathlib import Path

import pytest

# Real-engine regressions require explicitly prepared optional dependencies.
duckdb = pytest.importorskip("duckdb")
pytest.importorskip("openpyxl")
SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "skills/public/data-analysis/scripts/analyze.py"
)


@pytest.fixture
def analysis():
    return runpy.run_path(str(SCRIPT))


def csv_file(root, name, value):
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    path.write_text(f"value\n{value}\n", encoding="utf-8")
    return str(path)


@pytest.mark.parametrize(
    "names, expected",
    [
        (
            ["report.csv", "report.csv", "report_1.csv"],
            ["report", "report_1", "report_1_1"],
        ),
        (["Report.csv", "report.csv"], ["Report", "report_1"]),
        (["sales-2026.csv", "sales_2026.csv"], ["sales_2026", "sales_2026_1"]),
        (["a-b.csv", "a b.csv", "a_b.csv"], ["a_b", "a_b_1", "a_b_2"]),
    ],
)
def test_each_input_keeps_a_distinct_queryable_table(
    analysis, tmp_path, names, expected
):
    table_map = {}
    with duckdb.connect() as con:
        for i, name in enumerate(names, 1):
            analysis["_load_csv"](con, csv_file(tmp_path / str(i), name, i), table_map)
        assert list(table_map.values()) == expected
        assert len(table_map) == len(names)
        # Map-driven SQL queries and summaries must select the same data as the
        # canonical SQL name printed by inspect; no alias may redirect that name.
        for i, table in enumerate(expected, 1):
            output = analysis["action_query"](
                con, f'SELECT value FROM "{table}"', table_map
            )
            assert output.splitlines()[2].strip() == str(i)
            summary = analysis["action_summary"](con, table, table_map)
            assert f"  mean    : {float(i)}" in summary


def test_cache_reopen_keeps_all_duplicate_inputs(analysis, tmp_path):
    files = [csv_file(tmp_path / str(i), "report.csv", i) for i in (1, 2)]
    scope = analysis["main"].__globals__
    scope["CACHE_DIR"] = str(tmp_path / "cache")

    def load_csv(con, paths):
        table_map = {}
        for file in paths:
            analysis["_load_csv"](con, file, table_map)
        return table_map

    # Exercise the production generation manifest and read-only reopening.
    scope["load_files"] = load_csv
    for _ in range(2):
        with analysis["open_analysis_cache"](files) as (con, restored):
            assert restored == {"report": "report", "report_1": "report_1"}
            output = analysis["action_query"](
                con,
                "SELECT a.value, b.value FROM report a CROSS JOIN report_1 b",
                restored,
            )
            assert output.splitlines()[2].replace(" ", "") == "1|2"
        scope["load_files"] = lambda *_: pytest.fail("published map must be reused")


def test_cache_identity_changes_with_duplicate_input_order(analysis, tmp_path):
    files = [csv_file(tmp_path / str(i), "report.csv", i) for i in (1, 2)]
    assert analysis["compute_files_hash"](files) != analysis["compute_files_hash"](
        files[::-1]
    )


def test_cache_identity_changes_when_file_is_renamed(analysis, tmp_path):
    original = csv_file(tmp_path, "before.csv", 1)
    renamed = csv_file(tmp_path, "after.csv", 1)
    assert analysis["compute_files_hash"]([original]) != analysis["compute_files_hash"](
        [renamed]
    )


def test_cache_identity_preserves_file_boundaries(analysis, tmp_path):
    # Both streams concatenate to b"abc", but their per-file data differs.
    files = [tmp_path / "a.csv", tmp_path / "b.csv"]
    files[0].write_bytes(b"a")
    files[1].write_bytes(b"bc")
    before = analysis["compute_files_hash"]([str(p) for p in files])
    files[0].write_bytes(b"ab")
    files[1].write_bytes(b"c")
    assert analysis["compute_files_hash"]([str(p) for p in files]) != before


def test_relocating_the_same_named_inputs_reuses_cache(analysis, tmp_path):
    first = tmp_path / "year=2025" / "sales.csv"
    first.parent.mkdir()
    first.write_bytes(b"id,year\n1,2020\n2,2021\n")
    relocated = tmp_path / first.name
    relocated.write_bytes(first.read_bytes())
    key = analysis["compute_files_hash"]([str(first)])
    # The pre-#9215 loader cached two 2025 rows under this key for these bytes.
    hive_key = "c7c61b7761d92a6173ad13c644ade10132e26384be48da6769d9e56604d6c279"
    # The subsequent loader could cache another version saved during import.
    live_path_key = "bcc1c64a2d6590f7af8a311de1b44d3cc8a7b64e176a19266d8dd3faed1a8a72"
    assert key not in {hive_key, live_path_key}
    assert key == analysis["compute_files_hash"]([str(relocated)])


@pytest.mark.parametrize(
    "save_at", ["_open_cached_generation", "load_files"], ids=["replace", "restore"]
)
def test_save_during_import_does_not_change_an_archived_csv(
    analysis, tmp_path, monkeypatch, save_at
):
    live = Path(csv_file(tmp_path / "live", "sales.csv", 100))
    archive = csv_file(tmp_path / "archive", "sales.csv", 100)
    replacement = Path(csv_file(tmp_path, "next.csv", 900))
    scope = analysis["main"].__globals__
    scope["CACHE_DIR"] = str(tmp_path / "cache")
    original = scope[save_at]

    def save(*args):
        replacement.replace(live)
        try:
            return original(*args)
        finally:
            # A second save can restore the original bytes before publication.
            if save_at == "load_files":
                live.write_bytes(Path(archive).read_bytes())

    with monkeypatch.context() as patch:
        patch.setitem(scope, save_at, save)
        with analysis["open_analysis_cache"]([str(live)]):
            assert not replacement.exists()

    for _ in range(2):
        with analysis["open_analysis_cache"]([archive]) as (con, _):
            assert con.execute("SELECT value FROM sales").fetchall() == [(100,)]
        scope["load_files"] = lambda *_: pytest.fail("stable archive must be cached")


@pytest.mark.skipif(os.name == "nt", reason="POSIX surrogateescaped filenames")
def test_cache_hash_accepts_non_utf8_filesystem_names(analysis):
    # Even an unreadable POSIX argv path must reach load_files' warning, rather
    # than crashing in the hash function's fallback encoding.
    path = os.fsdecode(b"/missing/report-\xff.csv")
    assert len(analysis["compute_files_hash"]([path])) == 64


def test_excel_duplicate_sheet_names_keep_their_data(analysis, tmp_path):
    # Optional real-spatial integration: no download from the default test run.
    # Supply an already installed official extension directory to opt in.
    extension_dir = os.environ.get("DEERFLOW_TEST_SPATIAL_DIRECTORY")
    if not extension_dir:
        pytest.skip(
            "set DEERFLOW_TEST_SPATIAL_DIRECTORY for real Excel/spatial integration"
        )
    import openpyxl

    table_map = {}
    with duckdb.connect(config={"extension_directory": extension_dir}) as con:
        con.execute("LOAD spatial")
        for i in (1, 2):
            workbook = openpyxl.Workbook()
            sheet = workbook.active
            sheet.title = "Sheet1"
            sheet.append(["value"])
            sheet.append([i])
            path = tmp_path / f"book{i}.xlsx"
            workbook.save(path)
            workbook.close()
            analysis["_load_excel"](con, str(path), table_map)
        assert table_map == {"Sheet1": "Sheet1", "Sheet1_1": "Sheet1_1"}
        output = analysis["action_query"](
            con,
            "SELECT a.value, b.value FROM Sheet1 a CROSS JOIN Sheet1_1 b",
            table_map,
        )
        assert output.splitlines()[2].replace(" ", "") == "1|2"


def test_cli_cache_reopen_and_reorder_select_the_requested_sources(
    analysis, tmp_path, monkeypatch, capsys, caplog
):
    extension_dir = os.environ.get("DEERFLOW_TEST_SPATIAL_DIRECTORY")
    if not extension_dir:
        pytest.skip(
            "set DEERFLOW_TEST_SPATIAL_DIRECTORY for real CLI/spatial integration"
        )
    import logging
    import sys

    connect = duckdb.connect
    # Redirect only the official extension location. All loading, INSTALL/LOAD,
    # SQL, file hashing, database reopening, and CLI actions remain production code.
    monkeypatch.setattr(
        duckdb,
        "connect",
        lambda *a, **kw: connect(
            *a, **kw, config={"extension_directory": extension_dir}
        ),
    )
    analysis["main"].__globals__["CACHE_DIR"] = str(tmp_path / "cache")
    files = [
        csv_file(tmp_path / "owner's uploads" / str(i), "sales-2026.csv", i)
        for i in (1, 2)
    ]
    sql = 'SELECT a.value, b.value FROM "sales-2026" a CROSS JOIN sales_2026_1 b'

    def query(paths):
        monkeypatch.setattr(
            sys,
            "argv",
            [str(SCRIPT), "--files", *paths, "--action", "query", "--sql", sql],
        )
        caplog.clear()
        with caplog.at_level(logging.INFO):
            analysis["main"]()
        return capsys.readouterr().out.splitlines()[2].replace(" ", "")

    assert query(files) == "1|2"
    assert query(files[::-1]) == "2|1"
    assert "Cache hit!" not in caplog.text
    assert query(files[::-1]) == "2|1"
    assert "Cache hit!" in caplog.text


@pytest.mark.parametrize(
    "sql, expected",
    [
        ("SELECT 'sales-2026' AS label FROM sales_2026", {"label": "sales-2026"}),
        ('SELECT value FROM "sales-2026"', {"value": 7}),
        ('SELECT value AS "sales-2026" FROM sales_2026', {"sales-2026": 7}),
        (
            'WITH "sales-2026" AS (SELECT 9 AS value) SELECT * FROM "sales-2026"',
            {"value": 9},
        ),
        (
            'SELECT value FROM "sales-2026" -- sales-2026 is a source alias',
            {"value": 7},
        ),
    ],
)
def test_queries_preserve_sql_semantics(analysis, tmp_path, sql, expected):
    import json

    table_map = {}
    with duckdb.connect() as con:
        analysis["_load_csv"](con, csv_file(tmp_path, "sales-2026.csv", 7), table_map)
        output = tmp_path / "result.json"
        analysis["action_query"](con, sql, table_map, str(output))
        assert output.exists(), "query must succeed without rewriting identifiers"
        assert json.loads(output.read_text()) == [expected]


def test_original_aliases_work_on_read_only_cache(analysis, tmp_path):
    import json

    db = tmp_path / "cached.duckdb"
    table_map = {}
    with duckdb.connect(str(db)) as con:
        analysis["_load_csv"](con, csv_file(tmp_path, "sales-2026.csv", 7), table_map)
    # Double quotes are valid SQL alias characters, but Windows forbids them
    # in disk filenames. Exercise alias escaping independently of the CSV path.
    table_map['sales-"2026'] = table_map.pop("sales-2026")
    before = db.read_bytes()
    with duckdb.connect(str(db), read_only=True) as con:
        for i in range(2):
            output = tmp_path / f"result{i}.json"
            analysis["action_query"](
                con, 'SELECT value FROM "sales-""2026"', table_map, str(output)
            )
            assert output.exists(), "original names must work on cache hits too"
            assert json.loads(output.read_text()) == [{"value": 7}]
    assert db.read_bytes() == before
    with duckdb.connect(str(db), read_only=True) as con:
        assert (
            con.execute(
                "SELECT view_name FROM duckdb_views() WHERE NOT internal"
            ).fetchall()
            == []
        )


def test_csv_paths_are_bound_as_values(analysis, tmp_path):
    table_map = {}
    with duckdb.connect() as con:
        path = csv_file(tmp_path / "owner's uploads", "sales'2026.csv", 7)
        analysis["_load_csv"](con, path, table_map)
        assert table_map == {"sales'2026": "sales_2026"}
        assert con.execute("SELECT value FROM sales_2026").fetchall() == [(7,)]


@pytest.mark.parametrize(
    "requested, neighbor",
    [
        ("orders[1].csv", "orders1.csv"),
        ("batch[1]/orders.csv", "batch1/orders.csv"),
        pytest.param(
            "orders*?.csv",
            "orders12.csv",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="invalid Windows filename"
            ),
        ),
        pytest.param(
            r"west\orders[1].csv",
            "west/orders1.csv",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="backslash is a separator"
            ),
        ),
    ],
)
def test_csv_import_reads_only_the_named_file(analysis, tmp_path, requested, neighbor):
    selected = tmp_path / requested
    other = tmp_path / neighbor
    csv_file(selected.parent, selected.name, 20)
    csv_file(other.parent, other.name, 900)
    with duckdb.connect() as con:
        tables = analysis["load_files"](con, [str(selected)])
        table = tables[selected.stem]
        assert con.execute(f'SELECT value FROM "{table}"').fetchall() == [(20,)]


def test_inspect_and_summary_handle_quoted_headers(analysis, tmp_path):
    import csv

    path = tmp_path / "report.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(['net"amount', 'customer"name'])
        writer.writerows([(10, "Alice"), (20, "Alice"), (None, "Bob")])
    table_map = {}
    with duckdb.connect() as con:
        analysis["_load_csv"](con, str(path), table_map)
        inspected = analysis["action_inspect"](con, table_map)
        assert '  net"amount: 2 / 3' in inspected
        assert '  customer"name: 3 / 3' in inspected
        summary = analysis["action_summary"](con, "report", table_map)
        assert "Error computing stats" not in summary
        assert "  mean    : 15.0000" in summary
        assert "  unique  : 2" in summary
        assert "    Alice: 2 (66.7%)" in summary


@pytest.mark.parametrize("fallback", [False, True])
def test_inspect_keeps_multiline_names_on_one_line(analysis, monkeypatch, fallback):
    if fallback:
        monkeypatch.delattr(duckdb.DuckDBPyConnection, "fetchdf")

    with duckdb.connect() as con:
        con.execute("""CREATE TABLE sales AS SELECT 'a\r\nb' AS "order\nnote" """)
        lines = analysis["action_inspect"](con, {"Q1\rsales": "sales"}).splitlines()

    assert r'Table: Q1\rsales (SQL name: "sales")' in lines
    assert r"  order\nnote: 1 / 1" in lines
    assert any(line.startswith(r"order\nnote") and "VARCHAR" in line for line in lines)
    sample = lines.index("Sample data (first 5 rows):")
    assert lines[sample + 1].strip() == r"order\nnote"
    assert lines[sample + 2].strip() == r"a\r\nb"


def test_summary_keeps_multiline_names_and_values_on_one_line(analysis):
    with duckdb.connect() as con:
        con.execute("""CREATE TABLE sales AS SELECT 'a\r\nb' AS "order\nnote" """)
        summary = analysis["action_summary"](con, "Q1\rsales", {"Q1\rsales": "sales"})

    lines = summary.splitlines()
    assert r"Statistical Summary: Q1\rsales" in lines
    assert r"--- order\nnote (VARCHAR) ---" in lines
    assert r"  top     : a\r\nb" in lines
    assert r"    a\r\nb: 1 (100.0%)" in lines


def test_excel_paths_and_sheet_names_are_bound_as_values(analysis, tmp_path):
    extension_dir = os.environ.get("DEERFLOW_TEST_SPATIAL_DIRECTORY")
    if not extension_dir:
        pytest.skip("set DEERFLOW_TEST_SPATIAL_DIRECTORY for real Excel integration")
    import openpyxl

    path = tmp_path / "owner's report.xlsx"
    workbook = openpyxl.Workbook()
    workbook.active.title = "owner's sales"
    workbook.active.append(["value"])
    workbook.active.append([7])
    workbook.save(path)
    workbook.close()
    table_map = {}
    with duckdb.connect(config={"extension_directory": extension_dir}) as con:
        con.execute("LOAD spatial")
        analysis["_load_excel"](con, str(path), table_map)
        assert table_map == {"owner's sales": "owner_s_sales"}
        assert con.execute("SELECT value FROM owner_s_sales").fetchall() == [(7,)]


@pytest.mark.parametrize("name", ["sales.csv", "report[1].csv"])
def test_a_hive_style_directory_does_not_override_csv_columns(analysis, tmp_path, name):
    directory = tmp_path / "year=2025"
    directory.mkdir()
    source = directory / name
    source.write_text("year,amount\n1999,5\n", encoding="utf-8")

    table_map = {}
    with duckdb.connect() as con:
        analysis["_load_csv"](con, str(source), table_map)
        table = next(iter(table_map.values()))
        rows = con.execute(f'SELECT year, amount FROM "{table}"').fetchall()

    assert rows == [(1999, 5)]
