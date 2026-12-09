"""JSON record exports must not silently discard duplicate SQL columns."""

import csv
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("openpyxl")
SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "skills/public/data-analysis/scripts/analyze.py"
)


@pytest.fixture
def analysis():
    return runpy.run_path(str(SCRIPT))


@pytest.fixture
def cached_source(analysis, tmp_path):
    # A real matching cache keeps CLI tests offline without a spatial download.
    source = tmp_path / "input.csv"
    source.write_text("id\n1\n", encoding="utf-8")
    temp_root = tmp_path / "temp"
    scope = analysis["main"].__globals__
    scope["CACHE_DIR"] = str(temp_root / ".data-analysis-cache")

    def load_csv(con, files):
        table_map = {}
        for path in files:
            analysis["_load_csv"](con, path, table_map)
        return table_map

    # Seed through real generation publication, bypassing only spatial setup.
    scope["load_files"] = load_csv
    with analysis["open_analysis_cache"]([str(source)]):
        pass
    return source, temp_root


@pytest.fixture
def opened_connections(analysis, monkeypatch):
    connections = []

    def connect(*args, **kwargs):
        con = duckdb.connect(*args, **kwargs)
        connections.append(con)
        return con

    monkeypatch.setitem(
        analysis["main"].__globals__,
        "duckdb",
        SimpleNamespace(connect=connect, Error=duckdb.Error),
    )
    yield connections
    for con in connections:
        con.close()


@pytest.mark.parametrize("columns", [["id", "id"], ["数量", "数量"]])
@pytest.mark.parametrize("rows", [[(1, 2)], []])
@pytest.mark.parametrize("existing", [False, True])
def test_json_export_rejects_duplicate_keys_before_writing(
    analysis, tmp_path, columns, rows, existing
):
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    if existing:
        output.write_bytes(original)

    with pytest.raises(ValueError, match="unique column names.*SQL aliases"):
        analysis["_export_results"](columns, rows, str(output))

    if existing:
        assert output.read_bytes() == original
    else:
        assert not output.exists()


@pytest.mark.parametrize(
    "columns, duplicates",
    [
        (["z", "id", "id", "z", "z", "ID", "other"], ["z", "id"]),
        (["数量", "name", "数量", "name", "Name"], ["数量", "name"]),
        (["line\nbreak", "", "line\nbreak", ""], ["line\nbreak", ""]),
    ],
)
def test_json_error_names_exact_duplicates_once_in_column_order(
    analysis, tmp_path, columns, duplicates
):
    with pytest.raises(ValueError) as error:
        analysis["_export_results"](columns, [], str(tmp_path / "result.json"))

    assert str(error.value) == (
        "JSON export requires unique column names; duplicates: "
        + ", ".join(repr(name) for name in duplicates)
        + ". Use SQL aliases (AS) to give each result column a distinct name."
    )
    assert "\n" not in str(error.value)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 AS id, 2 AS id",
        "SELECT a.id, b.id FROM (VALUES (1)) a(id) CROSS JOIN (VALUES (2)) b(id)",
        "SELECT 1 AS id, 2 AS id WHERE FALSE",
    ],
)
def test_query_json_export_rejects_duplicate_result_columns(analysis, tmp_path, sql):
    output = tmp_path / "result.JSON"
    with duckdb.connect() as con:
        assert [column[0] for column in con.execute(sql).description] == ["id", "id"]
        with pytest.raises(ValueError, match="unique column names.*SQL aliases"):
            analysis["action_query"](con, sql, {}, str(output))
    assert not output.exists()


def test_json_export_preserves_unique_and_case_distinct_keys(analysis, tmp_path):
    output = tmp_path / "result.json"
    with duckdb.connect() as con:
        analysis["action_query"](
            con, 'SELECT 1 AS id, 2 AS ID, 3 AS "数量"', {}, str(output)
        )
    assert json.loads(output.read_text(encoding="utf-8")) == [
        {"id": 1, "ID": 2, "数量": 3}
    ]


@pytest.mark.parametrize(
    "expression",
    [
        "'NaN'::DOUBLE",
        "'Infinity'::DOUBLE",
        "'-Infinity'::DOUBLE",
        "[1.0, 'NaN'::DOUBLE]",
        "{'nested': 'Infinity'::DOUBLE}",
        "MAP {'NaN'::DOUBLE: 1}",
        "MAP {'-Infinity'::DOUBLE: 1}",
    ],
)
@pytest.mark.parametrize("existing", [False, True])
def test_json_export_rejects_nonfinite_values_before_writing(
    analysis, tmp_path, expression, existing
):
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    if existing:
        output.write_bytes(original)

    with duckdb.connect() as con:
        with pytest.raises(ValueError, match="Out of range float values"):
            analysis["action_query"](
                con, f"SELECT {expression} AS value", {}, str(output)
            )

    if existing:
        assert output.read_bytes() == original
    else:
        assert not output.exists()


