"""Offline tests for grading, triage, metrics, task validation, and reporting."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from scripts.benchmark.agent_tasks import cli, synthetic
from scripts.benchmark.agent_tasks.bundle import (
    EXPERIMENT_FILE,
    GRADES_FILE,
    REPORT_JSON_FILE,
    REPORT_MD_FILE,
    GradeRecord,
    TrialBundle,
    TrialError,
    read_grades,
    read_json,
    write_json,
    write_jsonl,
)
from scripts.benchmark.agent_tasks.checks import grade_output, run_check, validate_check_spec, validate_task
from scripts.benchmark.agent_tasks.metrics import extract_metrics
from scripts.benchmark.agent_tasks.report import build_report
from scripts.benchmark.agent_tasks.spec import Budget, CheckSpec, TaskSpec, load_task, load_tasks, task_grader_digest, task_input_digest

pytestmark = pytest.mark.benchmark


def _make_task_dir(
    root: Path,
    task_id: str,
    *,
    checks: list[dict[str, Any]],
    probe_code: str | None = None,
    hidden_files: dict[str, str] | None = None,
    reference_files: dict[str, str] | None = None,
    negatives: dict[str, tuple[dict[str, Any], dict[str, str]]] | None = None,
) -> TaskSpec:
    task_dir = root / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    spec_data = {
        "type": "artifact_delivery",
        "tier": "capability",
        "description": "Synthetic test task",
        "turns": ["Produce the requested output file."],
        "checks": checks,
    }
    import yaml

    (task_dir / "task.yaml").write_text(yaml.safe_dump(spec_data), encoding="utf-8", newline="\n")
    if probe_code is not None:
        (task_dir / "probe.py").write_text(probe_code, encoding="utf-8", newline="\n")
    for rel, text in (hidden_files or {}).items():
        path = task_dir / "hidden" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    if reference_files is not None:
        ref = task_dir / "reference"
        ref.mkdir(parents=True, exist_ok=True)
        for rel, text in reference_files.items():
            path = ref / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
    if negatives is not None:
        neg = task_dir / "negative"
        neg.mkdir(parents=True, exist_ok=True)
        for case_name, (expect, files) in negatives.items():
            case_dir = neg / case_name
            case_dir.mkdir(parents=True, exist_ok=True)
            write_json(case_dir / "expect.json", expect)
            for rel, text in files.items():
                path = case_dir / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8", newline="\n")
    return load_task(task_dir)


def test_every_committed_task_validates_and_each_negative_tree_fails_exact_checks():
    tasks = load_tasks()
    task_ids = [task.id for task in tasks]
    assert task_ids == ["deliver-csv-summary", "extract-incident-json", "join-inventory-csv"]

    for task in tasks:
        assert validate_task(task) == [], f"task {task.id} had validation problems"
        # Independently verify each negative case has an expect.json and at least 3 failure classes exist.
        cases = sorted(p for p in task.negative_dir.iterdir() if p.is_dir())
        assert len(cases) >= 3
        for case_dir in cases:
            expect = read_json(case_dir / "expect.json")
            delivered = expect.get("delivered")
            if delivered is None:
                outputs = case_dir / "outputs"
                delivered = sorted(p.relative_to(case_dir).as_posix() for p in outputs.rglob("*") if p.is_file()) if outputs.is_dir() else []
            events = synthetic.delivery_events(task.turns[0], delivered)
            runs = [synthetic.run_record(events)]
            results = [run_check(check, task=task, user_data=case_dir, events=events, runs=runs) for check in task.checks]
            assert all(result.error is None for result in results)
            actual_failed = {result.id for result in results if not result.passed}
            assert actual_failed == set(expect["fails"]), f"{task.id}/negative/{case_dir.name}"


def test_validate_task_rejects_broken_probe_and_invalid_check_parameters(tmp_path: Path):
    # Copy deliver-csv-summary and break its probe so it accepts the cancelled-orders wrong answer.
    src = next(task for task in load_tasks() if task.id == "deliver-csv-summary").root
    assert src is not None
    broken_dir = tmp_path / "deliver-csv-summary"
    shutil.copytree(src, broken_dir)
    (broken_dir / "probe.py").write_text(
        "def check_totals(ctx):\n    return {'passed': True, 'fields': {}, 'detail': 'always passes'}\n",
        encoding="utf-8",
        newline="\n",
    )
    problems = validate_task(load_task(broken_dir))
    assert problems
    assert any("includes-cancelled" in p and "totals" in p for p in problems)

    # Uncovered check id (no negative case names it in fails) must be rejected.
    uncovered_task = _make_task_dir(
        tmp_path / "uncovered",
        "uncovered-check",
        checks=[
            {"id": "delivered", "kind": "delivered", "path": "outputs/out.json"},
            {"id": "val", "kind": "python", "fn": "probe:always_true"},
        ],
        probe_code="def always_true(ctx):\n    return {'passed': True, 'fields': {}, 'detail': 'ok'}\n",
        reference_files={"outputs/out.json": "{}"},
        negatives={"not-delivered": ({"fails": ["delivered"], "delivered": []}, {"outputs/out.json": "{}"})},
    )
    uncovered_problems = validate_task(uncovered_task)
    assert any("val" in p and "negative" in p for p in uncovered_problems)

    # Check parameter validation rejects missing and unknown parameters.
    bad_specs = [
        CheckSpec.model_validate({"id": "c1", "kind": "delivered"}),
        CheckSpec.model_validate({"id": "c2", "kind": "file_exists", "path": "outputs/a.txt", "extra": 1}),
        CheckSpec.model_validate({"id": "c3", "kind": "json_file", "path": "../escape.json"}),
        CheckSpec.model_validate({"id": "c4", "kind": "event", "type": "run.end", "min_count": 0}),
        CheckSpec.model_validate({"id": "c5", "kind": "event", "type": "run.end", "min_count": True}),
        CheckSpec.model_validate({"id": "c6", "kind": "python", "fn": "not_probe_prefix"}),
        CheckSpec.model_validate({"id": "c7", "kind": "python", "fn": "probe:ok", "bogus": 2}),
    ]
    for check in bad_specs:
        assert validate_check_spec(check), f"expected validation error for {check}"


def test_all_five_check_kinds_pass_and_fail(tmp_path: Path):
    probe_code = """
import json

def check_value(ctx):
    path = ctx.user_data / "outputs" / "data.json"
    if not path.is_file():
        return {"passed": False, "fields": {"value": None}, "detail": "missing"}
    data = json.loads(path.read_text(encoding="utf-8"))
    expected = ctx.params.get("expected", 42)
    ok = data.get("value") == expected
    return {"passed": ok, "fields": {"value": data.get("value"), "expected": expected}, "detail": "ok" if ok else "mismatch"}
