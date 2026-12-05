from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest


def _load_module():
    path = Path(__file__).resolve().parents[1] / "scripts/benchmark/checkpoint/summarize_channels.py"
    spec = importlib.util.spec_from_file_location("summarize_checkpoint_channels", path)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


summarize = _load_module()


def _row(mode: str, repetition: int, write_ms: float, checkpoint_bytes: int, *, snapshot_frequency: int = 1000, success: bool = True) -> dict:
    return {
        "success": success,
        "mode": mode,
        "backend": "sqlite",
        "scenario": "append",
        "snapshot_frequency": snapshot_frequency,
        "update_count": 100,
        "payload_bytes": 128,
        "repetition": repetition,
        "write_total_ms": write_ms,
        "logical_checkpoint_bytes": checkpoint_bytes,
    }


def _write_rows(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8", newline="\n")


def test_summarize_uses_only_successful_paired_repetitions() -> None:
    rows = [
        _row("full", 0, 10, 1000),
        _row("delta", 0, 5, 200),
        _row("full", 1, 30, 3000),
        _row("delta", 1, 15, 600),
        _row("full", 2, 999, 9999),
        _row("delta", 2, 1, 1, success=False),
    ]

    result = summarize._summarize(rows, metrics=["write_total_ms", "logical_checkpoint_bytes"])

    assert result == [
        {
            "backend": "sqlite",
            "scenario": "append",
            "snapshot_frequency": 1000,
            "update_count": 100,
            "payload_bytes": 128,
            "paired_repetitions": 2,
            "failed_rows": 1,
            "full_write_total_ms": 20.0,
            "delta_write_total_ms": 10.0,
            "ratio_write_total_ms": 0.5,
            "full_logical_checkpoint_bytes": 2000.0,
            "delta_logical_checkpoint_bytes": 400.0,
            "ratio_logical_checkpoint_bytes": 0.2,
        }
    ]


def test_summarize_omits_group_without_a_successful_pair() -> None:
    assert summarize._summarize([_row("full", 0, 10, 1000)], metrics=["write_total_ms"]) == []


def test_summarize_excludes_profiled_pairs_from_baseline_medians() -> None:
    rows = [
        _row("full", 0, 10, 1000),
        _row("delta", 0, 5, 200),
        {**_row("full", 1, 1000, 1000), "profiled": True},
        {**_row("delta", 1, 1000, 200), "profiled": True},
        {**_row("full", 2, 1000, 1000, success=False), "profiled": True},
        {**_row("delta", 2, 1000, 200, success=False), "profiled": True},
    ]

    result = summarize._summarize(rows, metrics=["write_total_ms"])

    assert result[0]["paired_repetitions"] == 1
    assert result[0]["failed_rows"] == 0
    assert result[0]["full_write_total_ms"] == 10.0
    assert result[0]["delta_write_total_ms"] == 5.0


def test_summarize_sorts_numeric_update_counts_numerically() -> None:
    rows = []
    for update_count in (10, 2):
        full = _row("full", 0, 10, 1000)
        delta = _row("delta", 0, 5, 200)
        full["update_count"] = update_count
        delta["update_count"] = update_count
        rows.extend([full, delta])

    result = summarize._summarize(rows, metrics=["write_total_ms"])

    assert [row["update_count"] for row in result] == [2, 10]


def test_load_jsonl_reports_file_and_line_for_malformed_input(tmp_path: Path) -> None:
    path = tmp_path / "results.jsonl"
    path.write_text('{"success": true}\nnot-json\n', encoding="utf-8")

    with pytest.raises(ValueError, match=r"results\.jsonl:2"):
        summarize._load_jsonl([path])


def test_multiple_inputs_keep_same_numbered_repetitions_separate(tmp_path: Path) -> None:
    first = tmp_path / "first.jsonl"
    second = tmp_path / "second.jsonl"
    _write_rows(
        first,
        [
            _row("full", 0, 10, 1000),
            _row("delta", 0, 5, 200, snapshot_frequency=10),
            _row("delta", 0, 7, 200, snapshot_frequency=100),
        ],
    )
    _write_rows(
        second,
        [
            _row("full", 0, 30, 3000),
            _row("delta", 0, 15, 600, snapshot_frequency=100),
            _row("full", 1, 999, 9999, success=False),
        ],
    )

    result = summarize._summarize(summarize._load_jsonl([first, second]), metrics=["write_total_ms"])

    assert [row["snapshot_frequency"] for row in result] == [10, 100]
    assert [row["paired_repetitions"] for row in result] == [1, 2]
    assert [row["failed_rows"] for row in result] == [0, 1]
    assert [row["full_write_total_ms"] for row in result] == [10.0, 20.0]
    assert [row["delta_write_total_ms"] for row in result] == [5.0, 11.0]


def test_multiple_inputs_do_not_cross_pair_single_mode_results(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    full_only = tmp_path / "full.jsonl"
    delta_only = tmp_path / "delta.jsonl"
    _write_rows(full_only, [_row("full", 0, 10, 1000)])
    _write_rows(delta_only, [_row("delta", 0, 5, 200, snapshot_frequency=100)])

    rc = summarize.main([str(full_only), str(delta_only), "--json"])

    assert rc == 1
    assert json.loads(capsys.readouterr().out) == []


def test_main_writes_json_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "results.jsonl"
    rows = [_row("full", 0, 10, 1000), _row("delta", 0, 5, 200)]
    _write_rows(path, rows)

    rc = summarize.main([str(path), "--metrics", "write_total_ms", "--json"])

    assert rc == 0
    output = json.loads(capsys.readouterr().out)
    assert output[0]["ratio_write_total_ms"] == 0.5


@pytest.mark.parametrize("frequencies", [(100,), (10, 100)])
def test_main_reuses_full_baseline_for_delta_frequencies(tmp_path: Path, capsys: pytest.CaptureFixture[str], frequencies: tuple[int, ...]) -> None:
    path = tmp_path / "sweep.jsonl"
    rows = [_row("full", 0, 10, 1000, snapshot_frequency=10)]
    rows.extend(_row("delta", 0, 5, 200, snapshot_frequency=frequency) for frequency in frequencies)
    _write_rows(path, rows)

    rc = summarize.main([str(path), "--json"])

    output = json.loads(capsys.readouterr().out)
    assert (rc, [row["snapshot_frequency"] for row in output]) == (0, list(frequencies))
    for row in output:
        assert row["paired_repetitions"] == 1
        assert row["full_write_total_ms"] == 10.0
        assert row["full_logical_checkpoint_bytes"] == 1000.0
        assert row["ratio_write_total_ms"] == 0.5
        assert row["ratio_logical_checkpoint_bytes"] == 0.2


def test_main_warns_when_overwriting_a_successful_full_baseline(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "sweep.jsonl"
    _write_rows(
        path,
        [
            _row("full", 0, 10, 1000, snapshot_frequency=10),
            _row("full", 0, 20, 2000, snapshot_frequency=100),
            _row("delta", 0, 5, 200, snapshot_frequency=10),
            _row("delta", 0, 8, 200, snapshot_frequency=100),
        ],
    )

    rc = summarize.main([str(path), "--metrics", "write_total_ms", "--json"])

    captured = capsys.readouterr()
    assert rc == 0
    assert len(captured.err.splitlines()) == 1
    assert "Duplicate successful full baseline" in captured.err
    assert "input #1" in captured.err
    assert "repetition 0" in captured.err
    output = json.loads(captured.out)
    assert [row["full_write_total_ms"] for row in output] == [20.0, 20.0]
    assert [row["ratio_write_total_ms"] for row in output] == [0.25, 0.4]


def test_summarize_counts_failures_without_using_their_metrics() -> None:
    rows = [
        _row("full", 0, 10, 1000),
        _row("delta", 0, 5, 200, snapshot_frequency=10),
        _row("delta", 0, 8, 200, snapshot_frequency=100),
        _row("full", 1, 999, 9999, success=False),
        _row("delta", 1, 999, 9999, snapshot_frequency=10),
        _row("delta", 1, 999, 9999, snapshot_frequency=100, success=False),
        _row("delta", 1, 999, 9999, snapshot_frequency=1000, success=False),
        _row("delta", 2, 15, 600, snapshot_frequency=10),
        _row("full", 2, 30, 3000),
    ]

    result = summarize._summarize(rows, metrics=["write_total_ms"])

    assert [row["snapshot_frequency"] for row in result] == [10, 100]
    assert [row["paired_repetitions"] for row in result] == [2, 1]
    assert [row["failed_rows"] for row in result] == [1, 2]
    assert [row["full_write_total_ms"] for row in result] == [20.0, 10.0]
    assert [row["delta_write_total_ms"] for row in result] == [10.0, 8.0]
    assert [row["ratio_write_total_ms"] for row in result] == [0.5, 0.8]


def test_main_warns_when_profiled_rows_are_skipped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "results.jsonl"
    rows = [
        _row("full", 0, 10, 1000),
        _row("delta", 0, 5, 200),
        {**_row("full", 1, 1000, 1000), "profiled": True},
        {**_row("delta", 1, 1000, 200), "profiled": True},
    ]
    _write_rows(path, rows)

    rc = summarize.main([str(path), "--metrics", "write_total_ms", "--json"])

    captured = capsys.readouterr()
    assert rc == 0
    assert "Skipping 2 profiled row(s)" in captured.err