def test_json_export_keeps_finite_numbers_nulls_and_nonfinite_text(analysis, tmp_path):
    output = tmp_path / "result.json"
    with duckdb.connect() as con:
        analysis["action_query"](
            con,
            "SELECT 1.25::DOUBLE AS amount, NULL AS missing, "
            "['NaN', 'Infinity'] AS labels",
            {},
            str(output),
        )
    assert json.loads(output.read_text(encoding="utf-8")) == [
        {"amount": 1.25, "missing": None, "labels": ["NaN", "Infinity"]}
    ]


@pytest.mark.parametrize(
    "expression, expected",
    [
        ("3 * 1.1", 3.3),
        ("SUM(2) * 1.0", 2.0),
        ("19.99::DECIMAL(10, 2)", 19.99),
        ("-0.5", -0.5),
        ("[1.25, 2.5]", [1.25, 2.5]),
        ("{'price': 5.50::DECIMAL(10, 2)}", {"price": 5.5}),
        ("5.0", 5.0),
        ("5::DECIMAL(38, 0)", 5.0),
        ("-9223372036854775808::DECIMAL(38, 0)", -9223372036854775808),
        ("9223372036854775808.00::DECIMAL(38, 2)", 9223372036854775808),
    ],
)
def test_json_export_writes_decimals_as_numbers(
    analysis, tmp_path, expression, expected
):
    output = tmp_path / "result.json"
    with duckdb.connect() as con:
        analysis["action_query"](con, f"SELECT {expression} AS value", {}, str(output))
    exported = json.loads(output.read_text(encoding="utf-8"))
    # Re-encoding also tells 5 from 5.0 and ints from floats, which == does not.
    assert json.dumps(exported) == json.dumps([{"value": expected}])


@pytest.mark.parametrize(
    "expression, expected",
    [
        # Top-level values set the form that nested values must follow.
        ("TIMESTAMP '2024-01-02 03:04:05'", "2024-01-02T03:04:05"),
        ("'\\xDE\\xAD'::BLOB", "dead"),
        ("[TIMESTAMP '2024-01-02 03:04:05']", ["2024-01-02T03:04:05"]),
        ("{'at': TIMESTAMP '2024-01-02 03:04:05'}", {"at": "2024-01-02T03:04:05"}),
        (
            "[{'at': [TIMESTAMP '2024-01-02 03:04:05']}]",
            [{"at": ["2024-01-02T03:04:05"]}],
        ),
        ("['\\xDE\\xAD'::BLOB]", ["dead"]),
        ("[DATE '2024-01-02', NULL]", ["2024-01-02", None]),
        ("[TIME '10:11:12']", ["10:11:12"]),
        ("MAP {'k': TIMESTAMP '2024-01-02 03:04:05'}", {"k": "2024-01-02T03:04:05"}),
        # JSON object keys are text, whatever type the MAP key has.
        ("MAP {1: 'one'}", {"1": "one"}),
        ("MAP {DATE '2024-01-02': 1}", {"2024-01-02": 1}),
        ("MAP {TIMESTAMP '2024-01-02 03:04:05': 1}", {"2024-01-02T03:04:05": 1}),
        ("MAP {1.50::DECIMAL(3, 2): 'x'}", {"1.50": "x"}),
        ("MAP {'\\xDE\\xAD'::BLOB: 1}", {"dead": 1}),
        ("MAP {'k': 2.50::DECIMAL(10, 2)}", {"k": 2.5}),
    ],
)
def test_json_export_converts_nested_values_like_top_level_values(
    analysis, tmp_path, expression, expected
):
    output = tmp_path / "result.json"
    with duckdb.connect() as con:
        analysis["action_query"](con, f"SELECT {expression} AS value", {}, str(output))
    exported = json.loads(output.read_text(encoding="utf-8"))
    assert json.dumps(exported) == json.dumps([{"value": expected}])


@pytest.mark.parametrize(
    "expression",
    [
        "12345678901234567890.0123456789::DECIMAL(38, 10)",
        "[0.12345678901234567891::DECIMAL(38, 20)]",
        "9007199254740993::DECIMAL(38, 0)",
    ],
)
@pytest.mark.parametrize("existing", [False, True])
def test_json_export_rejects_inexact_decimals_before_writing(
    analysis, tmp_path, expression, existing
):
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    if existing:
        output.write_bytes(original)

    with duckdb.connect() as con:
        with pytest.raises(ValueError, match="exact JSON number.*DOUBLE.*VARCHAR"):
            analysis["action_query"](
                con, f"SELECT {expression} AS value", {}, str(output)
            )

    if existing:
        assert output.read_bytes() == original
    else:
        assert not output.exists()


