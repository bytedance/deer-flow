"""Real DuckDB regressions for multi-file loading, lookup, and cache identity."""

import os
import runpy
from decimal import Decimal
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

    # Exercise the production generation manifest and read-only reopening.
    for _ in range(2):
        with analysis["open_analysis_cache"](files) as (con, restored, complete):
            assert complete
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
    legacy_key = "c7c61b7761d92a6173ad13c644ade10132e26384be48da6769d9e56604d6c279"
    assert key != legacy_key
    assert key == analysis["compute_files_hash"]([str(relocated)])


def test_csv_integer_columns_named_key_and_value(analysis, tmp_path):
    path = tmp_path / "pairs.csv"
    path.write_bytes(b"key,value\n1,2\n3,4\n5,6\n")
    with duckdb.connect() as con:
        analysis["_load_csv"](con, str(path), {})
        rows = con.execute('SELECT "key", "value" FROM pairs ORDER BY 1').fetchall()
    assert rows == [(1, 2), (3, 4), (5, 6)]


@pytest.mark.parametrize("literal", ["0xff", "0b110"])
def test_late_csv_fraction_keeps_incompatible_values_as_text(analysis, tmp_path, literal):
    path = tmp_path / "sales.csv"
    path.write_bytes(
        b"mixed,amount\n" + b"10,10\n" * 21000 + f"{literal},\n1.25,1.25\n".encode()
    )
    with duckdb.connect() as con:
        analysis["_load_csv"](con, str(path), {})
        rows = con.execute(
            "SELECT mixed, amount, count(*) FROM sales GROUP BY ALL"
        ).fetchall()
    assert set(rows) == {("10", 10.0, 21000), (literal, None, 1), ("1.25", 1.25, 1)}


def test_late_csv_fractions_survive_import_and_cache_reuse(analysis, tmp_path):
    path = tmp_path / "sales.csv"
    path.write_bytes(b"amount\n" + b"10\n" * 21000 + b"0.49\n")
    files = [str(path)]
    scope = analysis["main"].__globals__
    scope["CACHE_DIR"] = str(tmp_path / "cache")
    for _ in range(2):
        with analysis["open_analysis_cache"](files) as (con, _, _):
            total = con.execute("SELECT sum(amount) FROM sales").fetchone()[0]
            assert total == pytest.approx(210000.49, abs=1e-6)
        scope["load_files"] = lambda *_: pytest.fail("expected a cache hit")
    # The old loader cached 210000 for these exact bytes.
    legacy_key = "1cebf99c5b6aec72a0f3399203257494bf6311ebe0c32247beb8a991b3d88b75"
    assert analysis["compute_files_hash"](files) != legacy_key


def test_late_csv_decimals_keep_large_integers_and_other_types(analysis, tmp_path):
    directory = tmp_path / "year=2025"
    directory.mkdir()
    path = directory / "sales[1].csv"
    path.write_bytes(
        b'year,"net""amount",rate,active,wide,shifted\n'
        + b"1999,9007199254740993,12,true,9007199254740993,10\n" * 21000
        + b"1999,9007199254740992,1e2,0,1e18,9007199253e9\n"
        + b"1999,1.25e-9,0.00000000000000000001,false,1e-21,1.0_1\n"
    )
    with duckdb.connect() as con:
        tables, _ = analysis["load_files"](con, [str(path)])
        table = tables[path.stem]
        result = con.execute(
            f'''SELECT min(year), sum(active), count(distinct "net""amount"),
                       max("net""amount"), min("net""amount"), min(rate), max(rate),
                       min(shifted), max(shifted)
                FROM "{table}"'''
        ).fetchone()
        # 19 integer digits plus 21 fractional digits exceed DuckDB's limit.
        assert set(con.execute(f'SELECT DISTINCT wide FROM "{table}"').fetchall()) == {
            ("9007199254740993",),
            ("1e18",),
            ("1e-21",),
        }
    assert result == (
        1999,
        21000,
        3,
        9007199254740993,
        Decimal("1.25e-9"),
        Decimal("1e-20"),
        100,
        Decimal("1.01"),
        9007199253000000000,
    )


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


def test_excel_duplicate_headers_keep_values_under_their_own_names(analysis, tmp_path):
    extension_dir = os.environ.get("DEERFLOW_TEST_SPATIAL_DIRECTORY")
    if not extension_dir:
        pytest.skip("set DEERFLOW_TEST_SPATIAL_DIRECTORY for real Excel integration")
    import openpyxl

    path = tmp_path / "sales.xlsx"
    # Streaming writers can omit both trailing empty cells and sheet dimensions.
    workbook = openpyxl.Workbook(write_only=True)
    sheet = workbook.create_sheet("Codes")
    sheet.append(["OGC_FID", None, "Field2", "É", "é", "Field7", None])
    sheet.append([101, 102, 103, 104, 105, 106, 107])
    sheet = workbook.create_sheet("Sales")
    sheet.append(["Amount", "amount", "Amount_1", 'Tax "A"', 'Tax "A"'])
    sheet.append([10, 20, 30, 40, 50])
    workbook.save(path)
    workbook.close()

    with duckdb.connect(config={"extension_directory": extension_dir}) as con:
        con.execute("LOAD spatial")
        assert analysis["_load_excel"](con, str(path), {})
        assert con.execute(
            'SELECT Amount, amount_2, Amount_1, "Tax ""A""", "Tax ""A""_1" FROM Sales'
        ).fetchall() == [(10, 20, 30, 40, 50)]
        assert con.execute(
            'SELECT OGC_FID_1, OGC_FID, Field2_1, Field2, "É", "é", Field7, Field7_1 FROM Codes'
        ).fetchall() == [(2, 101, 102, 103, 104, 105, 106, 107)]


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
        tables, complete = analysis["load_files"](con, [str(selected)])
        assert complete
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
