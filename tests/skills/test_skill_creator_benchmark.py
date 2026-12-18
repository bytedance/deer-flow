"""Regressions for skill-creator benchmark measurements."""

import builtins
import json
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def benchmark_script():
    script = (
        Path(__file__).resolve().parents[2]
        / "skills/public/skill-creator/scripts/aggregate_benchmark.py"
    )
    return runpy.run_path(str(script))


def write_run(
    root, *, grading_timing=None, timing=None, config="with_skill", run_number=1
):
    run_dir = root / "eval-1" / config / f"run-{run_number}"
    run_dir.mkdir(parents=True)
    grading = {
        "summary": {"pass_rate": 1.0, "passed": 1, "failed": 0, "total": 1},
        "execution_metrics": {"output_chars": 12450},
    }
    if grading_timing is not None:
        grading["timing"] = grading_timing
    (run_dir / "grading.json").write_text(json.dumps(grading), encoding="utf-8")
    if timing is not None:
        (run_dir / "timing.json").write_text(json.dumps(timing), encoding="utf-8")
    return run_dir


def write_grading(run_dir, *, pass_rate=1.0, timing=None, tokens=None):
    run_dir.mkdir(parents=True, exist_ok=True)
    grading = {
        "summary": {
            "pass_rate": pass_rate,
            "passed": 1,
            "failed": 0,
            "total": 1,
        },
        "execution_metrics": {"output_chars": 12450},
    }
    if timing is not None:
        grading["timing"] = timing
    (run_dir / "grading.json").write_text(json.dumps(grading), encoding="utf-8")
    if tokens is not None:
        (run_dir / "timing.json").write_text(
            json.dumps({"total_tokens": tokens}), encoding="utf-8"
        )


def test_recorded_tokens_used_when_grading_already_has_duration(
    tmp_path, benchmark_script
):
    write_run(
        tmp_path,
        grading_timing={"total_duration_seconds": 23.3},
        timing={"total_duration_seconds": 25.0, "total_tokens": 84852},
    )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert benchmark["runs"][0]["result"]["tokens"] == 84852
    assert benchmark["runs"][0]["result"]["time_seconds"] == 23.3
    assert benchmark["run_summary"]["with_skill"]["tokens"]["mean"] == 84852


@pytest.mark.parametrize("layout", ["workspace", "legacy"])
@pytest.mark.parametrize(
    "grading_timing",
    [None, {}, {"total_duration_seconds": 0}, {"total_duration_seconds": 23.3}],
)
@pytest.mark.parametrize("tokens", [0, 84852])
def test_recorded_tokens_preserved_in_both_layouts(
    tmp_path, benchmark_script, layout, grading_timing, tokens
):
    root = tmp_path / "runs" if layout == "legacy" else tmp_path
    write_run(
        root,
        grading_timing=grading_timing,
        timing={"total_duration_seconds": 23.3, "total_tokens": tokens},
    )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert benchmark["runs"][0]["result"]["tokens"] == tokens
    assert benchmark["runs"][0]["result"]["time_seconds"] == 23.3
    assert benchmark["run_summary"]["with_skill"]["tokens"]["mean"] == tokens


@pytest.mark.parametrize(
    "timing_state", ["absent", "missing_tokens", "null_tokens", "invalid_json"]
)
@pytest.mark.parametrize("has_grading_duration", [False, True])
def test_missing_token_measurements_keep_legacy_character_fallback(
    tmp_path, benchmark_script, timing_state, has_grading_duration, capsys
):
    grading_timing = {"total_duration_seconds": 23.3} if has_grading_duration else None
    timing = None
    if timing_state in {"missing_tokens", "null_tokens"}:
        timing = {"total_duration_seconds": 25.0}
        if timing_state == "null_tokens":
            timing["total_tokens"] = None
    run_dir = write_run(tmp_path, grading_timing=grading_timing, timing=timing)
    if timing_state == "invalid_json":
        (run_dir / "timing.json").write_text("{invalid", encoding="utf-8")

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert benchmark["runs"][0]["result"]["tokens"] == 12450
    expected_time = 23.3 if has_grading_duration else (25.0 if timing else 0.0)
    assert benchmark["runs"][0]["result"]["time_seconds"] == expected_time
    output = capsys.readouterr().err
    if timing_state == "invalid_json":
        assert "Warning:" in output
        assert str(run_dir / "timing.json") in output
    else:
        assert output == ""


@pytest.mark.parametrize("layout", ["workspace", "legacy"])
@pytest.mark.parametrize("has_grading_duration", [False, True])
@pytest.mark.parametrize(
    "timing_data",
    [None, [], [{"total_tokens": 84852}], "timing", 42, False],
    ids=["null", "empty-array", "array", "string", "number", "boolean"],
)
def test_non_object_timing_keeps_fallback_and_other_runs(
    tmp_path, benchmark_script, layout, has_grading_duration, timing_data, capsys
):
    root = tmp_path / "runs" if layout == "legacy" else tmp_path
    grading_timing = {"total_duration_seconds": 23.3} if has_grading_duration else None
    run_dir = write_run(root, grading_timing=grading_timing)
    (run_dir / "timing.json").write_text(json.dumps(timing_data), encoding="utf-8")
    write_run(
        root,
        timing={"total_duration_seconds": 25.0, "total_tokens": 0},
        config="without_skill",
    )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    results = {run["configuration"]: run["result"] for run in benchmark["runs"]}
    assert set(results) == {"with_skill", "without_skill"}
    assert results["with_skill"]["tokens"] == 12450
    assert results["with_skill"]["time_seconds"] == (
        23.3 if has_grading_duration else 0.0
    )
    assert results["without_skill"]["tokens"] == 0
    assert results["without_skill"]["time_seconds"] == 25.0
    assert benchmark["run_summary"]["with_skill"]["tokens"]["mean"] == 12450
    assert benchmark["run_summary"]["delta"]["tokens"] == "+12450"
    assert "| Tokens | 12450 ± 0 | 0 ± 0 | +12450 |" in benchmark_script[
        "generate_markdown"
    ](benchmark)
    output = capsys.readouterr().err
    assert "Warning:" in output
    assert "non-object" in output
    assert str(run_dir / "timing.json") in output


