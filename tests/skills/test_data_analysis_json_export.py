"""JSON record exports must not silently discard duplicate SQL columns."""

import csv
import json
import os
import runpy
import shutil
import subprocess
import sys
import tracemalloc
from datetime import date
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
        (
            "MAP([DATE '2024-01-02', DATE '2024-01-03'], [1, 2])",
            {"2024-01-02": 1, "2024-01-03": 2},
        ),
        (
            "MAP([TIMESTAMP '2024-01-02 03:04:05', TIMESTAMP '2024-01-03 04:05:06'], [1, 2])",
            {"2024-01-02T03:04:05": 1, "2024-01-03T04:05:06": 2},
        ),
        (
            "{'dates': MAP([DATE '2024-01-02'], [1]), 'labels': MAP {'infinity': 2}}",
            {"dates": {"2024-01-02": 1}, "labels": {"infinity": 2}},
        ),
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


def test_json_export_preserves_distinct_nanosecond_timestamps(analysis, tmp_path):
    output = tmp_path / "result.json"
    sql = """
        SELECT id, event_time, check_ns
        FROM (VALUES
            (1, TIMESTAMP_NS '1970-01-01 00:00:00.123456001', 123456001),
            (2, TIMESTAMP_NS '1970-01-01 00:00:00.123456999', 123456999)
        ) AS events(id, event_time, check_ns)
        ORDER BY id
    """
    with duckdb.connect() as con:
        analysis["action_query"](con, sql, {}, str(output))

    assert json.loads(output.read_text(encoding="utf-8")) == [
        {
            "id": 1,
            "event_time": "1970-01-01T00:00:00.123456001",
            "check_ns": 123456001,
        },
        {
            "id": 2,
            "event_time": "1970-01-01T00:00:00.123456999",
            "check_ns": 123456999,
        },
    ]


def test_json_export_rejects_timestamp_ns_in_nonrelation_dml(
    analysis, tmp_path, monkeypatch
):
    scope = analysis["action_query"].__globals__
    monkeypatch.setitem(scope, "_DUCKDB_COMMAND_RELATIONS", False)
    monkeypatch.setitem(scope, "_duckdb_extract_statements", None)
    output = tmp_path / "result.json"
    with duckdb.connect() as con:
        con.execute("CREATE TEMP TABLE events (id INTEGER, event_time TIMESTAMP_NS)")
        with pytest.raises(
            ValueError, match="TIMESTAMP_NS precision.*CAST.*epoch_ns"
        ):
            analysis["action_query"](
                con,
                "INSERT INTO events VALUES "
                "(1, TIMESTAMP_NS '1970-01-01 00:00:00.123456001') "
                "RETURNING id, event_time",
                {},
                str(output),
            )
    assert not output.exists()


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        (
            "[TIMESTAMP_NS '1970-01-01 00:00:00.123456001', "
            "TIMESTAMP_NS '1970-01-01 00:00:00.123456999']",
            [
                "1970-01-01T00:00:00.123456001",
                "1970-01-01T00:00:00.123456999",
            ],
        ),
        (
            "struct_pack(event_time := "
            "TIMESTAMP_NS '1970-01-01 00:00:00.123456001')",
            {"event_time": "1970-01-01T00:00:00.123456001"},
        ),
        (
            "map_entries(map("
            "[TIMESTAMP_NS '1970-01-01 00:00:00.123456001', "
            "TIMESTAMP_NS '1970-01-01 00:00:00.123456999'], "
            "['start', 'end']))",
            [
                {
                    "key": "1970-01-01T00:00:00.123456001",
                    "value": "start",
                },
                {
                    "key": "1970-01-01T00:00:00.123456999",
                    "value": "end",
                },
            ],
        ),
        (
            "TIMESTAMP_NS '1970-01-01 00:00:00'",
            "1970-01-01T00:00:00",
        ),
    ],
)
def test_json_export_preserves_nanosecond_timestamps_at_nested_depth(
    analysis, tmp_path, expression, expected
):
    output = tmp_path / "result.json"
    with duckdb.connect() as con:
        analysis["action_query"](
            con, f"SELECT {expression} AS value", {}, str(output)
        )

    assert json.loads(output.read_text(encoding="utf-8")) == [{"value": expected}]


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
    union = f"UNION({members})"
    return f"MAP([{first}::{union}, {second}::{union}], [17, 23])"