def _union_map(first, second, members):
    """A two-entry MAP whose keys are cast to one UNION type."""
    union = f"UNION({members})"
    return f"MAP([{first}::{union}, {second}::{union}], [17, 23])"


def _collision(typed, member, text, reverse=False):
    """A MAP whose two keys, one typed and one VARCHAR, share one JSON name."""
    keys = [typed, f"'{text}'"]
    if reverse:
        keys.reverse()
    return _union_map(*keys, f"m {member}, s VARCHAR")


@pytest.mark.parametrize(
    "expression, key_text",
    [
        (_collision("DATE '2024-01-02'", "DATE", "2024-01-02"), "2024-01-02"),
        (_collision("DATE '2024-01-02'", "DATE", "2024-01-02", True), "2024-01-02"),
        (
            _collision(
                "TIMESTAMP '2024-01-02 03:04:05'", "TIMESTAMP", "2024-01-02T03:04:05"
            ),
            "2024-01-02T03:04:05",
        ),
        (_collision("TIME '10:11:12'", "TIME", "10:11:12"), "10:11:12"),
        (_collision("1.50::DECIMAL(3, 2)", "DECIMAL(3, 2)", "1.50"), "1.50"),
        (_collision("'\\xDE\\xAD'::BLOB", "BLOB", "dead"), "dead"),
        (_collision("1", "INTEGER", "1"), "1"),
        (_collision("1", "INTEGER", "1", True), "1"),
        (_collision("1.5::DOUBLE", "DOUBLE", "1.5"), "1.5"),
        (_collision("true", "BOOLEAN", "true"), "true"),
        (_collision("false", "BOOLEAN", "false"), "false"),
        (_collision("union_value(m := NULL::INTEGER)", "INTEGER", "null"), "null"),
        (f"[{_collision('1', 'INTEGER', '1')}]", "1"),
        (f"{{'inner': {_collision('1', 'INTEGER', '1')}}}", "1"),
        (f"MAP {{'outer': {_collision('1', 'INTEGER', '1')}}}", "1"),
    ],
)
@pytest.mark.parametrize("existing", [False, True])
def test_json_export_rejects_map_keys_that_collide_as_json_text(
    analysis, tmp_path, expression, key_text, existing
):
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    if existing:
        output.write_bytes(original)

    with duckdb.connect() as con:
        sql = f"SELECT {expression} AS m"
        with pytest.raises(ValueError) as error:
            analysis["action_query"](con, sql, {}, str(output))

    assert str(error.value).startswith(
        "JSON export requires MAP keys that stay distinct as JSON text; "
        f"column 'm' has duplicate key {key_text!r}. "
    )
    assert "CAST" in str(error.value) and "VARCHAR" in str(error.value)
    if existing:
        assert output.read_bytes() == original
    else:
        assert not output.exists()


@pytest.mark.parametrize(
    "expression, expected",
    [
        (
            _union_map("DATE '2024-01-02'", "'2024-01-03'", "m DATE, s VARCHAR"),
            {"2024-01-02": 17, "2024-01-03": 23},
        ),
        (
            _union_map("1", "'01'", "m INTEGER, s VARCHAR"),
            {"1": 17, "01": 23},
        ),
        (
            _union_map(
                "DATE '2024-01-02'",
                "TIMESTAMP '2024-01-02 00:00:00'",
                "m DATE, s TIMESTAMP",
            ),
            {"2024-01-02": 17, "2024-01-02T00:00:00": 23},
        ),
        ("[MAP {1: 'a'}, MAP {1: 'b'}]", [{"1": "a"}, {"1": "b"}]),
    ],
)
def test_json_export_keeps_map_keys_that_stay_distinct(
    analysis, tmp_path, expression, expected
):
    output = tmp_path / "result.json"
    with duckdb.connect() as con:
        analysis["action_query"](con, f"SELECT {expression} AS m", {}, str(output))
    exported = json.loads(output.read_text(encoding="utf-8"))
    assert json.dumps(exported) == json.dumps([{"m": expected}])


@pytest.mark.parametrize(
    "sql, error",
    [
        ("SELECT 1.0 / 0.0 AS ratio FROM input", "Out of range float values"),
        (
            "SELECT id * 1.00000000000000000001 AS ratio FROM input",
            "DECIMAL value 1.00000000000000000001 cannot be exported",
        ),
    ],
)
@pytest.mark.parametrize("existing", [False, True])
def test_cli_rejects_lossy_json_without_overwriting(
    cached_source, tmp_path, sql, error, existing
):
    source, temp_root = cached_source
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    if existing:
        output.write_bytes(original)
    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--files",
            str(source),
            "--action",
            "query",
            "--sql",
            sql,
            "--output-file",
            str(output),
        ],
        env={**os.environ, "TMPDIR": str(temp_root)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )

    assert completed.returncode == 1
    assert f"Error: {error}" in completed.stderr
    assert "Traceback" not in completed.stderr
    assert "Results exported" not in completed.stdout
    if existing:
        assert output.read_bytes() == original
    else:
        assert not output.exists()