"""
    _make_task_dir(
        tmp_path / "tasks",
        "all-kinds",
        checks=[
            {"id": "deliv", "kind": "delivered", "path": "outputs/data.json"},
            {"id": "exists", "kind": "file_exists", "path": "outputs/data.json"},
            {"id": "json_ok", "kind": "json_file", "path": "outputs/data.json"},
            {"id": "ev", "kind": "event", "type": "middleware:tool_promotion", "min_count": 2},
            {"id": "val", "kind": "python", "fn": "probe:check_value", "params": {"expected": 7}},
        ],
        probe_code=probe_code,
    )

    # Passing trial
    pass_log = synthetic.EventLog()
    pass_log.start("go")
    pass_log.middleware("tool_promotion", name="ToolSearch", action="promote")
    pass_log.middleware("tool_promotion", name="ToolSearch", action="promote")
    pass_log.ai("done")
    pass_log.finish(delivered=["outputs/data.json"])
    pass_out = tmp_path / "out_pass"
    synthetic.write_trial(
        pass_out,
        task_id="all-kinds",
        arm="control",
        rep=1,
        events=pass_log.events,
        files={"outputs/data.json": '{"value": 7}'},
    )

    grades_pass = grade_output(pass_out, tasks_dir=tmp_path / "tasks")
    assert len(grades_pass) == 1
    g_pass = grades_pass[0]
    assert g_pass.triage == "behavior"
    assert g_pass.passed is True
    assert all(c.passed and c.error is None for c in g_pass.checks)
    by_id = {c.id: c for c in g_pass.checks}
    assert by_id["ev"].fields == {"event_type": "middleware:tool_promotion", "count": 2, "min_count": 2}
    assert by_id["val"].fields == {"value": 7, "expected": 7}

    # Failing trial: all 5 kinds fail cleanly without error
    fail_log = synthetic.EventLog()
    fail_log.start("go")
    fail_log.middleware("tool_promotion", name="ToolSearch", action="promote")
    fail_log.ai("done")
    fail_log.finish(delivered=[])
    fail_out = tmp_path / "out_fail"
    synthetic.write_trial(
        fail_out,
        task_id="all-kinds",
        arm="control",
        rep=1,
        events=fail_log.events,
        files={"outputs/other.txt": "wrong"},
    )
    grades_fail = grade_output(fail_out, tasks_dir=tmp_path / "tasks")
    g_fail = grades_fail[0]
    assert g_fail.triage == "behavior"
    assert g_fail.passed is False
    assert all(not c.passed and c.error is None for c in g_fail.checks)
    assert {"no_delivery", "missing_file", "invalid_json", "missing_event", "wrong_value"}.issubset(set(g_fail.flags))


def test_probes_are_tolerant_of_formatting_and_grade_final_state_not_path(tmp_path: Path):
    out = tmp_path / "out"
    # Route A: clean single write with float values and reordered JSON keys.
    events_a = synthetic.delivery_events("summarize", ["outputs/summary.json"])
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        events=events_a,
        files={"outputs/summary.json": '{"grand_total": 1400.0, "totals": {"west": 460.0, "east": 375, "south": 215.0, "north": 350}}'},
    )

    # Route B: extra turns and a tool error along the way, but same correct final file.
    log_b = synthetic.EventLog()
    log_b.start("summarize")
    (c1,) = log_b.ai(tool_calls=[{"name": "read_file", "args": {"path": "/mnt/user-data/uploads/missing.csv"}}])
    log_b.tool_result(c1, "read_file", "Error: file not found", error_type="not_found")
    (c2,) = log_b.ai(tool_calls=[{"name": "write_file", "args": {"path": "/mnt/user-data/outputs/summary.json"}}], cache_read=500)
    log_b.tool_result(c2, "write_file")
    (c3,) = log_b.ai(tool_calls=[{"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/summary.json"]}}], cache_read=700)
    log_b.tool_result(c3, "present_files")
    log_b.ai("Done.", cache_read=800)
    log_b.finish(delivered=["outputs/summary.json"])
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=1,
        events=log_b.events,
        files={"outputs/summary.json": '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}'},
    )

    # Also check CSV probe tolerates CRLF, whitespace, and .0 floats.
    events_csv = synthetic.delivery_events("join", ["outputs/inventory_value.csv"])
    synthetic.write_trial(
        out,
        task_id="join-inventory-csv",
        arm="control",
        rep=1,
        events=events_csv,
        files={"outputs/inventory_value.csv": ("sku, name, total_qty, stock_value\r\nSYN-101, Widget Alpha, 10.0, 100.0\r\nSYN-102, Widget Beta, 3, 75.0\r\nSYN-104, Module Delta, 10, 150\r\nSYN-105, Sensor Epsilon, 4, 120.0\r\n")},
    )

    grades = grade_output(out)
    by_key = {(g.task_id, g.arm, g.rep): g for g in grades}
    g_ctrl = by_key[("deliver-csv-summary", "control", 1)]
    g_trt = by_key[("deliver-csv-summary", "treatment", 1)]
    assert g_ctrl.passed is True and g_trt.passed is True
    assert g_trt.metrics.tool_errors == 1
    assert g_trt.metrics.lead_turns == 4
    assert g_ctrl.metrics.lead_turns == 3
    assert by_key[("join-inventory-csv", "control", 1)].passed is True

    # Probe strictness matches prompt: integer fields reject floats/booleans, and
    # deliver-csv-summary rejects unexpected top-level keys.
    strict_out = tmp_path / "strict"
    ev_inc = synthetic.delivery_events("extract", ["outputs/incident.json"])
    synthetic.write_trial(
        strict_out,
        task_id="extract-incident-json",
        arm="control",
        rep=1,
        events=ev_inc,
        files={
            "outputs/incident.json": json.dumps(
                {
                    "incident_id": "INC-2026-041",
                    "severity": "SEV-2",
                    "root_cause_service": "token-cache",
                    "affected_accounts": 18.0,
                    "downtime_minutes": 22,
                    "owner": "priya.nair",
                    "resolved": True,
                }
            )
        },
    )
    synthetic.write_trial(
        strict_out,
        task_id="extract-incident-json",
        arm="control",
        rep=2,
        events=ev_inc,
        files={
            "outputs/incident.json": json.dumps(
                {
                    "incident_id": "INC-2026-041",
                    "severity": "SEV-2",
                    "root_cause_service": "token-cache",
                    "affected_accounts": 18,
                    "downtime_minutes": True,
                    "owner": "priya.nair",
                    "resolved": True,
                }
            )
        },
    )
    synthetic.write_trial(
        strict_out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        events=events_a,
        files={"outputs/summary.json": '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400, "extra": 1}'},
    )
    strict_grades = {(g.task_id, g.rep): g for g in grade_output(strict_out)}
    assert strict_grades[("extract-incident-json", 1)].passed is False
    assert strict_grades[("extract-incident-json", 2)].passed is False
    assert strict_grades[("deliver-csv-summary", 1)].passed is False


def test_probe_exception_and_invalid_shape_produce_eval_error(tmp_path: Path):
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(
        tasks_dir,
        "crash-probe",
        checks=[{"id": "boom", "kind": "python", "fn": "probe:explode"}],
        probe_code="def explode(ctx):\n    raise RuntimeError('bug in probe')\n",
    )
    _make_task_dir(
        tasks_dir,
        "bad-shape-probe",
        checks=[{"id": "shape", "kind": "python", "fn": "probe:bad"}],
        probe_code="def bad(ctx):\n    return {'passed': 'yes', 'fields': {}, 'detail': 'wrong type'}\n",
    )

    out = tmp_path / "out"
    events = synthetic.delivery_events("go", [])
    synthetic.write_trial(out, task_id="crash-probe", arm="control", rep=1, events=events)
    synthetic.write_trial(out, task_id="bad-shape-probe", arm="control", rep=1, events=events)

    grades = grade_output(out, tasks_dir=tasks_dir)
    by_task = {g.task_id: g for g in grades}

    assert by_task["crash-probe"].triage == "eval_error"
    assert by_task["crash-probe"].passed is None
    assert by_task["crash-probe"].checks[0].error is not None
    assert "RuntimeError" in by_task["crash-probe"].checks[0].error
    assert "check_error" in by_task["crash-probe"].flags

    assert by_task["bad-shape-probe"].triage == "eval_error"
    assert by_task["bad-shape-probe"].passed is None
    assert by_task["bad-shape-probe"].checks[0].error is not None
    assert "bool" in by_task["bad-shape-probe"].checks[0].error


def test_triage_blocked_vs_recovered_vs_budget(tmp_path: Path):
    out = tmp_path / "out"
    valid_summary = '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}'

    # 1. Real model failure shape (llm.error with metadata.error_type, run.end, run.terminal error, no run.error) -> blocked
    rl_events = synthetic.model_failure_events("summarize", error_type="RateLimitError", message="Error code: 429 - rate limit exceeded")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        events=rl_events,
        runs=[synthetic.run_record(rl_events, status="error")],
    )

    # 2. Harness error -> blocked, passed=None
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=2,
        status="harness_error",
        error=TrialError(phase="setup", type="RuntimeError", message="gateway failed to bind"),
    )

    # 3. Transient llm.error that RECOVERED and succeeded -> behavior (NOT blocked!)
    rec_events = synthetic.recovered_events(
        "summarize",
        delivered=["outputs/summary.json"],
        error_type="ScriptedProviderError",
        message="scripted provider failure",
        failures=2,
    )
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=3,
        events=rec_events,
        runs=[synthetic.run_record(rec_events, status="success")],
        files={"outputs/summary.json": valid_summary},
    )

    # 3b. Earlier recovered run.error followed by a successful AI response and run.terminal=success -> behavior (NOT blocked!)
    rec_run_err_log = synthetic.EventLog()
    rec_run_err_log.start("summarize")
    rec_run_err_log.run_error("ConnectionError: reset before retry", error_type="ConnectionError")
    (rc1,) = rec_run_err_log.ai(tool_calls=[{"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/summary.json"]}}])
    rec_run_err_log.tool_result(rc1, None, "Successfully presented files", stamped=False)
    rec_run_err_log.ai("Done.")
    rec_run_err_log.finish(status="success", delivered=["outputs/summary.json"])
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=4,
        events=rec_run_err_log.events,
        runs=[synthetic.run_record(rec_run_err_log.events, status="success")],
        files={"outputs/summary.json": valid_summary},
    )

    # 4. Run stopped on loop_capped -> budget, graded normally (fails here, counts in pass rate)
    loop_log = synthetic.EventLog()
    loop_log.start("summarize")
    loop_log.ai("stuck")
    loop_log.finish(delivered=[])
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=1,
        events=loop_log.events,
        runs=[synthetic.run_record(loop_log.events, status="success", stop_reason="loop_capped")],
    )

    # 5. Token budget exceeded on a trial that still delivered the right file -> budget, passed=True
    tok_log = synthetic.EventLog()
    tok_log.start("summarize")
    tok_log.ai("Done.", input_tokens=9000, output_tokens=2000)
    tok_log.finish(delivered=["outputs/summary.json"])
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=2,
        events=tok_log.events,
        budget=Budget(wall_seconds=300, max_tokens=10000),
        files={"outputs/summary.json": valid_summary},
    )

    # 6. Real wall-budget cancellation shape (phase=run, runs non-empty, cancelled_events, status=interrupted) -> budget
    to_events = synthetic.cancelled_events("summarize")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=3,
        status="timeout",
        error=TrialError(phase="run", type="WallBudgetExceeded", message="turn 1 was still running after 20s; the run was cancelled"),
        events=to_events,
        runs=[synthetic.run_record(to_events, status="interrupted")],
    )

    grades = grade_output(out)
    by_key = {(g.arm, g.rep): g for g in grades}

    assert by_key[("control", 1)].triage == "blocked"
    assert by_key[("control", 1)].passed is None
    assert "rate_limited" in by_key[("control", 1)].flags

    assert by_key[("control", 2)].triage == "blocked"
    assert by_key[("control", 2)].passed is None
    assert "harness_error" in by_key[("control", 2)].flags

    assert by_key[("control", 3)].triage == "behavior"
    assert by_key[("control", 3)].passed is True

    assert by_key[("control", 4)].triage == "behavior"
    assert by_key[("control", 4)].passed is True

    assert by_key[("treatment", 1)].triage == "budget"
    assert by_key[("treatment", 1)].passed is False
    assert "loop_capped" in by_key[("treatment", 1)].flags

    assert by_key[("treatment", 2)].triage == "budget"
    assert by_key[("treatment", 2)].passed is True
    assert "token_budget_exceeded" in by_key[("treatment", 2)].flags

    assert by_key[("treatment", 3)].triage == "budget"
    assert by_key[("treatment", 3)].passed is False
    assert "timeout" in by_key[("treatment", 3)].flags

    report = build_report(out)
    # Inventory counts all trials per arm, unpaired.
    assert report["arms"]["control"]["trials"] == 4
    assert report["arms"]["control"]["triage"]["blocked"] == 2
    assert report["arms"]["treatment"]["trials"] == 3
    assert report["arms"]["treatment"]["triage"]["budget"] == 3
    # Only rep 3 is an included pair (reps 1 & 2 had blocked control); both arms compared on rep 3 only.
    assert report["paired"]["pairs"] == 1
    assert report["arms"]["control"]["included_pairs"] == 1
    assert report["arms"]["control"]["passed"] == 1
    assert report["arms"]["control"]["pass_rate"] == 1.0
    assert report["arms"]["control"]["budget_trials"] == 0
    assert report["arms"]["treatment"]["included_pairs"] == 1
    assert report["arms"]["treatment"]["budget_trials"] == 1
    assert report["arms"]["treatment"]["passed"] == 0
    assert report["arms"]["treatment"]["pass_rate"] == 0.0


def test_timeout_outside_run_phase_or_without_runs_is_blocked_as_harness_timeout(tmp_path: Path):
    out = tmp_path / "out"

    # 1. Hung in setup and killed by parent -> blocked with harness_timeout (not budget).
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        status="timeout",
        error=TrialError(phase="setup", type="TrialKilled", message="trial process hung in setup"),
    )

    # 2. Hung in collect and killed by parent even though runs exist -> blocked with harness_timeout.
    ev = synthetic.delivery_events("summarize", ["outputs/summary.json"])
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=2,
        status="timeout",
        error=TrialError(phase="collect", type="TrialKilled", message="trial process hung in collect"),
        events=ev,
        runs=[synthetic.run_record(ev, status="success")],
    )

    # 3. Wall budget expired in phase=run before any turn started (runs=[]) -> blocked with harness_timeout.
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=3,
        status="timeout",
        error=TrialError(phase="run", type="WallBudgetExceeded", message="wall budget expired before turn 1"),
        events=[],
        runs=[],
    )

    # 4. Timeout in phase=run with runs populated but missing run.terminal -> blocked (incomplete_evidence).
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=4,
        status="timeout",
        error=TrialError(phase="run", type="WallBudgetExceeded", message="turn 1 cancelled"),
        events=[],
        runs=[{"run_id": synthetic.RUN_ID, "status": "interrupted"}],
    )

    # 5. Parent killed hung trial in phase=run (TrialKilled) even if runs populated -> blocked (harness_timeout).
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=5,
        status="timeout",
        error=TrialError(phase="run", type="TrialKilled", message="trial process killed after grace period"),
        events=ev,
        runs=[synthetic.run_record(ev, status="interrupted")],
    )

    # 6. Real run-phase wall-budget cancellation with runs.json and run.terminal populated -> budget (counts in pass rate).
    cancelled = synthetic.cancelled_events("summarize")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=1,
        status="timeout",
        error=TrialError(phase="run", type="WallBudgetExceeded", message="turn 1 cancelled"),
        events=cancelled,
        runs=[synthetic.run_record(cancelled, status="interrupted")],
    )

    grades = grade_output(out)
    by_key = {(g.arm, g.rep): g for g in grades}

    for rep, expected_phase in ((1, "phase:setup"), (2, "phase:collect"), (3, "phase:run"), (5, "phase:run")):
        g = by_key[("control", rep)]
        assert g.triage == "blocked"
        assert g.passed is None
        assert "harness_timeout" in g.flags
        assert expected_phase in g.flags

    g_incomplete = by_key[("control", 4)]
    assert g_incomplete.triage == "blocked"
    assert g_incomplete.passed is None
    assert "incomplete_evidence" in g_incomplete.flags

    g_run = by_key[("treatment", 1)]
    assert g_run.triage == "budget"
    assert g_run.passed is False
    assert "timeout" in g_run.flags
    assert "harness_timeout" not in g_run.flags


def test_metrics_extracts_tokens_cache_tool_errors_callers_and_handles_missing_keys(tmp_path: Path):
    # 1. Event fallback when run records omit token totals, including a malformed event with missing keys.
    log = synthetic.EventLog()
    log.start("do work")
    (c1, c2) = log.ai(
        tool_calls=[{"name": "read_file", "args": {"path": "a"}}, {"name": "read_file", "args": {"path": "b"}}],
        caller="lead_agent",
        input_tokens=1000,
        output_tokens=150,
        cache_read=200,
        latency_ms=320,
    )
    log.tool_result(c1, "read_file", "Error: not found", error_type="not_found")
    log.tool_result(c2, "read_file", "Error: blocked", error_type="blocked_by_progress_guard")
    # Middleware LLM call counts in event-fallback totals, NOT in lead_turns or lead_input_tokens.
    log.ai(
        "summary",
        caller="middleware:summarization",
        input_tokens=500,
        output_tokens=50,
        cache_read=100,
        latency_ms=180,
    )
    (c3,) = log.ai(
        tool_calls=[{"name": "read_file", "args": {"path": "c"}}],
        caller="lead_agent",
        input_tokens=800,
        output_tokens=100,
        cache_read=600,
        latency_ms=250,
    )
    log.tool_result(c3, "read_file", "Error: still missing", error_type="not_found")
    # Malformed/minimal event with missing keys must not raise in extract_metrics.
    log.add("llm.ai.response", "message", {"type": "ai"}, {})
    log.finish(delivered=[])

    # Run records without token keys force event fallback, while still supplying stop_reason.
    runs_no_tokens = [
        {"run_id": synthetic.RUN_ID, "status": "success", "stop_reason": None},
        {"run_id": "run_2", "status": "success", "stop_reason": "token_capped"},
    ]
    directory = synthetic.write_trial(
        tmp_path / "fallback",
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        events=log.events,
        runs=runs_no_tokens,
        wall_seconds=18.25,
    )

    metrics = extract_metrics(TrialBundle(directory))
    assert metrics.llm_calls == 4
    assert metrics.lead_turns == 2
    assert metrics.tool_calls == 3
    assert metrics.tool_errors == 3
    assert metrics.tool_error_types == {"blocked_by_progress_guard": 1, "not_found": 2}
    assert metrics.input_tokens == 2300
    assert metrics.output_tokens == 300
    assert metrics.total_tokens == 2600
    assert metrics.lead_input_tokens == 1800
    assert metrics.cache_read_tokens == 800
    assert metrics.llm_latency_ms == 570
    assert metrics.wall_seconds == 18.25
    assert metrics.stop_reason == "token_capped"

    # 2. Run records are authoritative for total/subagent/middleware tokens and llm_calls;
    #    cache_hit_ratio divides by lead_input_tokens, and budget.max_tokens uses total_tokens.
    sub_out = tmp_path / "subagent_exp"
    valid_summary = '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}'
    for arm, sub_tok, mw_tok in (("control", 0, 0), ("treatment", 8000, 1000)):
        sub_log = synthetic.EventLog()
        sub_log.start("summarize")
        sub_log.ai("Done.", input_tokens=1000, output_tokens=200, cache_read=500, latency_ms=200)
        sub_log.finish(delivered=["outputs/summary.json"])
        run_rec = synthetic.run_record(sub_log.events, status="success")
        run_rec["total_input_tokens"] = 1000 + sub_tok + mw_tok
        run_rec["total_output_tokens"] = 200
        run_rec["total_tokens"] = 1200 + sub_tok + mw_tok
        run_rec["llm_call_count"] = 1 + (4 if sub_tok else 0) + (1 if mw_tok else 0)
        run_rec["lead_agent_tokens"] = 1200
        run_rec["subagent_tokens"] = sub_tok
        run_rec["middleware_tokens"] = mw_tok
        synthetic.write_trial(
            sub_out,
            task_id="deliver-csv-summary",
            arm=arm,
            rep=1,
            events=sub_log.events,
            runs=[run_rec],
            budget=Budget(wall_seconds=300, max_tokens=5000),
            files={"outputs/summary.json": valid_summary},
        )

    sub_grades = {g.arm: g for g in grade_output(sub_out)}
    trt = sub_grades["treatment"]
    assert trt.metrics.llm_calls == 6
    assert trt.metrics.lead_turns == 1
    assert trt.metrics.input_tokens == 10000
    assert trt.metrics.output_tokens == 200
    assert trt.metrics.total_tokens == 10200
    assert trt.metrics.lead_input_tokens == 1000
    assert trt.metrics.cache_read_tokens == 500
    assert trt.metrics.lead_agent_tokens == 1200
    assert trt.metrics.subagent_tokens == 8000
    assert trt.metrics.middleware_tokens == 1000
    # Total includes subagent + middleware tokens, exceeding max_tokens=5000.
    assert trt.triage == "budget"
    assert "token_budget_exceeded" in trt.flags

    sub_report = build_report(sub_out)
    trt_cost = sub_report["arms"]["treatment"]["cost"]
    assert trt_cost["mean_total_tokens"] == pytest.approx(10200.0)
    assert trt_cost["mean_subagent_tokens"] == pytest.approx(8000.0)
    # Cache hit ratio divides cache_read_tokens (500) by lead_input_tokens (1000), NOT input_tokens (10000).
    assert trt_cost["cache_hit_ratio"] == pytest.approx(0.5)
    md = (sub_out / REPORT_MD_FILE).read_text(encoding="utf-8")
    assert "subagent" in md.lower() and "middleware" in md.lower()


def test_report_hand_computed_three_tasks_two_arms_three_reps_with_blocked_pair(tmp_path: Path):
    out = tmp_path / "exp"
    committed_tasks = {task.id: {"input": task_input_digest(task), "grader": task_grader_digest(task)} for task in load_tasks()}
    write_json(
        out / EXPERIMENT_FILE,
        {
            "schema_version": 1,
            "name": "tool-search-ab",
            "declared_lever": "tool_search.enabled",
            "spec": {},
            "spec_sha256": "0" * 64,
            "tasks": committed_tasks,
            "trials": 3,
            "model": {"name": "synthetic-model"},
            "descriptor_diff": ["middlewares.ToolSearchMiddleware"],
            "started_at": synthetic.CLOCK,
        },
    )

    good_files = {
        "deliver-csv-summary": (
            "outputs/summary.json",
            '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}',
        ),
        "extract-incident-json": (
            "outputs/incident.json",
            json.dumps(
                {
                    "incident_id": "INC-2026-041",
                    "severity": "SEV-2",
                    "root_cause_service": "token-cache",
                    "affected_accounts": 18,
                    "downtime_minutes": 22,
                    "owner": "priya.nair",
                    "resolved": True,
                }
            ),
        ),
        "join-inventory-csv": (
            "outputs/inventory_value.csv",
            "sku,name,total_qty,stock_value\nSYN-101,Widget Alpha,10,100\nSYN-102,Widget Beta,3,75\nSYN-104,Module Delta,10,150\nSYN-105,Sensor Epsilon,4,120\n",
        ),
    }

    # Outcomes matrix: (task_id, arm, rep) -> "pass" | "fail" | "budget_fail" | "blocked"
    outcomes: dict[tuple[str, str, int], str] = {
        # Task A: both arms pass all 3 reps -> no-lift, control-saturated, treatment-saturated
        ("deliver-csv-summary", "control", 1): "pass",
        ("deliver-csv-summary", "treatment", 1): "pass",
        ("deliver-csv-summary", "control", 2): "pass",
        ("deliver-csv-summary", "treatment", 2): "pass",
        ("deliver-csv-summary", "control", 3): "pass",
        ("deliver-csv-summary", "treatment", 3): "pass",
        # Task B: rep 2 treatment blocked while control passed with huge cost; excluded pair must NOT
        # pollute control's pass_rate, mean cost, or Task B's labels (0/2 vs 2/2 -> treatment-saturated only).
        ("extract-incident-json", "control", 1): "fail",
        ("extract-incident-json", "treatment", 1): "pass",
        ("extract-incident-json", "control", 2): "pass",
        ("extract-incident-json", "treatment", 2): "blocked",
        ("extract-incident-json", "control", 3): "fail",
        ("extract-incident-json", "treatment", 3): "pass",
        # Task C: rep 1 control-only (treatment hits loop_capped); reps 2 & 3 both fail -> negative-delta, flaky
        ("join-inventory-csv", "control", 1): "pass",
        ("join-inventory-csv", "treatment", 1): "budget_fail",
        ("join-inventory-csv", "control", 2): "fail",
        ("join-inventory-csv", "treatment", 2): "fail",
        ("join-inventory-csv", "control", 3): "fail",
        ("join-inventory-csv", "treatment", 3): "fail",
    }

    for (task_id, arm, rep), outcome in sorted(outcomes.items()):
        rel_path, good_text = good_files[task_id]

        if outcome == "blocked":
            fail_events = synthetic.model_failure_events("task", error_type="ServiceUnavailableError", message="HTTP 503")
            synthetic.write_trial(
                out,
                task_id=task_id,
                arm=arm,
                rep=rep,
                experiment="tool-search-ab",
                events=fail_events,
                runs=[synthetic.run_record(fail_events, status="error")],
                wall_seconds=99.0,
            )
            continue

        log = synthetic.EventLog()
        log.start("task")
        if task_id == "extract-incident-json" and arm == "control" and rep == 2:
            # Partner of blocked pair: give extreme cost/turns/wall to verify exclusion from all compared stats.
            log.ai("done", input_tokens=90000, output_tokens=9999, cache_read=0)
            log.ai("extra", input_tokens=1, output_tokens=0, cache_read=0)
            wall = 88.0
        elif arm == "control":
            # 1 lead turn, 1000 input, 200 output, 1200 total, 250 cache_read, wall 10.0s
            log.ai("done", input_tokens=1000, output_tokens=200, cache_read=250)
            wall = 10.0
        else:
            # 2 lead turns, 1600 input, 200 output, 1800 total, 800 cache_read, wall 15.0s
            log.ai("step 1", input_tokens=800, output_tokens=100, cache_read=400)
            log.ai("done", input_tokens=800, output_tokens=100, cache_read=400)
            wall = 15.0

        delivered = [rel_path] if outcome == "pass" else []
        files = {rel_path: good_text} if outcome == "pass" else {}
        stop_reason = "loop_capped" if outcome == "budget_fail" else None
        log.finish(delivered=delivered)
        synthetic.write_trial(
            out,
            task_id=task_id,
            arm=arm,
            rep=rep,
            experiment="tool-search-ab",
            events=log.events,
            runs=[synthetic.run_record(log.events, status="success", stop_reason=stop_reason)],
            files=files,
            wall_seconds=wall,
        )

    grades = grade_output(out)
    assert len(grades) == 18
    assert len(read_grades(out)) == 18

    report = build_report(out)
    disk_report = read_json(out / REPORT_JSON_FILE)
    assert disk_report == report
    assert set(report.keys()) == {"experiment", "arms", "paired", "tasks", "caveats"}
    assert (out / REPORT_MD_FILE).is_file()

    # Verify per-arm inventory (unpaired) and compared outcomes/cost (included pairs only).
    ctrl = report["arms"]["control"]
    assert ctrl["trials"] == 9
    assert ctrl["triage"] == {"behavior": 9, "budget": 0, "blocked": 0, "eval_error": 0}
    assert ctrl["included_pairs"] == 8
    assert ctrl["budget_trials"] == 0
    assert ctrl["passed"] == 4
    assert ctrl["pass_rate"] == pytest.approx(0.5)
    assert ctrl["cost"]["mean_total_tokens"] == pytest.approx(1200.0)
    assert ctrl["cost"]["tokens_per_solved_task"] == pytest.approx(2400.0)
    assert ctrl["cost"]["cache_hit_ratio"] == pytest.approx(0.25)
    assert ctrl["cost"]["mean_lead_turns"] == pytest.approx(1.0)
    assert ctrl["cost"]["mean_wall_seconds"] == pytest.approx(10.0)

    trt = report["arms"]["treatment"]
    assert trt["trials"] == 9
    assert trt["triage"] == {"behavior": 7, "budget": 1, "blocked": 1, "eval_error": 0}
    assert trt["included_pairs"] == 8
    assert trt["budget_trials"] == 1
    assert trt["passed"] == 5
    assert trt["pass_rate"] == pytest.approx(5 / 8)
    assert trt["cost"]["mean_total_tokens"] == pytest.approx(1800.0)
    assert trt["cost"]["tokens_per_solved_task"] == pytest.approx(2880.0)
    assert trt["cost"]["cache_hit_ratio"] == pytest.approx(0.5)
    assert trt["cost"]["mean_lead_turns"] == pytest.approx(2.0)
    assert trt["cost"]["mean_wall_seconds"] == pytest.approx(15.0)

    # Verify paired comparison.
    paired = report["paired"]
    assert paired["pairs"] == 8
    assert paired["control_passes"] == 4
    assert paired["treatment_passes"] == 5
    assert paired["control_pass_rate"] == pytest.approx(0.5)
    assert paired["treatment_pass_rate"] == pytest.approx(0.625)
    assert paired["pass_rate_delta_pp"] == pytest.approx(12.5)
    assert paired["concordant"] == {"both_passed": 3, "both_failed": 2}
    assert paired["discordant"]["control_only"] == [{"task_id": "join-inventory-csv", "rep": 1}]
    assert paired["discordant"]["treatment_only"] == [
        {"task_id": "extract-incident-json", "rep": 1},
        {"task_id": "extract-incident-json", "rep": 3},
    ]
    assert paired["discordant"]["control_only_count"] == 1
    assert paired["discordant"]["treatment_only_count"] == 2
    assert paired["excluded_pairs"] == [
        {
            "task_id": "extract-incident-json",
            "rep": 2,
            "control_triage": "behavior",
            "treatment_triage": "blocked",
            "reason": "treatment=blocked",
        }
    ]

    # Verify per-task counts and labels are strictly over included pairs.
    task_b = report["tasks"]["extract-incident-json"]
    assert task_b["pairs"] == 2
    assert task_b["arms"]["control"]["passed"] == 0
    assert task_b["arms"]["treatment"]["passed"] == 2
    assert report["tasks"]["deliver-csv-summary"]["labels"] == ["no-lift", "control-saturated", "treatment-saturated"]
    assert task_b["labels"] == ["treatment-saturated"]
    assert report["tasks"]["join-inventory-csv"]["labels"] == ["negative-delta", "flaky"]
    assert any("budget-stopped" in c and "treatment: 1" in c for c in report["caveats"])


def test_report_copes_with_missing_experiment_json_zero_passes_and_small_delta_caveats(tmp_path: Path):
    out = tmp_path / "handbuilt"
    events = synthetic.delivery_events("summarize", [])
    for arm in ("control", "treatment"):
        synthetic.write_trial(out, task_id="deliver-csv-summary", arm=arm, rep=1, events=events)

    assert cli.main(["grade", str(out)]) == 0
    assert (out / GRADES_FILE).is_file()
    assert cli.main(["report", str(out)]) == 0

    report = read_json(out / REPORT_JSON_FILE)
    assert report["experiment"]["name"] == "synthetic"
    assert report["experiment"]["declared_lever"] is None
    assert report["arms"]["control"]["passed"] == 0
    assert report["arms"]["control"]["cost"]["tokens_per_solved_task"] is None
    assert report["arms"]["treatment"]["cost"]["tokens_per_solved_task"] is None
    assert report["paired"]["pass_rate_delta_pp"] == 0.0
    caveats = report["caveats"]
    assert any("Fewer than 3 included repetitions" in c and "deliver-csv-summary" in c for c in caveats)
    assert any("under 3 percentage points" in c and "+0.00 pp" in c for c in caveats)
    assert any("experiment.json was absent" in c for c in caveats)


def test_triage_provider_failures_from_state_marker_and_missing_state_fallback(tmp_path: Path):
    out = tmp_path / "out"

    # --- Primary authority: state.json deerflow_error_fallback marker (real Gateway shapes) ---
    # 1. status-503: 3x llm.error (ScriptedProviderError, no status code in text) + state marker transient/503 -> blocked
    e503 = synthetic.model_failure_events("go", error_type="ScriptedProviderError", message="upstream unavailable", attempts=3)
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        events=e503,
        runs=[synthetic.run_record(e503, status="error")],
        state=synthetic.fallback_state(error_reason="transient", error_type="ScriptedProviderError", error_detail="upstream unavailable", error_status_code=503),
    )

    # 2. status-401: state marker auth/401 -> blocked
    e401 = synthetic.model_failure_events("go", error_type="ScriptedProviderError", message="invalid key")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=2,
        events=e401,
        runs=[synthetic.run_record(e401, status="error")],
        state=synthetic.fallback_state(error_reason="auth", error_type="ScriptedProviderError", error_detail="invalid key", error_status_code=401),
    )

    # 3. status-429-quota: state marker quota/429 -> blocked
    e429 = synthetic.model_failure_events("go", error_type="ScriptedProviderError", message="quota exhausted")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=3,
        events=e429,
        runs=[synthetic.run_record(e429, status="error")],
        state=synthetic.fallback_state(error_reason="quota", error_type="ScriptedProviderError", error_detail="quota exhausted", error_status_code=429, error_code="insufficient_quota"),
    )

    # 4. timeout: 3x llm.error (TimeoutError) + state marker transient -> blocked
    eto = synthetic.model_failure_events("go", error_type="TimeoutError", message="scripted provider failure", attempts=3)
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=4,
        events=eto,
        runs=[synthetic.run_record(eto, status="error")],
        state=synthetic.fallback_state(error_reason="transient", error_type="TimeoutError", error_detail="scripted provider failure"),
    )

    # 5. empty response: 2x empty llm.ai.response, NO llm.error + state marker empty_response -> blocked
    eempty = synthetic.empty_response_events("go")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=5,
        events=eempty,
        runs=[synthetic.run_record(eempty, status="error")],
        state=synthetic.fallback_state(error_reason="empty_response", error_type="EmptyModelResponseError", error_detail="Model returned a completed response with no content", error_code="EMPTY_RESPONSE"),
    )

    # 6. circuit_open: state marker circuit_open -> blocked
    ecb = synthetic.model_failure_events("go", error_type="CircuitBreakerOpen", message="circuit open")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=6,
        events=ecb,
        runs=[synthetic.run_record(ecb, status="error")],
        state=synthetic.fallback_state(error_reason="circuit_open", error_type="CircuitBreakerOpen", error_detail="circuit open"),
    )

    # 7. status-400: state marker generic/400 -> behavior, failed
    e400 = synthetic.model_failure_events("go", error_type="ScriptedProviderError", message="bad request")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=1,
        events=e400,
        runs=[synthetic.run_record(e400, status="error")],
        state=synthetic.fallback_state(error_reason="generic", error_type="ScriptedProviderError", error_detail="bad request", error_status_code=400),
    )

    # 8. script-error: state marker generic/ScriptError -> behavior, failed
    escript = synthetic.model_failure_events("go", error_type="ScriptError", message="script exhausted")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=2,
        events=escript,
        runs=[synthetic.run_record(escript, status="error")],
        state=synthetic.fallback_state(error_reason="generic", error_type="ScriptError", error_detail="script exhausted"),
    )

    # 9. context_overflow: state marker context_overflow -> behavior, failed
    eovf = synthetic.model_failure_events("go", error_type="BadRequestError", message="maximum context length exceeded")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=3,
        events=eovf,
        runs=[synthetic.run_record(eovf, status="error")],
        state=synthetic.fallback_state(error_reason="context_overflow", error_type="BadRequestError", error_detail="maximum context length exceeded"),
    )

    # 10. Recursion cap -> budget (not blocked)
    rec_log = synthetic.EventLog()
    rec_log.start("summarize")
    rec_log.ai("looping")
    rec_log.finish(status="error", error="GraphRecursionError: recursion limit reached")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=4,
        events=rec_log.events,
        runs=[synthetic.run_record(rec_log.events, status="error", stop_reason="recursion_capped")],
    )

    # --- Missing state.json fallback via llm.error ---
    fallback_cases: list[tuple[int, str, str, str, str | None]] = [
        (7, "TimeoutError", "timed out", "blocked", "connection_error"),
        (8, "ReadError", "socket closed", "blocked", "connection_error"),
        (9, "StreamChunkTimeoutError", "chunk timeout", "blocked", "connection_error"),
        (10, "EmptyModelResponseError", "empty", "blocked", "provider_error"),
        (11, "AdmissionError", "admitted limit", "blocked", "provider_error"),
        (12, "CircuitBreakerOpen", "open", "blocked", "provider_error"),
        (13, "APIStatusError", "Error code: 503 - upstream unavailable", "blocked", "server_error"),
        (14, "HTTPStatusError", "HTTP status code 502 Bad Gateway", "blocked", "server_error"),
        (15, "ScriptedProviderError", "Error code: 503 - unavailable", "blocked", "server_error"),
        (16, "HTTPStatusError", "Server error '503 Service Unavailable' for url 'https://api.example.com/v1/chat'", "blocked", "server_error"),
        (17, "HTTPStatusError", "Client error '429 Too Many Requests' for url 'https://api.example.com/v1/chat'", "blocked", "rate_limited"),
    ]
    for rep, err_type, msg, _expected_triage, _expected_flag in fallback_cases:
        ev = synthetic.model_failure_events("go", error_type=err_type, message=msg)
        synthetic.write_trial(
            out,
            task_id="deliver-csv-summary",
            arm="control",
            rep=rep,
            events=ev,
            runs=[synthetic.run_record(ev, status="error")],
        )

    # --- Missing state.json on real failed shapes whose events cannot classify the cause -> blocked (incomplete_evidence, state_missing) ---
    unattributable_cases = [
        (18, synthetic.model_failure_events("go", error_type="ScriptedProviderError", message="upstream unavailable", attempts=3)),
        (19, synthetic.model_failure_events("go", error_type="ScriptedProviderError", message="bad key")),
        (20, synthetic.model_failure_events("go", error_type="ScriptedProviderError", message="quota")),
        (21, synthetic.empty_response_events("go")),
    ]
    for rep, ev in unattributable_cases:
        synthetic.write_trial(
            out,
            task_id="deliver-csv-summary",
            arm="control",
            rep=rep,
            events=ev,
            runs=[synthetic.run_record(ev, status="error")],
        )

    # Missing state.json when events positively show an agent-owned error (context overflow) -> behavior (not blocked).
    ev_ovf_no_state = synthetic.model_failure_events("go", error_type="BadRequestError", message="maximum context length exceeded")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=6,
        events=ev_ovf_no_state,
        runs=[synthetic.run_record(ev_ovf_no_state, status="error")],
    )

    # State present with no fallback marker: wrapper 400 errors stay behavior (not state_missing).
    empty_state: dict[str, Any] = {"values": {"messages": []}}
    ev_400_wrapper = synthetic.model_failure_events("go", error_type="APIStatusError", message="Error code: 400 - invalid tool schema")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=7,
        events=ev_400_wrapper,
        runs=[synthetic.run_record(ev_400_wrapper, status="error")],
        state=empty_state,
    )
    ev_400_httpx = synthetic.model_failure_events("go", error_type="HTTPStatusError", message="Client error '400 Bad Request' for url 'https://api.example.com/v1/chat'")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=8,
        events=ev_400_httpx,
        runs=[synthetic.run_record(ev_400_httpx, status="error")],
        state=empty_state,
    )

    # Dead path check: marker on llm.ai.response and runs[-1]["error"] are NOT real Gateway shapes
    # and must not trigger blocking on their own (when state is collected without a fallback marker).
    dead_log = synthetic.EventLog()
    dead_log.start("go")
    dead_log.add(
        "llm.ai.response",
        "message",
        {
            "type": "ai",
            "content": "fallback",
            "tool_calls": [],
            "additional_kwargs": {"deerflow_error_fallback": True, "error_reason": "auth", "error_status_code": 401},
        },
        {"caller": "lead_agent", "usage": {}},
    )
    dead_log.finish(status="error")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=5,
        events=dead_log.events,
        runs=[{"run_id": synthetic.RUN_ID, "status": "error", "error": "HTTP 503"}],
        state=empty_state,
    )

    grades = grade_output(out)
    by_key = {(g.arm, g.rep): g for g in grades}

    for rep in (1, 2, 3, 4, 5, 6):
        g = by_key[("control", rep)]
        assert g.triage == "blocked", f"control rep {rep}: {g}"
        assert g.passed is None
        assert "provider_error" in g.flags
    assert "auth_error" in by_key[("control", 2)].flags
    assert "quota_exceeded" in by_key[("control", 3)].flags

    for rep in (1, 2, 3, 6, 7, 8):
        g = by_key[("treatment", rep)]
        assert g.triage == "behavior", f"treatment rep {rep}: {g}"
        assert g.passed is False
        assert "provider_error" not in g.flags
        assert "state_missing" not in g.flags

    assert by_key[("treatment", 4)].triage == "budget"
    assert by_key[("treatment", 4)].passed is False
    assert "recursion_capped" in by_key[("treatment", 4)].flags

    for rep, _err_type, _msg, expected_triage, expected_flag in fallback_cases:
        g = by_key[("control", rep)]
        assert g.triage == expected_triage, f"fallback rep {rep}: {g}"
        assert g.passed is None
        assert "provider_error" in g.flags
        assert expected_flag in g.flags

    for rep, _ev in unattributable_cases:
        g = by_key[("control", rep)]
        assert g.triage == "blocked", f"unattributable rep {rep}: {g}"
        assert g.passed is None
        assert "incomplete_evidence" in g.flags
        assert "state_missing" in g.flags
        assert "provider_error" not in g.flags
        assert "state" in g.triage_reason.lower()

    # Dead paths must not block.
    assert by_key[("treatment", 5)].triage == "behavior"
    assert by_key[("treatment", 5)].passed is False


def test_real_run_quirks_unstamped_tool_results_none_name_missing_terminal_and_produced_not_presented(tmp_path: Path):
    out = tmp_path / "out"
    valid_summary = '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}'

    # 1. Clean real-run shape: unstamped write_file & present_files, name=None on present_files,
    #    no input_token_details in usage, WITH run.terminal -> behavior, passed=True.
    log1 = synthetic.EventLog()
    log1.start("summarize")
    (c1,) = log1.ai(tool_calls=[{"name": "write_file", "args": {"path": "/mnt/user-data/outputs/summary.json"}}], input_tokens=7000, output_tokens=50, cache_read=0)
    log1.tool_result(c1, "write_file", "OK", stamped=False)
    (c2,) = log1.ai(tool_calls=[{"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/summary.json"]}}], input_tokens=7100, output_tokens=30, cache_read=0)
    log1.tool_result(c2, None, "Successfully presented files", stamped=False)
    log1.ai("Done.", input_tokens=7200, output_tokens=20, cache_read=0)
    log1.finish(delivered=["outputs/summary.json"])
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        events=log1.events,
        files={"outputs/summary.json": valid_summary},
    )

    # 2. Completed trial missing run.terminal -> blocked with incomplete_evidence.
    events_no_terminal = [e for e in log1.events if e["event_type"] != "run.terminal"]
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=2,
        events=events_no_terminal,
        files={"outputs/summary.json": valid_summary},
    )

    # 3. Written file (produced) that was never presented (delivered=[]), plus an unstamped tool error.
    log2 = synthetic.EventLog()
    log2.start("summarize")
    (e1,) = log2.ai(tool_calls=[{"name": "write_file", "args": {"path": "/mnt/user-data/outputs/summary.json"}}], cache_read=0)
    log2.tool_result(e1, "write_file", "OK", stamped=False)
    (e2,) = log2.ai(tool_calls=[{"name": "read_file", "args": {"path": "/mnt/user-data/uploads/nope.csv"}}], cache_read=0)
    log2.add(
        "llm.tool.result",
        "message",
        {
            "type": "tool",
            "name": None,
            "content": "Error: missing",
            "tool_call_id": e2,
            "status": "error",
            "additional_kwargs": {},
        },
    )
    log2.ai("Done without presenting.", cache_read=0)
    log2.finish(delivered=[], produced=["outputs/summary.json"])
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=1,
        events=log2.events,
        files={"outputs/summary.json": valid_summary},
    )

    grades = grade_output(out)
    by_key = {(g.arm, g.rep): g for g in grades}

    ctrl1 = by_key[("control", 1)]
    assert ctrl1.triage == "behavior"
    assert ctrl1.passed is True
    assert ctrl1.metrics.llm_calls == 3
    assert ctrl1.metrics.tool_calls == 2
    assert ctrl1.metrics.tool_errors == 0
    assert ctrl1.metrics.cache_read_tokens == 0
    assert ctrl1.metrics.total_tokens == 21400

    ctrl2 = by_key[("control", 2)]
    assert ctrl2.triage == "blocked"
    assert ctrl2.passed is None
    assert "incomplete_evidence" in ctrl2.flags

    trt = by_key[("treatment", 1)]
    assert trt.triage == "behavior"
    assert trt.passed is False
    assert trt.metrics.tool_errors == 1
    assert trt.metrics.tool_error_types == {"unknown": 1}
    assert "no_delivery" in trt.flags
    deliv = next(c for c in trt.checks if c.id == "delivered")
    assert deliv.passed is False
    assert deliv.fields["delivered_paths"] == []
    assert deliv.fields["produced_paths"] == ["outputs/summary.json"]
    # File itself was valid, so parses and totals still pass.
    assert next(c for c in trt.checks if c.id == "parses").passed is True
    assert next(c for c in trt.checks if c.id == "totals").passed is True


def test_triage_does_not_block_on_bare_numbers_loose_words_tool_text_or_non_provider_error_type(tmp_path: Path):
    out = tmp_path / "out"
    # Present state without a fallback marker exercises the event-only classifier path
    # (a real failed run always carries state.json; missing state.json is incomplete_evidence).
    no_marker_state: dict[str, Any] = {"values": {"messages": []}}

    # 1. Reproduction from Review 1: bare 500 inside a ValueError must be behavior (not blocked).
    val_err_log = synthetic.EventLog()
    val_err_log.start("summarize")
    val_err_log.ai("oops")
    val_err_log.finish(status="error", error="ValueError: expected 500 rows but found 12")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        events=val_err_log.events,
        runs=[synthetic.run_record(val_err_log.events, status="error")],
        state=no_marker_state,
    )

    # 2. Loose words without provider exception or HTTP status context -> behavior.
    loose_log = synthetic.EventLog()
    loose_log.start("summarize")
    loose_log.ai("oops")
    loose_log.finish(status="error", error="RuntimeError: unauthorized server error in user script")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=2,
        events=loose_log.events,
        runs=[synthetic.run_record(loose_log.events, status="error")],
        state=no_marker_state,
    )

    # 3. Tool result text containing 503 (or HTTP 503) must never block the trial.
    tool_503_log = synthetic.EventLog()
    tool_503_log.start("summarize")
    (c1,) = tool_503_log.ai(tool_calls=[{"name": "read_file", "args": {"path": "/mnt/user-data/uploads/sales.csv"}}])
    tool_503_log.tool_result(c1, "read_file", "Error: upstream returned HTTP 503 Service Unavailable", error_type="transient")
    tool_503_log.ai("Could not read file.")
    tool_503_log.finish(status="error", error="RuntimeError: agent stopped after tool failure")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=3,
        events=tool_503_log.events,
        runs=[synthetic.run_record(tool_503_log.events, status="error")],
        state=no_marker_state,
    )

    # 4. Explicit non-provider metadata.error_type decides alone even if message starts with a provider class.
    script_err_events = synthetic.model_failure_events(
        "summarize",
        error_type="ScriptError",
        message="RateLimitError: Error code: 429 - rate limit exceeded",
    )
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=4,
        events=script_err_events,
        runs=[synthetic.run_record(script_err_events, status="error")],
        state=no_marker_state,
    )

    # 5. Explicit provider metadata.error_type on real model_failure_events -> blocked.
    rl_events = synthetic.model_failure_events(
        "summarize",
        error_type="RateLimitError",
        message="Error code: 429 - rate limit exceeded",
    )
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=1,
        events=rl_events,
        runs=[synthetic.run_record(rl_events, status="error")],
    )

    # 6. Explicit HTTP context next to status code when no metadata.error_type is present -> blocked.
    http_log = synthetic.EventLog()
    http_log.start("summarize")
    http_log.finish(status="error", error="Upstream call failed with HTTP 503")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=2,
        events=http_log.events,
        runs=[synthetic.run_record(http_log.events, status="error")],
    )

    grades = grade_output(out)
    by_key = {(g.arm, g.rep): g for g in grades}

    for rep in (1, 2, 3, 4):
        assert by_key[("control", rep)].triage == "behavior"
        assert by_key[("control", rep)].passed is False
        assert "provider_error" not in by_key[("control", rep)].flags

    assert by_key[("treatment", 1)].triage == "blocked"
    assert by_key[("treatment", 1)].passed is None
    assert "rate_limited" in by_key[("treatment", 1)].flags

    assert by_key[("treatment", 2)].triage == "blocked"
    assert by_key[("treatment", 2)].passed is None
    assert "server_error" in by_key[("treatment", 2)].flags


def test_safety_capped_is_triaged_as_behavior_with_flag_and_counts_in_pass_rate(tmp_path: Path):
    out = tmp_path / "out"
    log = synthetic.EventLog()
    log.start("summarize")
    log.ai("Refused.")
    log.finish(delivered=[])
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        events=log.events,
        runs=[synthetic.run_record(log.events, status="success", stop_reason="safety_capped")],
    )
    ev_pass = synthetic.delivery_events("summarize", ["outputs/summary.json"])
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=1,
        events=ev_pass,
        files={"outputs/summary.json": '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}'},
    )

    grades = grade_output(out)
    ctrl_grade = next(g for g in grades if g.arm == "control")
    assert ctrl_grade.triage == "behavior"
    assert ctrl_grade.passed is False
    assert "safety_capped" in ctrl_grade.flags

    report = build_report(out)
    assert report["arms"]["control"]["included_pairs"] == 1
    assert report["arms"]["control"]["triage"]["behavior"] == 1
    assert report["arms"]["control"]["pass_rate"] == 0.0
    assert report["arms"]["treatment"]["pass_rate"] == 1.0


def test_grade_marks_task_eval_error_when_task_changed_since_run(tmp_path: Path):
    tasks_dir = tmp_path / "tasks"
    src = next(task for task in load_tasks() if task.id == "deliver-csv-summary").root
    assert src is not None
    shutil.copytree(src, tasks_dir / "deliver-csv-summary")
    planned = load_task(tasks_dir / "deliver-csv-summary")
    original_digests = {"input": task_input_digest(planned), "grader": task_grader_digest(planned)}

    out = tmp_path / "out"
    write_json(
        out / EXPERIMENT_FILE,
        {
            "schema_version": 1,
            "name": "digest-check",
            "declared_lever": "tool_search.enabled",
            "spec": {},
            "spec_sha256": "0" * 64,
            "tasks": {"deliver-csv-summary": original_digests},
            "trials": 1,
            "model": {"name": "synthetic-model"},
            "started_at": synthetic.CLOCK,
        },
    )
    ev = synthetic.delivery_events("summarize", ["outputs/summary.json"])
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        events=ev,
        files={"outputs/summary.json": '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}'},
    )

    # Before mutation: grades normally and records grader_digest.
    grades_before = grade_output(out, tasks_dir=tasks_dir)
    assert grades_before[0].triage == "behavior"
    assert grades_before[0].passed is True
    assert grades_before[0].grader_digest == original_digests["grader"]
    assert "grader_changed" not in grades_before[0].flags

    # Change probe.py only (grader digest changes, input digest unchanged):
    # trial is still graded with the new grader_digest, flagged grader_changed, and reported in caveats.
    probe_path = tasks_dir / "deliver-csv-summary" / "probe.py"
    probe_path.write_text(probe_path.read_text(encoding="utf-8") + "\n# minor grader tweak\n", encoding="utf-8", newline="\n")
    new_grader_digest = task_grader_digest(load_task(tasks_dir / "deliver-csv-summary"))
    assert new_grader_digest != original_digests["grader"]
    grades_regraded = grade_output(out, tasks_dir=tasks_dir)
    assert grades_regraded[0].triage == "behavior"
    assert grades_regraded[0].passed is True
    assert grades_regraded[0].grader_digest == new_grader_digest
    assert "grader_changed" in grades_regraded[0].flags
    regraded_report = build_report(out)
    assert any("deliver-csv-summary" in c and "grader" in c.lower() for c in regraded_report["caveats"])

    # Change a seed file: the agent was given something else than the task now
    # holds, so the input digest no longer matches experiment.json -> eval_error.
    seed = tasks_dir / "deliver-csv-summary" / "seed" / "uploads" / "sales.csv"
    seed.write_text(seed.read_text(encoding="utf-8") + "SYN-9999,north,1,completed\n", encoding="utf-8", newline="\n")
    grades_after = grade_output(out, tasks_dir=tasks_dir)
    assert grades_after[0].triage == "eval_error"
    assert grades_after[0].triage_reason == "task changed since the run"
    assert grades_after[0].passed is None
    assert "task_changed" in grades_after[0].flags

    # Without experiment.json, grades normally against current task files.
    (out / EXPERIMENT_FILE).unlink()
    grades_no_exp = grade_output(out, tasks_dir=tasks_dir)
    assert grades_no_exp[0].triage == "behavior"
    assert grades_no_exp[0].passed is True
    assert grades_no_exp[0].grader_digest == new_grader_digest

    # Corrupt task.yaml so load_task raises -> grade_output does not crash and emits eval_error.
    (tasks_dir / "deliver-csv-summary" / "task.yaml").write_text("type: not_a_valid_type\n", encoding="utf-8", newline="\n")
    grades_corrupt = grade_output(out, tasks_dir=tasks_dir)
    assert grades_corrupt[0].triage == "eval_error"
    assert grades_corrupt[0].passed is None
    assert grades_corrupt[0].grader_digest is None
    assert grades_corrupt[0].triage_reason


def test_report_excludes_identical_assembly_pairs_and_copes_with_missing_trials_dir(tmp_path: Path):
    out = tmp_path / "with_trials"
    valid_summary = '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}'
    ev_pass = synthetic.delivery_events("summarize", ["outputs/summary.json"])
    ev_fail = synthetic.delivery_events("summarize", [])

    # Rep 1: identical non-null fingerprints -> excluded with reason identical_assembly.
    for arm in ("control", "treatment"):
        synthetic.write_trial(
            out,
            task_id="deliver-csv-summary",
            arm=arm,
            rep=1,
            events=ev_pass,
            files={"outputs/summary.json": valid_summary},
            fingerprint="same-agent-fingerprint",
        )

    # Rep 2: distinct default fingerprints -> included pair (treatment-only win).
    synthetic.write_trial(out, task_id="deliver-csv-summary", arm="control", rep=2, events=ev_fail)
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=2,
        events=ev_pass,
        files={"outputs/summary.json": valid_summary},
    )

    # Rep 3: null fingerprints on both sides -> NOT a match, included pair (both pass).
    for arm in ("control", "treatment"):
        synthetic.write_trial(
            out,
            task_id="deliver-csv-summary",
            arm=arm,
            rep=3,
            events=ev_pass,
            files={"outputs/summary.json": valid_summary},
            fingerprint=None,
        )

    grade_output(out)
    report = build_report(out)
    paired = report["paired"]
    assert paired["pairs"] == 2
    assert paired["control_passes"] == 1
    assert paired["treatment_passes"] == 2
    assert paired["pass_rate_delta_pp"] == pytest.approx(50.0)
    assert paired["excluded_pairs"] == [
        {
            "task_id": "deliver-csv-summary",
            "rep": 1,
            "control_triage": "behavior",
            "treatment_triage": "behavior",
            "reason": "identical_assembly",
        }
    ]
    assert paired["identical_assembly_pairs"] == [
        {
            "task_id": "deliver-csv-summary",
            "rep": 1,
            "assembly_fingerprint": "same-agent-fingerprint",
        }
    ]
    assert any("1 pair(s)" in caveat and "identical_assembly" in caveat for caveat in report["caveats"])

    # Output directory with grades.jsonl only and no trials/ directory.
    grades_only = tmp_path / "grades_only"
    write_jsonl(
        grades_only / GRADES_FILE,
        [
            GradeRecord(experiment="demo", task_id="t", arm="control", rep=1, triage="behavior", passed=False),
            GradeRecord(experiment="demo", task_id="t", arm="treatment", rep=1, triage="behavior", passed=True),
        ],
    )
    no_trials_report = build_report(grades_only)
    assert no_trials_report["paired"]["pairs"] == 1
    assert no_trials_report["paired"]["excluded_pairs"] == []
    assert no_trials_report["paired"]["identical_assembly_pairs"] == []
    assert no_trials_report["paired"]["pass_rate_delta_pp"] == pytest.approx(100.0)


def test_report_plans_missing_tasks_and_pairs_from_experiment_json(tmp_path: Path):
    out = tmp_path / "partial"
    committed_tasks = {task.id: {"input": task_input_digest(task), "grader": task_grader_digest(task)} for task in load_tasks()}
    write_json(
        out / EXPERIMENT_FILE,
        {
            "schema_version": 1,
            "name": "partial-ab",
            "declared_lever": "tool_search.enabled",
            "spec": {},
            "spec_sha256": "0" * 64,
            "tasks": committed_tasks,
            "trials": 3,
            "model": {"name": "synthetic-model"},
            "started_at": synthetic.CLOCK,
        },
    )

    valid_summary = '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}'
    ev = synthetic.delivery_events("summarize", ["outputs/summary.json"])
    for rep in (1, 2, 3):
        for arm in ("control", "treatment"):
            synthetic.write_trial(
                out,
                task_id="deliver-csv-summary",
                arm=arm,
                rep=rep,
                experiment="partial-ab",
                events=ev,
                files={"outputs/summary.json": valid_summary},
            )

    grade_output(out)
    report = build_report(out)
    paired = report["paired"]
    assert paired["planned_pairs"] == 9
    assert paired["pairs_with_trials"] == 3
    assert paired["pairs"] == 3
    assert len(paired["excluded_pairs"]) == 6
    missing_excluded = [p for p in paired["excluded_pairs"] if p["control_triage"] == "missing" and p["treatment_triage"] == "missing"]
    assert len(missing_excluded) == 6
    assert set(report["tasks"].keys()) == {"deliver-csv-summary", "extract-incident-json", "join-inventory-csv"}
    for missing_task in ("extract-incident-json", "join-inventory-csv"):
        assert report["tasks"][missing_task]["pairs"] == 0
        assert report["tasks"][missing_task]["excluded_pairs"] == 3
    assert any("6" in c and "no trial" in c.lower() for c in report["caveats"])
    md = (out / REPORT_MD_FILE).read_text(encoding="utf-8")
    assert "Planned Pairs" in md and "Pairs With Trials" in md


def test_multiturn_stop_reason_scans_all_runs_for_metrics_and_triage(tmp_path: Path):
    out = tmp_path / "multiturn"
    valid_summary = '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}'

    def _two_turn_events() -> list[dict[str, Any]]:
        log1 = synthetic.EventLog(run_id="run-turn-1")
        log1.start("turn 1")
        log1.ai("step 1")
        log1.finish(status="success", delivered=[])
        log2 = synthetic.EventLog(run_id="run-turn-2")
        log2.start("turn 2")
        log2.ai("step 2")
        log2.finish(status="success", delivered=["outputs/summary.json"])
        return log1.events + log2.events

    # 1. Turn 1 hit loop_capped, turn 2 had stop_reason=None -> budget + stop_reason=loop_capped.
    ev1 = _two_turn_events()
    r1a = synthetic.run_record([e for e in ev1 if e["run_id"] == "run-turn-1"], status="success", stop_reason="loop_capped")
    r1b = synthetic.run_record([e for e in ev1 if e["run_id"] == "run-turn-2"], status="success", stop_reason=None)
    synthetic.write_trial(out, task_id="deliver-csv-summary", arm="control", rep=1, events=ev1, runs=[r1a, r1b], files={"outputs/summary.json": valid_summary})

    # 2. Turn 1 hit infra stop_reason, turn 2 hit limit stop_reason -> infra wins -> blocked.
    ev2 = _two_turn_events()
    r2a = synthetic.run_record([e for e in ev2 if e["run_id"] == "run-turn-1"], status="error", stop_reason="model_stream_interrupted")
    r2b = synthetic.run_record([e for e in ev2 if e["run_id"] == "run-turn-2"], status="success", stop_reason="loop_capped")
    synthetic.write_trial(out, task_id="deliver-csv-summary", arm="control", rep=2, events=ev2, runs=[r2a, r2b], files={"outputs/summary.json": valid_summary})

    # 3. Turn 1 hit safety_capped, turn 2 had stop_reason=None -> behavior with safety_capped flag.
    ev3 = _two_turn_events()
    r3a = synthetic.run_record([e for e in ev3 if e["run_id"] == "run-turn-1"], status="success", stop_reason="safety_capped")
    r3b = synthetic.run_record([e for e in ev3 if e["run_id"] == "run-turn-2"], status="success", stop_reason=None)
    synthetic.write_trial(out, task_id="deliver-csv-summary", arm="control", rep=3, events=ev3, runs=[r3a, r3b], files={"outputs/summary.json": valid_summary})

    # 4. Turn 1 had status=timeout, turn 2 had status=success -> budget with timeout flag.
    ev4 = _two_turn_events()
    r4a = synthetic.run_record([e for e in ev4 if e["run_id"] == "run-turn-1"], status="timeout", stop_reason=None)
    r4b = synthetic.run_record([e for e in ev4 if e["run_id"] == "run-turn-2"], status="success", stop_reason=None)
    synthetic.write_trial(out, task_id="deliver-csv-summary", arm="control", rep=4, events=ev4, runs=[r4a, r4b], files={"outputs/summary.json": valid_summary})

    grades = {g.rep: g for g in grade_output(out)}
    assert grades[1].metrics.stop_reason == "loop_capped"
    assert grades[1].triage == "budget"
    assert "loop_capped" in grades[1].flags

    assert grades[2].metrics.stop_reason == "model_stream_interrupted"
    assert grades[2].triage == "blocked"
    assert grades[2].passed is None
    assert "model_stream_interrupted" in grades[2].flags

    assert grades[3].metrics.stop_reason == "safety_capped"
    assert grades[3].triage == "behavior"
    assert "safety_capped" in grades[3].flags

    assert grades[4].triage == "budget"
    assert "timeout" in grades[4].flags


def test_cli_validate_tasks_succeeds_for_committed_tasks():
    assert cli.main(["validate-tasks"]) == 0