_DATE_VARCHAR = _union_map("DATE '2024-01-02'", "'2024-01-02'", "d DATE, s VARCHAR")
_NS = "TIMESTAMP_NS '2024-01-01 00:00:00.00000000"
_TIMETZ_MAP = "MAP([TIMETZ '12:00:00+01', TIMETZ '11:00:00+00'], [17, 23])"
# DuckDB keeps both entries of each MAP; fetchall() merges or hides the pair.
_LOSSY_MAPS = [
    _union_map("1.50::DECIMAL(8, 2)", "1.5::DOUBLE", "d DECIMAL(8, 2), f DOUBLE"),
    _union_map("1", "1.0::DOUBLE", "i INTEGER, f DOUBLE"),
    _union_map("1", "true", "i INTEGER, b BOOLEAN"),
    _union_map("1", "1.0::DECIMAL(3, 1)", "i INTEGER, d DECIMAL(3, 1)"),
    _union_map("1::BIGINT", "1::HUGEINT", "b BIGINT, h HUGEINT"),
    _union_map("'2024-01-02'", "DATE '2024-01-02'", "s VARCHAR, d DATE"),
    _union_map("1", "'1'", "i INTEGER, s VARCHAR"),
    f"MAP([{_NS}1', {_NS}2'], [17, 23])",
    _TIMETZ_MAP,
    _DATE_VARCHAR,
    f"[{_DATE_VARCHAR}]",
    f"MAP {{'k': {_DATE_VARCHAR}}}",
]


@pytest.mark.parametrize("expression", _LOSSY_MAPS)
@pytest.mark.parametrize("existing", [False, True])
def test_json_export_rejects_maps_whose_keys_python_can_merge(
    analysis, tmp_path, expression, existing
):
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    if existing:
        output.write_bytes(original)

    with duckdb.connect() as con:
        with pytest.raises(ValueError) as error:
            analysis["action_query"](con, f"SELECT {expression} AS m", {}, str(output))

    assert str(error.value).startswith(
        "JSON export requires MAP keys that Python keeps apart; column 'm' has keys"
    )
    assert 'map_entries("m")' in str(error.value) and "VARCHAR" in str(error.value)
    assert output.read_bytes() == original if existing else not output.exists()


_INFINITE_DATE_MAPS = [
    "MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23])",
    "MAP([DATE '-infinity', DATE '0001-01-01'], [17, 23])",
    "MAP([TIMESTAMP 'infinity', TIMESTAMP '9999-12-31 23:59:59.999999'], [17, 23])",
    "MAP([TIMESTAMP '-infinity', TIMESTAMP '0001-01-01 00:00:00'], [17, 23])",
    "MAP([TIMESTAMP_S '-infinity', TIMESTAMP_S '0001-01-01 00:00:00'], [17, 23])",
    "MAP([TIMESTAMP_MS '-infinity', TIMESTAMP_MS '0001-01-01 00:00:00'], [17, 23])",
    "MAP([TIMESTAMPTZ 'infinity', TIMESTAMPTZ '9999-12-31 23:59:59.999999+00'], [17, 23])",
    "[MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23])]",
    "{'nested': MAP([DATE 'infinity'], [17])}",
]


@pytest.mark.parametrize("expression", _INFINITE_DATE_MAPS)
@pytest.mark.parametrize("existing", [False, True])
def test_json_export_rejects_infinite_map_keys_before_writing(
    analysis, tmp_path, expression, existing
):
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    if existing:
        output.write_bytes(original)

    with duckdb.connect() as con:
        with pytest.raises(ValueError, match="infinite MAP keys.*collide.*CAST"):
            analysis["action_query"](
                con, f"SELECT {expression} AS m", {}, str(output)
            )

    assert output.read_bytes() == original if existing else not output.exists()


@pytest.mark.parametrize("when, expected_error", [(1, True), (2, False)])
def test_json_export_infinite_map_probe_materializes_volatile_query_once(
    analysis, tmp_path, when, expected_error
):
    output = tmp_path / "result.json"
    sql = f"""
        WITH n AS MATERIALIZED (SELECT nextval('review_seq') AS run),
        maps AS MATERIALIZED (
            SELECT run, CASE WHEN run = {when}
                THEN MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23])
                ELSE MAP([DATE '2026-01-01'], [42])
            END AS m FROM n
        )
        SELECT run, cardinality(m) AS entries, m FROM maps
    """
    with duckdb.connect() as con:
        con.execute("CREATE SEQUENCE review_seq START 1")
        if expected_error:
            with pytest.raises(ValueError, match="infinite MAP keys"):
                analysis["action_query"](con, sql, {}, str(output))
            assert not output.exists()
        else:
            analysis["action_query"](con, sql, {}, str(output))
            assert json.loads(output.read_text(encoding="utf-8")) == [
                {"run": 1, "entries": 1, "m": {"2026-01-01": 42}}
            ]
        assert con.execute("SELECT currval('review_seq')").fetchone()[0] == 1


