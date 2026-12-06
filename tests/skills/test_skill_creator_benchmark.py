"""Regressions for skill-creator benchmark measurements."""

import builtins
import json
import math
import runpy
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


# Distinguishes an omitted grading timing object from explicit JSON null.
OMIT_GRADING_TIMING = object()


def write_run(
    root,
    *,
    grading_timing=OMIT_GRADING_TIMING,
    timing=None,
    config="with_skill",
    run_number=1,
):
    run_dir = root / "eval-1" / config / f"run-{run_number}"
    run_dir.mkdir(parents=True)
    grading = {
        "summary": {"pass_rate": 1.0, "passed": 1, "failed": 0, "total": 1},
        "execution_metrics": {"output_chars": 12450},
    }
    if grading_timing is not OMIT_GRADING_TIMING:
        grading["timing"] = grading_timing
    (run_dir / "grading.json").write_text(json.dumps(grading), encoding="utf-8")
    if timing is not None:
        (run_dir / "timing.json").write_text(json.dumps(timing), encoding="utf-8")
    return run_dir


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
    [OMIT_GRADING_TIMING, {}, {"total_duration_seconds": 0}, {"total_duration_seconds": 23.3}],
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
    grading_timing = {"total_duration_seconds": 23.3} if has_grading_duration else OMIT_GRADING_TIMING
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
    output = capsys.readouterr().out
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
    grading_timing = {"total_duration_seconds": 23.3} if has_grading_duration else OMIT_GRADING_TIMING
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
    output = capsys.readouterr().out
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
        10**400,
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
        "int-beyond-float-range",
    ],
)
def test_invalid_timing_field_warns_and_preserves_other_measurements(
    tmp_path, benchmark_script, layout, has_grading_duration, field, value, capsys
):
    root = tmp_path / "runs" if layout == "legacy" else tmp_path
    timing = {"total_tokens": 0, "total_duration_seconds": 25.0, field: value}
    grading_timing = {"total_duration_seconds": 23.3} if has_grading_duration else OMIT_GRADING_TIMING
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
    output = capsys.readouterr().out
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
    assert capsys.readouterr().out == ""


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
    grading_timing = {"total_duration_seconds": 23.3} if has_grading_duration else OMIT_GRADING_TIMING
    write_run(tmp_path, grading_timing=grading_timing, timing=timing)

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert benchmark["runs"][0]["result"]["tokens"] == 12450
    assert benchmark["runs"][0]["result"]["time_seconds"] == (
        23.3 if has_grading_duration else 0.0
    )
    assert capsys.readouterr().out == ""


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
    grading_timing = {"total_duration_seconds": 23.3} if has_grading_duration else OMIT_GRADING_TIMING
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
    assert "Warning:" in completed.stdout
    assert str(run_dir / "timing.json") in completed.stdout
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
    grading_timing = {"total_duration_seconds": 23.3} if has_grading_duration else OMIT_GRADING_TIMING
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
    output = capsys.readouterr().out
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


@pytest.mark.parametrize("layout", ["workspace", "legacy"])
@pytest.mark.parametrize(
    "grading_timing",
    [
        None,
        [],
        "timing",
        {"total_duration_seconds": None},
        {"total_duration_seconds": "12.5"},
        {"total_duration_seconds": True},
        {"total_duration_seconds": -1},
        {"total_duration_seconds": float("nan")},
        {"total_duration_seconds": float("inf")},
        {"total_duration_seconds": 10**400},
    ],
)
@pytest.mark.parametrize("fallback", [12.5, None])
def test_invalid_grading_timing_uses_available_fallback(
    tmp_path, benchmark_script, capsys, layout, grading_timing, fallback
):
    root = tmp_path / "runs" if layout == "legacy" else tmp_path
    sibling = (
        {"total_duration_seconds": fallback, "total_tokens": 100}
        if fallback is not None
        else None
    )
    directory = write_run(
        root, run_number=1, grading_timing=grading_timing, timing=sibling
    )
    write_run(
        root,
        run_number=2,
        grading_timing={"total_duration_seconds": 20.0},
        timing={"total_duration_seconds": 12.5, "total_tokens": 100},
    )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    runs = {run["run_number"]: run["result"] for run in benchmark["runs"]}
    expected = fallback if fallback is not None else 0.0
    assert runs[1]["time_seconds"] == expected
    assert runs[2]["time_seconds"] == 20.0
    assert runs[1]["tokens"] == (100 if fallback is not None else 12450)
    assert (
        benchmark["run_summary"]["with_skill"]["time_seconds"]["mean"]
        == (expected + 20.0) / 2
    )
    json.dumps(benchmark, allow_nan=False)
    assert "| Time |" in benchmark_script["generate_markdown"](benchmark)
    warnings = capsys.readouterr().out
    if grading_timing == {"total_duration_seconds": None}:
        assert warnings == ""
    else:
        assert "Warning:" in warnings
        assert str(directory / "grading.json") in warnings