@pytest.mark.parametrize("layout", ["workspace", "legacy"])
@pytest.mark.parametrize("has_grading_duration", [False, True])
@pytest.mark.parametrize("field", ["total_tokens", "total_duration_seconds"])
@pytest.mark.parametrize(
    "value",
    [
        "84852",
        {"n": 1},
        [],
        True,
        False,
        -1,
        -0.5,
        float("nan"),
        float("inf"),
        -float("inf"),
    ],
    ids=[
        "string",
        "object",
        "array",
        "true",
        "false",
        "negative-int",
        "negative-float",
        "nan",
        "infinity",
        "negative-infinity",
    ],
)
def test_invalid_timing_field_warns_and_preserves_other_measurements(
    tmp_path, benchmark_script, layout, has_grading_duration, field, value, capsys
):
    root = tmp_path / "runs" if layout == "legacy" else tmp_path
    timing = {"total_tokens": 0, "total_duration_seconds": 25.0, field: value}
    grading_timing = {"total_duration_seconds": 23.3} if has_grading_duration else None
    run_dir = write_run(root, grading_timing=grading_timing, timing=timing)
    write_run(
        root, timing={"total_tokens": 0, "total_duration_seconds": 25.0}, run_number=2
    )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    results = {run["run_number"]: run["result"] for run in benchmark["runs"]}
    assert set(results) == {1, 2}
    expected_tokens = 12450 if field == "total_tokens" else 0
    expected_time = (
        23.3
        if has_grading_duration
        else (0.0 if field == "total_duration_seconds" else 25.0)
    )
    assert results[1]["tokens"] == expected_tokens
    assert results[1]["time_seconds"] == expected_time
    assert results[2]["tokens"] == 0
    assert results[2]["time_seconds"] == 25.0
    summary = benchmark["run_summary"]["with_skill"]
    assert summary["tokens"]["mean"] == expected_tokens / 2
    assert summary["time_seconds"]["mean"] == (expected_time + 25.0) / 2
    assert "| Tokens |" in benchmark_script["generate_markdown"](benchmark)
    json.dumps(benchmark, allow_nan=False)
    output = capsys.readouterr().err
    assert "Warning:" in output
    assert field in output
    assert str(run_dir / "timing.json") in output


