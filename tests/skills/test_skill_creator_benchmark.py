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
def test_cli_flat_grade_without_usable_summary_fails(
    tmp_path, benchmark_script, grading
):
    config_dir = tmp_path / "eval-1" / "with_skill"
    config_dir.mkdir(parents=True)
    (config_dir / "grading.json").write_text(json.dumps(grading), encoding="utf-8")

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
    assert report["metadata"]["runs_per_configuration"] is None
    assert report["metadata"]["run_counts_by_eval"] == {
        "1": {"with_skill": 2, "without_skill": 1}
    }
    markdown = (tmp_path / "benchmark.md").read_text(encoding="utf-8")
    assert "Eval 1: with_skill=2, without_skill=1" in markdown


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


def test_cli_omits_delta_when_baseline_runs_have_no_grades(tmp_path, benchmark_script):
    write_run(tmp_path)
    (tmp_path / "eval-1" / "without_skill" / "run-1").mkdir(parents=True)

    completed = run_cli(benchmark_script, tmp_path)

    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert report["run_summary"]["delta"] == {}
    markdown = (tmp_path / "benchmark.md").read_text(encoding="utf-8")
    assert "| Pass Rate | 100% ± 0% | — | — |" in markdown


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


def _write_grade_json(run_dir: Path, pass_rate: float) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "grading.json").write_text(
        json.dumps({"summary": {"pass_rate": pass_rate}}), encoding="utf-8"
    )


def test_load_run_results_ignores_non_directory_and_non_numeric_entries(
    tmp_path, benchmark_script
):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    (runs_dir / "eval-notes.md").write_text("stray file", encoding="utf-8")
    (tmp_path / "eval-summary.md").write_text("stray file", encoding="utf-8")
    for stray_dir in (
        runs_dir / "eval-debug",
        tmp_path / "eval-debug",
        tmp_path / "eval-1-backup",
    ):
        _write_grade_json(stray_dir / "with_skill" / "run-1", pass_rate=0.0)

    for run_number in (10, 2, 1):
        write_run(tmp_path, run_number=run_number)

    config_dir = tmp_path / "eval-1" / "with_skill"
    (config_dir / "run-notes.md").write_text("stray file", encoding="utf-8")
    (config_dir / "run-debug").mkdir()
    _write_grade_json(config_dir / "run-1-backup", pass_rate=0.0)

    flat_config = tmp_path / "eval-2" / "with_skill"
    flat_config.mkdir(parents=True)
    (flat_config / "run-notes.md").write_text("stray file", encoding="utf-8")
    (flat_config / "run-debug").mkdir()
    _write_grade_json(flat_config, pass_rate=1.0)

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert benchmark["metadata"]["evals_run"] == [1, 2]
    eval1_runs = [r for r in benchmark["runs"] if r["eval_id"] == 1]
    assert [r["run_number"] for r in eval1_runs] == [1, 2, 10]
    eval2_runs = [r for r in benchmark["runs"] if r["eval_id"] == 2]
    assert [r["run_number"] for r in eval2_runs] == [1]


def test_stray_non_numeric_eval_dir_does_not_collide_or_skew_delta(
    tmp_path, benchmark_script
):
    for eval_id, with_pr, without_pr in ((1, 1.0, 0.5), (2, 0.8, 0.4)):
        _write_grade_json(tmp_path / f"eval-{eval_id}" / "with_skill" / "run-1", with_pr)
        _write_grade_json(
            tmp_path / f"eval-{eval_id}" / "without_skill" / "run-1", without_pr
        )
    for stray_dir in ("eval-debug", "eval-2-backup"):
        _write_grade_json(tmp_path / stray_dir / "with_skill" / "run-1", pass_rate=0.0)

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    assert benchmark["metadata"]["evals_run"] == [1, 2]
    assert benchmark["metadata"]["runs_per_configuration"] == 1
    assert "run_counts_by_eval" not in benchmark["metadata"]
    assert benchmark["run_summary"]["delta"]["pass_rate"] == "+0.45"


@pytest.mark.parametrize(
    "raw_metadata,expected_eval2_id",
    [
        (None, 2),
        (b"[]", 2),
        (b"null", 2),
        (b"\xff\xfe", 2),
        (b'{"eval_id": null}', 2),
        (b'{"eval_id": true}', 2),
        (b'{"eval_id": "abc"}', 2),
        (b'{"eval_id": "5"}', 5),
        (b'{"eval_id": 7}', 7),
    ],
    ids=[
        "absent",
        "array",
        "null",
        "invalid-utf8",
        "null-id",
        "bool-id",
        "non-numeric-str-id",
        "digit-str-id",
        "int-id",
    ],
)
def test_load_run_results_tolerates_malformed_eval_metadata_and_orders_evals_numerically(
    tmp_path, benchmark_script, raw_metadata, expected_eval2_id
):
    for eval_num in (1, 2):
        _write_grade_json(tmp_path / f"eval-{eval_num}" / "with_skill" / "run-1", 1.0)
        _write_grade_json(
            tmp_path / f"eval-{eval_num}" / "without_skill" / "run-1", 0.5
        )
    _write_grade_json(tmp_path / "eval-10" / "with_skill" / "run-1", 1.0)
    if raw_metadata is not None:
        (tmp_path / "eval-2" / "eval_metadata.json").write_bytes(raw_metadata)

    benchmark = benchmark_script["generate_benchmark"](tmp_path)

    with_skill_ids = [
        r["eval_id"] for r in benchmark["runs"] if r["configuration"] == "with_skill"
    ]
    assert with_skill_ids == [1, expected_eval2_id, 10]
    assert benchmark["metadata"]["evals_run"] == [1, expected_eval2_id, 10]
    assert benchmark["metadata"]["delta_eval_ids"] == [1, expected_eval2_id]
    assert benchmark["run_summary"]["delta"]["pass_rate"] == "+0.50"