@pytest.mark.parametrize("duration", [0, 0.0, 5, 5.5])
def test_valid_grading_duration_keeps_precedence(
    tmp_path, benchmark_script, capsys, duration
):
    write_run(
        tmp_path,
        grading_timing={"total_duration_seconds": duration},
        timing={"total_duration_seconds": 12.5, "total_tokens": 100},
    )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert benchmark["runs"][0]["result"]["time_seconds"] == (
        duration if duration else 12.5
    )
    assert capsys.readouterr().out == ""


def test_cli_writes_reports_after_null_grading_duration(tmp_path, benchmark_script):
    write_run(
        tmp_path,
        grading_timing={"total_duration_seconds": None},
        timing={"total_duration_seconds": 12.5, "total_tokens": 100},
    )

    result = subprocess.run(
        [sys.executable, "-B", benchmark_script["__file__"], str(tmp_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    benchmark = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert benchmark["runs"][0]["result"]["time_seconds"] == 12.5
    assert "12.5s" in (tmp_path / "benchmark.md").read_text(encoding="utf-8")


def run_benchmark_cli(benchmark_script, benchmark_dir):
    return subprocess.run(
        [sys.executable, "-B", benchmark_script["__file__"], str(benchmark_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )


def reject_non_finite_json(constant):
    raise AssertionError(f"benchmark.json contains {constant}")


@pytest.mark.parametrize("layout", ["workspace", "legacy"])
@pytest.mark.parametrize(
    "duration", [10**400, 2**1024], ids=["10-pow-400", "2-pow-1024"]
)
def test_cli_unrepresentable_grading_duration_uses_sibling_fallback(
    tmp_path, benchmark_script, layout, duration
):
    root = tmp_path / "runs" if layout == "legacy" else tmp_path
    directory = write_run(
        root,
        run_number=1,
        grading_timing={"total_duration_seconds": duration},
        timing={"total_duration_seconds": 12.5, "total_tokens": 100},
    )
    write_run(
        root,
        run_number=2,
        grading_timing={"total_duration_seconds": 20.0},
        timing={"total_duration_seconds": 12.5, "total_tokens": 100},
    )

    result = run_benchmark_cli(benchmark_script, tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Warning:" in result.stdout
    assert str(directory / "grading.json") in result.stdout
    benchmark = json.loads(
        (tmp_path / "benchmark.json").read_text(encoding="utf-8"),
        parse_constant=reject_non_finite_json,
    )
    runs = {run["run_number"]: run["result"] for run in benchmark["runs"]}
    assert runs[1]["time_seconds"] == 12.5
    assert runs[2]["time_seconds"] == 20.0
    assert benchmark["run_summary"]["with_skill"]["time_seconds"]["mean"] == 16.25
    markdown = (tmp_path / "benchmark.md").read_text(encoding="utf-8")
    assert markdown == benchmark_script["generate_markdown"](benchmark)
    assert "| Time | 16.2s ± 5.3s |" in markdown


# Adjacent large floats, whose differences rescaling would distort: their sample stddev is one ulp.
_CLOSE_LARGE = 1.01e151
_CLOSE_LARGE_ULP = math.ulp(_CLOSE_LARGE)


@pytest.mark.parametrize(
    "durations,expected_mean,expected_stddev",
    [
        ((1e308, 20.0), 5e307, 1e308 / 2**0.5),
        ((sys.float_info.max, sys.float_info.max), sys.float_info.max, 0.0),
        ((10**308, 20), 5e307, 1e308 / 2**0.5),
        (
            (_CLOSE_LARGE, _CLOSE_LARGE + _CLOSE_LARGE_ULP, _CLOSE_LARGE + 2 * _CLOSE_LARGE_ULP),
            _CLOSE_LARGE + _CLOSE_LARGE_ULP,
            _CLOSE_LARGE_ULP,
        ),
    ],
    ids=[
        "float-1e308-with-neighbor",
        "two-float-max",
        "int-1e308-with-neighbor",
        "close-large-floats",
    ],
)
def test_cli_large_finite_grading_durations_write_finite_reports(
    tmp_path, benchmark_script, durations, expected_mean, expected_stddev
):
    for run_number, duration in enumerate(durations, start=1):
        write_run(
            tmp_path,
            run_number=run_number,
            grading_timing={"total_duration_seconds": duration},
            timing={"total_duration_seconds": 12.5, "total_tokens": 100},
        )

    result = run_benchmark_cli(benchmark_script, tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Warning:" not in result.stdout
    benchmark = json.loads(
        (tmp_path / "benchmark.json").read_text(encoding="utf-8"),
        parse_constant=reject_non_finite_json,
    )
    runs = {run["run_number"]: run["result"] for run in benchmark["runs"]}
    assert [runs[n]["time_seconds"] for n in sorted(runs)] == list(durations)
    stats = benchmark["run_summary"]["with_skill"]["time_seconds"]
    assert math.isclose(stats["mean"], expected_mean, rel_tol=1e-12)
    assert math.isclose(stats["stddev"], expected_stddev, rel_tol=1e-12)
    assert (tmp_path / "benchmark.md").read_text(encoding="utf-8") == benchmark_script[
        "generate_markdown"
    ](benchmark)