@pytest.mark.parametrize("tokens", [0, 0.0, 84852, 12.5])
@pytest.mark.parametrize("duration", [0, 0.0, 25.0])
def test_finite_non_negative_timing_numbers_are_preserved(
    tmp_path, benchmark_script, tokens, duration, capsys
):
    write_run(
        tmp_path, timing={"total_tokens": tokens, "total_duration_seconds": duration}
    )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert benchmark["runs"][0]["result"]["tokens"] == tokens
    assert benchmark["runs"][0]["result"]["time_seconds"] == duration
    assert benchmark["run_summary"]["with_skill"]["tokens"]["mean"] == tokens
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("has_grading_duration", [False, True])
@pytest.mark.parametrize(
    "timing",
    [
        {},
        {"total_tokens": None},
        {"total_duration_seconds": None},
        {"total_tokens": None, "total_duration_seconds": None},
    ],
)
def test_missing_or_null_timing_fields_use_fallbacks_without_warning(
    tmp_path, benchmark_script, has_grading_duration, timing, capsys
):
    grading_timing = {"total_duration_seconds": 23.3} if has_grading_duration else None
    write_run(tmp_path, grading_timing=grading_timing, timing=timing)

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert benchmark["runs"][0]["result"]["tokens"] == 12450
    assert benchmark["runs"][0]["result"]["time_seconds"] == (
        23.3 if has_grading_duration else 0.0
    )
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("layout", ["workspace", "legacy"])
@pytest.mark.parametrize("has_grading_duration", [False, True])
@pytest.mark.parametrize(
    "timing_content,expected_tokens,expected_duration",
    [
        ("null", 12450, 0.0),
        ("{invalid", 12450, 0.0),
        (b"\xff\xfe{invalid", 12450, 0.0),
        (None, 12450, 0.0),
        ('{"total_tokens": "84852", "total_duration_seconds": 25.0}', 12450, 25.0),
        ('{"total_tokens": 0, "total_duration_seconds": {"n": 1}}', 0, 0.0),
        ('{"total_tokens": false, "total_duration_seconds": true}', 12450, 0.0),
    ],
    ids=[
        "non-object",
        "invalid-json",
        "invalid-utf8",
        "directory",
        "invalid-tokens",
        "invalid-duration",
        "both-invalid",
    ],
)
def test_cli_warns_and_writes_reports_for_invalid_timing(
    tmp_path,
    benchmark_script,
    layout,
    has_grading_duration,
    timing_content,
    expected_tokens,
    expected_duration,
):
    root = tmp_path / "runs" if layout == "legacy" else tmp_path
    grading_timing = {"total_duration_seconds": 23.3} if has_grading_duration else None
    run_dir = write_run(root, grading_timing=grading_timing)
    timing_file = run_dir / "timing.json"
    if timing_content is None:
        timing_file.mkdir()
    elif isinstance(timing_content, bytes):
        timing_file.write_bytes(timing_content)
    else:
        timing_file.write_text(timing_content, encoding="utf-8")
    write_run(
        root,
        timing={"total_tokens": 0, "total_duration_seconds": 25.0},
        config="without_skill",
    )

    completed = subprocess.run(
        [sys.executable, benchmark_script["__file__"], str(tmp_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    assert "Warning:" in completed.stderr
    assert str(run_dir / "timing.json") in completed.stderr
    benchmark = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    results = {run["configuration"]: run["result"] for run in benchmark["runs"]}
    assert set(results) == {"with_skill", "without_skill"}
    assert results["with_skill"]["tokens"] == expected_tokens
    assert results["with_skill"]["time_seconds"] == (
        23.3 if has_grading_duration else expected_duration
    )
    assert results["without_skill"]["tokens"] == 0
    assert results["without_skill"]["time_seconds"] == 25.0
    assert (tmp_path / "benchmark.md").read_text(encoding="utf-8") == benchmark_script[
        "generate_markdown"
    ](benchmark)


@pytest.mark.parametrize("layout", ["workspace", "legacy"])
@pytest.mark.parametrize("has_grading_duration", [False, True])
@pytest.mark.parametrize("operation", ["open", "exists"])
def test_unreadable_timing_warns_and_keeps_fallback_and_other_runs(
    tmp_path,
    benchmark_script,
    layout,
    has_grading_duration,
    operation,
    monkeypatch,
    capsys,
):
    root = tmp_path / "runs" if layout == "legacy" else tmp_path
    grading_timing = {"total_duration_seconds": 23.3} if has_grading_duration else None
    run_dir = write_run(
        root,
        grading_timing=grading_timing,
        timing={"total_tokens": 84852, "total_duration_seconds": 25.0},
    )
    timing_file = run_dir / "timing.json"
    write_run(
        root,
        timing={"total_tokens": 0, "total_duration_seconds": 25.0},
        config="without_skill",
    )
    # Inject access failures without relying on OS permissions or the test user's UID.
    if operation == "open":
        original_open = builtins.open

        def denied_open(file, *args, **kwargs):
            if file == timing_file:
                raise PermissionError("timing access denied")
            return original_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", denied_open)
    else:
        original_exists = Path.exists

        def denied_exists(path, *args, **kwargs):
            if path == timing_file:
                raise PermissionError("timing access denied")
            return original_exists(path, *args, **kwargs)

        monkeypatch.setattr(Path, "exists", denied_exists)

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    results = {run["configuration"]: run["result"] for run in benchmark["runs"]}
    assert set(results) == {"with_skill", "without_skill"}
    assert results["with_skill"]["tokens"] == 12450
    assert results["with_skill"]["time_seconds"] == (
        23.3 if has_grading_duration else 0.0
    )
    assert results["without_skill"]["tokens"] == 0
    assert results["without_skill"]["time_seconds"] == 25.0
    assert benchmark["run_summary"]["delta"]["tokens"] == "+12450"
    assert "| Tokens |" in benchmark_script["generate_markdown"](benchmark)
    json.dumps(benchmark, allow_nan=False)
    output = capsys.readouterr().err
    assert "Warning:" in output
    assert str(timing_file) in output
    assert "timing access denied" in output


def test_recorded_tokens_propagate_to_summary_delta_and_markdown(
    tmp_path, benchmark_script
):
    write_run(
        tmp_path,
        grading_timing={"total_duration_seconds": 23.3},
        timing={"total_tokens": 84852},
        config="with_skill",
    )
    write_run(
        tmp_path,
        grading_timing={"total_duration_seconds": 20.0},
        timing={"total_tokens": 10000},
        config="without_skill",
    )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert benchmark["run_summary"]["without_skill"]["tokens"]["mean"] == 10000
    assert benchmark["run_summary"]["delta"]["tokens"] == "+74852"
    assert "| Tokens | 84852 ± 0 | 10000 ± 0 | +74852 |" in benchmark_script[
        "generate_markdown"
    ](benchmark)


def run_cli(benchmark_script, benchmark_dir):
    return subprocess.run(
        [sys.executable, benchmark_script["__file__"], str(benchmark_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


def assert_single_passing_run(benchmark_dir):
    benchmark = json.loads(
        (benchmark_dir / "benchmark.json").read_text(encoding="utf-8")
    )
    assert len(benchmark["runs"]) == 1
    run = benchmark["runs"][0]
    assert run["eval_id"] == 1
    assert run["configuration"] == "with_skill"
    assert run["run_number"] == 1
    assert run["result"]["pass_rate"] == 1.0


@pytest.mark.parametrize(
    "subdirs,message",
    [
        ([], "No eval directories found"),
        (["eval-1/with_skill/outputs"], "No run results found"),
    ],
    ids=["empty", "no-grading"],
)
def test_cli_without_run_results_fails_without_writing_files(
    tmp_path, benchmark_script, subdirs, message
):
    for subdir in subdirs:
        (tmp_path / subdir).mkdir(parents=True)

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 1
    assert message in completed.stderr
    assert not (tmp_path / "benchmark.json").exists()
    assert not (tmp_path / "benchmark.md").exists()


def test_cli_missing_benchmark_dir_reports_on_stderr(tmp_path, benchmark_script):
    completed = run_cli(benchmark_script, tmp_path / "missing")

    assert completed.returncode == 1
    assert "Directory not found" in completed.stderr


def test_cli_aggregates_flat_eval_layout_from_skill_md(tmp_path, benchmark_script):
    # SKILL.md saves outputs to eval-<ID>/<config>/outputs/ and grader.md leaves
    # grading.json next to outputs/, with no run-N directory.
    run_dir = write_run(tmp_path)
    config_dir = run_dir.parent
    (run_dir / "grading.json").rename(config_dir / "grading.json")
    run_dir.rmdir()
    (config_dir / "outputs").mkdir()

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    assert_single_passing_run(tmp_path)


def test_cli_empty_runs_dir_falls_back_to_eval_dirs(tmp_path, benchmark_script):
    (tmp_path / "runs").mkdir()
    write_run(tmp_path)

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    assert_single_passing_run(tmp_path)


@pytest.mark.parametrize("layout", ["workspace", "legacy"])
def test_cli_ignores_stray_eval_files(tmp_path, benchmark_script, layout):
    root = tmp_path / "runs" if layout == "legacy" else tmp_path
    write_run(root)
    (root / "eval-notes.md").write_text("notes", encoding="utf-8")
    (tmp_path / "eval-summary.md").write_text("summary", encoding="utf-8")

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    assert_single_passing_run(tmp_path)
    assert completed.stderr == ""


def test_cli_runs_dir_with_only_stray_eval_entries_falls_back(
    tmp_path, benchmark_script
):
    (tmp_path / "runs" / "eval-debug").mkdir(parents=True)
    (tmp_path / "runs" / "eval-notes.md").write_text("notes", encoding="utf-8")
    write_run(tmp_path)

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    assert_single_passing_run(tmp_path)
    assert completed.stderr == ""


def test_cli_only_stray_eval_entries_reports_no_eval_directories(
    tmp_path, benchmark_script
):
    (tmp_path / "runs" / "eval-debug").mkdir(parents=True)
    (tmp_path / "runs" / "eval-notes.md").write_text("notes", encoding="utf-8")
    (tmp_path / "eval-summary.md").write_text("summary", encoding="utf-8")

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 1
    assert "No eval directories found" in completed.stderr
    assert not (tmp_path / "benchmark.json").exists()


@pytest.mark.parametrize("layout", ["workspace", "legacy"])
@pytest.mark.parametrize("stray", ["run-notes.md", "run-debug", "run-1-backup"])
def test_cli_ignores_stray_run_entries_beside_run_dirs(
    tmp_path, benchmark_script, layout, stray
):
    root = tmp_path / "runs" if layout == "legacy" else tmp_path
    config_dir = write_run(root).parent
    stray_path = config_dir / stray
    if stray.endswith(".md"):
        stray_path.write_text("notes", encoding="utf-8")
    else:
        stray_path.mkdir()

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    assert_single_passing_run(tmp_path)
    assert completed.stderr == ""


@pytest.mark.parametrize("stray", ["run-notes.md", "run-debug", "run-1-backup"])
def test_cli_flat_layout_ignores_stray_run_entries(tmp_path, benchmark_script, stray):
    config_dir = tmp_path / "eval-1" / "with_skill"
    config_dir.mkdir(parents=True)
    (config_dir / "grading.json").write_text(
        json.dumps({"summary": {"pass_rate": 1.0}}), encoding="utf-8"
    )
    stray_path = config_dir / stray
    if stray.endswith(".md"):
        stray_path.write_text("notes", encoding="utf-8")
    else:
        stray_path.mkdir()

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    assert_single_passing_run(tmp_path)
    assert completed.stderr == ""


def test_cli_orders_run_dirs_numerically(tmp_path, benchmark_script):
    for run_number in (10, 2):
        write_grading(
            tmp_path / "eval-1" / "with_skill" / f"run-{run_number}",
            pass_rate=float(run_number == 2),
        )

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert [run["run_number"] for run in report["runs"]] == [2, 10]
    assert [run["result"]["pass_rate"] for run in report["runs"]] == [1.0, 0.0]
    assert completed.stderr == ""


def test_cli_ignores_stray_non_numeric_eval_dirs(tmp_path, benchmark_script):
    for eval_name in ("eval-1", "eval-2"):
        write_grading(tmp_path / eval_name / "with_skill" / "run-1", pass_rate=1.0)
        write_grading(tmp_path / eval_name / "without_skill" / "run-1", pass_rate=0.75)
    for stray in ("eval-debug", "eval-2-backup"):
        for config in ("with_skill", "without_skill"):
            write_grading(
                tmp_path / stray / config / "run-1",
                pass_rate=0.0,
                timing={"total_duration_seconds": 99.0},
                tokens=999,
            )

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert len(report["runs"]) == 4
    assert report["metadata"]["evals_run"] == [1, 2]
    assert report["run_summary"]["with_skill"]["pass_rate"]["mean"] == 1.0
    assert report["run_summary"]["without_skill"]["pass_rate"]["mean"] == 0.75
    assert report["run_summary"]["delta"] == {
        "pass_rate": "+0.25",
        "time_seconds": "+0.0",
        "tokens": "+0",
    }


def test_cli_orders_eval_dirs_numerically(tmp_path, benchmark_script):
    for eval_number in (10, 2):
        write_grading(
            tmp_path / f"eval-{eval_number}" / "with_skill" / "run-1",
            pass_rate=float(eval_number == 2),
        )

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert [run["eval_id"] for run in report["runs"]] == [2, 10]
    assert [run["result"]["pass_rate"] for run in report["runs"]] == [1.0, 0.0]
    assert completed.stderr == ""


@pytest.mark.parametrize("layout", ["workspace", "legacy"])
def test_cli_descriptive_eval_dirs_load_by_explicit_eval_id(
    tmp_path, benchmark_script, layout
):
    root = tmp_path / "runs" if layout == "legacy" else tmp_path
    for name, eval_id, pass_rate in (
        ("eval-10-export", 10, 0.5),
        ("eval-1-chart", 1, 1.0),
        ("eval-2-summary", 2, 0.75),
    ):
        eval_dir = root / name
        eval_dir.mkdir(parents=True)
        (eval_dir / "eval_metadata.json").write_text(
            json.dumps({"eval_id": eval_id}), encoding="utf-8"
        )
        write_grading(eval_dir / "with_skill" / "run-1", pass_rate=pass_rate)
    for stray, metadata in (
        ("eval-debug", None),
        ("eval-broken", '{"eval_id": "abc"}'),
        ("eval-bad-json", "{invalid"),
    ):
        eval_dir = root / stray
        eval_dir.mkdir(parents=True)
        if metadata is not None:
            (eval_dir / "eval_metadata.json").write_text(metadata, encoding="utf-8")
        write_grading(eval_dir / "with_skill" / "run-1", pass_rate=0.0)

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert [run["eval_id"] for run in report["runs"]] == [1, 2, 10]
    assert [run["result"]["pass_rate"] for run in report["runs"]] == [1.0, 0.75, 0.5]
    assert report["metadata"]["evals_run"] == [1, 2, 10]
    assert completed.stderr == ""


@pytest.mark.parametrize(
    "metadata_content",
    [
        "[]",
        "null",
        b"\xff\xfe",
        '{"eval_id": null}',
        '{"eval_id": true}',
        '{"eval_id": "abc"}',
        '{"eval_id": 2.0}',
        '{"eval_id": [5]}',
        '{"eval_id": {"id": 5}}',
        None,
    ],
    ids=[
        "array",
        "null",
        "invalid-utf8",
        "null-eval-id",
        "bool-eval-id",
        "non-numeric-string",
        "float-eval-id",
        "list-eval-id",
        "object-eval-id",
        "directory",
    ],
)
def test_eval_metadata_falls_back_to_directory_id(
    tmp_path, benchmark_script, metadata_content
):
    write_grading(tmp_path / "eval-5" / "with_skill" / "run-1")
    metadata_path = tmp_path / "eval-5" / "eval_metadata.json"
    if metadata_content is None:
        metadata_path.mkdir()
    elif isinstance(metadata_content, bytes):
        metadata_path.write_bytes(metadata_content)
    else:
        metadata_path.write_text(metadata_content, encoding="utf-8")

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert len(benchmark["runs"]) == 1
    assert benchmark["runs"][0]["eval_id"] == 5
    assert benchmark["metadata"]["evals_run"] == [5]


@pytest.mark.parametrize(
    "metadata_eval_id,expected", [(5, 5), ("5", 5)], ids=["int", "digit-string"]
)
def test_eval_metadata_reads_numeric_eval_id(
    tmp_path, benchmark_script, metadata_eval_id, expected
):
    write_grading(tmp_path / "eval-9" / "with_skill" / "run-1")
    (tmp_path / "eval-9" / "eval_metadata.json").write_text(
        json.dumps({"eval_id": metadata_eval_id}), encoding="utf-8"
    )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert [run["eval_id"] for run in benchmark["runs"]] == [expected]


def test_cli_duplicate_eval_id_keeps_canonical_padded_dir(
    tmp_path, benchmark_script, capsys
):
    write_grading(tmp_path / "eval-7" / "with_skill" / "run-1", pass_rate=1.0)
    write_grading(tmp_path / "eval-007" / "with_skill" / "run-1", pass_rate=0.0)

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert len(benchmark["runs"]) == 1
    assert benchmark["runs"][0]["eval_id"] == 7
    assert benchmark["runs"][0]["result"]["pass_rate"] == 1.0
    assert benchmark["run_summary"]["with_skill"]["pass_rate"]["mean"] == 1.0
    err = capsys.readouterr().err
    assert "Warning:" in err
    assert "eval_id 7" in err
    assert str(tmp_path / "eval-7") in err
    assert str(tmp_path / "eval-007") in err


def test_cli_duplicate_eval_id_keeps_canonical_over_descriptive_dir(
    tmp_path, benchmark_script, capsys
):
    write_grading(tmp_path / "eval-1" / "with_skill" / "run-1", pass_rate=1.0)
    eval_dir = tmp_path / "eval-1-chart"
    write_grading(eval_dir / "with_skill" / "run-1", pass_rate=0.0)
    (eval_dir / "eval_metadata.json").write_text(
        json.dumps({"eval_id": 1}), encoding="utf-8"
    )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert len(benchmark["runs"]) == 1
    assert benchmark["runs"][0]["eval_id"] == 1
    assert benchmark["runs"][0]["result"]["pass_rate"] == 1.0
    assert benchmark["run_summary"]["with_skill"]["pass_rate"]["mean"] == 1.0
    err = capsys.readouterr().err
    assert "Warning:" in err
    assert "eval_id 1" in err
    assert str(tmp_path / "eval-1") in err
    assert str(eval_dir) in err


def test_cli_duplicate_resolved_eval_id_skips_later_eval_dir(
    tmp_path, benchmark_script, capsys
):
    write_grading(tmp_path / "eval-1" / "with_skill" / "run-1", pass_rate=1.0)
    (tmp_path / "eval-1" / "eval_metadata.json").write_text(
        json.dumps({"eval_id": 2}), encoding="utf-8"
    )
    write_grading(tmp_path / "eval-2" / "with_skill" / "run-1", pass_rate=0.0)

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert len(benchmark["runs"]) == 1
    assert benchmark["runs"][0]["eval_id"] == 2
    assert benchmark["runs"][0]["result"]["pass_rate"] == 0.0
    assert benchmark["run_summary"]["with_skill"]["pass_rate"]["mean"] == 0.0
    err = capsys.readouterr().err
    assert "Warning:" in err
    assert "eval_id 2" in err
    assert str(tmp_path / "eval-2") in err
    assert str(tmp_path / "eval-1") in err


def test_cli_descriptive_dirs_claiming_same_eval_id_keep_first(
    tmp_path, benchmark_script, capsys
):
    for name, pass_rate in (("eval-1-export", 0.0), ("eval-1-chart", 1.0)):
        eval_dir = tmp_path / name
        write_grading(eval_dir / "with_skill" / "run-1", pass_rate=pass_rate)
        (eval_dir / "eval_metadata.json").write_text(
            json.dumps({"eval_id": 1}), encoding="utf-8"
        )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert len(benchmark["runs"]) == 1
    assert benchmark["runs"][0]["eval_id"] == 1
    assert benchmark["runs"][0]["result"]["pass_rate"] == 1.0
    err = capsys.readouterr().err
    assert "Warning:" in err
    assert "eval_id 1" in err
    assert str(tmp_path / "eval-1-chart") in err
    assert str(tmp_path / "eval-1-export") in err


def test_cli_empty_eval_dir_does_not_block_padded_eval_dir(
    tmp_path, benchmark_script, capsys
):
    (tmp_path / "eval-1").mkdir()
    write_grading(tmp_path / "eval-01" / "with_skill" / "run-1", pass_rate=0.75)

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert len(benchmark["runs"]) == 1
    assert benchmark["runs"][0]["eval_id"] == 1
    assert benchmark["runs"][0]["result"]["pass_rate"] == 0.75
    assert set(benchmark["run_summary"]) == {"with_skill", "delta"}
    assert capsys.readouterr().err == ""


def test_cli_ungraded_eval_dir_does_not_block_descriptive_eval_dir(
    tmp_path, benchmark_script, capsys
):
    (tmp_path / "eval-1" / "with_skill" / "run-1").mkdir(parents=True)
    (tmp_path / "eval-1" / "without_skill" / "run-1").mkdir(parents=True)
    eval_dir = tmp_path / "eval-1-chart"
    write_grading(eval_dir / "with_skill" / "run-1", pass_rate=0.75)
    (eval_dir / "eval_metadata.json").write_text(
        json.dumps({"eval_id": 1}), encoding="utf-8"
    )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert [
        (run["eval_id"], run["result"]["pass_rate"]) for run in benchmark["runs"]
    ] == [(1, 0.75)]
    assert "without_skill" not in benchmark["run_summary"]
    err = capsys.readouterr().err
    assert "grading.json not found" in err
    assert "already loaded" not in err


def test_cli_duplicate_run_number_keeps_canonical_padded_dir(
    tmp_path, benchmark_script, capsys
):
    config_dir = tmp_path / "eval-1" / "with_skill"
    write_grading(config_dir / "run-1", pass_rate=1.0)
    write_grading(config_dir / "run-01", pass_rate=0.0)

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert len(benchmark["runs"]) == 1
    assert benchmark["runs"][0]["run_number"] == 1
    assert benchmark["runs"][0]["result"]["pass_rate"] == 1.0
    assert benchmark["run_summary"]["with_skill"]["pass_rate"]["mean"] == 1.0
    err = capsys.readouterr().err
    assert "Warning:" in err
    assert "run_number 1" in err
    assert str(config_dir / "run-1") in err
    assert str(config_dir / "run-01") in err


@pytest.mark.parametrize(
    "grading_state,expected_error",
    [
        ("missing", "grading.json not found"),
        ("invalid-json", "Invalid JSON"),
        ("invalid-summary", "Missing or invalid grading summary"),
        ("empty-summary", "Missing or invalid grading summary"),
    ],
)
def test_cli_unusable_run_does_not_block_zero_padded_run(
    tmp_path, benchmark_script, capsys, grading_state, expected_error
):
    config_dir = tmp_path / "eval-1" / "with_skill"
    (config_dir / "run-1").mkdir(parents=True)
    if grading_state == "invalid-json":
        (config_dir / "run-1" / "grading.json").write_text("{invalid", encoding="utf-8")
    elif grading_state == "invalid-summary":
        (config_dir / "run-1" / "grading.json").write_text(
            '{"summary": {"pass_rate": "0.9"}}', encoding="utf-8"
        )
    elif grading_state == "empty-summary":
        (config_dir / "run-1" / "grading.json").write_text("{}", encoding="utf-8")
    write_grading(config_dir / "run-01", pass_rate=0.75)

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert len(benchmark["runs"]) == 1
    assert benchmark["runs"][0]["run_number"] == 1
    assert benchmark["runs"][0]["result"]["pass_rate"] == 0.75
    assert benchmark["metadata"]["skipped_runs_by_configuration"] == {"with_skill": 1}
    err = capsys.readouterr().err
    assert expected_error in err
    assert "already loaded" not in err


def test_cli_non_colliding_zero_padded_dirs_aggregate_without_warning(
    tmp_path, benchmark_script, capsys
):
    write_grading(tmp_path / "eval-007" / "with_skill" / "run-01")

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert len(benchmark["runs"]) == 1
    assert benchmark["runs"][0]["eval_id"] == 7
    assert benchmark["runs"][0]["run_number"] == 1
    assert benchmark["run_summary"]["with_skill"]["pass_rate"]["mean"] == 1.0
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "name,expected",
    [
        ("eval-0", 0),
        ("eval-007", 7),
        ("eval-10", 10),
        ("eval-", None),
        ("eval-debug", None),
        ("eval-2-backup", None),
        ("eval-２", None),
        ("eval-²", None),
        ("run-1", None),
    ],
)
def test_parse_prefixed_number_requires_ascii_digits(benchmark_script, name, expected):
    assert benchmark_script["_parse_prefixed_number"](name, "eval") == expected


def test_list_prefixed_dirs_sorts_numerically_and_skips_non_dirs(
    tmp_path, benchmark_script
):
    for name in ("eval-10", "eval-2", "eval-02", "eval-1", "eval-debug", "eval-２"):
        (tmp_path / name).mkdir()
    (tmp_path / "eval-4").write_text("notes", encoding="utf-8")
    (tmp_path / "eval-notes.md").write_text("notes", encoding="utf-8")

    listed = benchmark_script["_list_prefixed_dirs"](tmp_path, "eval")

    assert [(number, path.name) for number, path in listed] == [
        (1, "eval-1"),
        (2, "eval-2"),
        (2, "eval-02"),
        (10, "eval-10"),
    ]


def test_cli_flat_comparison_puts_current_skill_first(tmp_path, benchmark_script):
    for config, pass_rate in (("old_skill", 0.0), ("with_skill", 1.0)):
        config_dir = tmp_path / "eval-1" / config
        config_dir.mkdir(parents=True)
        (config_dir / "grading.json").write_text(
            json.dumps({"summary": {"pass_rate": pass_rate}}), encoding="utf-8"
        )

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert [run["configuration"] for run in report["runs"]] == [
        "with_skill",
        "old_skill",
    ]
    assert report["run_summary"]["delta"]["pass_rate"] == "+1.00"
    assert report["metadata"]["runs_per_configuration"] == 1
    assert "1 run each per configuration" in (tmp_path / "benchmark.md").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("grading", [{}, {"summary": {}}, {"summary": []}, []])
@pytest.mark.parametrize("layout", ["with_skill", "with_skill/run-1"])
def test_cli_grade_without_usable_summary_fails(
    tmp_path, benchmark_script, grading, layout
):
    run_dir = tmp_path / "eval-1" / layout
    run_dir.mkdir(parents=True)
    (run_dir / "grading.json").write_text(json.dumps(grading), encoding="utf-8")

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 1
    assert "No run results found" in completed.stderr
    assert not (tmp_path / "benchmark.json").exists()
    assert not (tmp_path / "benchmark.md").exists()


def test_cli_reports_uneven_run_counts(tmp_path, benchmark_script):
    write_run(tmp_path)
    write_run(tmp_path, run_number=2)
    write_run(tmp_path, config="without_skill")

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert "skipped_runs_by_configuration" not in report["metadata"]
    assert report["metadata"]["runs_per_configuration"] is None
    assert report["metadata"]["run_counts_by_eval"] == {
        "1": {"with_skill": 2, "without_skill": 1}
    }
    markdown = (tmp_path / "benchmark.md").read_text(encoding="utf-8")
    assert "Eval 1: with_skill=2, without_skill=1" in markdown


def test_cli_reports_skipped_runs_even_when_accepted_counts_are_uniform(
    tmp_path, benchmark_script
):
    write_run(tmp_path)
    write_run(tmp_path, config="without_skill")
    invalid = write_run(tmp_path, run_number=2)
    (invalid / "grading.json").write_text(
        '{"summary": {"pass_rate": "0.9"}}', encoding="utf-8"
    )

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert report["metadata"]["runs_per_configuration"] == 1
    assert report["metadata"]["skipped_runs_by_configuration"] == {"with_skill": 1}
    assert len(report["runs"]) == 2
    assert report["run_summary"]["delta"]["pass_rate"] == "+0.00"
    markdown = (tmp_path / "benchmark.md").read_text(encoding="utf-8")
    assert "**Skipped runs**: with_skill=1" in markdown


@pytest.mark.parametrize("baseline_grading", [None, {}])
def test_cli_omits_delta_without_measured_baseline(
    tmp_path, benchmark_script, baseline_grading
):
    for config, grading in (
        ("with_skill", {"summary": {"pass_rate": 0.75}}),
        ("old_skill", baseline_grading),
    ):
        if grading is None:
            continue
        config_dir = tmp_path / "eval-1" / config
        config_dir.mkdir(parents=True)
        (config_dir / "grading.json").write_text(json.dumps(grading), encoding="utf-8")

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert len(report["runs"]) == 1
    assert report["run_summary"]["delta"] == {}
    markdown = (tmp_path / "benchmark.md").read_text(encoding="utf-8")
    assert "Comparison incomplete" in markdown
    assert "+0.75" not in markdown
    assert "+0.75" not in completed.stdout
    assert "| Pass Rate | 75% ± 0% | — | — |" in markdown


@pytest.mark.parametrize(
    "grading",
    [None, {}, {"summary": {"pass_rate": True}}, {"summary": {"pass_rate": 1.5}}],
)
def test_cli_omits_delta_when_baseline_runs_have_no_grades(
    tmp_path, benchmark_script, grading
):
    write_run(tmp_path)
    baseline = tmp_path / "eval-1" / "without_skill" / "run-1"
    baseline.mkdir(parents=True)
    if grading is not None:
        (baseline / "grading.json").write_text(json.dumps(grading), encoding="utf-8")

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert "Without Skill: —" in completed.stdout
    assert "Without Skill: 0.0%" not in completed.stdout
    assert str(baseline) in completed.stderr
    assert report["metadata"]["skipped_runs_by_configuration"] == {"without_skill": 1}
    assert len(report["runs"]) == 1
    assert report["run_summary"]["delta"] == {}
    markdown = (tmp_path / "benchmark.md").read_text(encoding="utf-8")
    assert "| Pass Rate | 100% ± 0% | — | — |" in markdown


def test_cli_preserves_a_measured_zero(tmp_path, benchmark_script):
    write_run(tmp_path)
    baseline = write_run(tmp_path, config="without_skill")
    (baseline / "grading.json").write_text(
        '{"summary": {"pass_rate": 0}}', encoding="utf-8"
    )
    completed = run_cli(benchmark_script, tmp_path)
    assert completed.returncode == 0, completed.stderr
    assert "Without Skill: 0.0% pass rate" in completed.stdout


def write_flat_grade(benchmark_dir, eval_id, config, pass_rate):
    config_dir = benchmark_dir / f"eval-{eval_id}" / config
    config_dir.mkdir(parents=True)
    grading = {"summary": {"pass_rate": pass_rate}}
    (config_dir / "grading.json").write_text(json.dumps(grading), encoding="utf-8")


def test_cli_omits_delta_when_no_eval_measured_both_sides(tmp_path, benchmark_script):
    write_flat_grade(tmp_path, 1, "with_skill", 1.0)
    write_flat_grade(tmp_path, 2, "old_skill", 0.0)

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert len(report["runs"]) == 2
    assert report["run_summary"]["delta"] == {}
    markdown = (tmp_path / "benchmark.md").read_text(encoding="utf-8")
    assert "Comparison incomplete" in markdown
    assert "| Pass Rate | 100% ± 0% | 0% ± 0% | — |" in markdown
    assert "+1.00" not in markdown + completed.stdout


def test_cli_computes_delta_over_shared_evals_only(tmp_path, benchmark_script):
    write_flat_grade(tmp_path, 1, "with_skill", 0.5)
    write_flat_grade(tmp_path, 1, "old_skill", 0.25)
    write_flat_grade(tmp_path, 2, "with_skill", 1.0)

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert report["run_summary"]["with_skill"]["pass_rate"]["mean"] == 0.75
    assert report["run_summary"]["delta"]["pass_rate"] == "+0.25"
    assert report["metadata"]["delta_eval_ids"] == [1]
    markdown = (tmp_path / "benchmark.md").read_text(encoding="utf-8")
    assert "Delta covers only the evals measured in both configurations: 1." in markdown


def test_cli_delta_weighs_each_shared_eval_equally(tmp_path, benchmark_script):
    # Both configs pass eval 1 and fail eval 2; only the repeat counts differ.
    counts = {"with_skill": {1: 2, 2: 1}, "old_skill": {1: 1, 2: 2}}
    for config, by_eval in counts.items():
        for eval_id, repeats in by_eval.items():
            for run in range(1, repeats + 1):
                run_dir = tmp_path / f"eval-{eval_id}" / config / f"run-{run}"
                run_dir.mkdir(parents=True)
                grading = {
                    "summary": {"pass_rate": 1.0 if eval_id == 1 else 0.0},
                    "timing": {
                        "total_duration_seconds": 30.0 if eval_id == 1 else 10.0
                    },
                    "execution_metrics": {
                        "output_chars": 3000 if eval_id == 1 else 1000
                    },
                }
                (run_dir / "grading.json").write_text(
                    json.dumps(grading), encoding="utf-8"
                )

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert report["metadata"]["delta_method"] == "equal_weight_per_shared_eval"
    delta = report["run_summary"]["delta"]
    assert delta == {"pass_rate": "+0.00", "time_seconds": "+0.0", "tokens": "+0"}
    markdown = (tmp_path / "benchmark.md").read_text(encoding="utf-8")
    assert "| Delta (equal weight per shared eval) |" in markdown


def render_benchmark_viewer(benchmark):
    viewer = (
        Path(__file__).resolve().parents[2]
        / "skills/public/skill-creator/eval-viewer/viewer.html"
    ).read_text(encoding="utf-8")
    start = viewer.index("function renderBenchmark()")
    end = viewer.index("\n    }\n", start) + len("\n    }\n")
    data = {"benchmark": benchmark}
    script = f"""
const elements = {{}};
const document = {{ getElementById: id => (elements[id] ??= {{ style: {{}} }}) }};
const escapeHtml = text => String(text);
const EMBEDDED_DATA = {json.dumps(data)};
{viewer[start:end]}
renderBenchmark();
console.log(elements["benchmark-content"].innerHTML);
"""

    completed = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, check=False
    )

    assert completed.returncode == 0, completed.stderr
    return completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize(
    "metadata,expected",
    [
        (
            {
                "runs_per_configuration": None,
                "run_counts_by_eval": {"1": {"with_skill": 2, "without_skill": 1}},
            },
            "Eval 1: with_skill=2, without_skill=1",
        ),
        (
            {
                "runs_per_configuration": 1,
                "skipped_runs_by_configuration": {"with_skill": 1},
            },
            "Skipped runs: with_skill=1",
        ),
        ({"runs_per_configuration": 3}, "3 runs per configuration"),
        (
            {"runs_per_configuration": 1, "delta_eval_ids": [1, 3]},
            "Delta covers only the evals measured in both configurations: 1, 3.",
        ),
    ],
)
def test_viewer_shows_run_counts(metadata, expected):
    html = render_benchmark_viewer(
        {"metadata": metadata, "run_summary": {}, "runs": []}
    )
    assert expected in html
    assert "? runs per configuration" not in html
    if "skipped_runs_by_configuration" not in metadata:
        assert "Skipped runs" not in html


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize(
    "metadata,delta,heading",
    [
        ({}, "+0.33", "Delta"),
        ({"delta_method": "unknown"}, "+0.33", "Delta"),
        (
            {"delta_method": "equal_weight_per_shared_eval"},
            "+0.00",
            "Delta (equal weight per shared eval)",
        ),
    ],
    ids=["legacy", "unknown-method", "equal-weight"],
)
def test_viewer_labels_only_the_declared_delta_method(metadata, delta, heading):
    html = render_benchmark_viewer(
        {"metadata": metadata, "run_summary": {"delta": {"pass_rate": delta}}}
    )
    assert f"<th>{heading}</th>" in html
    assert f">{delta}</td>" in html