def test_duplicate_eval_and_run_ids_warn_and_skip_without_skewing_stats(
    tmp_path, benchmark_script, capsys
):
    eval_case = tmp_path / "leading_zero_eval"
    _write_grade_json(eval_case / "eval-7" / "with_skill" / "run-1", pass_rate=1.0)
    _write_grade_json(eval_case / "eval-7" / "without_skill" / "run-1", pass_rate=0.5)
    _write_grade_json(eval_case / "eval-007" / "with_skill" / "run-1", pass_rate=0.0)

    benchmark = benchmark_script["generate_benchmark"](eval_case)
    err = capsys.readouterr().err

    assert benchmark["metadata"]["evals_run"] == [7]
    assert benchmark["metadata"]["runs_per_configuration"] == 1
    assert "run_counts_by_eval" not in benchmark["metadata"]
    assert benchmark["run_summary"]["with_skill"]["pass_rate"]["mean"] == 1.0
    assert benchmark["run_summary"]["delta"]["pass_rate"] == "+0.50"
    assert "duplicate eval_id 7" in err
    assert "eval-007" in err
    assert "eval-7" in err

    run_case = tmp_path / "leading_zero_run"
    _write_grade_json(run_case / "eval-1" / "with_skill" / "run-1", pass_rate=1.0)
    _write_grade_json(run_case / "eval-1" / "with_skill" / "run-01", pass_rate=0.0)
    _write_grade_json(run_case / "eval-1" / "without_skill" / "run-1", pass_rate=0.5)

    benchmark = benchmark_script["generate_benchmark"](run_case)
    err = capsys.readouterr().err

    assert benchmark["metadata"]["runs_per_configuration"] == 1
    assert "run_counts_by_eval" not in benchmark["metadata"]
    assert benchmark["run_summary"]["with_skill"]["pass_rate"]["mean"] == 1.0
    assert benchmark["run_summary"]["delta"]["pass_rate"] == "+0.50"
    assert "duplicate run_number 1" in err
    assert "run-01" in err
    assert "run-1" in err

    meta_case = tmp_path / "metadata_collision"
    _write_grade_json(meta_case / "eval-1" / "with_skill" / "run-1", pass_rate=1.0)
    _write_grade_json(meta_case / "eval-1" / "without_skill" / "run-1", pass_rate=0.5)
    (meta_case / "eval-1" / "eval_metadata.json").write_text(
        json.dumps({"eval_id": 2}), encoding="utf-8"
    )
    _write_grade_json(meta_case / "eval-2" / "with_skill" / "run-1", pass_rate=0.0)
    _write_grade_json(meta_case / "eval-2" / "without_skill" / "run-1", pass_rate=0.5)

    benchmark = benchmark_script["generate_benchmark"](meta_case)
    err = capsys.readouterr().err

    assert benchmark["metadata"]["evals_run"] == [2]
    assert benchmark["metadata"]["runs_per_configuration"] == 1
    assert "run_counts_by_eval" not in benchmark["metadata"]
    assert benchmark["run_summary"]["with_skill"]["pass_rate"]["mean"] == 1.0
    assert benchmark["run_summary"]["delta"]["pass_rate"] == "+0.50"
    assert "duplicate eval_id 2" in err
    assert "eval-2" in err
    assert "eval-1" in err


def test_zero_padded_non_colliding_eval_and_run_dirs_aggregate_without_warning(
    tmp_path, benchmark_script, capsys
):
    for name, with_pr, without_pr in (("eval-01", 1.0, 0.5), ("eval-02", 0.8, 0.4)):
        _write_grade_json(tmp_path / name / "with_skill" / "run-01", pass_rate=with_pr)
        _write_grade_json(
            tmp_path / name / "without_skill" / "run-01", pass_rate=without_pr
        )

    benchmark = benchmark_script["generate_benchmark"](tmp_path)
    err = capsys.readouterr().err

    assert benchmark["metadata"]["evals_run"] == [1, 2]
    assert benchmark["metadata"]["runs_per_configuration"] == 1
    assert benchmark["run_summary"]["delta"]["pass_rate"] == "+0.45"
    assert err == ""