@pytest.mark.parametrize("extension", ["csv", "md"])
def test_non_json_exports_keep_duplicate_columns(analysis, tmp_path, extension):
    output = tmp_path / f"result.{extension}"
    with duckdb.connect() as con:
        analysis["action_query"](con, "SELECT 1 AS id, 2 AS id", {}, str(output))
    if extension == "csv":
        with output.open(encoding="utf-8", newline="") as exported:
            assert list(csv.reader(exported)) == [["id", "id"], ["1", "2"]]
    else:
        assert output.read_text(encoding="utf-8").splitlines() == [
            "| id | id |",
            "| --- | --- |",
            "| 1 | 2 |",
        ]


@pytest.mark.parametrize("existing", [False, True])
def test_cli_rejects_duplicate_json_columns_without_overwriting(
    cached_source, tmp_path, existing
):
    source, temp_root = cached_source
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    if existing:
        output.write_bytes(original)
    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--files",
            str(source),
            "--action",
            "query",
            "--sql",
            "SELECT id, id + 1 AS id FROM input",
            "--output-file",
            str(output),
        ],
        env={**os.environ, "TMPDIR": str(temp_root)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )

    assert completed.returncode == 1
    assert "Error: JSON export requires unique column names" in completed.stderr
    assert "duplicates: 'id'" in completed.stderr
    assert "SQL aliases" in completed.stderr
    assert "Traceback" not in completed.stderr
    assert "Results exported" not in completed.stdout
    if existing:
        assert output.read_bytes() == original
    else:
        assert not output.exists()


def test_main_closes_connection_after_duplicate_export(
    analysis, cached_source, opened_connections, tmp_path, monkeypatch
):
    source, _ = cached_source
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(SCRIPT),
            "--files",
            str(source),
            "--action",
            "query",
            "--sql",
            "SELECT id, id + 1 AS id FROM input",
            "--output-file",
            str(tmp_path / "result.json"),
        ],
    )

    # The subprocess test pins the CLI message; this independently pins cleanup
    # even on the pre-fix version, where the export error escapes as ValueError.
    with pytest.raises((ValueError, SystemExit)):
        analysis["main"]()
    assert len(opened_connections) == 1
    with pytest.raises(duckdb.ConnectionException, match="closed"):
        opened_connections[0].execute("SELECT 1")


@pytest.mark.parametrize(
    "action, extra_args",
    [
        ("inspect", []),
        ("query", ["--sql", "SELECT id FROM input"]),
        ("summary", ["--table", "input"]),
    ],
)
def test_main_closes_connection_after_success(
    analysis, cached_source, opened_connections, monkeypatch, action, extra_args
):
    source, _ = cached_source
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--files", str(source), "--action", action, *extra_args],
    )
    analysis["main"]()
    assert len(opened_connections) == 1
    with pytest.raises(duckdb.ConnectionException, match="closed"):
        opened_connections[0].execute("SELECT 1")


def test_main_closes_connection_without_swallowing_unexpected_errors(
    analysis, cached_source, opened_connections, monkeypatch
):
    source, _ = cached_source
    failure = RuntimeError("unexpected action failure")

    def fail_inspection(con, table_map):
        raise failure

    monkeypatch.setitem(analysis["main"].__globals__, "action_inspect", fail_inspection)
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--files", str(source), "--action", "inspect"]
    )
    with pytest.raises(RuntimeError) as error:
        analysis["main"]()
    assert error.value is failure
    assert len(opened_connections) == 1
    with pytest.raises(duckdb.ConnectionException, match="closed"):
        opened_connections[0].execute("SELECT 1")


def test_empty_cache_is_closed_before_removal(
    analysis, opened_connections, tmp_path, monkeypatch
):
    namespace = analysis["main"].__globals__
    monkeypatch.setitem(namespace, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setitem(namespace, "load_files", lambda con, files: {})
    removed = []

    rmtree = shutil.rmtree

    def remove_closed_generation(path):
        assert len(opened_connections) == 1
        with pytest.raises(duckdb.ConnectionException, match="closed"):
            opened_connections[0].execute("SELECT 1")
        removed.append(path)
        rmtree(path)

    monkeypatch.setitem(
        namespace,
        "shutil",
        SimpleNamespace(rmtree=remove_closed_generation),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--files", str(tmp_path / "missing.csv"), "--action", "inspect"],
    )
    with pytest.raises(SystemExit) as error:
        analysis["main"]()
    assert error.value.code == 1
    assert len(removed) == 1
    assert not Path(removed[0]).exists()