def test_json_export_finite_date_map_query_runs_once(analysis, tmp_path):
    output = tmp_path / "result.json"
    sql = (
        "SELECT nextval('review_seq') AS run, "
        "MAP([DATE '2024-01-01'], [42]) AS m"
    )
    with duckdb.connect() as con:
        con.execute("CREATE SEQUENCE review_seq START 1")
        analysis["action_query"](con, sql, {}, str(output))
        assert json.loads(output.read_text(encoding="utf-8")) == [
            {"run": 1, "m": {"2024-01-01": 42}}
        ]
        assert con.execute("SELECT currval('review_seq')").fetchone()[0] == 1


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 AS first; "
        "SELECT MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23]) AS m",
        "CREATE TEMP TABLE pre AS SELECT 1 AS id; "
        "SELECT MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23]) AS m",
    ],
)
@pytest.mark.parametrize("existing", [False, True])
def test_json_export_rejects_infinite_map_keys_in_multi_statement_sql(
    analysis, tmp_path, sql, existing
):
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    if existing:
        output.write_bytes(original)
    with duckdb.connect() as con:
        with pytest.raises(ValueError, match="infinite MAP keys"):
            analysis["action_query"](con, sql, {}, str(output))
    assert output.read_bytes() == original if existing else not output.exists()


def test_json_export_multi_statement_materializes_final_select_once(analysis, tmp_path):
    output = tmp_path / "result.json"
    sql = (
        "SELECT nextval('prefix_seq') AS ignored; "
        "SELECT nextval('review_seq') AS run, "
        "MAP([DATE '2024-01-01'], [1]) AS m"
    )
    with duckdb.connect() as con:
        con.execute("CREATE SEQUENCE prefix_seq START 1")
        con.execute("CREATE SEQUENCE review_seq START 1")
        analysis["action_query"](con, sql, {}, str(output))
        assert json.loads(output.read_text(encoding="utf-8")) == [
            {"run": 1, "m": {"2024-01-01": 1}}
        ]
        assert con.execute("SELECT currval('prefix_seq')").fetchone()[0] == 1
        assert con.execute("SELECT currval('review_seq')").fetchone()[0] == 1


def test_json_export_multi_statement_does_not_convert_discarded_prefix(
    analysis, tmp_path
):
    output = tmp_path / "result.json"
    with duckdb.connect() as con:
        analysis["action_query"](
            con, "SELECT now() AS started; SELECT 2 AS result", {}, str(output)
        )
    assert json.loads(output.read_text(encoding="utf-8")) == [{"result": 2}]


def test_json_export_multi_statement_does_not_fetch_discarded_prefix_rows(
    analysis, tmp_path
):
    output = tmp_path / "result.json"
    sql = "SELECT i FROM range(200000) AS t(i); SELECT 1 AS result"
    with duckdb.connect() as con:
        tracemalloc.start()
        try:
            analysis["action_query"](con, sql, {}, str(output))
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert json.loads(output.read_text(encoding="utf-8")) == [{"result": 1}]
    assert peak < 2_000_000


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO src VALUES (2) "
        "RETURNING MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23]) AS m",
        "UPDATE src SET id = 2 "
        "RETURNING MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23]) AS m",
        "DELETE FROM src "
        "RETURNING MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23]) AS m",
    ],
)
@pytest.mark.parametrize("existing", [False, True])
def test_json_export_rejects_infinite_map_keys_in_returning_dml(
    analysis, tmp_path, statement, existing
):
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    if existing:
        output.write_bytes(original)
    with duckdb.connect() as con:
        con.execute("CREATE TABLE src AS SELECT 1 AS id")
        with pytest.raises(ValueError, match="infinite MAP keys"):
            analysis["action_query"](con, statement, {}, str(output))
    assert output.read_bytes() == original if existing else not output.exists()


def test_json_export_keeps_finite_map_in_returning_dml(analysis, tmp_path):
    if int(duckdb.__version__.split(".", 1)[0]) < 2:
        pytest.skip("DuckDB 1.x cannot probe non-SELECT result columns")
    output = tmp_path / "result.json"
    with duckdb.connect() as con:
        con.execute("CREATE TABLE src (id INTEGER)")
        analysis["action_query"](
            con,
            "INSERT INTO src VALUES (1) RETURNING MAP([DATE '2024-01-01'], [1]) AS m",
            {},
            str(output),
        )
        assert json.loads(output.read_text(encoding="utf-8")) == [
            {"m": {"2024-01-01": 1}}
        ]
        assert con.execute("SELECT count(*) FROM src").fetchone()[0] == 1


@pytest.mark.parametrize(
    "sql, expected",
    [
        (
            "SELECT ROW(1, 2) AS r, MAP([DATE '2024-01-01'], [1]) AS m",
            [{"r": [1, 2], "m": {"2024-01-01": 1}}],
        ),
        (
            "SELECT [ROW(1, 2)] AS rows, {'a': ROW(3, 4)} AS s, "
            "MAP([DATE '2024-01-01'], [1]) AS m",
            [{"rows": [[1, 2]], "s": {"a": [3, 4]}, "m": {"2024-01-01": 1}}],
        ),
        (
            "SELECT MAP(['k'], [ROW(1, 2)]) AS m, MAP([DATE '2024-01-01'], [1]) AS d",
            [{"m": {"k": [1, 2]}, "d": {"2024-01-01": 1}}],
        ),
        (
            "SELECT union_value(x := [ROW(1, 2)]) AS u, "
            "MAP([DATE '2024-01-01'], [1]) AS m",
            [{"u": [[1, 2]], "m": {"2024-01-01": 1}}],
        ),
        (
            "SELECT union_value(x := ROW(1, 2)) AS u, "
            "MAP([DATE '2024-01-01'], [1]) AS m",
            [{"u": [1, 2], "m": {"2024-01-01": 1}}],
        ),
        (
            "SELECT union_value(x := MAP(['a'], [ROW(1, 2)])) AS u, "
            "MAP([DATE '2024-01-01'], [1]) AS m",
            [{"u": {"a": [1, 2]}, "m": {"2024-01-01": 1}}],
        ),
        (
            "SELECT union_value(a := union_value(x := MAP(['a'], [ROW(1, 2)]))) AS u, "
            "MAP([DATE '2024-01-01'], [1]) AS m",
            [{"u": {"a": [1, 2]}, "m": {"2024-01-01": 1}}],
        ),
        (
            "SELECT MAP(['k'], [union_value(x := MAP(['a'], [ROW(1, 2)]))]) AS m, "
            "MAP([DATE '2024-01-01'], [1]) AS d",
            [{"m": {"k": {"a": [1, 2]}}, "d": {"2024-01-01": 1}}],
        ),
        (
            "SELECT [union_value(x := MAP(['a'], [ROW(1, 2)]))] AS l, "
            "MAP([DATE '2024-01-01'], [1]) AS d",
            [{"l": [{"a": [1, 2]}], "d": {"2024-01-01": 1}}],
        ),
        (
            "SELECT CASE WHEN false THEN union_value(x := ROW(1, 2)) END AS u, "
            "MAP([DATE '2024-01-01'], [1]) AS m",
            [{"u": None, "m": {"2024-01-01": 1}}],
        ),
        (
            "SELECT ROW(MAP([DATE '2024-01-01'], [1]), 1) AS r",
            [{"r": [{"2024-01-01": 1}, 1]}],
        ),
    ],
)
def test_json_export_keeps_unrelated_unnamed_row_columns(
    analysis, tmp_path, sql, expected
):
    output = tmp_path / "result.json"
    with duckdb.connect() as con:
        analysis["action_query"](con, sql, {}, str(output))
    assert json.loads(output.read_text(encoding="utf-8")) == expected


def test_json_export_rejects_infinite_map_with_unrelated_unnamed_row(
    analysis, tmp_path
):
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    output.write_bytes(original)
    sql = (
        "SELECT ROW(1, 2) AS r, "
        "MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23]) AS m"
    )
    with duckdb.connect() as con:
        with pytest.raises(ValueError, match="infinite MAP keys"):
            analysis["action_query"](con, sql, {}, str(output))
    assert output.read_bytes() == original


def test_query_commands_use_execute_path_on_readonly_cache(analysis, tmp_path):
    database = tmp_path / "cache.duckdb"
    with duckdb.connect(str(database)) as writer:
        writer.execute("CREATE TABLE input AS SELECT 1 AS id")

    csv_target = tmp_path / "copied.csv"
    copy_result = tmp_path / "copy.json"
    create_result = tmp_path / "create.json"
    quoted_csv = str(csv_target).replace("'", "''")
    with duckdb.connect(str(database), read_only=True) as con:
        analysis["action_query"](
            con,
            f"COPY (SELECT * FROM input) TO '{quoted_csv}' (FORMAT CSV, HEADER)",
            {},
            str(copy_result),
        )
        assert csv_target.read_text(encoding="utf-8") == "id\n1\n"
        assert json.loads(copy_result.read_text(encoding="utf-8")) == [{"Count": 1}]

        analysis["action_query"](
            con,
            "CREATE TEMP TABLE created_by_query AS SELECT * FROM input",
            {},
            str(create_result),
        )
        assert con.execute("SELECT id FROM created_by_query").fetchone() == (1,)
        assert json.loads(create_result.read_text(encoding="utf-8")) == [{"Count": 1}]


def test_json_export_infinite_map_probe_uses_column_position(analysis, tmp_path):
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    output.write_bytes(original)
    sql = (
        "SELECT 1 AS M, "
        "MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23]) AS m"
    )
    with duckdb.connect() as con:
        with pytest.raises(
            ValueError, match=r"infinite MAP keys.*column 'm'.*map_entries\(\"m\"\)"
        ):
            analysis["action_query"](con, sql, {}, str(output))
    assert output.read_bytes() == original


@pytest.mark.parametrize(
    "sql, error",
    [
        (
            "SELECT ROW(m, 1) AS r FROM (SELECT "
            "MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23]) AS m)",
            "infinite MAP keys",
        ),
        (
            "SELECT UNION_VALUE(d := m) AS u FROM (SELECT "
            "MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23]) AS m)",
            "infinite MAP keys",
        ),
        (
            "SELECT MAP([m], [1]) AS outer_map FROM (SELECT "
            "MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23]) AS m)",
            "infinite MAP keys",
        ),
    ],
)
@pytest.mark.parametrize("existing", [False, True])
def test_json_export_rejects_infinite_map_keys_in_nested_shapes(
    analysis, tmp_path, sql, error, existing
):
    output = tmp_path / "result.json"
    original = b'[{"previous": "keep me"}]\n'
    if existing:
        output.write_bytes(original)
    with duckdb.connect() as con:
        with pytest.raises(ValueError, match=error):
            analysis["action_query"](con, sql, {}, str(output))
    assert output.read_bytes() == original if existing else not output.exists()


@pytest.mark.parametrize("pair", [(date(2024, 1, 2), "2024-01-02"), (1, "1")])
def test_json_export_rejects_distinct_keys_with_the_same_json_text(
    analysis, tmp_path, pair
):
    with pytest.raises(ValueError, match="distinct as JSON text; column 'm' has dup"):
        analysis["_export_results"](
            ["m"], [(dict.fromkeys(pair, 1),)], str(tmp_path / "result.json")
        )


@pytest.mark.parametrize(
    "expression, expected",
    [
        ("MAP {'k': 1::UNION(i INTEGER, s VARCHAR)}", {"k": 1}),
        (
            f"map_entries({_TIMETZ_MAP})",
            [{"key": "12:00:00+01:00", "value": 17}, {"key": "11:00:00+00:00", "value": 23}],
        ),
        (
            f"map_entries({_LOSSY_MAPS[0]})",
            [{"key": 1.5, "value": 17}, {"key": 1.5, "value": 23}],
        ),
        (
            "CAST(MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23]) AS MAP(VARCHAR, INTEGER))",
            {"infinity": 17, "9999-12-31": 23},
        ),
    ],
)
def test_json_export_keeps_maps_whose_entries_stay_distinct(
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
        (
            "SELECT MAP([DATE 'infinity', DATE '9999-12-31'], [17, 23]) AS m FROM input",
            "JSON export cannot preserve infinite MAP keys",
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
    monkeypatch.setitem(namespace, "load_files", lambda con, files: ({}, False))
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
