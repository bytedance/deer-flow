"""Offline tests for grading, triage, metrics, task validation, reporting, and declared evidence."""

from __future__ import annotations

import hashlib
import json
import os
import py_compile
import re
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from deerflow_extension_api import Placement as _ExtensionPlacement
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from support import agent_tasks_observer as observer_fixture
from support.symlinks import symlink_or_skip

from deerflow.runtime.journal import RunJournal
from deerflow.subagents.token_collector import SubagentTokenCollector
from scripts.benchmark.agent_tasks import cli
from scripts.benchmark.agent_tasks.core import evidence, grade_experiment, synthetic
from scripts.benchmark.agent_tasks.core import grade as grade_module
from scripts.benchmark.agent_tasks.core.bundle import (
    ENVIRONMENT_FILE,
    EVENTS_FILE,
    EXPERIMENT_FILE,
    GRADES_FILE,
    REPORT_JSON_FILE,
    REPORT_MD_FILE,
    RUNS_FILE,
    SEAL_FILE,
    STATE_FILE,
    TRIAL_FILE,
    USER_DATA_MANIFEST_FILE,
    GradeRecord,
    TrialBundle,
    TrialError,
    read_experiment,
    read_grades,
    read_json,
    seal_digest,
    seal_trial,
    staged_tasks_dir,
    trial_dir,
    verify_seal,
    write_json,
    write_jsonl,
)
from scripts.benchmark.agent_tasks.core.checks import _fixture_evidence, _FixtureReader, run_check, validate_check_spec, validate_task
from scripts.benchmark.agent_tasks.core.evidence import manifest as evidence_manifest
from scripts.benchmark.agent_tasks.core.evidence.contract import ObserverPlacement
from scripts.benchmark.agent_tasks.core.grade import grade_output, grade_trial
from scripts.benchmark.agent_tasks.core.metrics import extract_metrics, extract_metrics_from_data
from scripts.benchmark.agent_tasks.core.report import build_report
from scripts.benchmark.agent_tasks.core.spec import TASKS_DIR, Budget, CheckSpec, TaskSpec, load_task, load_tasks, task_grader_digest, task_input_digest
from scripts.benchmark.agent_tasks.runtime import collector as collector_module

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


SALES = "deliver-csv-summary"
_DELIVERY_TASKS = [SALES, "extract-incident-json", "join-inventory-csv"]
_FIXTURES = Path(__file__).parent / "fixtures/agent_tasks"


@pytest.fixture
def delivery_tasks(tmp_path: Path) -> Path:
    """Synthetic graders used only by multi-task and strict file parsing tests."""
    root = tmp_path / "graders"
    shutil.copytree(load_tasks([SALES])[0].root, root / SALES)
    for task_id, filename, kind, check_id, fn in (
        ("extract-incident-json", "incident.json", "json_file", "fields", "check_incident"),
        ("join-inventory-csv", "inventory_value.csv", "file_exists", "rows", "check_inventory"),
    ):
        shutil.copytree(_FIXTURES / task_id, root / task_id)
        path = "outputs/" + filename
        correct = (root / task_id / "reference" / path).read_text(encoding="utf-8")
        _make_task_dir(
            root,
            task_id,
            checks=[
                {"id": "delivered", "kind": "delivered", "path": path},
                {"id": "file", "kind": kind, "path": path},
                {"id": check_id, "kind": "python", "fn": "probe:" + fn},
            ],
            negatives={
                "missing": ({"fails": ["delivered", "file", check_id]}, {}),
                "not-delivered": ({"fails": ["delivered"], "delivered": []}, {path: correct}),
                "wrong": ({"fails": [check_id]}, {path: correct.replace("18", "19").replace("Widget Alpha", "Widget")}),
            },
        )
    return root


def test_every_committed_task_validates_and_each_negative_tree_fails_exact_checks(delivery_tasks: Path):
    tasks = load_tasks()
    task_ids = [task.id for task in tasks]
    assert task_ids == ["compaction-none", "compaction-single", SALES, "system-stable-first-durable", "system-stable-tool-result"]
    tasks.extend(load_tasks(_DELIVERY_TASKS[1:], tasks_dir=delivery_tasks))

    for task in tasks:
        assert validate_task(task) == [], f"task {task.id} had validation problems"
        # Distinguish missing, undelivered and incorrect files.
        cases = sorted(p for p in task.negative_dir.iterdir() if p.is_dir())
        assert len(cases) >= (3 if task.id in _DELIVERY_TASKS else 1)
        for case_dir in cases:
            expect = read_json(case_dir / "expect.json")
            delivered = expect.get("delivered")
            if delivered is None:
                outputs = case_dir / "outputs"
                delivered = sorted(p.relative_to(case_dir).as_posix() for p in outputs.rglob("*") if p.is_file()) if outputs.is_dir() else []
            # A tree whose checks read the run journal supplies it; any other tree is a clean delivery.
            journal = _fixture_evidence(case_dir).get("run_events.v1")
            events = journal or synthetic.delivery_events(task.turns[0], delivered)
            runs = [synthetic.run_record(events)]
            results = []
            for check in task.checks:
                reader = _FixtureReader(case_dir, task.id, check) if check.requires else None
                results.append(run_check(check, task=task, user_data=case_dir, events=events, runs=runs, evidence=reader, state=reader.state if reader else None))
            assert all(result.error is None for result in results)
            actual_failed = {result.id for result in results if not result.passed}
            assert actual_failed == set(expect["fails"]), f"{task.id}/negative/{case_dir.name}"


def _assert_evidence_negatives_fail_exactly(task: TaskSpec) -> None:
    """Re-run an evidence task's probe on its trees without the validator's fixture reader.

    The records are parsed with the live schema and served through a plain
    view, so a reader bug cannot make the validator and this check agree.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(f"_probe_{task.id.replace('-', '_')}", task.probe_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def failed(tree: Path) -> set[str]:
        data = _fixture_evidence(tree)
        records = tuple(evidence.ObservationRecord.model_validate(row) for row in data["model_requests.v1"])
        view = evidence.EvidenceView(evidence="model_requests.v1", status="available", complete=True, records=records)
        out = set()
        for check in task.checks:
            ctx = SimpleNamespace(hidden=task.hidden_dir, params=dict(check.params.get("params") or {}), state=data["conversation_state.v1"], evidence=SimpleNamespace(get=lambda name, view=view: view))
            if not getattr(module, check.params["fn"].split(":", 1)[1])(ctx)["passed"]:
                out.add(check.id)
        return out

    assert failed(task.reference_dir) == set(), task.id
    cases = sorted(p for p in task.negative_dir.iterdir() if p.is_dir())
    assert cases
    for case_dir in cases:
        assert failed(case_dir) == set(read_json(case_dir / "expect.json")["fails"]), f"{task.id}/negative/{case_dir.name}"


@pytest.mark.parametrize("task_id", ["system-stable-tool-result", "system-stable-first-durable"])
def test_stability_task_trees_fail_exactly_without_the_fixture_reader(task_id: str):
    task = load_tasks([task_id])[0]
    assert validate_task(task) == []
    _assert_evidence_negatives_fail_exactly(task)


def test_offline_observer_markers_match_the_harness_text_they_count():
    """Each fixed marker occurs in the harness text it stands for, and only there.

    A marker that drifts from its text counts zero everywhere; the stability
    checks then read a missing contract, not a stable prompt.
    """
    from support.agent_tasks_offline import MARKERS

    from deerflow.agents.middlewares import durable_context_middleware as durable
    from deerflow.agents.middlewares import tool_error_handling_middleware as tool_errors
    from deerflow.tools.artifact_registry import render_artifact_registry

    authority = durable._AUTHORITY_CONTRACT
    assert authority.count(MARKERS["durable_authority_contract"]) == 1
    assert MARKERS["durable_context_data"] not in authority, "the contract names the tag; only a data block closes it"
    assert durable._DATA_BLOCK_CLOSE == MARKERS["durable_context_data"]
    assert tool_errors._TOOL_RESULT_CONTRACT.count(MARKERS["tool_result_contract"]) == 1
    assert MARKERS["tool_result_envelope"] not in tool_errors._TOOL_RESULT_CONTRACT
    entry = {"handle": "art_00000001", "artifact_type": "file", "display_name": "note.txt", "tool_name": "ls", "real_ref": "/mnt/user-data/uploads/note.txt"}
    assert render_artifact_registry([entry]).count(MARKERS["artifact_handles"]) == 1
    assert MARKERS["artifact_handles"] not in authority + tool_errors._TOOL_RESULT_CONTRACT


def test_system_prompt_stability_reverse_patch_touches_only_the_two_pr_9171_files():
    from scripts.benchmark.agent_tasks.core.spec import load_experiment, resolve_experiment

    path = resolve_experiment("system-prompt-stability")
    spec = load_experiment(path)
    assert spec.intervention.treatment.patch is None
    patch = (path.parent / spec.intervention.control.patch).read_text(encoding="utf-8")
    touched = sorted(set(re.findall(r"^diff --git a/(\S+) b/\1$", patch, flags=re.M)))
    middlewares = "backend/packages/harness/deerflow/agents/middlewares/"
    assert touched == [middlewares + "durable_context_middleware.py", middlewares + "tool_error_handling_middleware.py"]
    # The reverse restores the pre-fix conditions: no contract on tool-only requests.
    assert "-        if request.tools or projected_anchor is not None" in patch
    assert "+        if all(projected is original for projected, original in zip(messages, request.messages, strict=True)):" in patch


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

    grades_pass = grade_experiment(pass_out, tasks_dir=tmp_path / "tasks")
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


def test_probes_are_tolerant_of_formatting_and_grade_final_state_not_path(tmp_path: Path, delivery_tasks: Path):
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

    # Also check CSV probe tolerates CRLF, trailing newline, and .0 floats with the exact header required by task.yaml.
    events_csv = synthetic.delivery_events("join", ["outputs/inventory_value.csv"])
    synthetic.write_trial(
        out,
        task_id="join-inventory-csv",
        arm="control",
        rep=1,
        events=events_csv,
        files={"outputs/inventory_value.csv": ("sku,name,total_qty,stock_value\r\nSYN-101,Widget Alpha,10.0,100.0\r\nSYN-102,Widget Beta,3,75.0\r\nSYN-104,Module Delta,10,150\r\nSYN-105,Sensor Epsilon,4,120.0\r\n")},
    )

    grades = grade_output(out, tasks_dir=delivery_tasks)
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
    strict_grades = {(g.task_id, g.rep): g for g in grade_output(strict_out, tasks_dir=delivery_tasks)}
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
    assert metrics.usage_complete is False

    # Child calls add to the parent run's count. Only lead input belongs in
    # the cache denominator, whereas budget.max_tokens covers all callers.
    sub_out = tmp_path / "subagent_exp"
    valid_summary = '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}'
    for arm, sub_in, sub_out_tok, mw_in in (("control", 0, 0, 0), ("treatment", 7500, 500, 1000)):
        sub_log = synthetic.EventLog()
        sub_log.start("summarize")
        sub_log.ai("Done.", input_tokens=1000, output_tokens=200, cache_read=500, latency_ms=200)
        sub_log.finish(delivered=["outputs/summary.json"])

        journal = RunJournal(synthetic.RUN_ID, synthetic.THREAD_ID, None)
        lead_msg = AIMessage(
            content="Done.",
            usage_metadata={"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200, "input_token_details": {"cache_read": 500}},
        )
        journal.on_llm_end(LLMResult(generations=[[ChatGeneration(message=lead_msg)]]), run_id=uuid4(), tags=["lead_agent"])
        if sub_in or sub_out_tok:
            collector = SubagentTokenCollector("subagent:researcher")
            sub_msg = AIMessage(
                content="subagent result",
                usage_metadata={"input_tokens": sub_in, "output_tokens": sub_out_tok, "total_tokens": sub_in + sub_out_tok},
            )
            collector.on_llm_end(LLMResult(generations=[[ChatGeneration(message=sub_msg)]]), run_id=uuid4())
            journal.record_external_llm_usage_records(collector.snapshot_records())
        if mw_in:
            # Middleware external usage record (count_call omitted, matching journal.py:1556).
            journal.record_external_llm_usage_records(
                [
                    {
                        "source_run_id": f"mw-{arm}-1",
                        "caller": "middleware:summarization",
                        "input_tokens": mw_in,
                        "output_tokens": 0,
                        "total_tokens": mw_in,
                    }
                ]
            )
        completion = journal.get_completion_data()
        run_rec = synthetic.run_record(sub_log.events, status="success")
        for key in ("total_input_tokens", "total_output_tokens", "total_tokens", "llm_call_count", "lead_agent_tokens", "subagent_tokens", "middleware_tokens"):
            run_rec[key] = completion[key]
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
    # A child call adds to the parent count. The middleware record did not ask to count a call.
    assert sub_grades["control"].metrics.llm_calls == 1
    assert trt.metrics.llm_calls == 2
    assert trt.metrics.lead_turns == 1
    assert trt.metrics.input_tokens == 9500
    assert trt.metrics.output_tokens == 700
    assert trt.metrics.total_tokens == 10200
    assert trt.metrics.lead_input_tokens == 1000
    assert trt.metrics.cache_read_tokens == 500
    assert trt.metrics.lead_agent_tokens == 1200
    assert trt.metrics.subagent_tokens == 8000
    assert trt.metrics.middleware_tokens == 1000
    assert trt.metrics.usage_complete is True
    # Total includes subagent + middleware tokens, exceeding max_tokens=5000.
    assert trt.triage == "budget"
    assert "token_budget_exceeded" in trt.flags

    sub_report = build_report(sub_out)
    trt_cost = sub_report["arms"]["treatment"]["cost"]
    assert trt_cost["mean_total_tokens"] == pytest.approx(10200.0)
    assert trt_cost["mean_subagent_tokens"] == pytest.approx(8000.0)
    # Cache hit ratio divides cache_read_tokens (500) by lead_input_tokens (1000), NOT input_tokens (9500).
    assert trt_cost["cache_hit_ratio"] == pytest.approx(0.5)
    md = (sub_out / REPORT_MD_FILE).read_text(encoding="utf-8")
    assert "subagent" in md.lower() and "middleware" in md.lower()


@pytest.mark.parametrize(
    "planned,expected_sha256",
    [
        (True, "1b4f884c0ad49698b2dacd31b2327ca2d3ef4612ad730adba28a1c6f105d566c"),
        (False, "79cb5351595dac22e0d43053beb2a5558a25619b583545e82f9b7913b2265877"),
    ],
    ids=["planned", "without-plan"],
)
def test_grade_file_matches_golden_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, planned: bool, expected_sha256: str):
    import hashlib

    # The plan ID enters both the grades and the seals. Synthetic evidence already has a fixed clock.
    monkeypatch.setattr(synthetic, "new_execution_id", lambda: "1" * 32)
    tasks = tmp_path / "tasks"
    task = _make_task_dir(tasks, "sample", checks=[{"kind": "delivered", "id": "delivered", "path": "outputs/a.json"}])
    out = tmp_path / "run"
    args = ["grade", str(out)]
    if planned:
        synthetic.write_plan(out, [task], trials=3)
        broken = synthetic.write_trial(out, task_id=task.id, arm="treatment", rep=3)
        (broken / EVENTS_FILE).write_bytes(b"changed")
    else:
        args.extend(["--tasks", str(tasks)])
    events = synthetic.delivery_events("go", [])
    synthetic.write_trial(out, task_id=task.id, events=synthetic.delivery_events("go", ["outputs/a.json"]), files={"outputs/a.json": "{}"})
    synthetic.write_trial(out, task_id=task.id, rep=2, events=events)
    synthetic.write_trial(out, task_id=task.id, arm="treatment", events=events, runs=[synthetic.run_record(events, stop_reason="turn_capped")])
    synthetic.write_trial(out, task_id=task.id, arm="treatment", rep=2, status="harness_error")

    assert cli.main(args) == 0
    grades = read_grades(out)
    assert [g.triage for g in grades] == ["behavior", "behavior", "budget", "blocked"] + (["eval_error"] if planned else [])
    assert grades[0].passed and grades[1].passed is False
    assert grades[3].metrics.cache_read_tokens is None
    if planned:
        assert "seal_broken" in grades[-1].flags
    assert hashlib.sha256((out / GRADES_FILE).read_bytes()).hexdigest() == expected_sha256


def test_grade_summary_counts_verdicts_and_preserves_the_grade_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    import shlex

    out = tmp_path / "partial run"
    (task,) = load_tasks([SALES])
    synthetic.write_plan(out, [task], trials=3)
    synthetic.write_trial(out, task_id=SALES, events=synthetic.delivery_events("go", ["outputs/summary.json"]), user_data=task.reference_dir)
    events = synthetic.delivery_events("go", [])
    failed = synthetic.write_trial(out, task_id=SALES, rep=2, events=events, runs=[synthetic.run_record(events, stop_reason="turn_capped")])
    synthetic.write_trial(out, task_id=SALES, arm="treatment", status="harness_error")
    synthetic.write_trial(out, task_id=SALES, arm="treatment", rep=2, seal=False)
    grades = grade_experiment(out)
    original = (out / GRADES_FILE).read_bytes()
    assert [g.triage for g in grades] == ["behavior", "budget", "blocked", "eval_error"]
    assert grade_output(out) == grades

    assert cli.main(["grade", str(out), "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    data = json.loads(captured.out)
    assert set(data) == {
        "experiment",
        "out",
        "grades_file",
        "has_plan",
        "planned",
        "found",
        "missing",
        "unplanned",
        "passed",
        "failed",
        "unscored",
        "arms",
        "checks_passed",
        "checks_run",
        "verified",
        "unverified",
        "grader_source",
        "tasks_dir",
        "grader_changed",
        "task_changed",
        "task_changed_during_grading",
        "issues",
        "stray_directories",
    }
    assert (data["experiment"], data["out"], data["grades_file"]) == ("synthetic", str(out), str(out / GRADES_FILE))
    assert (data["has_plan"], data["planned"], data["found"]) == (True, 6, 4)
    assert (data["missing"], data["unplanned"]) == (2, 0)
    assert (data["passed"], data["failed"], data["unscored"]) == (1, 1, 2)
    assert data["arms"] == {
        "control": {"passed": 1, "failed": 1, "blocked": 0, "eval_error": 0},
        "treatment": {"passed": 0, "failed": 0, "blocked": 1, "eval_error": 1},
    }
    assert (data["checks_passed"], data["checks_run"]) == (3, 6)
    assert (data["verified"], data["unverified"]) == (3, {"seal_broken": 1})
    assert data["grader_source"] == "staged"
    assert len(data["issues"]) == 3
    assert data["issues"][0] == {
        "task_id": SALES,
        "arm": "control",
        "rep": 2,
        "triage": "budget",
        "failed_checks": ["delivered", "parses", "totals"],
        "flags": grades[1].flags,
        "directory": str(failed),
    }
    assert cli.main(["grade", str(out)]) == 0
    captured = capsys.readouterr()
    assert "Grade complete" in captured.out and "1 passed" in captured.out and "1 failed" in captured.out and "2 unscored" in captured.out
    assert "Planned  6  |  Found  4  |  Missing  2" in captured.out and "Not in plan" not in captured.out
    assert "turn_capped" in captured.out and "delivered" in captured.out and str(failed) in captured.out
    assert shlex.split(captured.out.splitlines()[-1])[-2:] == ["report", str(out)]
    assert (out / GRADES_FILE).read_bytes() == original


def test_grade_summary_distinguishes_execution_from_a_shared_failed_check_and_pair_coverage(tmp_path: Path):
    import shlex

    from scripts.benchmark.agent_tasks.cli.presentation import report, run_summary
    from scripts.benchmark.agent_tasks.cli.presentation.grade import render_grade
    from scripts.benchmark.agent_tasks.cli.presentation.locations import Locations
    from scripts.benchmark.agent_tasks.core.summary import summarize_run

    where = Locations(root=tmp_path / "author's archive", design_id="a" * 32, grade_id="b" * 32, report_id="c" * 32)
    checks = [{"id": event.replace(".", "-"), "kind": "event", "type": event} for event in ("run.start", "llm.ai.response", "run.terminal")]
    checks.append({"id": "query-template", "kind": "delivered", "path": "outputs/query.sql"})
    task = _make_task_dir(tmp_path / "tasks", "synthetic-query", checks=checks)
    synthetic.write_plan(where.run, [task])
    records = []
    for arm in ("control", "treatment"):
        trial = synthetic.write_trial(where.run, task_id=task.id, arm=arm, events=synthetic.delivery_events("PRIVATE-REQUEST", []))
        records.append(TrialBundle(trial).record)
    run = run_summary.render_summary(summarize_run(where.run, records), 25.0, False, where=where)
    _, summary = grade_module.grade_with_summary(where.run, destination=where.grade)
    grade = render_grade(summary, False, where=where)
    result = build_report(where.run, grade_dir=where.grade, destination=where.report)
    comparison = report.render_summary(result, where.run, None, None, where=where)
    assert "2/2 trials recorded" in run and "2 matched" in run and "own plan" in run
    assert shlex.split(run.splitlines()[-1])[-4:] == ["grade", str(where.run), "--archive", str(where.root)]
    assert "0 passed  |  2 failed  |  0 unscored" in grade and "6/8 passed" in grade
    assert "Staged with the plan" in grade and "failed in both arms" in grade
    assert "synthetic-query  |  query-template" in grade and str(where.grades_file) in grade
    assert shlex.split(grade.splitlines()[-1])[-6:] == ["report", str(where.run), "--archive", str(where.root), "--grade-id", where.grade_id]
    assert "1/1 pairs included" in comparison and "1/1 included pairs with complete usage" in comparison
    assert "1 both failed" in comparison and "exploratory only" in _flat(comparison)
    assert str(where.report_json) in comparison and str(where.report_markdown) in comparison
    assert str(where.grades_file) in comparison and "Next" not in comparison
    assert "PRIVATE-REQUEST" not in run + grade + comparison


def test_grade_summary_does_not_combine_check_names_across_tasks_or_unscored_trials(tmp_path: Path):
    from scripts.benchmark.agent_tasks.cli.presentation.grade import render_grade

    tasks = [_make_task_dir(tmp_path / "tasks", name, checks=[{"id": "delivery", "kind": "delivered", "path": "outputs/a.txt"}]) for name in ("one", "two")]
    out = tmp_path / "run"
    synthetic.write_plan(out, tasks)
    for task, arm in zip(tasks, ("control", "treatment"), strict=True):
        synthetic.write_trial(out, task_id=task.id, arm=arm, events=synthetic.delivery_events("go", []))
    _, summary = grade_module.grade_with_summary(out)
    assert summary.failed == 2 and "failed in both arms" not in render_grade(summary, True)

    first, second = _sealed_docker_pair(tmp_path / "docker")
    receipt = second / ENVIRONMENT_FILE
    write_json(receipt, read_json(receipt) | {"network_id": read_json(first / ENVIRONMENT_FILE)["network_id"]})
    seal_trial(tmp_path / "docker", second)
    _, summary = grade_module.grade_with_summary(tmp_path / "docker")
    for verbose in (False, True):
        text = render_grade(summary, verbose)
        assert "2 unscored" in text and "environment_reused" in text and ENVIRONMENT_FILE in text
        assert "failed in both arms" not in text


@pytest.mark.parametrize("task_id,arm,rep", [(None, "extra", 1), (None, "control", 2), ("other", "control", 1)])
def test_grade_extra_directory_cannot_hide_a_missing_trial(tmp_path: Path, capsys: pytest.CaptureFixture[str], task_id: str | None, arm: str, rep: int):
    synthetic.write_plan(tmp_path, load_tasks([SALES]), trials=1)
    # The planned control directory still counts even though only its seal remains.
    control = synthetic.write_trial(tmp_path, task_id=SALES)
    (control / TRIAL_FILE).unlink()
    synthetic.write_trial(tmp_path, task_id=task_id or SALES, arm=arm, rep=rep)
    assert cli.main(["grade", str(tmp_path)]) == 0
    assert "Planned  2  |  Found  2  |  Missing  1  |  Not in plan  1" in capsys.readouterr().out
    assert cli.main(["grade", str(tmp_path), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert (data["planned"], data["found"], data["missing"], data["unplanned"]) == (2, 2, 1, 1)


def test_grade_progress_observes_one_listing_and_precedes_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from scripts.benchmark.agent_tasks.core import bundle

    out = _make_valid_planned_output(tmp_path / "plan")
    events = []
    calls = []
    for module, name in [(grade_module, "read_experiment"), (bundle, "_record_directories"), (grade_module, "verify_seal"), (grade_module, "_source_changed"), (grade_module, "write_jsonl")]:
        original = getattr(module, name)

        def observe(*args, call=original, label=name, **kwargs):
            calls.append((label, events[-1].phase))
            return call(*args, **kwargs)

        monkeypatch.setattr(module, name, observe)

    grade_experiment(out, progress=events.append)
    assert [e.phase for e in events] == ["grade_reading", "grade_discovered", "grade_trial", "grade_trial", "grade_rechecking", "grade_saving"]
    assert events[1].total == 2
    assert [(e.current, e.total, e.task_id, e.arm, e.rep) for e in events[2:4]] == [(1, 2, SALES, "control", 1), (2, 2, SALES, "treatment", 1)]
    assert all(isinstance(value, str | int) or value is None for e in events for value in vars(e).values())
    assert calls == [
        ("read_experiment", "grade_reading"),
        ("_record_directories", "grade_reading"),
        ("verify_seal", "grade_trial"),
        ("verify_seal", "grade_trial"),
        ("_source_changed", "grade_rechecking"),
        ("write_jsonl", "grade_saving"),
    ]


@pytest.mark.parametrize("tty", [False, pytest.param(True, marks=pytest.mark.skipif(os.name != "posix", reason="Transient terminal display requires POSIX"))])
def test_grade_shows_the_first_stage_immediately_and_bounds_pipe_progress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tty: bool):
    import sys

    for rep in range(1, 74):
        synthetic.write_trial(tmp_path, task_id=SALES, rep=rep, status="harness_error")
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: tty)
    read = grade_module.read_experiment
    first = []

    def read_plan(path):
        first.append(capsys.readouterr())
        return read(path)

    monkeypatch.setattr(grade_module, "read_experiment", read_plan)
    assert cli.main(["grade", str(tmp_path)]) == 0
    assert len(first) == 1 and first[0].out == "" and "Reading experiment plan" in first[0].err
    output = capsys.readouterr()
    assert "Grade complete" in output.out and "Grade complete" not in output.err
    assert "Writing grades.jsonl" in output.err and "Writing grades.jsonl" not in output.out
    assert "[1/73]" in output.err and "[73/73]" in output.err
    if tty:
        assert "[37/73]" in output.err and output.err.endswith("\r")
    else:
        assert "\r" not in output.err and len(output.err.splitlines()) <= 13


@pytest.mark.parametrize("case", ["missing", "file", "empty", "stray", "tasks"])
def test_grade_refuses_missing_inputs_without_creating_or_emptying_results(tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str):
    # A directory name can hold terminal control characters; the refusal must not replay them.
    out = tmp_path / ("run\x1b[31m" if case == "missing" else "run")
    args = ["grade", str(out)]
    if case == "file":
        out.write_bytes(b"file")
    elif case != "missing":
        out.mkdir()
        (out / GRADES_FILE).write_bytes(b"previous\n")
        if case == "stray":
            trial = synthetic.write_trial(out, task_id=SALES)
            trial.rename(trial.with_name("01"))
        if case == "tasks":
            synthetic.write_trial(out, task_id=SALES)
            args += ["--tasks", str(tmp_path / "missing")]
    assert cli.main(args) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and ("--tasks" if case == "tasks" else "run ") in captured.err
    assert "\x1b" not in captured.err
    if case == "missing":
        assert not out.exists()
    elif case == "file":
        assert out.read_bytes() == b"file"
    else:
        assert (out / GRADES_FILE).read_bytes() == b"previous\n"
        if case == "stray":
            assert "01" in captured.err and "not a trial directory" in captured.err
        if case == "tasks":
            assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("failure,code", [(KeyboardInterrupt, 130), (OSError, 1), (RuntimeError, 1)])
def test_grade_stops_before_replacing_grades(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, failure, code: int):
    synthetic.write_trial(tmp_path, task_id=SALES)
    path = tmp_path / GRADES_FILE
    path.write_bytes(b"prior grades\n")
    attempted = []

    def fail(source, destination):
        attempted.append(destination)
        raise failure("write failed")

    monkeypatch.setattr(os, "replace", fail)
    assert cli.main(["grade", str(tmp_path), "--json"]) == code
    captured = capsys.readouterr()
    assert attempted == [path] and path.read_bytes() == b"prior grades\n"
    assert captured.out == "" and ("grades.jsonl was not changed" if code == 130 else "write failed") in captured.err


@pytest.mark.parametrize("prior", [False, True])
def test_grade_interrupt_after_atomic_replacement_reports_the_written_grades(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, prior: bool):
    synthetic.write_trial(tmp_path, task_id=SALES, status="harness_error")
    path = tmp_path / GRADES_FILE
    if prior:
        path.write_bytes(b"prior grades\n")
    replace = os.replace

    def interrupt_after_write(source, destination):
        replace(source, destination)
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", interrupt_after_write)
    assert cli.main(["grade", str(tmp_path)]) == 130
    captured = capsys.readouterr()
    assert captured.out == "" and "grades.jsonl was written" in captured.err
    assert read_grades(tmp_path)[0].triage == "blocked"


@pytest.mark.parametrize("mode", [[], ["--json"]])
def test_grade_interrupt_printing_summary_reports_the_written_grades(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, mode: list[str]):
    import sys

    synthetic.write_trial(tmp_path, task_id=SALES, status="harness_error")

    def interrupt(text):
        raise KeyboardInterrupt

    monkeypatch.setattr(sys.stdout, "write", interrupt)
    assert cli.main(["grade", str(tmp_path), *mode]) == 130
    captured = capsys.readouterr()
    assert captured.out == "" and "grades.jsonl was written" in captured.err
    assert read_grades(tmp_path)[0].triage == "blocked"


def test_grade_summary_tracks_strays_and_grader_edits_during_grading(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    from scripts.benchmark.agent_tasks import core

    out = _make_valid_planned_output(tmp_path / "plan")
    stray = trial_dir(out, SALES, "control", 1).with_name("backup")
    shutil.copytree(trial_dir(out, SALES, "control", 1), stray)
    assert cli.main(["grade", str(out), "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["stray_directories"] == [str(stray)]
    assert captured.err.count("not a trial directory") == 1 and str(stray) in captured.err
    assert "Reading experiment plan" not in captured.err

    def edit_source(event):
        if event.phase == "grade_rechecking":
            (staged_tasks_dir(out) / SALES / "task.yaml").unlink()

    grades, summary = core.grade_with_summary(out, progress=edit_source)
    assert all(grade.passed for grade in grades) and summary.passed == 2
    assert summary.data()["task_changed_during_grading"] == [SALES]
    empty = tmp_path / "empty"
    assert grade_experiment(empty) == [] and (empty / GRADES_FILE).read_bytes() == b""


def test_an_invalid_plan_is_refused_by_field_name_without_echoing_its_values(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    synthetic.write_trial(tmp_path, task_id=SALES)
    write_json(tmp_path / EXPERIMENT_FILE, {"headers": {"Authorization": "PRIVATE-HEADER"}})
    for mode in ([], ["--verbose"], ["--json"]):
        assert cli.main(["grade", str(tmp_path), *mode]) == 2
        captured = capsys.readouterr()
        assert captured.out == "" and EXPERIMENT_FILE in captured.err and "PRIVATE-HEADER" not in captured.err
        assert "execution_id: missing" in captured.err
        assert not (tmp_path / GRADES_FILE).exists()
    # ``report`` reads the same plan through the same reader.
    (tmp_path / GRADES_FILE).write_text("", encoding="utf-8")
    for mode in ([], ["--verbose"], ["--json"], ["--markdown"]):
        assert cli.main(["report", str(tmp_path), *mode]) == 2
        captured = capsys.readouterr()
        assert captured.out == "" and EXPERIMENT_FILE in captured.err and "PRIVATE-HEADER" not in captured.err
        assert "execution_id: missing" in captured.err
        assert not (tmp_path / REPORT_JSON_FILE).exists() and not (tmp_path / REPORT_MD_FILE).exists()
    (tmp_path / EXPERIMENT_FILE).write_text('{"name": "PRIVATE-HEADER"', encoding="utf-8")
    with pytest.raises(ValueError, match="not JSON") as refused:
        read_experiment(tmp_path)
    assert "PRIVATE-HEADER" not in str(refused.value)


def test_an_invalid_grade_row_is_refused_by_line_and_field_without_echoing_the_row(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    synthetic.write_trial(tmp_path, task_id=SALES, status="harness_error", error=TrialError(phase="setup", type="RuntimeError", message="PRIVATE-TRIAL-TEXT"))
    grade_output(tmp_path)
    row = json.loads((tmp_path / GRADES_FILE).read_text(encoding="utf-8"))
    assert "PRIVATE-TRIAL-TEXT" in row["triage_reason"]
    del row["triage"]
    (tmp_path / GRADES_FILE).write_text("\n" + json.dumps(row) + "\n", encoding="utf-8")
    for mode in ([], ["--verbose"], ["--json"], ["--markdown"]):
        assert cli.main(["report", str(tmp_path), *mode]) == 2
        captured = capsys.readouterr()
        assert captured.out == "" and f"{GRADES_FILE} line 2" in captured.err and "triage: missing" in captured.err
        assert "PRIVATE-TRIAL-TEXT" not in captured.err
    (tmp_path / GRADES_FILE).write_text('{"triage_reason": "PRIVATE-TRIAL-TEXT"', encoding="utf-8")
    with pytest.raises(ValueError, match="line 1 is not a grade this version can read .not JSON.") as refused:
        read_grades(tmp_path)
    assert "PRIVATE-TRIAL-TEXT" not in str(refused.value)
    assert not (tmp_path / REPORT_JSON_FILE).exists() and not (tmp_path / REPORT_MD_FILE).exists()


def test_grade_distinguishes_failed_verification_from_errors_after_identity(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    synthetic.write_plan(tmp_path, load_tasks([SALES]), trials=2)
    synthetic.write_trial(tmp_path, task_id=SALES, seal=False)
    synthetic.write_trial(tmp_path, task_id=SALES, arm="extra")
    synthetic.write_trial(tmp_path, task_id=SALES, rep=2, fingerprint="other")
    for rep, filename in enumerate((TRIAL_FILE, EVENTS_FILE), 1):
        directory = synthetic.write_trial(tmp_path, task_id=SALES, arm="treatment", rep=rep)
        (directory / filename).write_bytes(b"{")
        seal_trial(tmp_path, directory)
    assert cli.main(["grade", str(tmp_path), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["unscored"] == 5 and data["verified"] == 1
    assert data["unverified"] == {"seal_broken": 1, "evidence_mismatch": 1, "assembly_mismatch": 1, "evidence_unreadable": 1}
    assert list(data["arms"]) == ["control", "treatment", "extra"]
    assert (data["missing"], data["unplanned"]) == (0, 1)
    assert cli.main(["grade", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert "No trials scored" in output and "agent_tasks report" not in output
    assert "Planned  4  |  Found  5  |  Not in plan  1" in output and "Missing" not in output


def test_grade_shows_changed_grader_and_task_sources(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    out = _make_valid_planned_output(tmp_path / "plan")
    plan = read_experiment(out)
    fixed = shutil.copytree(staged_tasks_dir(out), tmp_path / "fixed")
    hidden = fixed / SALES / "hidden" / "expected.json"
    write_json(hidden, read_json(hidden) | {"grand_total": 1401})
    args = ["grade", str(out), "--tasks", str(fixed)]
    assert cli.main([*args, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert (data["grader_source"], data["tasks_dir"], data["grader_changed"]) == ("override", str(fixed), [SALES])
    assert cli.main([*args, "--verbose"]) == 0
    output = capsys.readouterr().out
    assert "grader_changed" in output and str(fixed) in output
    assert plan.tasks[SALES].grader[:12] in output and task_grader_digest(load_task(fixed / SALES))[:12] in output
    (staged_tasks_dir(out) / SALES / "task.yaml").unlink()
    assert cli.main(["grade", str(out), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["task_changed"] == [SALES]


def test_grade_caps_only_human_issues_and_keeps_evidence_private(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    marker = "PRIVATE-EVIDENCE"
    untrusted = synthetic.delivery_events(marker, [], model=marker)
    synthetic.write_trial(tmp_path, task_id=SALES, events=untrusted, runs=[synthetic.run_record(untrusted, stop_reason=marker)])
    for rep in range(2, 7):
        synthetic.write_trial(tmp_path, task_id=SALES, rep=rep, status="harness_error", error=TrialError(phase="setup", type=marker, message=marker))
    events = synthetic.model_failure_events(marker, message=marker)
    last = synthetic.write_trial(tmp_path, task_id=SALES, rep=7, events=events, runs=[synthetic.run_record(events, status="error")], state=synthetic.fallback_state(marker, error_reason="quota", error_detail=marker), gateway_log=marker)
    for mode in ([], ["--verbose"], ["--json"]):
        assert cli.main(["grade", str(tmp_path), *mode]) == 0
        captured = capsys.readouterr()
        assert marker not in captured.out + captured.err and synthetic.MODEL_NAME not in captured.out
        if mode == ["--json"]:
            data = json.loads(captured.out)
            assert (data["experiment"], data["has_plan"], data["planned"], data["verified"], data["grader_source"]) == (None, False, None, None, "library")
            assert data["missing"] is None and data["unplanned"] is None
            assert len(data["issues"]) == 7 and "provider_error" in data["issues"][-1]["flags"]
        else:
            assert "No plan" in captured.out and "not verified" in captured.out
            assert captured.out.count("  rep ") == (7 if mode else 5)
            lines = captured.out.splitlines()
            assert f"  {SALES}  control  rep 1  behavior  |  failed checks: " in captured.out
            if mode:
                assert str(last) in captured.out and "gateway.log" in captured.out
                assert any(line.startswith(f"  {SALES}  control  rep 7  blocked  |  flags: ") and "provider_error" in line for line in lines)
            else:
                assert "2 more" in captured.out and "--verbose" in captured.out


def test_grade_keeps_grader_diagnostics_in_the_private_grade_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    checks = [
        {"kind": "event", "id": "started", "type": "run.start"},
        {"kind": "python", "id": "custom", "fn": "probe:check"},
        {"kind": "python", "id": "broken", "fn": "probe:broken"},
    ]
    probe = """def check(ctx):
    return dict(passed=False, fields={}, detail="wrong\\nvalue".ljust(158, "x") + "END")
def broken(ctx):
    raise ValueError("bad\\x1bprobe")
"""
    task = _make_task_dir(tmp_path / "tasks", "example", checks=checks, probe_code=probe)
    synthetic.write_plan(tmp_path, [task])
    synthetic.write_trial(tmp_path, task_id=task.id, events=synthetic.delivery_events("go", []))
    for mode in ([], ["--json"], ["--verbose"]):
        assert cli.main(["grade", str(tmp_path), *mode]) == 0
        captured = capsys.readouterr()
        output = captured.out
        assert "custom" in output and "broken" in output
        assert all(marker not in output + captured.err for marker in ("wrong?value", "wrong\nvalue", "bad?probe", "bad\x1bprobe", "x" * 100, "END"))
        if mode == ["--verbose"]:
            assert "custom (python)" in output and "broken (python)" in output and "check_error" in output
            assert output.count(str(tmp_path / GRADES_FILE)) == 1
        if mode == ["--json"]:
            (grade,) = read_grades(tmp_path)
            assert grade.triage == "eval_error" and [c.passed for c in grade.checks] == [True, False, False]
            assert grade.checks[1].detail == "wrong\nvalue".ljust(158, "x") + "END" and "bad\x1bprobe" in grade.checks[2].error
            data = json.loads(output)
            assert (data["checks_passed"], data["checks_run"]) == (0, 0)


def test_report_hand_computed_three_tasks_two_arms_three_reps_with_blocked_pair(tmp_path: Path, delivery_tasks: Path):
    out = tmp_path / "exp"
    synthetic.write_plan(out, load_tasks(_DELIVERY_TASKS, tasks_dir=delivery_tasks), experiment="tool-search-ab", trials=3)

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
    assert set(report.keys()) == {"experiment", "arms", "paired", "tasks", "unexpected_rows", "trial_checks", "caveats"}
    assert len(report["trial_checks"]) == 18
    assert {(r["task_id"], r["arm"], r["rep"]) for r in report["trial_checks"] if not r["included"]} == {("extract-incident-json", arm, 2) for arm in ("control", "treatment")}
    assert report["unexpected_rows"] == []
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
    assert paired["excluded_trials_by_arm"] == {
        "control": {"total": 0, "by_reason": {}},
        "treatment": {"total": 1, "by_reason": {"blocked": 1}},
    }
    assert any("uneven" in c.lower() and "control: 0" in c and "treatment: 1" in c for c in report["caveats"])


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

    # Missing state.json with prose-only "maximum context length exceeded" on a
    # generic BadRequestError does NOT attribute to the agent (G6.2: no prose attribution).
    ev_ovf_no_state = synthetic.model_failure_events("go", error_type="BadRequestError", message="maximum context length exceeded")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=6,
        events=ev_ovf_no_state,
        runs=[synthetic.run_record(ev_ovf_no_state, status="error")],
    )

    # Missing state.json when metadata.error_type IS an agent-owned exception class
    # (GraphRecursionError) -> attributed by class, not state_missing.
    ev_rec_class = synthetic.model_failure_events("go", error_type="GraphRecursionError", message="limit reached")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=9,
        events=ev_rec_class,
        runs=[synthetic.run_record(ev_rec_class, status="error")],
    )

    # Thread-bound state present with no fallback marker: wrapper 400 errors stay behavior (not state_missing).
    bound_state = synthetic.thread_state()
    ev_400_wrapper = synthetic.model_failure_events("go", error_type="APIStatusError", message="Error code: 400 - invalid tool schema")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=7,
        events=ev_400_wrapper,
        runs=[synthetic.run_record(ev_400_wrapper, status="error")],
        state=bound_state,
    )
    ev_400_httpx = synthetic.model_failure_events("go", error_type="HTTPStatusError", message="Client error '400 Bad Request' for url 'https://api.example.com/v1/chat'")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=8,
        events=ev_400_httpx,
        runs=[synthetic.run_record(ev_400_httpx, status="error")],
        state=bound_state,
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
        runs=[{"run_id": synthetic.RUN_ID, "thread_id": synthetic.THREAD_ID, "status": "error", "error": "HTTP 503"}],
        state=bound_state,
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

    for rep in (1, 2, 3, 7, 8, 9):
        g = by_key[("treatment", rep)]
        assert g.triage == "behavior", f"treatment rep {rep}: {g}"
        assert g.passed is False
        assert "provider_error" not in g.flags
        assert "state_missing" not in g.flags
    assert "model_error_unclassified" in by_key[("treatment", 1)].flags
    assert "model_error_unclassified" in by_key[("treatment", 2)].flags
    assert "model_error_unclassified" not in by_key[("treatment", 3)].flags

    # Prose-only BadRequestError without state.json is blocked as state_missing.
    assert by_key[("treatment", 6)].triage == "blocked"
    assert {"incomplete_evidence", "state_missing"} <= set(by_key[("treatment", 6)].flags)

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
    # Present thread-bound state without a fallback marker exercises the event-only
    # classifier path (missing/untied state.json is incomplete_evidence).
    no_marker_state = synthetic.thread_state()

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
    synthetic.write_plan(out, [planned], experiment="digest-check")
    ev = synthetic.delivery_events("summarize", ["outputs/summary.json"])
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        experiment="digest-check",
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

    # Hand-built, unsealed evidence grades against current task files.
    (out / EXPERIMENT_FILE).unlink()
    (trial_dir(out, planned.id, "control", 1) / SEAL_FILE).unlink()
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


def test_report_plans_missing_tasks_and_pairs_from_experiment_json(tmp_path: Path, delivery_tasks: Path):
    out = tmp_path / "partial"
    synthetic.write_plan(out, load_tasks(_DELIVERY_TASKS, tasks_dir=delivery_tasks), experiment="partial-ab", trials=3)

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

    def _two_turn_events(*, turn1_status: str = "success") -> list[dict[str, Any]]:
        log1 = synthetic.EventLog(run_id="run-turn-1")
        log1.start("turn 1")
        log1.ai("step 1")
        log1.finish(status=turn1_status, delivered=[])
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
    ev2 = _two_turn_events(turn1_status="error")
    r2a = synthetic.run_record([e for e in ev2 if e["run_id"] == "run-turn-1"], status="error", stop_reason="model_stream_interrupted")
    r2b = synthetic.run_record([e for e in ev2 if e["run_id"] == "run-turn-2"], status="success", stop_reason="loop_capped")
    synthetic.write_trial(out, task_id="deliver-csv-summary", arm="control", rep=2, events=ev2, runs=[r2a, r2b], files={"outputs/summary.json": valid_summary})

    # 3. Turn 1 hit safety_capped, turn 2 had stop_reason=None -> behavior with safety_capped flag.
    ev3 = _two_turn_events()
    r3a = synthetic.run_record([e for e in ev3 if e["run_id"] == "run-turn-1"], status="success", stop_reason="safety_capped")
    r3b = synthetic.run_record([e for e in ev3 if e["run_id"] == "run-turn-2"], status="success", stop_reason=None)
    synthetic.write_trial(out, task_id="deliver-csv-summary", arm="control", rep=3, events=ev3, runs=[r3a, r3b], files={"outputs/summary.json": valid_summary})

    # 4. Turn 1 had status=timeout, turn 2 had status=success -> budget with timeout flag.
    ev4 = _two_turn_events(turn1_status="timeout")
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


def _make_valid_planned_output(
    out: Path,
    *,
    experiment: str = "planned-ab",
    task_ids: tuple[str, ...] = ("deliver-csv-summary",),
    tasks_dir: Path = TASKS_DIR,
    trials: int = 1,
) -> Path:
    """Write a complete, valid planned output directory that grades and reports cleanly."""
    loaded = {task.id: task for task in load_tasks(list(task_ids), tasks_dir=tasks_dir)}
    synthetic.write_plan(out, list(loaded.values()), experiment=experiment, trials=trials)
    for task_id, task in loaded.items():
        ref_file = next((task.reference_dir / "outputs").glob("*"))
        rel_path = f"outputs/{ref_file.name}"
        ref_text = ref_file.read_text(encoding="utf-8")
        for rep in range(1, trials + 1):
            for arm in ("control", "treatment"):
                ev = synthetic.delivery_events(task.turns[0], [rel_path])
                synthetic.write_trial(
                    out,
                    task_id=task_id,
                    arm=arm,
                    rep=rep,
                    experiment=experiment,
                    events=ev,
                    runs=[synthetic.run_record(ev, status="success")],
                    files={rel_path: ref_text},
                    state=synthetic.thread_state(task.turns[0]),
                )
    return out


def test_g1_unreadable_plan_identity_mismatch_unreadable_evidence_and_probe_serialization(tmp_path: Path, delivery_tasks: Path):
    base = _make_valid_planned_output(tmp_path / "base", task_ids=("deliver-csv-summary", "extract-incident-json"), tasks_dir=delivery_tasks, trials=1)
    assert all(g.triage == "behavior" and g.passed is True for g in grade_output(base))
    assert build_report(base)["paired"]["pairs"] == 2

    def _copy(name: str) -> Path:
        dst = tmp_path / name
        shutil.copytree(base, dst)
        return dst

    # G1.1: Unreadable or legacy-shaped experiment.json stops both grade_output and build_report and writes nothing.
    for label, mutate in (
        ("legacy_plan", lambda p: write_json(p / EXPERIMENT_FILE, read_json(p / EXPERIMENT_FILE) | {"tasks": {"deliver-csv-summary": "old-digest"}})),
        ("corrupt_plan", lambda p: (p / EXPERIMENT_FILE).write_text("{", encoding="utf-8")),
    ):
        d = _copy(label)
        (d / REPORT_JSON_FILE).unlink()
        (d / REPORT_MD_FILE).unlink()
        mutate(d)
        # Keep grades.jsonl present first so build_report reaches plan reading, not missing grades.
        with pytest.raises(ValueError, match="not an experiment record"):
            build_report(d)
        assert not (d / REPORT_JSON_FILE).exists()
        assert not (d / REPORT_MD_FILE).exists()
        (d / GRADES_FILE).unlink()
        with pytest.raises(ValueError, match="not an experiment record"):
            grade_output(d)
        assert not (d / GRADES_FILE).exists()

    # G1.1: Without a plan, both grade and report work and the caveat states planned pairs and task files could not be checked.
    d_no_plan = _copy("no_plan")
    (d_no_plan / EXPERIMENT_FILE).unlink()
    assert len(grade_output(d_no_plan)) == 4
    no_plan_report = build_report(d_no_plan)
    assert any("planned pairs" in c.lower() and "task files" in c.lower() for c in no_plan_report["caveats"])

    # G1.2: Absolute path in trial.json task_id must NOT load or run outside probe code -> eval_error + evidence_mismatch.
    d_abs = _copy("abs_task_id")
    sentinel = tmp_path / "outside_probe_executed.txt"
    outside_task = tmp_path / "outside" / "deliver-csv-summary"
    src_task = next(t for t in load_tasks() if t.id == "deliver-csv-summary").root
    assert src_task is not None
    shutil.copytree(src_task, outside_task)
    (outside_task / "probe.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('pwned')\ndef check_totals(ctx):\n    return {{'passed': True, 'fields': {{}}, 'detail': 'ok'}}\n",
        encoding="utf-8",
        newline="\n",
    )
    ctrl_dir = trial_dir(d_abs, "deliver-csv-summary", "control", 1)
    rec = TrialBundle(ctrl_dir).record
    write_json(ctrl_dir / TRIAL_FILE, rec.model_copy(update={"task_id": str(outside_task)}))
    seal_trial(d_abs, ctrl_dir)
    grades_abs = {(g.task_id, g.arm, g.rep): g for g in grade_output(d_abs)}
    assert not sentinel.exists(), "probe outside tasks_dir was executed"
    bad = grades_abs[("deliver-csv-summary", "control", 1)]
    assert bad.triage == "eval_error" and bad.passed is None and bad.checks == []
    assert "evidence_mismatch" in bad.flags
    # Every other trial in the experiment is still graded normally.
    assert grades_abs[("deliver-csv-summary", "treatment", 1)].passed is True
    assert grades_abs[("extract-incident-json", "control", 1)].passed is True

    # G1.2: Directory/arm/rep/experiment/plan mismatches all become eval_error with evidence_mismatch.
    d_mis = _copy("mismatches")
    # Wrong arm inside control/1
    c_dir = trial_dir(d_mis, "deliver-csv-summary", "control", 1)
    write_json(c_dir / TRIAL_FILE, TrialBundle(c_dir).record.model_copy(update={"arm": "treatment"}))
    # Wrong experiment inside treatment/1
    t_dir = trial_dir(d_mis, "deliver-csv-summary", "treatment", 1)
    write_json(t_dir / TRIAL_FILE, TrialBundle(t_dir).record.model_copy(update={"experiment": "foreign-exp"}))
    seal_trial(d_mis, c_dir)
    seal_trial(d_mis, t_dir)
    # Unplanned rep=2 directory
    ev_extra = synthetic.delivery_events("go", [])
    synthetic.write_trial(d_mis, task_id="deliver-csv-summary", arm="control", rep=2, experiment="planned-ab", events=ev_extra)
    grades_mis = {(g.task_id, g.arm, g.rep): g for g in grade_output(d_mis)}
    for key in (("deliver-csv-summary", "control", 1), ("deliver-csv-summary", "treatment", 1), ("deliver-csv-summary", "control", 2)):
        assert grades_mis[key].triage == "eval_error" and "evidence_mismatch" in grades_mis[key].flags
    assert grades_mis[("extract-incident-json", "control", 1)].passed is True

    # G1.3: Unreadable evidence files give only that trial an evaluation error.
    for filename, payload in (
        (EVENTS_FILE, '{"e"'),
        (RUNS_FILE, "["),
        (STATE_FILE, "{"),
        (USER_DATA_MANIFEST_FILE, "{"),
        (TRIAL_FILE, "{"),
    ):
        d_bad = _copy(f"unreadable_{filename.replace('.', '_')}")
        damaged = trial_dir(d_bad, "deliver-csv-summary", "control", 1)
        (damaged / filename).write_text(payload, encoding="utf-8")
        seal_trial(d_bad, damaged)
        grades_bad = {(g.task_id, g.arm, g.rep): g for g in grade_output(d_bad)}
        assert len(grades_bad) == 4
        g_bad = grades_bad[("deliver-csv-summary", "control", 1)]
        assert g_bad.triage == "eval_error" and g_bad.passed is None
        assert {"incomplete_evidence", "evidence_unreadable"} <= set(g_bad.flags)
        assert grades_bad[("deliver-csv-summary", "treatment", 1)].passed is True
        assert grades_bad[("extract-incident-json", "control", 1)].passed is True
        # build_report also survives an unreadable trial.json without crashing.
        rep_bad = build_report(d_bad)
        assert rep_bad["paired"]["pairs"] == 1

    # G1.3: A harness_error trial is blocked BEFORE any other evidence of it is read.
    d_he = _copy("harness_error_corrupt_evidence")
    he_dir = trial_dir(d_he, "deliver-csv-summary", "control", 1)
    he_rec = TrialBundle(he_dir).record.model_copy(
        update={
            "status": "harness_error",
            "error": TrialError(phase="setup", type="RuntimeError", message="boom"),
        }
    )
    write_json(he_dir / TRIAL_FILE, he_rec)
    (he_dir / EVENTS_FILE).write_text('{"truncated', encoding="utf-8")
    (he_dir / RUNS_FILE).write_text("{", encoding="utf-8")
    (he_dir / STATE_FILE).write_text("{", encoding="utf-8")
    (he_dir / USER_DATA_MANIFEST_FILE).write_text("{", encoding="utf-8")
    seal_trial(d_he, he_dir)
    g_he = {(g.task_id, g.arm, g.rep): g for g in grade_output(d_he)}[("deliver-csv-summary", "control", 1)]
    assert g_he.triage == "blocked" and g_he.passed is None
    assert "harness_error" in g_he.flags and "evidence_unreadable" not in g_he.flags

    # G1.4: Probe returning an unserializable value (object() or NaN) becomes per-trial eval_error and fails validate_task.
    tasks_root = tmp_path / "tasks_g14"
    unser_task = _make_task_dir(
        tasks_root,
        "unserializable-probe",
        checks=[{"id": "c", "kind": "python", "fn": "probe:bad_fields"}],
        probe_code="def bad_fields(ctx):\n    return {'passed': True, 'fields': {'meta': object()}, 'detail': 'ok'}\n",
        reference_files={"outputs/a.txt": "ok"},
        negatives={"fail": ({"fails": ["c"]}, {"outputs/a.txt": "bad"})},
    )
    val_problems = validate_task(unser_task)
    assert any("non-json" in p.lower() or "serializ" in p.lower() for p in val_problems)

    out_g14 = tmp_path / "out_g14"
    ev_ok = synthetic.delivery_events("go", ["outputs/a.txt"])
    synthetic.write_trial(out_g14, task_id="unserializable-probe", arm="control", rep=1, events=ev_ok, files={"outputs/a.txt": "ok"})
    g_unser = grade_output(out_g14, tasks_dir=tasks_root)[0]
    assert g_unser.triage == "eval_error" and g_unser.passed is None
    assert g_unser.checks[0].error is not None
    assert read_grades(out_g14)[0].triage == "eval_error"

    # G1.4: validate_task reports seed_strays() (e.g. a nested file under seed/uploads or file under seed/).
    stray_task_dir = tmp_path / "tasks_stray" / "deliver-csv-summary"
    shutil.copytree(src_task, stray_task_dir)
    nested_stray = stray_task_dir / "seed" / "uploads" / "nested" / "extra.csv"
    nested_stray.parent.mkdir(parents=True, exist_ok=True)
    nested_stray.write_text("a,b\n1,2\n", encoding="utf-8")
    stray_problems = validate_task(load_task(stray_task_dir))
    assert any("seed/uploads/nested/extra.csv" in p for p in stray_problems)


def test_g2_probe_runs_hashed_bytes_ignoring_stale_pyc(tmp_path: Path):
    # F14 reproduction: pre-compile probe.py with TIMESTAMP .pyc, edit probe.py
    # with an equal-length semantic flip and restore its exact mtime_ns.
    src_task = next(t for t in load_tasks() if t.id == "deliver-csv-summary").root
    assert src_task is not None
    tasks_root = tmp_path / "tasks"
    dst_task = tasks_root / "deliver-csv-summary"
    shutil.copytree(src_task, dst_task, ignore=shutil.ignore_patterns("__pycache__"))

    out = _make_valid_planned_output(tmp_path / "out", task_ids=("deliver-csv-summary",), trials=1)
    assert all(g.passed is True for g in grade_output(out, tasks_dir=tasks_root))

    probe_file = dst_task / "probe.py"
    original_src = probe_file.read_text(encoding="utf-8")
    assert "passed = grand_ok" in original_src
    mtime_ns = probe_file.stat().st_mtime_ns
    py_compile.compile(str(probe_file), invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    assert list((dst_task / "__pycache__").glob("probe.*.pyc"))

    flipped = original_src.replace("passed = grand_ok", "passed = False   ", 1)
    assert len(flipped.encode("utf-8")) == len(original_src.encode("utf-8"))
    probe_file.write_text(flipped, encoding="utf-8")
    os.utime(probe_file, ns=(mtime_ns, mtime_ns))

    # Even with the stale .pyc still on disk, both grade_output and validate_task
    # execute the newly hashed bytes (semantic flip -> both trials fail and reference fails).
    regraded = grade_output(out, tasks_dir=tasks_root)
    assert all(g.passed is False and "grader_changed" in g.flags and "wrong_value" in g.flags for g in regraded)
    val_problems = validate_task(load_task(dst_task))
    assert any("reference:" in p and "totals" in p for p in val_problems)


def test_g3_plan_controls_report_unexpected_duplicates_digest_mismatch_not_graded_and_uneven_exclusions(tmp_path: Path, delivery_tasks: Path):
    base = _make_valid_planned_output(tmp_path / "base", task_ids=("deliver-csv-summary", "extract-incident-json"), tasks_dir=delivery_tasks, trials=1)
    base_grades = grade_output(base)
    assert len(base_grades) == 4

    def _copy(name: str) -> Path:
        dst = tmp_path / name
        shutil.copytree(base, dst)
        return dst

    # G3.1: Foreign experiment, unplanned task, unplanned arm, and rep > trials go to unexpected_rows only.
    d_unexp = _copy("unexpected")
    extras = [
        base_grades[0].model_copy(update={"experiment": "foreign"}),
        base_grades[0].model_copy(update={"task_id": "join-inventory-csv"}),
        base_grades[0].model_copy(update={"arm": "baseline"}),
        base_grades[0].model_copy(update={"rep": 2}),
    ]
    write_jsonl(d_unexp / GRADES_FILE, base_grades + extras)
    rep_unexp = build_report(d_unexp)
    assert len(rep_unexp["unexpected_rows"]) == 4
    assert rep_unexp["paired"]["planned_pairs"] == 2
    assert rep_unexp["paired"]["pairs"] == 2
    assert set(rep_unexp["arms"]) == {"control", "treatment"}
    assert rep_unexp["arms"]["control"]["trials"] == 2
    assert set(rep_unexp["tasks"]) == {"deliver-csv-summary", "extract-incident-json"}
    assert any("4 unexpected grade row" in c for c in rep_unexp["caveats"])

    # G3.2: Duplicate grade row for one (task, arm, rep) excludes that pair (last row does NOT win).
    d_dup = _copy("duplicate")
    trt_row = next(g for g in base_grades if g.task_id == "deliver-csv-summary" and g.arm == "treatment")
    write_jsonl(d_dup / GRADES_FILE, base_grades + [trt_row.model_copy(update={"passed": False})])
    rep_dup = build_report(d_dup)
    assert rep_dup["paired"]["pairs"] == 1
    assert len(rep_dup["paired"]["duplicate_grade_pairs"]) == 1
    dup_excl = next(p for p in rep_dup["paired"]["excluded_pairs"] if p["task_id"] == "deliver-csv-summary")
    assert "duplicate_grade" in dup_excl["reason"]
    assert any("duplicate grade" in c.lower() for c in rep_dup["caveats"])

    # G3.3: Different grader digests on the two arms exclude that pair with its own reason.
    d_dig = _copy("digest_mismatch")
    mutated_dig = [g.model_copy(update={"grader_digest": "different-digest"}) if (g.task_id == "deliver-csv-summary" and g.arm == "treatment") else g for g in base_grades]
    write_jsonl(d_dig / GRADES_FILE, mutated_dig)
    rep_dig = build_report(d_dig)
    assert rep_dig["paired"]["pairs"] == 1
    dig_excl = next(p for p in rep_dig["paired"]["excluded_pairs"] if p["task_id"] == "deliver-csv-summary")
    assert dig_excl["reason"] == "grader_digest_mismatch"
    assert len(rep_dig["paired"]["grader_mismatch_pairs"]) == 1
    assert any("different grader digests" in c.lower() for c in rep_dig["caveats"])

    # G3.4: Planned pair without a grade is "not run" when no trial.json exists, "not graded" when trial.json exists.
    d_ng = _copy("not_run_vs_not_graded")
    # Remove trials on disk AND grades for extract-incident-json -> not run.
    for arm in ("control", "treatment"):
        shutil.rmtree(trial_dir(d_ng, "extract-incident-json", arm, 1))
    # Keep trial.json on disk for deliver-csv-summary, but omit its grades from grades.jsonl -> not graded.
    write_jsonl(d_ng / GRADES_FILE, [])
    rep_ng = build_report(d_ng)
    excl_by_task = {p["task_id"]: p for p in rep_ng["paired"]["excluded_pairs"]}
    assert excl_by_task["extract-incident-json"]["reason"] == "control=not_run, treatment=not_run"
    assert excl_by_task["deliver-csv-summary"]["reason"] == "control=not_graded, treatment=not_graded"
    assert any("1 planned pair(s) have no trial on either arm." == c for c in rep_ng["caveats"])
    assert any("not graded" in c.lower() for c in rep_ng["caveats"])
    md_ng = (d_ng / REPORT_MD_FILE).read_text(encoding="utf-8")
    assert "### Excluded Trials by Arm and Reason" in md_ng
    assert "not run" in md_ng and "not graded" in md_ng

    # Uneven exclusion caveat: treatment loses 2 trials to blocked while control loses 0.
    d_uneven = _copy("uneven")
    uneven_rows = [g.model_copy(update={"triage": "blocked", "passed": None}) if g.arm == "treatment" else g for g in base_grades]
    write_jsonl(d_uneven / GRADES_FILE, uneven_rows)
    rep_uneven = build_report(d_uneven)
    assert rep_uneven["paired"]["excluded_trials_by_arm"] == {
        "control": {"total": 0, "by_reason": {}},
        "treatment": {"total": 2, "by_reason": {"blocked": 2}},
    }
    assert any("uneven" in c.lower() and "selects the sample" in c.lower() for c in rep_uneven["caveats"])


@pytest.mark.parametrize(
    "source,flag",
    [
        ("receipt", "run_id_mismatch"),
        ("unbound", "run_id_mismatch"),
        ("run", "run_id_mismatch"),
        ("duplicate-id", "run_id_mismatch"),
        ("duplicate-delivery", "duplicate_delivery_receipt"),
        ("malformed-duplicate", "duplicate_delivery_receipt"),
        ("duplicate-terminal", "duplicate_terminal_event"),
        ("malformed-path", "missing_delivery_receipt"),
        ("conflicting-status", "run_status_mismatch"),
        ("absent-status", "run_status_mismatch"),
        ("unfinished", "missing_terminal_event"),
        ("blank-status", "missing_terminal_event"),
    ],
)
def test_only_the_trials_own_runs_can_supply_evidence(tmp_path: Path, source: str, flag: str):
    out = _make_valid_planned_output(tmp_path / "out")
    directory = trial_dir(out, SALES, "treatment", 1)
    bundle = TrialBundle(directory)
    if source in ("receipt", "unbound", "duplicate-delivery", "malformed-duplicate", "malformed-path"):
        events = bundle.events
        receipt = next(e for e in events if e["event_type"] == "run.delivery")
        if source == "malformed-path":
            receipt["content"]["paths"].append("  ")
        else:
            # The good file appears only in an extra receipt. A second receipt
            # for this very run cannot supply credit either, even with a fresh event ID.
            rid = {"receipt": "extra", "unbound": ""}.get(source, receipt["run_id"])
            events.append(receipt | {"run_id": rid, "event_id": "extra-receipt"})
            receipt["content"] = {} if source == "malformed-duplicate" else {"paths": []}
        write_jsonl(directory / EVENTS_FILE, events)
    elif source in ("duplicate-terminal", "blank-status", "unfinished"):
        events = bundle.events
        terminal = next(e for e in events if e["event_type"] == "run.terminal")
        if source == "duplicate-terminal":
            events.append(terminal | {"event_id": "extra-terminal"})
        else:
            terminal["content"] = {"status": "running" if source == "unfinished" else " "}
        write_jsonl(directory / EVENTS_FILE, events)
    elif source in ("conflicting-status", "absent-status"):
        runs = bundle.runs
        if source == "conflicting-status":
            runs[0]["status"] = "interrupted"
        else:
            del runs[0]["status"]
        write_json(directory / RUNS_FILE, runs)
    elif source == "run":
        write_json(directory / RUNS_FILE, [*bundle.runs, bundle.runs[0] | {"run_id": "extra"}])
    else:
        write_json(directory / TRIAL_FILE, bundle.record.model_copy(update={"run_ids": bundle.record.run_ids * 2}))
    seal_trial(out, directory)
    peer, grade = grade_output(out)
    assert peer.passed is True
    assert (grade.triage, grade.passed) == ("blocked", None)
    assert {"incomplete_evidence", flag} <= set(grade.flags)
    assert build_report(out)["paired"]["pairs"] == 0


def test_g4_required_evidence_manifest_and_thread_bound_state(tmp_path: Path):
    base = _make_valid_planned_output(tmp_path / "base", task_ids=("deliver-csv-summary",), trials=1)
    assert all(g.triage == "behavior" and g.passed is True for g in grade_output(base))

    def _copy(name: str) -> Path:
        dst = tmp_path / name
        shutil.copytree(base, dst)
        return dst

    # G4.1: Missing run.delivery blocks with incomplete_evidence + missing_delivery_receipt (NOT behavior/no_delivery).
    d_nodeliv = _copy("missing_delivery")
    ctrl = TrialBundle(trial_dir(d_nodeliv, "deliver-csv-summary", "control", 1))
    write_jsonl(ctrl.directory / EVENTS_FILE, [e for e in ctrl.events if e["event_type"] != "run.delivery"])
    seal_trial(d_nodeliv, ctrl.directory)
    g_nodeliv = {g.arm: g for g in grade_output(d_nodeliv)}
    assert g_nodeliv["control"].triage == "blocked" and g_nodeliv["control"].passed is None
    assert {"incomplete_evidence", "missing_delivery_receipt"} <= set(g_nodeliv["control"].flags)
    assert g_nodeliv["treatment"].passed is True

    # Contrast: a present run.delivery receipt listing paths=[] IS the agent's failure (behavior, no_delivery).
    d_empty_receipt = _copy("empty_delivery_receipt")
    ctrl_e = TrialBundle(trial_dir(d_empty_receipt, "deliver-csv-summary", "control", 1))
    mutated_events = [(e | {"content": {"presented": 0, "paths": [], "by_tool": {}}}) if e["event_type"] == "run.delivery" else e for e in ctrl_e.events]
    write_jsonl(ctrl_e.directory / EVENTS_FILE, mutated_events)
    seal_trial(d_empty_receipt, ctrl_e.directory)
    g_empty = {g.arm: g for g in grade_output(d_empty_receipt)}["control"]
    assert g_empty.triage == "behavior" and g_empty.passed is False and "no_delivery" in g_empty.flags

    # G4.1: Missing runs.json blocks with incomplete_evidence + missing_run_record.
    d_noruns = _copy("missing_runs")
    (trial_dir(d_noruns, "deliver-csv-summary", "control", 1) / RUNS_FILE).unlink()
    seal_trial(d_noruns, trial_dir(d_noruns, "deliver-csv-summary", "control", 1))
    g_noruns = {g.arm: g for g in grade_output(d_noruns)}["control"]
    assert g_noruns.triage == "blocked" and {"incomplete_evidence", "missing_run_record"} <= set(g_noruns.flags)

    # G4.1: Missing run.terminal blocks with incomplete_evidence + missing_terminal_event.
    d_noterm = _copy("missing_terminal")
    ctrl_t = TrialBundle(trial_dir(d_noterm, "deliver-csv-summary", "control", 1))
    write_jsonl(ctrl_t.directory / EVENTS_FILE, [e for e in ctrl_t.events if e["event_type"] != "run.terminal"])
    seal_trial(d_noterm, ctrl_t.directory)
    g_noterm = {g.arm: g for g in grade_output(d_noterm)}["control"]
    assert g_noterm.triage == "blocked" and {"incomplete_evidence", "missing_terminal_event"} <= set(g_noterm.flags)

    # G4.1: Thread ID mismatch in runs.json or events.jsonl blocks with thread_id_mismatch.
    d_tid = _copy("thread_mismatch")
    ctrl_tid = TrialBundle(trial_dir(d_tid, "deliver-csv-summary", "control", 1))
    write_json(ctrl_tid.directory / RUNS_FILE, [r | {"thread_id": "other-thread-id"} for r in ctrl_tid.runs])
    seal_trial(d_tid, ctrl_tid.directory)
    g_tid = {g.arm: g for g in grade_output(d_tid)}["control"]
    assert g_tid.triage == "blocked" and {"incomplete_evidence", "thread_id_mismatch"} <= set(g_tid.flags)

    # G4.1: Empty run_ids on a completed trial blocks with missing_runs.
    d_norunids = _copy("empty_run_ids")
    ctrl_nr = TrialBundle(trial_dir(d_norunids, "deliver-csv-summary", "control", 1))
    write_json(ctrl_nr.directory / TRIAL_FILE, ctrl_nr.record.model_copy(update={"run_ids": []}))
    seal_trial(d_norunids, ctrl_nr.directory)
    g_nr = {g.arm: g for g in grade_output(d_norunids)}["control"]
    assert g_nr.triage == "blocked" and {"incomplete_evidence", "missing_runs"} <= set(g_nr.flags)

    # G4.1: Timeout in phase=run also requires runs.json, run.terminal, and run.delivery.
    d_to = tmp_path / "timeout_missing_delivery"
    to_events = [e for e in synthetic.cancelled_events("go") if e["event_type"] != "run.delivery"]
    synthetic.write_trial(
        d_to,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        status="timeout",
        error=TrialError(phase="run", type="WallBudgetExceeded", message="cancelled"),
        events=to_events,
        runs=[synthetic.run_record(to_events, status="interrupted")],
    )
    g_to = grade_output(d_to)[0]
    assert g_to.triage == "blocked" and {"incomplete_evidence", "missing_delivery_receipt"} <= set(g_to.flags)

    # G4.2: Modifying, adding, or deleting a file under user-data/ while keeping the old manifest blocks the trial.
    for mutation_name, mutate_ud in (
        ("modified", lambda ud: (ud / "outputs" / "summary.json").write_text("{}", encoding="utf-8")),
        ("extra", lambda ud: (ud / "outputs" / "stray.txt").write_text("extra", encoding="utf-8")),
        ("deleted", lambda ud: (ud / "outputs" / "summary.json").unlink()),
    ):
        d_m = _copy(f"manifest_{mutation_name}")
        mutate_ud(trial_dir(d_m, "deliver-csv-summary", "control", 1) / "user-data")
        g_m = {g.arm: g for g in grade_output(d_m)}["control"]
        assert g_m.triage == "blocked" and g_m.passed is None
        assert {"incomplete_evidence", "manifest_mismatch"} <= set(g_m.flags)

    # Without the manifest nothing says the files are the collected ones, so the trial is not scored either.
    d_gone = _copy("manifest_missing")
    (trial_dir(d_gone, "deliver-csv-summary", "control", 1) / USER_DATA_MANIFEST_FILE).unlink()
    seal_trial(d_gone, trial_dir(d_gone, "deliver-csv-summary", "control", 1))
    g_gone = {g.arm: g for g in grade_output(d_gone)}
    assert (g_gone["control"].triage, g_gone["control"].passed) == ("blocked", None) and {"incomplete_evidence", "missing_manifest"} <= set(g_gone["control"].flags)
    assert g_gone["treatment"].passed is True

    # G4.3: State from another thread (F7 repro: replacing a failed 401 run's state with an unrelated
    # thread's successful state, copying .agent/real-r3/status-401/ and recovered-503/) is NOT trusted
    # and must NOT turn blocked into behavior.
    d_state = tmp_path / "foreign_state"
    ev_401 = synthetic.model_failure_events("go", error_type="ScriptedProviderError", message="invalid key")
    foreign_ok_state = synthetic.thread_state("go", thread_id="other-thread-999", run_id="other-run-999")
    synthetic.write_trial(
        d_state,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        events=ev_401,
        runs=[synthetic.run_record(ev_401, status="error")],
        state=foreign_ok_state,
    )
    # State with no thread identity at all -> unverified, also not trusted.
    synthetic.write_trial(
        d_state,
        task_id="deliver-csv-summary",
        arm="control",
        rep=2,
        events=ev_401,
        runs=[synthetic.run_record(ev_401, status="error")],
        state={"values": {"messages": []}},
    )
    # Two-turn trial where turn 1 succeeded and turn 2 failed (401), with stale turn-1 state only -> rejected.
    log_t1 = synthetic.EventLog(run_id="run-turn-1")
    log_t1.start("one")
    log_t1.ai("first")
    log_t1.finish(status="success", delivered=[])
    log_t2 = synthetic.EventLog(run_id="run-turn-2")
    log_t2.start("two")
    log_t2.llm_error("invalid key", error_type="ScriptedProviderError")
    log_t2.finish(status="error")
    stale_t1_state = synthetic.thread_state("one", thread_id=synthetic.THREAD_ID, run_id="run-turn-1")
    synthetic.write_trial(
        d_state,
        task_id="deliver-csv-summary",
        arm="control",
        rep=3,
        events=log_t1.events + log_t2.events,
        runs=[synthetic.run_record(log_t1.events, status="success"), synthetic.run_record(log_t2.events, status="error")],
        state=stale_t1_state,
    )
    g_state = {g.rep: g for g in grade_output(d_state)}
    assert g_state[1].triage == "blocked" and {"incomplete_evidence", "state_thread_mismatch"} <= set(g_state[1].flags)
    assert g_state[2].triage == "blocked" and {"incomplete_evidence", "state_unverified"} <= set(g_state[2].flags)
    assert g_state[3].triage == "blocked" and {"incomplete_evidence", "state_thread_mismatch"} <= set(g_state[3].flags)


def test_g5_incomplete_usage_run_by_run_budget_and_report_cost_filtering(tmp_path: Path):
    # G5.1: Token tracking off (real shape from repro-r4/f09.py & journal.py:674-710):
    # events hold 28,923 lead tokens across 4 calls, while runs.json has all zeros.
    ev = synthetic.delivery_events("summarize", ["outputs/summary.json"])
    zero_run = synthetic.run_record(ev, status="success") | {
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_tokens": 0,
        "llm_call_count": 0,
        "lead_agent_tokens": 0,
    }
    m_off = extract_metrics_from_data(ev, [zero_run])
    assert m_off.usage_complete is False
    assert m_off.total_tokens == 3300 and m_off.input_tokens == 3000 and m_off.output_tokens == 300 and m_off.llm_calls == 3

    # G5.1: Bare {"llm_call_count": 0} (exact F9 repro) -> usage_complete=False, recovers event floor.
    m_bare = extract_metrics_from_data(ev, [{"llm_call_count": 0}])
    assert m_bare.usage_complete is False and m_bare.total_tokens == 3300 and m_bare.llm_calls == 3

    # G5.1: No run record at all -> events are the floor and usage is incomplete.
    m_none = extract_metrics_from_data(ev, [])
    assert m_none.usage_complete is False and m_none.total_tokens == 3300

    # G5.1: Multi-turn with run 1 complete (1200 tok) and run 2 missing from runs.json (2400 tok in events).
    l1 = synthetic.EventLog(run_id="run-1")
    l1.start("t1")
    l1.ai("ok", input_tokens=1000, output_tokens=200)
    l1.finish(delivered=[])
    l2 = synthetic.EventLog(run_id="run-2")
    l2.start("t2")
    l2.ai("ok", input_tokens=2000, output_tokens=400)
    l2.finish(delivered=["outputs/summary.json"])
    m_partial = extract_metrics_from_data(l1.events + l2.events, [synthetic.run_record(l1.events)])
    assert m_partial.usage_complete is False and m_partial.total_tokens == 3600 and m_partial.llm_calls == 2

    # G5.2: Production SubagentTokenCollector + RunJournal (exact repro-r4/f10.py sequence).
    collector = SubagentTokenCollector("subagent:test")
    collector.on_llm_end(
        LLMResult(generations=[[ChatGeneration(message=AIMessage(content="ok", usage_metadata={"input_tokens": 9, "output_tokens": 1, "total_tokens": 10}))]]),
        run_id=uuid4(),
    )
    journal = RunJournal("r", "t", None)
    # Replaying the same child usage must not double-count calls or tokens.
    journal.record_external_llm_usage_records(collector.snapshot_records())
    journal.record_external_llm_usage_records(collector.snapshot_records())
    m_f10 = extract_metrics_from_data([], [journal.get_completion_data()])
    assert m_f10.usage_complete is True
    assert m_f10.llm_calls == 1 and m_f10.total_tokens == 10 and m_f10.subagent_tokens == 10

    # G5.4: Incomplete usage below budget.max_tokens is NOT budget and carries usage_incomplete;
    # incomplete usage whose known floor exceeds max_tokens IS budget with both flags.
    valid_summary = '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}'
    out_bud = tmp_path / "budget_incomplete"
    synthetic.write_trial(
        out_bud,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        events=ev,
        runs=[zero_run],
        budget=Budget(wall_seconds=300, max_tokens=5000),
        files={"outputs/summary.json": valid_summary},
    )
    synthetic.write_trial(
        out_bud,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=1,
        events=ev,
        runs=[zero_run],
        budget=Budget(wall_seconds=300, max_tokens=2000),
        files={"outputs/summary.json": valid_summary},
    )
    g_bud = {g.arm: g for g in grade_output(out_bud)}
    assert g_bud["control"].triage == "behavior" and "usage_incomplete" in g_bud["control"].flags and "token_budget_exceeded" not in g_bud["control"].flags
    assert g_bud["treatment"].triage == "budget" and {"usage_incomplete", "token_budget_exceeded"} <= set(g_bud["treatment"].flags)

    # G5.3 + G5.5: Report cost columns exclude pairs with incomplete usage on either arm,
    # show how many pairs were left out, and distinguish budget-stopped vs finished-over-token-budget.
    out_rep = tmp_path / "cost_filtering"
    # Rep 1: both complete (control 1200 tok, treatment 1800 tok). Control finishes above max_tokens=1000 (NOT stopped!).
    l_c1 = synthetic.EventLog()
    l_c1.start("go")
    l_c1.ai("done", input_tokens=1000, output_tokens=200, cache_read=250)
    l_c1.finish(delivered=["outputs/summary.json"])
    l_t1 = synthetic.EventLog()
    l_t1.start("go")
    l_t1.ai("done", input_tokens=1600, output_tokens=200, cache_read=800)
    l_t1.finish(delivered=["outputs/summary.json"])
    synthetic.write_trial(out_rep, task_id="deliver-csv-summary", arm="control", rep=1, events=l_c1.events, budget=Budget(wall_seconds=300, max_tokens=1000), files={"outputs/summary.json": valid_summary}, wall_seconds=10.0)
    synthetic.write_trial(out_rep, task_id="deliver-csv-summary", arm="treatment", rep=1, events=l_t1.events, budget=Budget(wall_seconds=300, max_tokens=5000), files={"outputs/summary.json": valid_summary}, wall_seconds=15.0)
    # Rep 2: control complete with huge cost (90,000 tok), treatment incomplete (zeroed run record -> usage_complete=False).
    l_c2 = synthetic.EventLog()
    l_c2.start("go")
    l_c2.ai("done", input_tokens=80000, output_tokens=10000, cache_read=0)
    l_c2.finish(delivered=["outputs/summary.json"])
    l_t2 = synthetic.EventLog()
    l_t2.start("go")
    l_t2.ai("done", input_tokens=50000, output_tokens=5000, cache_read=0)
    l_t2.finish(delivered=["outputs/summary.json"])
    zero_t2 = synthetic.run_record(l_t2.events, status="success") | {"total_input_tokens": 0, "total_output_tokens": 0, "total_tokens": 0, "llm_call_count": 0, "lead_agent_tokens": 0}
    synthetic.write_trial(out_rep, task_id="deliver-csv-summary", arm="control", rep=2, events=l_c2.events, files={"outputs/summary.json": valid_summary}, wall_seconds=99.0)
    synthetic.write_trial(out_rep, task_id="deliver-csv-summary", arm="treatment", rep=2, events=l_t2.events, runs=[zero_t2], files={"outputs/summary.json": valid_summary}, wall_seconds=99.0)

    grade_output(out_rep)
    rep = build_report(out_rep)
    # Pass rate covers BOTH pairs; cost columns cover ONLY rep 1 (1 pair left out).
    assert rep["paired"]["pairs"] == 2
    assert rep["paired"]["cost_pairs"] == 1
    assert rep["paired"]["cost_excluded_pairs"] == 1
    assert rep["arms"]["control"]["cost"]["pairs"] == 1
    assert rep["arms"]["control"]["cost"]["mean_total_tokens"] == pytest.approx(1200.0)
    assert rep["arms"]["control"]["cost"]["mean_wall_seconds"] == pytest.approx(10.0)
    assert rep["arms"]["treatment"]["cost"]["mean_total_tokens"] == pytest.approx(1800.0)
    assert any("1 included pair(s) were omitted from all cost columns" in c for c in rep["caveats"])
    # G5.5: Control finished above token budget (not cut short) -> caveat distinguishes it from budget-stopped.
    assert not any("budget-stopped" in c for c in rep["caveats"])
    assert any("finished above their token budget" in c and "control: 1" in c and "not cut short" in c for c in rep["caveats"])
    md = (out_rep / REPORT_MD_FILE).read_text(encoding="utf-8")
    assert "1 pair(s) left out" in md


def test_g6_retry_pending_timeout_no_prose_attribution_script_fault_generic_and_recovered_tail(tmp_path: Path):
    out = tmp_path / "g6"
    task = load_tasks(["deliver-csv-summary"])[0]

    # G6.1: Retry pending when wall budget ran out (copies real event sequence from repro-r4/f11.py:
    # run.start, llm.human.input, llm.error(ConnectionError), run.error(CancelledError) x2, run.delivery, run.terminal(interrupted)).
    retry_log = synthetic.EventLog()
    retry_log.start("go")
    retry_log.llm_error("upstream unavailable", error_type="ConnectionError")
    retry_log.run_error(error_type="CancelledError")
    retry_log.run_error(error_type="CancelledError")
    retry_log.finish(status="interrupted", run_end=False)
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        status="timeout",
        error=TrialError(phase="run", type="WallBudgetExceeded", message="turn 1 cancelled"),
        events=retry_log.events,
        gateway_log=synthetic.retry_warning("upstream unavailable"),
        runs=[synthetic.run_record(retry_log.events, status="interrupted")],
    )

    # G6.1: Retry pending AFTER an earlier lead response + tool result -> still blocked with retry_pending.
    mid_retry_log = synthetic.EventLog()
    mid_retry_log.start("go")
    (tc_id,) = mid_retry_log.ai(tool_calls=[{"name": "ls", "args": {"path": "/mnt/user-data/uploads"}}])
    mid_retry_log.tool_result(tc_id, "ls", "sales.csv", stamped=False)
    mid_retry_log.llm_error("connection reset", error_type="ConnectionError")
    mid_retry_log.run_error(error_type="CancelledError")
    mid_retry_log.finish(status="interrupted", run_end=False)
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=2,
        status="timeout",
        error=TrialError(phase="run", type="WallBudgetExceeded", message="turn 1 cancelled"),
        events=mid_retry_log.events,
        gateway_log=synthetic.retry_warning("connection reset"),
        runs=[synthetic.run_record(mid_retry_log.events, status="interrupted")],
    )

    # G6.1: Timeout whose last model/tool evidence is a lead response (after an earlier recovered error) -> stays budget!
    after_resp_log = synthetic.EventLog()
    after_resp_log.start("go")
    after_resp_log.llm_error("connection reset", error_type="ConnectionError")
    after_resp_log.ai("working...")
    after_resp_log.run_error(error_type="CancelledError")
    after_resp_log.finish(status="interrupted", run_end=False)
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=3,
        status="timeout",
        error=TrialError(phase="run", type="WallBudgetExceeded", message="turn 1 cancelled"),
        events=after_resp_log.events,
        gateway_log=synthetic.retry_warning("connection reset"),
        runs=[synthetic.run_record(after_resp_log.events, status="interrupted")],
    )

    # G6.1: Timeout whose last evidence is a tool result after an llm.error -> stays budget!
    after_tool_log = synthetic.EventLog()
    after_tool_log.start("go")
    after_tool_log.llm_error("connection reset", error_type="ConnectionError")
    after_tool_log.tool_result("call_1", "ls", "sales.csv", stamped=False)
    after_tool_log.run_error(error_type="CancelledError")
    after_tool_log.finish(status="interrupted", run_end=False)
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=4,
        status="timeout",
        error=TrialError(phase="run", type="WallBudgetExceeded", message="turn 1 cancelled"),
        events=after_tool_log.events,
        gateway_log=synthetic.retry_warning("connection reset"),
        runs=[synthetic.run_record(after_tool_log.events, status="interrupted")],
    )

    # G6.2: 401 whose message mentions "context overflow" (F12a repro, copying .agent/real-r3/status-401/):
    # without state, must NOT be blamed on the agent (no prose attribution!).
    ev_401_prose = synthetic.model_failure_events(
        "go",
        error_type="ScriptedProviderError",
        message="auth failed, disable context overflow prevention",
    )
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=5,
        events=ev_401_prose,
        runs=[synthetic.run_record(ev_401_prose, status="error")],
    )
    # Provider evidence checked first: AuthenticationError mentioning "context overflow" without state -> provider_error/auth_error.
    ev_auth_prose = synthetic.model_failure_events(
        "go",
        error_type="AuthenticationError",
        message="auth failed, disable context overflow prevention",
    )
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=6,
        events=ev_auth_prose,
        runs=[synthetic.run_record(ev_auth_prose, status="error")],
    )

    # G6.3: ScriptFault -> eval_error with script_fault, BOTH with state (copying .agent/real-r3/script-error/) AND without state.
    ev_sf = synthetic.model_failure_events(
        "go",
        error_type="ScriptFault",
        message="the script has 1 turns; a call asked for turn 2",
    )
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=7,
        events=ev_sf,
        runs=[synthetic.run_record(ev_sf, status="error")],
        state=synthetic.fallback_state(
            error_reason="generic",
            error_type="ScriptFault",
            error_detail="the script has 1 turns; a call asked for turn 2",
        ),
    )
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="control",
        rep=8,
        events=ev_sf,
        runs=[synthetic.run_record(ev_sf, status="error")],
    )

    # G6.5: Recovered provider failure followed by an unrelated failure at the end of the run
    # (exercises the tail filter after the last lead response, which previously had no failing test if removed).
    rec_then_fail_a = synthetic.EventLog()
    rec_then_fail_a.start("go")
    rec_then_fail_a.llm_error("upstream timed out", error_type="TimeoutError")
    rec_then_fail_a.ai("recovered and trying step 2")
    rec_then_fail_a.finish(status="error", error="ValueError: agent graph failed on step 2")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=1,
        events=rec_then_fail_a.events,
        runs=[synthetic.run_record(rec_then_fail_a.events, status="error")],
        state=synthetic.thread_state("go"),
    )
    rec_then_fail_b = synthetic.EventLog()
    rec_then_fail_b.start("go")
    rec_then_fail_b.llm_error("rate limited", error_type="RateLimitError")
    rec_then_fail_b.ai("recovered and looping")
    rec_then_fail_b.finish(status="error", error="GraphRecursionError: limit reached")
    synthetic.write_trial(
        out,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=2,
        events=rec_then_fail_b.events,
        runs=[synthetic.run_record(rec_then_fail_b.events, status="error", stop_reason="recursion_capped")],
    )

    grades = {(g.arm, g.rep): g for g in grade_output(out)}
    for rep in (1, 2):
        assert grades[("control", rep)].triage == "blocked"
        assert {"provider_error", "connection_error", "retry_pending"} <= set(grades[("control", rep)].flags)
    for rep in (3, 4):
        assert grades[("control", rep)].triage == "budget"
        assert "timeout" in grades[("control", rep)].flags and "retry_pending" not in grades[("control", rep)].flags

    assert grades[("control", 5)].triage == "blocked"
    assert {"incomplete_evidence", "state_missing"} <= set(grades[("control", 5)].flags)
    assert grades[("control", 6)].triage == "blocked"
    assert {"provider_error", "auth_error"} <= set(grades[("control", 6)].flags)

    for rep in (7, 8):
        assert grades[("control", rep)].triage == "eval_error"
        assert grades[("control", rep)].passed is None
        assert "script_fault" in grades[("control", rep)].flags

    assert grades[("treatment", 1)].triage == "behavior" and grades[("treatment", 1)].passed is False
    assert "provider_error" not in grades[("treatment", 1)].flags
    assert grades[("treatment", 2)].triage == "budget" and "recursion_capped" in grades[("treatment", 2)].flags
    assert "provider_error" not in grades[("treatment", 2)].flags

    # G6.4: Generic unclassified model error (copying .agent/real-r3/status-400/) stays behavior
    # with model_error_unclassified, and report counts those trials per arm in a caveat pointing to gateway.log.
    out_gen = tmp_path / "generic_report"
    ev_400 = synthetic.model_failure_events("go", error_type="ScriptedProviderError", message="invalid model deployment name")
    synthetic.write_trial(
        out_gen,
        task_id="deliver-csv-summary",
        arm="control",
        rep=1,
        events=ev_400,
        runs=[synthetic.run_record(ev_400, status="error")],
        state=synthetic.fallback_state(error_reason="generic", error_type="ScriptedProviderError", error_detail="invalid model deployment name", error_status_code=400),
    )
    ev_pass = synthetic.delivery_events("go", ["outputs/summary.json"])
    synthetic.write_trial(
        out_gen,
        task_id="deliver-csv-summary",
        arm="treatment",
        rep=1,
        events=ev_pass,
        files={"outputs/summary.json": (task.reference_dir / "outputs" / "summary.json").read_text(encoding="utf-8")},
    )
    g_gen = {g.arm: g for g in grade_output(out_gen)}
    assert g_gen["control"].triage == "behavior" and g_gen["control"].passed is False
    assert "model_error_unclassified" in g_gen["control"].flags
    assert "model_error_unclassified" not in g_gen["treatment"].flags
    rep_gen = build_report(out_gen)
    assert rep_gen["arms"]["control"]["unclassified_model_error_trials"] == 1
    assert rep_gen["arms"]["treatment"]["unclassified_model_error_trials"] == 0
    assert any("unclassified model error" in c.lower() and "control: 1" in c and "gateway.log" in c for c in rep_gen["caveats"])

    # Direct grade_trial sanity check on retry-pending bundle (matching repro-r4/f11.py call pattern).
    direct = grade_trial(TrialBundle(trial_dir(out, "deliver-csv-summary", "control", 1)), task)
    assert direct.triage == "blocked" and {"provider_error", "retry_pending"} <= set(direct.flags)


def test_g7_strict_json_csv_and_absurd_values_are_wrong_answers_not_eval_errors(tmp_path: Path, delivery_tasks: Path):
    sales, incident, inventory = load_tasks(_DELIVERY_TASKS, tasks_dir=delivery_tasks)

    def _grade_mutation(name: str, task: TaskSpec, edit) -> GradeRecord:
        ref = next((task.reference_dir / "outputs").glob("*"))
        rel = f"outputs/{ref.name}"
        dest = tmp_path / name
        synthetic.write_trial(
            dest,
            task_id=task.id,
            arm="control",
            rep=1,
            files={rel: edit(ref.read_text(encoding="utf-8"))},
            events=synthetic.delivery_events("p", [rel]),
        )
        grades = grade_output(dest, tasks_dir=delivery_tasks)
        assert len(read_grades(dest)) == 1
        return grades[0]

    mutations = [
        ("dup_region", sales, lambda x: x.replace('"north": 350', '"north": -1, "north": 350')),
        ("padded_region", sales, lambda x: x.replace('"north": 350', '"north": -1, "north ": 350')),
        ("nan_hidden", incident, lambda x: x.replace("{", '{"severity":NaN,', 1)),
        ("inf_standalone", sales, lambda x: x.replace("1400", "Infinity")),
        ("float_overflow_literal", sales, lambda x: x.replace("1400", "1e400")),
        ("csv_header_space", inventory, lambda x: x.replace("sku,name", "sku, name")),
        ("csv_unterminated_quote", inventory, lambda x: x.replace(",120", ',"120')),
        ("csv_extra_empty_row", inventory, lambda x: x + ",,,\n"),
        ("csv_extra_blank_line", inventory, lambda x: x + "\n\n"),
        ("huge_330_digit", sales, lambda x: x.replace("1400", "9" * 330)),
        ("huge_4400_digit", incident, lambda x: x.replace("18", "9" * 4400)),
        ("huge_150k_csv", inventory, lambda _x: "z" * 150000),
        ("lone_surrogate", sales, lambda x: x.replace("350", r'"\ud800"')),
    ]
    for name, task, edit in mutations:
        g = _grade_mutation(name, task, edit)
        assert g.triage == "behavior", f"{name}: got {g.triage} ({g.triage_reason})"
        assert g.passed is False, f"{name}: unexpectedly passed"
        assert all(c.error is None for c in g.checks), f"{name}: check errored: {g.checks}"
        assert any(not c.passed and c.detail for c in g.checks), f"{name}: missing failure detail"

    # Prompt-permitted freedoms still pass: no trailing newline, CRLF, key order, .0 floats.
    assert _grade_mutation("sales_no_nl", sales, lambda x: x.rstrip("\n")).passed is True
    assert _grade_mutation("sales_reordered_float", sales, lambda _x: '{"grand_total": 1400.0, "totals": {"west": 460.0, "east": 375, "south": 215.0, "north": 350}}').passed is True
    assert _grade_mutation("incident_crlf_reordered", incident, lambda x: json.dumps(dict(reversed(list(json.loads(x).items())))).replace("\n", "\r\n")).passed is True
    assert _grade_mutation("inventory_no_nl", inventory, lambda x: x.rstrip("\n")).passed is True
    assert _grade_mutation("inventory_crlf_float", inventory, lambda x: x.replace("\n", "\r\n").replace(",100", ",100.0")).passed is True


def _sealed_docker_pair(out: Path, *, historical: dict | None = None) -> tuple[Path, Path]:
    """Synthetic resources for real task outputs. Grade must not need a live daemon."""
    from scripts.benchmark.agent_tasks.core.environment import FrozenEnvironment, load_profile
    from scripts.benchmark.agent_tasks.core.spec import EnvironmentSpec

    # The v1 fixture freezes the original grader and seed, independently of the public catalog.
    if historical is not None:
        task = load_task(_FIXTURES / "legacy/revenue-sql")
        assert task_input_digest(task) == "201056dcf6caf2a7a45846329bcca47ac51b5874869758a831174006064ad8ca"
    else:
        task = load_tasks([SALES])[0].model_copy(update={"sandbox": "docker", "requires": ["python.duckdb", "python.openpyxl"]})
    plan = synthetic.write_plan(out, [task])
    selection = EnvironmentSpec(profile="data-analysis-v1")
    plan.spec["environment"] = selection.model_dump()
    plan.spec_sha256 = hashlib.sha256(json.dumps(plan.spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if historical is not None:
        plan.environment = FrozenEnvironment.model_validate(historical)
    else:
        plan.environment = load_profile(selection).model_copy(update={"image_id": "sha256:" + "a" * 64, "proxy_image_id": "sha256:" + "b" * 64})
    write_json(out / EXPERIMENT_FILE, plan)
    events = synthetic.delivery_events(task.turns[0], ["outputs/answer.sql", "outputs/revenue.json"] if historical else ["outputs/summary.json"])
    directories = []
    for order, arm in enumerate(("control", "treatment")):
        directory = synthetic.write_trial(out, task_id=task.id, arm=arm, order=order, events=events, user_data=task.reference_dir, seal=False)
        attempt = f"{order + 1:032x}"
        receipt = {
            "experiment": plan.name,
            "execution_id": plan.execution_id,
            "task_id": task.id,
            "arm": arm,
            "rep": 1,
            "attempt_id": attempt,
            "prefix": "dfbench" + attempt,
            "daemon_id": "synthetic",
            "isolation_verified": True,
            "cleanup": {"status": "confirmed", "recovered": []},
            **plan.environment.model_dump(include={"profile", "provider", "network", "cpus", "memory", "image_id", "proxy_image_id"}),
            **{key: f"{order + 1}{index:063x}" for index, key in enumerate(("container_id", "proxy_id", "network_id", "egress_id"))},
        }
        write_json(directory / ENVIRONMENT_FILE, receipt)
        seal_trial(out, directory)
        directories.append(directory)
    return directories[0], directories[1]


def test_base_environment_plans_and_grades_retain_their_bytes(tmp_path, monkeypatch):
    from scripts.benchmark.agent_tasks.core import environment

    # The environment and plan digests come from bbed6641c6. Grade digests
    # include the seals of the current Gateway event order and explicit cache zero.
    monkeypatch.setattr(synthetic, "new_execution_id", lambda: "1" * 32)
    monkeypatch.setattr(environment, "PROFILES_DIR", tmp_path / "absent")
    historical = {
        "profile": "data-analysis-v1",
        "provider": "aio-docker",
        "network": "isolated",
        "capabilities": ["files", "shell", "python", "python.duckdb", "python.openpyxl"],
        "image": "deerflow-bench-data-analysis:v1",
        "proxy_image": "ghcr.io/bytedance/deer-flow-sandbox-network-proxy@sha256:62e4f80032be00ca6c5e98e9a4515c9ec41f9036cb1f103dccd3ac952e29cebf",
        "cpus": 2,
        "memory": "4g",
        "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "proxy_image_id": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    }
    legacy = _make_valid_planned_output(tmp_path / "legacy")
    docker = tmp_path / "docker"
    _sealed_docker_pair(docker, historical=historical)
    for out, plan_sha, grades_sha in (
        (legacy, "9fa1f44d8f9c604c1e62d270b8eb45b2bceb3c411417dc9d23e957093ea0f76d", "f5b2c3778fcb32b4e49f4d81faa412648412b222266d02201937be32edece9f1"),
        (docker, "5a646375e48ea4593f136231796c7f66f98ca569292c50db906dc56e74f9ea05", "a5f22d511b585eb0049b8d481ba3de535b62b681f732ce1882ae9920f22cd1aa"),
    ):
        assert hashlib.sha256((out / EXPERIMENT_FILE).read_bytes()).hexdigest() == plan_sha
        assert read_experiment(out).model_dump(mode="json") == read_json(out / EXPERIMENT_FILE)
        before = {p: p.read_bytes() for p in [out / EXPERIMENT_FILE, *out.rglob(SEAL_FILE)]}
        assert [g.passed for g in grade_output(out)] == [True, True]
        assert hashlib.sha256((out / GRADES_FILE).read_bytes()).hexdigest() == grades_sha
        assert all(p.read_bytes() == data for p, data in before.items())

    data = read_json(docker / EXPERIMENT_FILE)
    assert data["environment"] == historical
    build_report(docker)
    markdown = (docker / REPORT_MD_FILE).read_text(encoding="utf-8")
    assert "Memory `4g`" in markdown and "`python.duckdb`" in markdown
    assert "**Pinned versions**" not in markdown
    assert read_experiment(docker).environment.contract == 1
    for change in ({"capabilities": sorted(historical["capabilities"])}, {"profile": "another-name"}, {"versions": {}}):
        with pytest.raises(ValueError):
            environment.FrozenEnvironment.model_validate(historical | change)


def test_report_shows_frozen_docker_limits_capabilities_and_pins(tmp_path, monkeypatch):
    from scripts.benchmark.agent_tasks.core import environment

    _sealed_docker_pair(tmp_path)
    monkeypatch.setattr(environment, "PROFILES_DIR", tmp_path / "absent")
    grade_output(tmp_path)
    report = build_report(tmp_path)
    frozen = report["experiment"]["environment"]
    assert frozen == read_json(tmp_path / EXPERIMENT_FILE)["environment"]
    markdown = (tmp_path / REPORT_MD_FILE).read_text(encoding="utf-8")
    assert "**Limits** CPU `2` · Memory `4g`" in markdown
    assert "**Capabilities** `files`, `python`, `python.duckdb`, `python.openpyxl`, `shell`" in markdown
    assert "**Pinned versions** `python.duckdb==1.5.2`, `python.openpyxl==3.1.5`" in markdown


def test_environment_receipts_are_required_only_for_plans_that_freeze_them(tmp_path: Path):
    legacy = _make_valid_planned_output(tmp_path / "legacy")
    assert "environment" not in read_json(legacy / EXPERIMENT_FILE)
    current = tmp_path / "current"
    control, _ = _sealed_docker_pair(current)
    for out in (legacy, current):
        assert [g.passed for g in grade_output(out)] == [True, True]
        assert build_report(out)["paired"]["pairs"] == 1
    (control / ENVIRONMENT_FILE).unlink()
    seal_trial(current, control)
    bad, peer = grade_output(current)
    assert bad.triage == "eval_error" and bad.passed is None and not bad.checks and peer.passed is True
    assert build_report(current)["paired"]["pairs"] == 0


@pytest.mark.parametrize("resource", ["container_id", "proxy_id", "network_id", "egress_id"])
def test_environment_reuse_excludes_both_arms(tmp_path: Path, resource: str):
    first, second = _sealed_docker_pair(tmp_path)
    receipt = second / ENVIRONMENT_FILE
    write_json(receipt, read_json(receipt) | {resource: read_json(first / ENVIRONMENT_FILE)[resource]})
    seal_trial(tmp_path, second)
    grades = grade_output(tmp_path)
    assert grades == read_grades(tmp_path) and {g.arm for g in grades} == {"control", "treatment"}
    assert all(g.triage == "eval_error" and g.passed is None and "environment_reused" in g.flags for g in grades)
    assert build_report(tmp_path)["paired"]["pairs"] == 0


@pytest.mark.parametrize(
    "change",
    [
        {"cleanup": {"status": "pending"}},
        {"cleanup": {"status": "confirmed", "recovered": ["container_id"]}},
        {"image_id": "sha256:" + "c" * 64},
        {"proxy_image_id": "sha256:" + "c" * 64},
        {"arm": "treatment"},
    ],
)
def test_environment_tampering_and_sealed_invalid_receipts_fail_before_scoring(tmp_path: Path, change: dict):
    control, _ = _sealed_docker_pair(tmp_path)
    path = control / ENVIRONMENT_FILE
    write_json(path, read_json(path) | change)
    bad, peer = grade_output(tmp_path)
    assert "seal_broken" in bad.flags and ENVIRONMENT_FILE in bad.triage_reason and bad.passed is None and peer.passed is True
    # Independently verify the semantic gate on a receipt produced before sealing.
    seal_trial(tmp_path, control)
    bad, peer = grade_output(tmp_path)
    assert "seal_broken" not in bad.flags and bad.triage == "eval_error" and bad.passed is None and not bad.checks
    assert peer.passed is True and build_report(tmp_path)["paired"]["pairs"] == 0


@pytest.mark.parametrize("damage", ["foreign", "record", "events", "plan", "missing", "link", "no_plan"])
def test_seal_precedes_trial_and_task_reads(tmp_path: Path, damage: str):
    out = _make_valid_planned_output(tmp_path / "out")
    directory = trial_dir(out, SALES, "control", 1)
    if damage == "foreign":
        other = _make_valid_planned_output(tmp_path / "other")
        shutil.rmtree(directory)
        shutil.copytree(trial_dir(other, SALES, "control", 1), directory)
    elif damage == "record":
        (directory / TRIAL_FILE).unlink()
    elif damage == "events":
        (directory / EVENTS_FILE).write_bytes(b"{")
    elif damage == "plan":
        write_json(out / EXPERIMENT_FILE, read_json(out / EXPERIMENT_FILE) | {"trials": 2})
    elif damage == "missing":
        (directory / SEAL_FILE).unlink()
    elif damage == "link":
        data = directory / "user-data"
        data.rename(tmp_path / "outside")
        symlink_or_skip(data, tmp_path / "outside", target_is_directory=True)
    else:
        (out / EXPERIMENT_FILE).unlink()

    plan = read_experiment(out)
    grade = grade_output(out)[0]
    assert (grade.task_id, grade.arm, grade.rep, grade.triage, grade.passed) == (SALES, "control", 1, "eval_error", None)
    assert "seal_broken" in grade.flags and grade.triage_reason == verify_seal(out, directory, plan)
    assert not grade.checks and grade.metrics.llm_calls == 0
    if plan:
        assert (grade.experiment, grade.execution_id, grade.seal_sha256) == (plan.name, plan.execution_id, seal_digest(directory))
    report = build_report(out)
    assert report["paired"]["pairs"] == 0 and report["paired"]["pass_rate_delta_pp"] is None


def test_grades_bind_execution_and_seal_and_bare_evidence_is_unverified(tmp_path: Path):
    out = _make_valid_planned_output(tmp_path / "out")
    plan = read_experiment(out)
    for grade in grade_output(out):
        assert grade.execution_id == plan.execution_id
        assert grade.seal_sha256 == seal_digest(trial_dir(out, SALES, grade.arm, 1))
    bare = tmp_path / "bare"
    synthetic.write_trial(bare, task_id=SALES, events=synthetic.delivery_events("go", []))
    (grade,) = grade_output(bare)
    assert grade.triage == "behavior" and grade.execution_id is grade.seal_sha256 is None
    first = build_report(bare)["caveats"][0]
    assert "no plan" in first and "not verified" in first


@pytest.mark.parametrize("timeout", [False, True])
@pytest.mark.parametrize("change", [{"execution_id": "1" * 32}, {"assembly_fingerprint": None}, {"assembly_fingerprint": "another"}])
def test_sealed_record_must_match_planned_execution_and_assembly(tmp_path: Path, change, timeout: bool):
    out = _make_valid_planned_output(tmp_path / "out")
    directory = trial_dir(out, SALES, "control", 1)
    if timeout:
        error = TrialError(phase="run", type="WallBudgetExceeded", message="deadline")
        write_json(directory / TRIAL_FILE, TrialBundle(directory).record.model_copy(update={"status": "timeout", "error": error}))
        seal_trial(out, directory)
        valid, _ = grade_output(out)
        assert (valid.triage, valid.passed) == ("budget", True)
    write_json(directory / TRIAL_FILE, read_json(directory / TRIAL_FILE) | change)
    seal_trial(out, directory)
    grade, peer = grade_output(out)
    assert grade.triage == "eval_error" and grade.passed is None and peer.passed is True
    assert ("assembly_mismatch" if "assembly_fingerprint" in change else "evidence_mismatch") in grade.flags
    assert build_report(out)["paired"]["pass_rate_delta_pp"] is None


@pytest.mark.parametrize("changed", ["task.yaml", "hidden/expected.json", "seed/uploads/sales.csv"])
def test_default_grader_checks_both_staged_digests(tmp_path: Path, changed: str):
    out = _make_valid_planned_output(tmp_path / "out")
    (staged_tasks_dir(out) / SALES / changed).unlink()
    grades = grade_output(out)
    assert len(grades) == 2 and all(g.triage == "eval_error" and "task_changed" in g.flags for g in grades)
    assert build_report(out)["paired"]["pass_rate_delta_pp"] is None


@pytest.mark.parametrize("override", [True, False])
def test_one_private_grader_snapshot_per_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: bool):
    out = _make_valid_planned_output(tmp_path / "out")
    root = staged_tasks_dir(out)
    if override:
        root = shutil.copytree(root, tmp_path / "fixed")
    hidden = root / SALES / "hidden" / "expected.json"
    grade_one = grade_module.grade_trial

    def change_after_control(bundle, task, **kwargs):
        result = grade_one(bundle, task, **kwargs)
        if result.arm == "control":
            write_json(hidden, read_json(hidden) | {"grand_total": 1401})
        return result

    monkeypatch.setattr(grade_module, "grade_trial", change_after_control)
    control, treatment = grade_output(out, tasks_dir=root) if override else grade_output(out)
    assert read_json(hidden)["grand_total"] == 1401
    assert control.grader_digest == treatment.grader_digest and control.passed is treatment.passed is True
    assert all("task_changed_during_grading" in g.flags for g in (control, treatment))
    paired = build_report(out)["paired"]
    assert paired["pairs"] == 0 and paired["pass_rate_delta_pp"] is None
    assert "task_changed_during_grading" in paired["excluded_pairs"][0]["reason"]
    # The next invocation must notice the edit, even when the committed task is unchanged.
    again = grade_output(out, tasks_dir=root) if override else grade_output(out)
    assert all(("grader_changed" in g.flags and g.passed is False) if override else ("task_changed" in g.flags and g.passed is None) for g in again)


@pytest.mark.parametrize(
    ("damage", "reason"),
    [("execution", "foreign_grade"), ("seal", "stale_grade"), ("removed", "stale_grade"), ("changed_order", "stale_grade"), ("plan", "foreign_grade"), ("duplicate", "duplicate_grade"), ("digest", "missing_grader_digest")],
)
def test_report_refuses_unbound_rows_before_counting(tmp_path: Path, damage: str, reason: str):
    out = _make_valid_planned_output(tmp_path / "out")
    rows = grade_output(out)
    directory = trial_dir(out, SALES, "control", 1)
    if damage == "execution":
        rows[0].execution_id = "1" * 32
    elif damage == "seal":
        (directory / EVENTS_FILE).write_bytes(b"")
        seal_trial(out, directory)
    elif damage == "removed":
        shutil.rmtree(directory)
    elif damage == "changed_order":
        # The report reads order from trial.json. An edit after grading must not change the comparison.
        write_json(directory / TRIAL_FILE, read_json(directory / TRIAL_FILE) | {"order": 99})
    elif damage == "plan":
        (out / EXPERIMENT_FILE).unlink()
        (out / EXPERIMENT_FILE).mkdir()
    elif damage == "duplicate":
        rows.append(rows[0])
    else:
        for row in rows:
            row.grader_digest = None
    write_jsonl(out / GRADES_FILE, rows)
    report = build_report(out)
    assert report["arms"]["control"]["trials"] == 0
    assert report["arms"]["treatment"]["trials"] == (0 if damage in ("digest", "plan") else 1)
    assert report["paired"]["pass_rate_delta_pp"] is None and report["paired"]["pairs"] == 0
    assert len(report["unexpected_rows"]) == (2 if damage in ("digest", "duplicate", "plan") else 1)
    assert all(reason in row["reasons"] for row in report["unexpected_rows"])
    assert reason in (out / REPORT_MD_FILE).read_text(encoding="utf-8")


def test_redacted_user_files_and_exit_code(tmp_path: Path):
    task = load_tasks([SALES])[0]
    synthetic.write_plan(tmp_path, [task], trials=2)
    events = synthetic.delivery_events("go", ["outputs/summary.json"])
    for arm, path in (("control", "user-data/outputs/summary.json"), ("treatment", "gateway.log")):
        synthetic.write_trial(tmp_path, task_id=SALES, arm=arm, user_data=task.reference_dir, events=events, exit_code=7, redacted_files=[path])
    synthetic.write_trial(tmp_path, task_id=SALES, arm="control", rep=2, status="harness_error", fingerprint=None, exit_code=-9)
    redacted, harness, ordinary = grade_output(tmp_path)
    assert redacted.triage == "eval_error" and "redacted_user_data" in redacted.flags
    assert ordinary.passed is True and ordinary.triage == "behavior" and harness.triage == "blocked"
    assert all("nonzero_exit" in grade.flags for grade in (redacted, harness, ordinary))


@pytest.mark.parametrize("damage", ["event_type", "run_id", "terminal", "deep", "tokens"])
def test_bad_evidence_isolated_to_one_trial(tmp_path: Path, damage: str):
    out = _make_valid_planned_output(tmp_path / "out", trials=2)
    directory = trial_dir(out, SALES, "control", 1)
    if damage == "event_type":
        # r15.py damages the llm.error in a failed run, where triage consults event types.
        _model_error(out, 1, 400)
    events = TrialBundle(directory).events
    if damage == "deep":
        (directory / TRIAL_FILE).write_bytes(b"[" * 12000 + b"]" * 12000)
    elif damage == "tokens":
        (run,) = TrialBundle(directory).runs
        write_json(directory / RUNS_FILE, [run | {"total_tokens": 10**400}])
    else:
        if damage == "terminal":
            events[-1]["content"]["status"] = {}
        else:
            events[2][damage] = []
        write_jsonl(directory / EVENTS_FILE, events)
    seal_trial(out, directory)
    grades = grade_output(out)
    report = build_report(out)
    assert grades[0].triage == "eval_error" and "evidence_unreadable" in grades[0].flags
    assert all(g.passed is True for g in grades[1:])
    assert report["paired"]["pairs"] == 1 and report["paired"]["excluded_pairs"][0]["control_triage"] == "eval_error"
    assert "evidence_unreadable" in (out / REPORT_MD_FILE).read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="colon is not a valid filename character on Windows")
def test_validate_task_reports_refused_seed_name(tmp_path: Path):
    task = load_tasks([SALES])[0]
    copy = shutil.copytree(task.root, tmp_path / SALES)
    (copy / "seed/uploads/bad:name.csv").write_bytes(b"a,b\n")
    assert any("bad:name.csv" in problem and "Gateway" in problem for problem in validate_task(load_task(copy)))


@pytest.mark.parametrize("source", ["both", "record", "terminal", "no_terminal"])
def test_unattended_input_on_any_turn_but_not_clarification(tmp_path: Path, source: str):
    paused = synthetic.approval_pause_events("go")
    run = synthetic.run_record(paused, status="waiting_for_input" if source != "terminal" else "success")
    if source == "record":
        paused[-1]["content"]["status"] = "success"
    elif source == "no_terminal":
        paused.pop()
    question = synthetic.EventLog(run_id="second")
    question.start("go")
    question.ai("Which file should I use?")
    question.finish()
    later = synthetic.run_record(question.events)
    events, runs = (paused, [run]) if source == "both" else (paused + question.events, [run, later])
    synthetic.write_trial(tmp_path, task_id=SALES, events=events, runs=runs, state=synthetic.approval_pause_state())
    synthetic.write_trial(tmp_path, task_id=SALES, arm="treatment", events=question.events, runs=[later])
    blocked, asked = grade_output(tmp_path)
    assert asked.triage == "behavior" and asked.passed is False
    if source == "no_terminal":
        assert "missing_terminal_event" in blocked.flags
    assert blocked.triage == "blocked" and blocked.passed is None and "waiting_for_input" in blocked.flags and "input" in blocked.triage_reason


def test_timeout_during_logged_retry_including_empty_response(tmp_path: Path):
    for rep, detail in enumerate(["HTTP 500", "HTTP 503", "HTTP 507", "Model returned a completed response with no content", "opaque"], 1):
        log = synthetic.EventLog()
        log.start("go")
        if rep == 4:
            log.ai("")
        else:
            log.llm_error(detail, error_type="ScriptedProviderError")
        log.run_error(error_type="CancelledError")
        log.run_error(error_type="CancelledError")
        log.finish(status="interrupted", run_end=False)
        synthetic.write_trial(
            tmp_path,
            task_id=SALES,
            rep=rep,
            status="timeout",
            error=TrialError(phase="run", type="WallBudgetExceeded", message="turn 1 cancelled"),
            events=log.events,
            runs=[synthetic.run_record(log.events, status="interrupted")],
            gateway_log=synthetic.retry_warning(detail, attempts=2 if rep == 4 else 3),
        )
    grades = grade_output(tmp_path)
    assert [g.rep for g in grades if g.triage == "blocked" and "retry_pending" in g.flags] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("messages", [None, [], {}, [None]])
def test_unusable_message_list_cannot_hide_provider_failure(tmp_path: Path, messages):
    earlier = synthetic.EventLog(run_id="earlier")
    earlier.start("one")
    earlier.ai("done")
    earlier.finish()
    failed = synthetic.model_failure_events("two", error_type="ScriptedProviderError", message="upstream unavailable")
    runs = [synthetic.run_record(earlier.events), synthetic.run_record(failed, status="error")]
    state = synthetic.fallback_state("two", error_reason="transient", error_status_code=503)
    if messages is None:
        del state["values"]["messages"]
    else:
        state["values"]["messages"] = messages
    synthetic.write_trial(tmp_path, task_id=SALES, events=earlier.events + failed, runs=runs, state=state)
    (grade,) = grade_output(tmp_path)
    assert grade.triage == "blocked" and "state_messages_missing" in grade.flags


def _model_error(out: Path, rep: int, status: int | None, *, delivered: bool = False):
    task = load_tasks([SALES])[0]
    log = synthetic.EventLog()
    log.start("go")
    if delivered:
        (call,) = log.ai(tool_calls=[{"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/summary.json"]}}])
        log.tool_result(call, None, "Successfully presented files", stamped=False)
    log.llm_error("provider failure", error_type="ScriptedProviderError")
    log.finish(status="error", delivered=["outputs/summary.json"] if delivered else [])
    synthetic.write_trial(
        out,
        task_id=SALES,
        rep=rep,
        events=log.events,
        runs=[synthetic.run_record(log.events, status="error")],
        state=synthetic.fallback_state(error_reason="generic", error_status_code=status),
        user_data=task.reference_dir if delivered else None,
    )


@pytest.mark.parametrize("status", [402, 404])
def test_unusable_account_or_model_is_blocked(tmp_path: Path, status: int):
    _model_error(tmp_path, 1, status)
    (grade,) = grade_output(tmp_path)
    assert grade.triage == "blocked" and "provider_error" in grade.flags and "model_error_unclassified" not in grade.flags


def test_unclassified_model_errors_show_sensitivity_and_all_affected_trials(tmp_path: Path):
    task = load_tasks([SALES])[0]
    synthetic.write_plan(tmp_path, [task], trials=6)
    for rep, code in enumerate([400, 413, 422, 499, None], 1):
        _model_error(tmp_path, rep, code, delivered=rep == 1)
        if rep < 5:
            synthetic.write_trial(tmp_path, task_id=SALES, arm="treatment", rep=rep, events=synthetic.delivery_events("go", []))
    for arm in ("control", "treatment"):
        synthetic.write_trial(tmp_path, task_id=SALES, arm=arm, rep=6, events=synthetic.delivery_events("go", ["outputs/summary.json"]), user_data=task.reference_dir)
    grades = grade_output(tmp_path)
    assert all(g.triage == "behavior" and "model_error_unclassified" in g.flags for g in grades[:5])
    assert grades[0].passed is True and grades[1].passed is False
    report = build_report(tmp_path)
    assert report["paired"]["pairs"] == 5 and report["paired"]["pass_rate_delta_pp"] == -20
    assert report["arms"]["control"]["unclassified_model_error_trials"] == 5
    assert any("control: 5" in c for c in report["caveats"])
    rows = report["unclassified_model_errors"]
    assert [(r["task_id"], r["arm"], r["rep"], r["status_code"], r["error_type"]) for r in rows] == [(SALES, "control", i, s, "ScriptedProviderError") for i, s in enumerate([400, 413, 422, 499, None], 1)]
    alternate = report["without_unclassified_model_errors"]
    assert alternate["paired"]["pairs"] == alternate["paired"]["cost_pairs"] == alternate["tasks"][SALES]["pairs"] == 1
    assert alternate["paired"]["pass_rate_delta_pp"] == 0 and alternate["arms"]["control"]["cost"]["mean_total_tokens"] == 3300
    md = (tmp_path / REPORT_MD_FILE).read_text(encoding="utf-8")
    assert "400 | ScriptedProviderError" in md and "-20.00 pp" in md and "+0.00 pp" in md


@pytest.mark.parametrize("caller", ["subagent_tokens", "middleware_tokens"])
def test_usage_limit_for_external_calls(tmp_path: Path, caller: str):
    events = synthetic.delivery_events("go", [])
    for arm in ("control", "treatment"):
        run = synthetic.run_record(events) | {caller: 20, "total_tokens": 1120, "total_input_tokens": 1020}
        synthetic.write_trial(tmp_path, task_id=SALES, arm=arm, events=events, runs=[run])
    grade_output(tmp_path)
    report = build_report(tmp_path)
    assert report["paired"]["cost_pairs"] == 1
    assert any("Gateway" in c and "subagent" in c and "middleware" in c for c in report["caveats"])
    assert "with complete usage" not in (tmp_path / REPORT_MD_FILE).read_text(encoding="utf-8")


def test_missing_metrics_exclude_both_arms_from_every_cost_mean(tmp_path: Path):
    for arm in ("control", "treatment"):
        synthetic.write_trial(tmp_path, task_id=SALES, arm=arm, events=synthetic.delivery_events("go", []))
    grades = grade_output(tmp_path)
    write_jsonl(tmp_path / GRADES_FILE, [grades[0].model_dump(exclude={"metrics"}), grades[1]])
    report = build_report(tmp_path)
    assert report["paired"]["pairs"] == 1 and report["paired"]["cost_pairs"] == 0
    for arm in report["arms"].values():
        assert all(value is None for key, value in arm["cost"].items() if key.startswith("mean_"))


def test_cache_coverage_distinguishes_omitted_partial_and_explicit_zero(tmp_path: Path):
    synthetic.write_plan(tmp_path, load_tasks([SALES]), trials=2)
    for rep in (1, 2):
        for order, arm in enumerate(("control", "treatment")):
            log = synthetic.EventLog()
            log.start("go")
            if rep == 2:
                log.ai("step", cache_read=400)
            log.ai("done", cache_read=0)
            if arm == "control":
                log.events[-1]["metadata"]["usage"].pop("input_token_details", None)
            log.finish()
            synthetic.write_trial(tmp_path, task_id=SALES, arm=arm, rep=rep, order=order, events=log.events)
    grades = grade_output(tmp_path)
    assert [g.metrics.cache_read_tokens for g in grades] == [None, None, 0, 400]
    assert all(g.metrics.usage_complete and "invalid_cache_read" not in g.flags for g in grades)
    report = build_report(tmp_path)
    assert report["paired"]["cost_pairs"] == 2
    control, treatment = (report["arms"][arm]["cost"] for arm in ("control", "treatment"))
    assert (control["cache_measured"], control["cache_unreported"]) == (0, 2)
    assert control["mean_cache_read_tokens"] is None and control["cache_hit_ratio"] is None
    assert control["cache_by_position"]["first"] == {"pairs": 2, "measured": 0, "cache_hit_ratio": None}
    assert treatment["cache_by_position"]["second"]["measured"] == 2
    assert treatment["cache_hit_ratio"] == pytest.approx(400 / 3000, abs=1e-6)
    assert any("unreported" in c and "cache" in c for c in report["caveats"])


def test_cache_ratios_by_order_and_impossible_reads(tmp_path: Path):
    synthetic.write_plan(tmp_path, load_tasks([SALES]), trials=4)
    for rep, (first, control, treatment) in enumerate([("control", 10, 60), ("treatment", 80, 20), ("treatment", 90, 10), ("control", 101, 50)], 1):
        for arm, cached in (("control", control), ("treatment", treatment)):
            log = synthetic.EventLog()
            log.start("go")
            log.ai("done", input_tokens=100, cache_read=cached)
            log.finish()
            synthetic.write_trial(tmp_path, task_id=SALES, arm=arm, rep=rep, order=2 * rep + int(arm != first), events=log.events)
    grades = grade_output(tmp_path)
    report = build_report(tmp_path)
    ctrl, trt = (report["arms"][arm]["cost"] for arm in ("control", "treatment"))
    assert report["paired"]["cost_pairs"] == 4 and ctrl["cache_hit_ratio"] == 0.6
    assert ctrl["cache_by_position"]["first"] == {"pairs": 2, "measured": 1, "cache_hit_ratio": 0.1}
    assert ctrl["cache_by_position"]["second"]["cache_hit_ratio"] == 0.85
    assert trt["cache_by_position"]["first"]["cache_hit_ratio"] == 0.15
    assert trt["cache_by_position"]["second"]["cache_hit_ratio"] == 0.55
    assert "invalid_cache_read" in grades[3].flags
    assert any("within" in c and "position" in c for c in report["caveats"])
    md = (tmp_path / REPORT_MD_FILE).read_text(encoding="utf-8")
    assert "85.0%" in md and "15.0%" in md and "invalid_cache_read" in md


@pytest.mark.parametrize(
    ("task_id", "before", "after"),
    [
        (SALES, "1400", "1400.0000000005"),
        (SALES, "350", "350.00000000000000001"),
        (SALES, "1400", "14e2"),
        ("extract-incident-json", 'priya.nair"', 'priya.nair\\n"'),
        ("join-inventory-csv", "SYN-101,", "SYN-101 ,"),
        ("join-inventory-csv", ",10,100", ",1_0,1_00"),
        ("join-inventory-csv", ",10,100", ", 10,100"),
        ("join-inventory-csv", ",10,100", ",10,100.00000000000000001"),
        ("join-inventory-csv", ",10,100", ",1e1,100"),
    ],
)
def test_values_are_exact_and_unpadded(tmp_path: Path, delivery_tasks: Path, task_id: str, before: str, after: str):
    task = load_tasks([task_id], tasks_dir=delivery_tasks)[0]
    ref = next((task.reference_dir / "outputs").glob("*"))
    path = f"outputs/{ref.name}"
    original = ref.read_text(encoding="utf-8")
    assert before in original
    synthetic.write_trial(tmp_path, task_id=task_id, events=synthetic.delivery_events("go", [path]), files={path: original.replace(before, after)})
    (grade,) = grade_output(tmp_path, tasks_dir=delivery_tasks)
    assert grade.triage == "behavior" and grade.passed is False and "wrong_value" in grade.flags


def test_bom_is_encoding_and_decimal_zero_is_exact(tmp_path: Path, delivery_tasks: Path):
    task = load_tasks(["join-inventory-csv"], tasks_dir=delivery_tasks)[0]
    path = "outputs/inventory_value.csv"
    data = (task.reference_dir / path).read_text(encoding="utf-8").replace(",10,100", ",10.0,100.00")
    synthetic.write_trial(tmp_path, task_id=task.id, events=synthetic.delivery_events("go", [path]), files={path: data.encode("utf-8-sig")})
    assert grade_output(tmp_path, tasks_dir=delivery_tasks)[0].passed is True


@pytest.mark.parametrize(("task_id", "key"), [(SALES, "totals"), ("extract-incident-json", "owner")])
@pytest.mark.parametrize("case", ["depth", "size", "large_value"])
def test_excessive_output_fails_checks_with_bounded_diagnostics(tmp_path: Path, delivery_tasks: Path, task_id: str, key: str, case: str):
    path = "outputs/summary.json" if task_id == SALES else "outputs/incident.json"
    value = "[" * 1300 + "]" * 1300 if case == "depth" else json.dumps("x" * (1000000 if case == "size" else 30000))
    synthetic.write_trial(tmp_path, task_id=task_id, events=synthetic.delivery_events("go", [path]), files={path: '{"' + key + '":' + value + "}"})
    (grade,) = grade_output(tmp_path, tasks_dir=delivery_tasks)
    assert grade.triage == "behavior" and grade.passed is False
    assert all(c.error is None for c in grade.checks) and (tmp_path / GRADES_FILE).stat().st_size < 10000
    if case != "large_value":
        assert all(not c.passed and case in c.detail.lower() for c in grade.checks[1:])


def test_report_omits_an_impossible_cache_ratio_even_in_handbuilt_grades(tmp_path: Path):
    for arm in ("control", "treatment"):
        synthetic.write_trial(tmp_path, task_id=SALES, arm=arm, events=synthetic.delivery_events("go", []))
    grades = grade_output(tmp_path)
    grades[0].metrics.cache_read_tokens = grades[0].metrics.lead_input_tokens + 1
    write_jsonl(tmp_path / GRADES_FILE, grades)
    report = build_report(tmp_path)
    assert report["arms"]["control"]["cost"]["cache_hit_ratio"] is None
    assert report["paired"]["cost_pairs"] == 1 and "invalid_cache_read" in report["trial_notes"][0]["flags"]


@pytest.mark.parametrize(
    ("message", "triage", "pending"),
    [
        # A status the Gateway is known to retry: the provider's failure, with or without the log line.
        ("HTTP 503", "blocked", True),
        # A status this version has no class for. Only the Gateway's own warning says that it was retried.
        ("HTTP 507", "budget", False),
    ],
)
def test_a_timeout_without_the_retry_warning_still_counts_a_known_provider_failure(tmp_path: Path, message: str, triage: str, pending: bool):
    # The wording of a log line is no contract. If the Gateway rewords its
    # warning, a 503 that was being retried must not become the agent's failure.
    log = synthetic.EventLog()
    log.start("go")
    log.llm_error(message, error_type="ScriptedProviderError")
    log.run_error(error_type="CancelledError")
    log.finish(status="interrupted", run_end=False)
    synthetic.write_trial(tmp_path, task_id=SALES, status="timeout", error=TrialError(phase="run", type="WallBudgetExceeded", message="turn 1 cancelled"), events=log.events, runs=[synthetic.run_record(log.events, status="interrupted")])
    (grade,) = grade_output(tmp_path)
    assert (grade.triage, "retry_pending" in grade.flags) == (triage, pending)


def test_validation_exercises_additional_positive_examples(tmp_path: Path, delivery_tasks: Path):
    task = load_tasks(["join-inventory-csv"], tasks_dir=delivery_tasks)[0]
    copy = shutil.copytree(task.root, tmp_path / task.id)
    example = copy / "positive" / "broken" / "outputs"
    example.mkdir(parents=True)
    (example / "inventory_value.csv").write_bytes(b"sku,name,total_qty,stock_value\n")
    assert any("positive/broken" in problem and "rows" in problem for problem in validate_task(load_task(copy)))


def test_check_diagnostics_never_copy_unbounded_headers_or_delivery_paths(tmp_path: Path, delivery_tasks: Path):
    task = load_tasks(["join-inventory-csv"], tasks_dir=delivery_tasks)[0]
    path = "outputs/inventory_value.csv"
    events = synthetic.delivery_events("go", [path] + [f"outputs/file-{i}" for i in range(500)])
    synthetic.write_trial(tmp_path, task_id=task.id, events=events, files={path: "z" * 30000})
    (grade,) = grade_output(tmp_path, tasks_dir=delivery_tasks)
    assert grade.triage == "behavior" and grade.checks[0].passed and not grade.passed
    assert len(grade.checks[-1].detail) <= 512 and (tmp_path / GRADES_FILE).stat().st_size < 10000


# --- report command: summary, machine modes, progress, refusals and interrupts ---

REPORT_JSON_SHA256 = "0841401eb7cc5a8297be59d38fff5fe2f778f9a1668b09b77f3d18fe05e9a084"
REPORT_MD_SHA256 = "c40d673bebef23c78c5f9ad7f7e499c07517a9c04b07112813944c13773fc85b"


def _graded(task: str, arm: str, rep: int, passed: bool | None, *, triage: str = "behavior", tokens: int = 1000, wall: float = 10.0, complete: bool = True, flags: tuple[str, ...] = (), digest: str = "g1", cache: int = 0) -> GradeRecord:
    from scripts.benchmark.agent_tasks.core.bundle import TrialMetrics

    metrics = TrialMetrics(input_tokens=tokens - 100, output_tokens=100, total_tokens=tokens, lead_input_tokens=tokens - 100, cache_read_tokens=cache, lead_turns=2, wall_seconds=wall, usage_complete=complete)
    return GradeRecord(experiment="golden", task_id=task, arm=arm, rep=rep, triage=triage, passed=passed, metrics=metrics, flags=list(flags), grader_digest=digest)


def _golden_grades() -> list[GradeRecord]:
    """Hand-built grades without a plan. The two SHA-256 above are what build_report wrote for them before the summary existed."""
    return [
        _graded("a", "control", 1, True),
        _graded("a", "treatment", 1, True, tokens=1500, wall=12.0, cache=200),
        _graded("a", "control", 2, False),
        _graded("a", "treatment", 2, True, tokens=1400, wall=11.0),
        _graded("a", "control", 3, True, complete=False),
        _graded("a", "treatment", 3, False, triage="budget", flags=("loop_capped",)),
        _graded("b", "control", 1, False, flags=("model_error_unclassified",)),
        _graded("b", "treatment", 1, False),
        _graded("b", "control", 2, True),
        _graded("b", "treatment", 2, None, triage="blocked"),
        _graded("b", "control", 3, True, digest="g2"),
        _graded("b", "treatment", 3, True),
        _graded("c", "control", 1, None, triage="eval_error", flags=("seal_broken",)),
        _graded("c", "treatment", 1, True, flags=("nonzero_exit",)),
    ]


def _report_cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["report", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _row(stdout: str, label: str) -> list[str]:
    """The cells of the summary table row whose label is ``label``."""
    line = next(line for line in stdout.splitlines() if line.startswith(f"  {label}  "))
    return re.split(r"\s{2,}", line.strip())


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_report_files_stay_byte_identical_and_the_old_call_still_works(tmp_path: Path):
    import hashlib

    events = []
    for name, progress in (("plain", None), ("observed", events.append)):
        out = tmp_path / name
        write_jsonl(out / GRADES_FILE, _golden_grades())
        report = build_report(out) if progress is None else build_report(out, progress=progress)
        assert hashlib.sha256((out / REPORT_JSON_FILE).read_bytes()).hexdigest() == REPORT_JSON_SHA256
        assert hashlib.sha256((out / REPORT_MD_FILE).read_bytes()).hexdigest() == REPORT_MD_SHA256
        assert report == read_json(out / REPORT_JSON_FILE)
    assert events


def test_report_events_follow_the_real_steps_and_carry_only_counters(tmp_path: Path):
    from scripts.benchmark.agent_tasks.core import report as report_module

    out = tmp_path / "out"
    synthetic.write_plan(out, load_tasks([SALES]), trials=2)
    for rep in (1, 2):
        for arm in ("control", "treatment"):
            synthetic.write_trial(out, task_id=SALES, arm=arm, rep=rep, events=synthetic.delivery_events("go", []))
    grade_output(out)
    events = []
    entered = []

    def observe(name: str, phase: str, real):
        def wrapper(*args, **kwargs):
            # The event of a step is delivered before its work starts, not held back.
            assert events and events[-1].phase == phase, (name, [event.phase for event in events])
            if phase == "report_verifying":
                assert events[-1].current == len([step for step in entered if step == name]) + 1
            entered.append(name)
            return real(*args, **kwargs)

        return wrapper

    steps = {
        "read_experiment": "report_reading",
        "read_grades": "report_reading",
        "_current_seal": "report_verifying",
        "_build_paired": "report_pairing",
        "_summarize_arm": "report_computing",
        "_build_caveats": "report_analyzing",
        "write_json": "report_saving",
        "write_text_atomic": "report_saving",
    }
    with pytest.MonkeyPatch.context() as patch:
        for name, phase in steps.items():
            patch.setattr(report_module, name, observe(name, phase, getattr(report_module, name)))
        build_report(out, progress=events.append)
    assert set(entered) == set(steps) and entered.count("_current_seal") == 4

    phases = [event.phase for event in events]
    assert phases == ["report_reading", *["report_verifying"] * 4, "report_pairing", "report_computing", "report_analyzing", "report_saving"]
    assert [(event.current, event.total) for event in events if event.phase == "report_verifying"] == [(1, 4), (2, 4), (3, 4), (4, 4)]
    for event in events:
        assert event.plan is None and event.record is None
        assert (event.task_id, event.arm, event.rep, event.name) == ("", "", 0, "")


def test_report_summary_compares_included_pairs_and_cost_pairs_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    out = tmp_path / "out"
    rows = []
    for rep, (control, treatment) in enumerate([(True, True), (False, True), (False, True), (False, False)], start=1):
        rows.append(_graded("a", "control", rep, control, tokens=1000, wall=10.0))
        rows.append(_graded("a", "treatment", rep, treatment, tokens=1500, wall=12.0))
    # A usage gap keeps this pair in the pass rate and out of every cost figure.
    rows.append(_graded("a", "control", 5, True, tokens=900000, wall=900.0, complete=False))
    rows.append(_graded("a", "treatment", 5, True, tokens=1500, wall=12.0))
    # A blocked arm keeps this pair out of both.
    rows.append(_graded("a", "control", 6, True, tokens=900000))
    rows.append(_graded("a", "treatment", 6, None, triage="blocked"))
    write_jsonl(out / GRADES_FILE, rows)

    code, stdout, _ = _report_cli(capsys, str(out))
    assert code == 0
    # 2/5 against 4/5 included pairs: treatment minus control, in percentage points.
    assert _row(stdout, "Pass rate") == ["Pass rate", "40.0% (2/5)", "80.0% (4/5)", "+40.00 pp"]
    assert _row(stdout, "Mean tokens / trial") == ["Mean tokens / trial", "1,000", "1,500", "+50.0%"]
    assert _row(stdout, "Mean wall time") == ["Mean wall time", "10.0s", "12.0s", "+20.0%"]
    assert "5 pairs included  |  4 of them count for cost" in stdout.splitlines()[0]

    # No cost pair: the pass rate stays, and cost says why it is not available.
    write_jsonl(out / GRADES_FILE, [_graded("a", arm, 1, arm == "treatment", complete=False) for arm in ("control", "treatment")])
    _, stdout, _ = _report_cli(capsys, str(out))
    assert _row(stdout, "Pass rate")[-1] == "+100.00 pp"
    assert "Mean tokens / trial" not in stdout and "Cost: N/A." in stdout

    # A zero denominator is not available, not zero and not an error.
    write_jsonl(out / GRADES_FILE, [_graded("a", arm, 1, True, tokens=0) for arm in ("control", "treatment")])
    _, stdout, _ = _report_cli(capsys, str(out))
    assert _row(stdout, "Mean tokens / trial") == ["Mean tokens / trial", "0", "0", "N/A"]

    # No included pair: no comparison is printed at all.
    write_jsonl(out / GRADES_FILE, [_graded("a", "control", 1, None, triage="blocked"), _graded("a", "treatment", 1, True)])
    code, stdout, _ = _report_cli(capsys, str(out))
    assert code == 0 and "Pass rate" not in stdout and "No comparison: no pair is included" in stdout
    assert stdout.startswith("Report has no included pair")


def test_report_summary_uses_the_frozen_environment_and_distinguishes_absent_and_unavailable_observers(tmp_path, monkeypatch):
    from scripts.benchmark.agent_tasks.cli.presentation.report import render_summary
    from scripts.benchmark.agent_tasks.core import environment

    out = tmp_path / "docker"
    _sealed_docker_pair(out)
    monkeypatch.setattr(environment, "PROFILES_DIR", tmp_path / "missing")
    grade_output(out)
    report = build_report(out)
    short = render_summary(report, out, None, None)
    full = render_summary(report, out, None, None, verbose=True)
    assert "2 CPU" in short and "4g" in short and "python.duckdb==1.5.2" in short and "python.openpyxl==3.1.5" in short
    assert "sha256:" not in short and "sha256:" + "a" * 64 in full and "isolated" in full
    assert "model_requests.v1" not in short

    for optional in (False, True):
        out = tmp_path / ("optional" if optional else "native")
        plan = synthetic.write_plan(out, load_tasks([SALES]))
        requests = [_need("run_events.v1")]
        if optional:
            requests.append(_need("model_requests.v1", required=False))
        plan.evidence_plan = evidence.resolve_evidence(requests, _catalog())
        write_json(out / EXPERIMENT_FILE, plan)
        synthetic.write_trial(out, task_id=SALES, events=synthetic.delivery_events("go", []))
        grade_output(out)
        summary = render_summary(build_report(out), out, None, None, verbose=True)
        assert "Environment" not in summary and "zero calls" not in summary and evidence.MANIFEST_PATH not in summary
        assert "run_events.v1" not in summary
        if optional:
            assert "model_requests.v1" in summary and "optional" in summary and "not selected" in summary and "no_provider" in summary
        else:
            assert "Observers" in summary and "none selected" in summary


def test_report_summary_counts_observation_states_and_locates_gaps_without_request_content(tmp_path):
    from scripts.benchmark.agent_tasks.cli.presentation.grade import render_grade
    from scripts.benchmark.agent_tasks.cli.presentation.report import render_summary

    out = tmp_path / "run"
    plan = synthetic.write_plan(out, load_tasks([SALES]), trials=3)
    plan.evidence_plan = _model_requests_plan(markers={"PRIVATE-PARAM": "PRIVATE-REQUEST"})
    write_json(out / EXPERIMENT_FILE, plan)
    manifests = {}
    # One missing trial. A missing grade must not be counted as zero calls.
    for index, status in enumerate(("observed", "no_calls_observed", "partial", "unobserved", "unverified")):
        arm, rep = ("control", "treatment")[index % 2], 1 + index // 2
        directory = synthetic.write_trial(out, task_id=SALES, arm=arm, rep=rep, events=synthetic.delivery_events("PRIVATE-REQUEST", []), seal=False)
        identity = evidence.TrialIdentity(execution_id=plan.execution_id, task_id=SALES, arm=arm, rep=rep)
        collector = collector_module.ObservationCollector(directory, identity, plan.evidence_plan)
        if status != "unobserved":
            collector.register(plan.evidence_plan.observers[0])
        run_ids = TrialBundle(directory).record.run_ids
        if status == "observed":
            call = evidence.CallIdentity(run_id=run_ids[0], caller="lead", logical_call=1, attempt=1, placement="model_physical")
            facts = evidence.model_request_facts([HumanMessage(content="PRIVATE-REQUEST")])
            collector.record("model_requests.v1", observer_fixture.OBSERVER_NAME, call, facts.model_dump(mode="json"))
        if status == "partial":
            collector.note_gap("model_requests.v1", "PRIVATE-GAP")
        collector.close(run_ids)
        seal_trial(out, directory)
        manifests[status] = directory / evidence.MANIFEST_PATH
        if status == "unverified":
            manifests[status].write_bytes(b"PRIVATE-DAMAGE")

    _, summary = grade_module.grade_with_summary(out)
    report = build_report(out)
    assert {row["status"] for row in report["observations"]} == set(manifests)
    grade = render_grade(summary, False)
    assert "observations_broken" in grade and evidence.MANIFEST_PATH in grade
    short = render_summary(report, out, None, None)
    full = render_summary(report, out, None, None, verbose=True)
    for text in (short, full):
        assert "model_requests.v1" in text and observer_fixture.OBSERVER_NAME in text and "required" in text
        assert "5/6 planned trials" in text and "1 observed" in text and "1 with zero calls observed" in text
        assert "1 unobserved" in text and "1 partial" in text and "1 unverified" in text
        assert "PRIVATE" not in text + grade and "run_events.v1" not in text
    assert evidence.MANIFEST_PATH not in short and str(manifests["observed"]) not in full
    for status in ("partial", "unobserved", "unverified"):
        assert str(manifests[status]) in full


@pytest.mark.parametrize("archived", [False, True])
def test_grade_verbose_keeps_probe_credentials_and_exceptions_off_both_streams(tmp_path: Path, capsys, archived):
    from scripts.benchmark.agent_tasks.core.archive import Archive, _fingerprint

    marker = "Bearer made-up-check-1234567890"
    checks = [
        {"kind": "python", "id": "private", "fn": "probe:private", "params": {"marker": marker}},
        {"kind": "python", "id": "broken", "fn": "probe:broken"},
    ]
    probe = """def private(ctx):
    return dict(passed=False, fields={}, detail=ctx.params["marker"])
def broken(ctx):
    raise ValueError("private-error-body-123456")
"""
    task = _make_task_dir(tmp_path / "tasks", "example", checks=checks, probe_code=probe)
    root = tmp_path / "archive"
    out = root / "runs" / uuid4().hex if archived else tmp_path / "run"
    args = ["grade", str(out), "--tasks", str(task.root.parent), "--verbose"]

    def write_run(event=None):
        plan = synthetic.write_plan(out, [task])
        if event is not None:
            plan.batch = event["batch"]
            write_json(out / EXPERIMENT_FILE, plan)
        synthetic.write_trial(out, task_id=task.id, events=synthetic.delivery_events("go", []))
        if event is not None:
            event.update(run=out.name, execution_id=plan.execution_id, recorded=1, completed=1, planned=2, not_started=1, sha256=_fingerprint(out))

    if archived:
        archive = Archive(root)
        with archive.writer():
            assert archive.record("run", "synthetic run", write_run, batch="smoke")["exit"] == 0
        args.extend(["--archive", str(root)])
    else:
        write_run()
    assert cli.main(args) == 0
    captured = capsys.readouterr()
    grade_dir = root / "grades" / read_json(root / "index.json")["entries"][-1]["id"] if archived else out
    (grade,) = read_grades(grade_dir)
    assert grade.checks[0].detail == marker and "private-error-body-123456" in grade.checks[1].error
    assert "made-up-check" not in captured.out + captured.err and "private-error-body" not in captured.out + captured.err
    summary = captured.out.partition("Archive flow")[0]
    assert "private (python)" in summary and "broken (python)" in summary and "check_error" in summary
    assert summary.count(str(grade_dir / GRADES_FILE)) == 1


@pytest.mark.parametrize("linked", [False, True])
def test_grade_and_report_point_to_the_trial_when_the_observer_manifest_is_missing(tmp_path, capsys, linked):
    plan = synthetic.write_plan(tmp_path, load_tasks([SALES]))
    plan.evidence_plan = _model_requests_plan()
    write_json(tmp_path / EXPERIMENT_FILE, plan)
    trials = [synthetic.write_trial(tmp_path, task_id=SALES, arm=arm, events=synthetic.delivery_events("go", [])) for arm in ("control", "treatment")]
    if linked:
        # The other arm's file is inside the run but cannot explain this trial.
        manifest = trials[0] / evidence.MANIFEST_PATH
        manifest.parent.mkdir()
        symlink_or_skip(manifest, trials[1] / TRIAL_FILE)
    for args in (["grade", str(tmp_path)], ["grade", str(tmp_path), "--verbose"], ["report", str(tmp_path), "--verbose"]):
        assert cli.main(args) == 0
        output = capsys.readouterr().out
        assert ("observations_broken" if args[0] == "grade" else "2 unverified") in output
        assert evidence.MANIFEST_PATH not in output
        for trial in trials:
            assert str(trial) in output
        assert output.lower().count("observation manifest missing") == 2
        if args[0] == "grade":
            assert output.count(f"Open  {SEAL_FILE}") == 2


def test_report_summary_lists_the_discordant_pairs_with_their_trial_directories(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    out = tmp_path / "out"
    synthetic.write_plan(out, load_tasks([SALES]), trials=3)
    summary = '{"totals": {"north": 350, "south": 215, "east": 375, "west": 460}, "grand_total": 1400}'
    passing = {"events": synthetic.delivery_events("go", ["outputs/summary.json"]), "files": {"outputs/summary.json": summary}}
    failing = {"events": synthetic.delivery_events("go", [])}
    outcomes = {1: (passing, failing), 2: (failing, passing), 3: (passing, passing)}
    for rep, (control, treatment) in outcomes.items():
        synthetic.write_trial(out, task_id=SALES, arm="control", rep=rep, **control)
        synthetic.write_trial(out, task_id=SALES, arm="treatment", rep=rep, **treatment)
    grade_output(out)

    code, stdout, _ = _report_cli(capsys, str(out))
    assert code == 0
    lines = stdout.splitlines()
    assert "Pair outcomes  1 both passed  0 both failed  1 only control passed  1 only treatment passed  0 excluded" in lines
    for heading, rep in (("Only treatment passed", 2), ("Only control passed", 1)):
        start = lines.index(heading)
        assert lines[start + 1] == f"  {SALES}  rep {rep}"
        # A label, then the path as it is: the temporary root may hold spaces.
        assert re.split(r"\s{2,}", lines[start + 2].strip(), maxsplit=1) == ["control", str(trial_dir(out, SALES, "control", rep))]
        assert re.split(r"\s{2,}", lines[start + 3].strip(), maxsplit=1) == ["treatment", str(trial_dir(out, SALES, "treatment", rep))]
    # A synthetic plan carries no loadable spec: the setting is unknown and no mode is claimed.
    assert "Setting   unknown" in stdout and "scripted" not in stdout
    assert lines[0].startswith("Report ready  synthetic  |") and "3/3 pairs included" in lines[0]
    assert "3 planned  |  3 with trials  |" in stdout

    # A trial directory that is gone after the report was built is not offered to open.
    report = build_report(out)
    shutil.rmtree(trial_dir(out, SALES, "treatment", 2))
    from scripts.benchmark.agent_tasks.cli.presentation.report import render_summary

    lines = render_summary(report, out, None, None).splitlines()
    start = lines.index("Only treatment passed")
    assert re.split(r"\s{2,}", lines[start + 2].strip()) == ["control", str(trial_dir(out, SALES, "control", 2))]
    assert re.split(r"\s{2,}", lines[start + 3].strip()) == ["treatment", "no trial directory"]


def test_report_without_a_plan_names_no_experiment_and_no_path_outside_the_directory(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    out = tmp_path / "out"
    # Hand-built grades: the name, the task ids and the directories they imply are unverified.
    outside = tmp_path / "outside"
    for arm in ("control", "treatment"):
        (outside / arm / "1").mkdir(parents=True)
    rows = [_graded(str(outside), "control", 1, False), _graded(str(outside), "treatment", 1, True), _graded("a", "control", 1, True), _graded("a", "treatment", 1, False)]
    rows = [row.model_copy(update={"experiment": "NAME-from-a-grade-row"}) for row in rows]
    write_jsonl(out / GRADES_FILE, rows)

    code, stdout, stderr = _report_cli(capsys, str(out))
    assert code == 0
    lines = stdout.splitlines()
    assert lines[0].startswith("Report ready  No plan  |") and "NAME-from-a-grade-row" not in stdout
    assert "N/A planned  |  2 named by grade rows  |  2 included" in stdout and "with trials" not in stdout
    for heading in ("Only treatment passed", "Only control passed"):
        start = lines.index(heading)
        assert [re.split(r"\s{2,}", line.strip()) for line in lines[start + 2 : start + 4]] == [["control", "no trial directory"], ["treatment", "no trial directory"]]
    assert str(outside / "control") not in stdout and str(out / "trials") not in stdout
    # Nothing is checked against a trial, and the stage says no more than that.
    assert "[4/4] Checking each grade row" in stderr and "against its trial" not in stderr


def _plan_with_spec(out: Path, spec_overrides: dict[str, Any] | None = None) -> None:
    from scripts.benchmark.agent_tasks.core import load_experiment, resolve_experiment

    spec = load_experiment(resolve_experiment("smoke")).model_copy(update=spec_overrides or {})
    record = synthetic.write_plan(out, load_tasks([SALES]), experiment=spec.name, trials=spec.trials)
    write_json(out / EXPERIMENT_FILE, record.model_copy(update={"spec": spec.model_dump(mode="json")}))
    for arm in ("control", "treatment"):
        synthetic.write_trial(out, task_id=SALES, arm=arm, experiment=spec.name, events=synthetic.delivery_events("go", []))
    grade_output(out)


@pytest.mark.parametrize(
    ("model", "scripted"),
    [
        (None, True),
        ({"name": "provider", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test", "api_key": "$OPENAI_API_KEY"}, False),
    ],
)
def test_report_names_the_planned_setting_and_says_scripted_only_when_the_plan_shows_it(tmp_path: Path, capsys: pytest.CaptureFixture[str], model: dict[str, Any] | None, scripted: bool):
    from scripts.benchmark.agent_tasks.cli.presentation.experiment import setting
    from scripts.benchmark.agent_tasks.core.config import model_info
    from scripts.benchmark.agent_tasks.core.report import planned_setting

    out = tmp_path / "out"
    _plan_with_spec(out, {"model": model} if model else None)
    code, stdout, _ = _report_cli(capsys, str(out))
    assert code == 0
    spec, mode = planned_setting(out, read_json(out / REPORT_JSON_FILE))
    assert spec is not None and mode == model_info(spec, load_tasks([SALES]))[1] == ("scripted" if scripted else "live")
    assert f"  Setting   {setting(spec)}" in stdout.splitlines()
    markdown = (out / REPORT_MD_FILE).read_text(encoding="utf-8")
    assert "control=false" in markdown and "treatment=true" in markdown
    assert "Assembly changes" in markdown and "$OPENAI_API_KEY" not in markdown
    assert "(trials/deliver-csv-summary/treatment/1/trial.json)" in markdown
    assert ("The plan uses the scripted model only: this run checks the pipeline, not a model" in _flat(stdout)) is scripted
    assert "no provider was called" not in stdout

    # A staged task that no longer has its planned digests hides the mode rather than guessing it.
    (staged_tasks_dir(out) / SALES / "task.yaml").write_text("turns: [changed]\n", encoding="utf-8", newline="\n")
    _, stdout, _ = _report_cli(capsys, str(out))
    assert "scripted model" not in stdout and f"  Setting   {setting(spec)}" in stdout.splitlines()


def test_report_notes_the_scripted_model_of_a_mixed_plan_and_nothing_for_a_plan_without_tasks(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch):
    from scripts.benchmark.agent_tasks.core import report as report_module
    from scripts.benchmark.agent_tasks.core.report import planned_setting
    from scripts.benchmark.agent_tasks.core.spec import ExperimentSpec

    out = tmp_path / "out"
    _plan_with_spec(out)
    monkeypatch.setattr(report_module, "model_info", lambda spec, tasks: (None, "mixed"))
    _, stdout, _ = _report_cli(capsys, str(out))
    assert "The plan uses the scripted model for some trials; their token usage is an estimate." in _flat(stdout)

    # No task: model_info over an empty list says scripted, as all([]) is true; no plan shows that.
    monkeypatch.undo()
    report = build_report(out)
    assert report_module.model_info(ExperimentSpec.model_validate(report["experiment"]["spec"]), [])[1] == "scripted"
    report["experiment"]["tasks"] = {}
    spec, mode = planned_setting(out, report)
    assert spec is not None and mode is None


def test_report_reading_notes_are_the_reports_own_caveats(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    # Without a plan: missing plan, fewer than three repetitions, a small difference and a grader mismatch.
    handbuilt = tmp_path / "handbuilt"
    write_jsonl(handbuilt / GRADES_FILE, _golden_grades())
    # With trials: identical assembly and uneven exclusion.
    sealed = tmp_path / "sealed"
    for arm in ("control", "treatment"):
        synthetic.write_trial(sealed, task_id=SALES, arm=arm, rep=1, events=synthetic.delivery_events("go", []), fingerprint="same-agent")
    synthetic.write_trial(sealed, task_id=SALES, arm="control", rep=2, events=synthetic.delivery_events("go", []))
    synthetic.write_trial(sealed, task_id=SALES, arm="treatment", rep=2, status="harness_error", error=TrialError(phase="setup", type="GatewayStartFailed", message="no port"))
    grade_output(sealed)

    expected = {
        handbuilt: ("experiment.json was absent", "Fewer than 3 included repetitions", "under 3 percentage points", "different grader digests"),
        sealed: ("identical_assembly", "Uneven trial exclusion"),
    }
    for out, fragments in expected.items():
        caveats = build_report(out)["caveats"]
        for fragment in fragments:
            assert any(fragment in caveat for caveat in caveats), fragment
        assert len(caveats) > 4
        # A caveat is a risk for the reader: the default screen shows each one, in the report's order.
        for mode in ([], ["--verbose"]):
            _, stdout, _ = _report_cli(capsys, str(out), *mode)
            notes = _flat(stdout[stdout.index("Reading notes") :])
            assert [notes.index(_flat(caveat)) for caveat in caveats] == sorted(notes.index(_flat(caveat)) for caveat in caveats)


def test_report_machine_modes_print_one_document_and_keep_the_old_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    out = tmp_path / "out"
    write_jsonl(out / GRADES_FILE, _golden_grades())

    code, stdout, stderr = _report_cli(capsys, str(out), "--markdown")
    # What report printed before it had a summary.
    assert (code, stderr) == (0, "") and stdout == (out / REPORT_MD_FILE).read_text(encoding="utf-8") + "\n"
    code, stdout, stderr = _report_cli(capsys, str(out), "--json")
    assert (code, stderr) == (0, "") and stdout == (out / REPORT_JSON_FILE).read_text(encoding="utf-8")
    assert json.loads(stdout) == build_report(out)

    code, stdout, stderr = _report_cli(capsys, str(out))
    # Without a plan the name in the grade rows is not shown; report.md keeps it as before.
    assert code == 0 and stdout.startswith("Report ready  No plan  |") and "golden" not in stdout.splitlines()[0]
    assert "# Agent Task Eval Report" not in stdout
    assert stderr.splitlines()[0] == "Reading the plan and grades" and "Report ready" not in stderr

    for flags in (["--verbose", "--json"], ["--verbose", "--markdown"], ["--json", "--markdown"]):
        with pytest.raises(SystemExit) as exit_info:
            cli.build_parser().parse_args(["report", str(out), *flags])
        assert exit_info.value.code == 2
    assert cli.build_parser().parse_args(["report", "x"]).verbose is False


def test_report_shows_its_first_stage_at_once_and_bounds_a_pipe_log(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch):
    from scripts.benchmark.agent_tasks.core import report as report_module

    out = tmp_path / "out"
    write_jsonl(out / GRADES_FILE, [_graded(f"t{index}", arm, 1, True) for index in range(100) for arm in ("control", "treatment")])
    real_build = report_module.build_report
    seen = []

    def build(path, *, progress=None):
        seen.append(capsys.readouterr().err)
        return real_build(path, progress=progress)

    monkeypatch.setattr(report_module, "build_report", build)
    code, stdout, stderr = _report_cli(capsys, str(out))
    assert code == 0 and seen == ["Reading the plan and grades\n"]
    lines = stderr.splitlines()
    # 200 rows give about ten count lines, and every other stage gets its own line.
    counted = [line for line in lines if line.startswith("[")]
    assert 2 <= len(counted) <= 11 and counted[-1].startswith("[200/200]")
    assert len(lines) == len(counted) + 4 and lines[-1] == "Saving report.json and report.md"
    assert stdout.startswith("Report ready")


@pytest.mark.skipif(os.name == "nt", reason="the transient line needs a POSIX terminal")
def test_report_on_a_terminal_draws_one_transient_line_and_clears_it(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch):
    import io
    import sys

    from scripts.benchmark.agent_tasks.core import report as report_module

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    terminal = Terminal()
    monkeypatch.setattr(sys, "stderr", terminal)
    monkeypatch.setenv("TERM", "xterm")
    out = tmp_path / "out"
    write_jsonl(out / GRADES_FILE, _golden_grades())
    real_build = report_module.build_report
    seen = []
    monkeypatch.setattr(report_module, "build_report", lambda path, *, progress=None: seen.append(terminal.getvalue()) or real_build(path, progress=progress))

    assert cli.main(["report", str(out)]) == 0
    assert "Reading the plan and grades" in seen[0] and "\n" not in seen[0]
    drawn = terminal.getvalue()
    assert "[14/14]" in drawn and "\n" not in drawn
    # The last write blanks the line and returns to its start, so only the summary stays.
    # The last frame is the saving stage; the clear returns to the start, blanks every cell it drew and returns again.
    *_, frame, blank, rest = drawn.split("\r")
    assert rest == "" and frame.endswith("Saving report.json and report.md") and blank == " " * len(frame)
    assert capsys.readouterr().out.startswith("Report ready")


def test_report_refuses_a_missing_directory_or_missing_grades_and_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    import shlex

    missing = tmp_path / "missing"
    code, stdout, stderr = _report_cli(capsys, str(missing))
    assert (code, stdout) == (2, "") and "is not a directory" in stderr and "run EXPERIMENT --out DIR" in stderr and not missing.exists()

    out = tmp_path / "a run"
    synthetic.write_trial(out, task_id=SALES, events=synthetic.delivery_events("go", []))
    before = sorted(path.relative_to(out) for path in out.rglob("*"))
    code, stdout, stderr = _report_cli(capsys, str(out))
    assert (code, stdout) == (2, "") and GRADES_FILE in stderr
    hint = stderr.splitlines()[-1].removeprefix("Next  ")
    assert shlex.split(hint)[-2:] == ["grade", str(out)]
    assert sorted(path.relative_to(out) for path in out.rglob("*")) == before


@pytest.mark.parametrize(("step", "state"), [("_build_paired", "were not changed"), ("write_text_atomic", "may be out of step")])
@pytest.mark.parametrize("mode", [[], ["--json"]])
def test_report_interrupt_says_what_state_the_files_are_in(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, step: str, state: str, mode: list[str]):
    from scripts.benchmark.agent_tasks.core import report as report_module

    out = tmp_path / "out"
    write_jsonl(out / GRADES_FILE, _golden_grades())
    (out / REPORT_MD_FILE).write_text("previous\n", encoding="utf-8")
    fired = []

    def interrupt(*args, **kwargs):
        fired.append(step)
        raise KeyboardInterrupt

    monkeypatch.setattr(report_module, step, interrupt)
    code, stdout, stderr = _report_cli(capsys, str(out), *mode)
    assert fired == [step]
    assert (code, stdout) == (130, "") and stderr.splitlines()[-1].startswith("Report interrupted") and state in stderr
    if state == "were not changed":
        assert not (out / REPORT_JSON_FILE).exists() and (out / REPORT_MD_FILE).read_text(encoding="utf-8") == "previous\n"
    else:
        assert (out / REPORT_JSON_FILE).is_file() and (out / REPORT_MD_FILE).read_text(encoding="utf-8") == "previous\n"


def test_report_output_never_carries_text_from_a_trial(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    marker = "MARKER-7f3a-never-printed"
    # Two values the evidence does not restrict, which the report files keep as before.
    stop_marker, type_marker = "STOP-MARKER-from-runs-json", "TypeMarker in evidence"
    out = tmp_path / "out"
    synthetic.write_plan(out, load_tasks([SALES]), trials=4)
    # An unclassified model error, whose message, events, state and log hold the marker.
    failed = synthetic.model_failure_events("go", error_type="BadRequestError", message=f"Error code: 400 {marker}")
    state = synthetic.fallback_state(error_reason="generic", error_type="BadRequestError", error_detail=f"invalid request {marker}", error_status_code=400)
    synthetic.write_trial(out, task_id=SALES, arm="control", rep=1, events=failed, runs=[synthetic.run_record(failed, status="error")], state=state, gateway_log=f"ERROR {marker}\n")
    synthetic.write_trial(out, task_id=SALES, arm="treatment", rep=1, events=synthetic.delivery_events("go", []))
    # A harness error, whose reason in grades.jsonl quotes the trial's exception message.
    synthetic.write_trial(out, task_id=SALES, arm="control", rep=2, status="harness_error", error=TrialError(phase="setup", type="GatewayStartFailed", message=marker), gateway_log=marker)
    synthetic.write_trial(out, task_id=SALES, arm="treatment", rep=2, events=synthetic.delivery_events("go", []))
    # A run's stop reason, which triage copies into the flags of a trial with a note.
    delivered = synthetic.delivery_events("go", [])
    synthetic.write_trial(out, task_id=SALES, arm="control", rep=3, events=delivered, runs=[synthetic.run_record(delivered, stop_reason=stop_marker)], exit_code=1)
    synthetic.write_trial(out, task_id=SALES, arm="treatment", rep=3, events=delivered)
    # An error type from fallback metadata that is not the name of a type.
    odd = synthetic.fallback_state(error_reason="generic", error_type=type_marker, error_detail="invalid request", error_status_code=400)
    synthetic.write_trial(out, task_id=SALES, arm="control", rep=4, events=failed, runs=[synthetic.run_record(failed, status="error")], state=odd)
    synthetic.write_trial(out, task_id=SALES, arm="treatment", rep=4, events=delivered)
    grade_output(out)
    assert marker in (out / GRADES_FILE).read_text(encoding="utf-8")
    assert "model_error_unclassified" in read_grades(out)[0].flags
    report = build_report(out)
    assert [row["error_type"] for row in report["unclassified_model_errors"]] == ["BadRequestError", type_marker]
    assert any(stop_marker in note["flags"] for note in report["trial_notes"])

    outputs = []
    for mode in ([], ["--verbose"], ["--json"], ["--markdown"]):
        code, stdout, stderr = _report_cli(capsys, str(out), *mode)
        assert code == 0
        outputs.append(stdout + stderr)
    # The verbose summary names the status and an error type shaped like a type name, and nothing else.
    verbose = outputs[1].splitlines()
    assert [re.split(r"\s{2,}", line.strip())[3:5] for line in verbose if line.startswith(f"  {SALES}  control") and line.split()[2] in ("1", "4")] == [["400", "BadRequestError"], ["400", "N/A"]]
    # Trial notes are counted and pointed to, not listed with their flags.
    assert f"Trial notes  {len(report['trial_notes'])} trial(s) have notes; see Trial Notes in {REPORT_MD_FILE}, or run grade --verbose." in verbose
    assert not any(marker in output for output in outputs)
    assert not any(stop_marker in output or type_marker in output for output in outputs[:2])
    # The files print as written, and they hold both values as they did before this summary existed.
    assert all(stop_marker in output and type_marker in output for output in outputs[2:])


@pytest.mark.parametrize("wall", ["NaN", "1e999"])
def test_report_prints_a_figure_that_is_not_a_finite_number_as_not_available(tmp_path: Path, capsys: pytest.CaptureFixture[str], wall: str):
    out = tmp_path / "out"
    rows = [_graded("a", "control", 1, False), _graded("a", "treatment", 1, True)]
    rows[1].metrics.wall_seconds = float(wall)
    write_jsonl(out / GRADES_FILE, rows)
    assert f'"wall_seconds": {"NaN" if wall == "NaN" else "Infinity"}' in (out / GRADES_FILE).read_text(encoding="utf-8")

    code, stdout, stderr = _report_cli(capsys, str(out))
    assert code == 0 and "Traceback" not in stderr
    assert _row(stdout, "Mean wall time") == ["Mean wall time", "10.0s", "N/A", "N/A"]
    assert _row(stdout, "Mean tokens / trial") == ["Mean tokens / trial", "1,000", "1,000", "+0.0%"]
    # Both files are written, and hold the figure as json and Python write it: report.json as a
    # non-standard literal, report.md as Python's text for the float.
    literal, text = ("NaN", "nan") if wall == "NaN" else ("Infinity", "inf")
    assert f'"mean_wall_seconds": {literal}' in (out / REPORT_JSON_FILE).read_text(encoding="utf-8")
    assert re.search(rf"^\| treatment \|.* \| {text} \|$", (out / REPORT_MD_FILE).read_text(encoding="utf-8"), re.MULTILINE)

    # No figure the summary formats can make it raise.
    from scripts.benchmark.agent_tasks.cli.presentation.report import render_summary

    report = build_report(out)
    for value in (float("nan"), float("inf"), float("-inf"), 10**400, "text", None):
        report["paired"]["control_pass_rate"] = report["paired"]["pass_rate_delta_pp"] = value
        report["arms"]["control"]["cost"]["mean_total_tokens"] = report["arms"]["treatment"]["cost"]["mean_wall_seconds"] = value
        summary = render_summary(report, out, None, None, verbose=True)
        assert _row(summary, "Pass rate")[1].startswith("N/A") and _row(summary, "Mean tokens / trial")[1] == "N/A"


def test_report_too_large_to_compute_fails_with_an_error_line_and_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    out = tmp_path / "out"
    rows = [_graded("a", arm, 1, arm == "treatment") for arm in ("control", "treatment")]
    for row in rows:
        row.metrics.total_tokens = int("9" * 311)
    write_jsonl(out / GRADES_FILE, rows)
    before = sorted(path.name for path in out.iterdir())

    code, stdout, stderr = _report_cli(capsys, str(out))
    assert (code, stdout) == (1, "")
    assert stderr.splitlines()[-1].startswith("error: report failed: ") and "Traceback" not in stderr
    assert sorted(path.name for path in out.iterdir()) == before


@pytest.mark.parametrize("mode", [[], ["--json"]])
def test_report_interrupt_while_printing_says_that_both_files_were_written(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, mode: list[str]):
    from scripts.benchmark.agent_tasks.cli import commands

    out = tmp_path / "out"
    write_jsonl(out / GRADES_FILE, _golden_grades())

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(commands, "print", interrupt, raising=False)
    code, stdout, stderr = _report_cli(capsys, str(out), *mode)
    assert (code, stdout) == (130, "")
    assert stderr.splitlines()[-1] == f"Report interrupted. {REPORT_JSON_FILE} and {REPORT_MD_FILE} were written; open them, or run report again for the summary."
    assert (out / REPORT_JSON_FILE).is_file() and (out / REPORT_MD_FILE).is_file()


def test_report_summary_pins_the_reasons_the_per_task_arms_and_the_comparison_without_model_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    out = tmp_path / "golden"
    write_jsonl(out / GRADES_FILE, _golden_grades())
    _, stdout, _ = _report_cli(capsys, str(out))
    assert "  Excluded by reason: 1 treatment=blocked, 1 grader digest mismatch, 1 control=eval_error" in stdout.splitlines()
    _, stdout, _ = _report_cli(capsys, str(out), "--verbose")
    lines = stdout.splitlines()
    start = lines.index("Without those pairs  |  3 pairs included  |  2 for cost")
    after = "\n".join(lines[start:])
    assert _row(after, "Pass rate") == ["Pass rate", "66.7% (2/3)", "66.7% (2/3)", "+0.00 pp"]
    assert _row(after, "Mean tokens / trial") == ["Mean tokens / trial", "1,000", "1,450", "+45.0%"]
    assert _row(after, "Mean wall time") == ["Mean wall time", "10.0s", "11.5s", "+15.0%"]

    # Uneven arms, so that control and treatment cannot trade places unseen.
    out = tmp_path / "uneven"
    rows = []
    for rep, (control, treatment) in enumerate([(True, True), (False, True), (False, True), (False, False)], start=1):
        rows += [_graded("a", "control", rep, control), _graded("a", "treatment", rep, treatment)]
    rows += [_graded("a", "control", 5, True), _graded("a", "treatment", 5, None, triage="blocked")]
    write_jsonl(out / GRADES_FILE, rows)
    _, stdout, _ = _report_cli(capsys, str(out), "--verbose")
    lines = stdout.splitlines()
    start = lines.index("By task (included pairs)")
    assert re.split(r"\s{2,}", lines[start + 1].strip()) == ["Task", "Pairs", "Excluded", "control", "treatment", "delta", "labels"]
    assert re.split(r"\s{2,}", lines[start + 2].strip())[:6] == ["a", "4", "1", "1/4", "3/4", "+50.00 pp"]


def test_report_exit_codes_tell_a_wrong_input_from_a_failed_read(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    out = tmp_path / "out"
    write_jsonl(out / GRADES_FILE, _golden_grades())
    with (out / GRADES_FILE).open("a", encoding="utf-8") as handle:
        handle.write('{"task_id": "a"}\n')
    code, stdout, stderr = _report_cli(capsys, str(out))
    assert (code, stdout) == (2, "") and "line 15" in stderr and not (out / REPORT_JSON_FILE).exists()

    write_jsonl(out / GRADES_FILE, _golden_grades())
    if os.name == "nt" or os.geteuid() == 0:
        return
    (out / GRADES_FILE).chmod(0)
    try:
        code, stdout, stderr = _report_cli(capsys, str(out))
    finally:
        (out / GRADES_FILE).chmod(0o644)
    assert (code, stdout) == (1, "") and stderr.splitlines()[-1].startswith("error: report failed: ") and not (out / REPORT_JSON_FILE).exists()
    help_text = cli.build_parser()._subparsers._group_actions[0].choices["report"].format_help()
    assert "1    failed while reading or writing, a permission error" in help_text and "2    wrong input:" in help_text


# --- Declared evidence: resolution, collection, manifest and offline reading ---------------------

_TRIAL = evidence.TrialIdentity(execution_id="e" * 32, task_id="edit", arm="control", rep=1)


def _need(item: str, by: str = "check-a", **kwargs: Any) -> evidence.EvidenceRequirement:
    return evidence.EvidenceRequirement(evidence=item, requested_by=by, **kwargs)


def _observer(name: str = observer_fixture.OBSERVER_NAME, **kwargs: Any) -> evidence.ProviderDescriptor:
    fields = {"version": "1", "kind": "observer", "provides": ("model_requests.v1",), "digest": "0" * 64, "placement": "model_physical", "approved": True}
    return evidence.ProviderDescriptor(name=name, **{**fields, **kwargs})


def _catalog(*observers: evidence.ProviderDescriptor) -> list[evidence.ProviderDescriptor]:
    return [*evidence.native_providers(), *observers]


def _model_requests_plan(**kwargs: Any) -> evidence.EvidencePlan:
    return evidence.resolve_evidence([_need("model_requests.v1"), _need("run_events.v1")], _catalog(observer_fixture.descriptor(**kwargs)))


def test_evidence_resolution_uses_native_evidence_and_loads_a_shared_observer_once():
    native_only = evidence.resolve_evidence([_need("run_events.v1"), _need("artifacts.v1", by="check-b")], _catalog(_observer()))
    assert native_only.observers == () and native_only.observed() == []
    assert [(item.evidence, item.provider_kind) for item in native_only.entries] == [("artifacts.v1", "native"), ("run_events.v1", "native")]

    plan = evidence.resolve_evidence([_need("model_requests.v1", by="check-b"), _need("model_requests.v1", by="check-a", required=False), _need("run_events.v1")], _catalog(_observer()))
    entry = plan.entry("model_requests.v1")
    assert entry is not None and (entry.required, entry.requested_by, entry.provider) == (True, ("check-a", "check-b"), observer_fixture.OBSERVER_NAME)
    assert [item["name"] for item in plan.observers] == [observer_fixture.OBSERVER_NAME]

    # Requester order does not change the plan; any identity field of an observer does.
    reordered = evidence.resolve_evidence([_need("run_events.v1"), _need("model_requests.v1", by="check-a", required=False), _need("model_requests.v1", by="check-b")], _catalog(_observer()))
    assert reordered.digest == plan.digest
    assert evidence.resolve_evidence([_need("model_requests.v1")], _catalog(_observer(params={"markers": {"x": "y"}}))).digest != evidence.resolve_evidence([_need("model_requests.v1")], _catalog(_observer())).digest
    # A plan written before declared evidence reads as one that observes nothing.
    assert evidence.evidence_plan_from(None) == evidence.EvidencePlan() and evidence.evidence_plan_from(plan.model_dump(mode="json")) == plan


def test_request_evidence_dumps_stay_byte_identical(tmp_path: Path):
    """Pins what plans, seals and manifests of request evidence hash, so a new evidence kind cannot shift them."""
    provider = _observer(params={"markers": {"m": "M"}})
    identity = provider.identity()
    assert list(identity) == ["name", "version", "kind", "provides", "scope", "digest", "placement", "order", "params"]
    assert evidence.canonical_sha256(identity) == evidence.canonical_sha256(
        {"name": observer_fixture.OBSERVER_NAME, "version": "1", "kind": "observer", "provides": ["model_requests.v1"], "scope": ["lead"], "digest": "0" * 64, "placement": "model_physical", "order": 0, "params": {"markers": {"m": "M"}}}
    )
    plan = evidence.resolve_evidence([_need("model_requests.v1", by="t/c"), _need("run_events.v1", by="t/c")], _catalog(provider))
    assert plan.digest == "d62bc72803c7f86c67df648efccab3561972cfd1d9cdea2a1f5cc3bd47bae0f5"

    trial = evidence.TrialIdentity(execution_id="a" * 32, task_id="t", arm="control", rep=1)
    call = evidence.CallIdentity(run_id="r1", turn=1, caller="lead", logical_call=1, attempt=1, placement="model_physical")
    record = evidence.ObservationRecord(evidence="model_requests.v1", provider=observer_fixture.OBSERVER_NAME, seq=1, trial=trial, call=call, facts=evidence.model_request_facts([]).model_dump(mode="json"))
    line = json.dumps(record.model_dump(mode="json"), ensure_ascii=False)
    assert hashlib.sha256(line.encode("utf-8")).hexdigest() == "f5a212889d18365754b7693ce341cf7a9d646833919a4e003ca3bfeb6659e3c3"

    entry = evidence.ManifestEntry(evidence="model_requests.v1", provider=observer_fixture.OBSERVER_NAME, status="complete", records=1, file="model_requests.v1.jsonl", sha256="b" * 64, bytes=10)
    manifest = evidence.ObservationManifest(trial=trial, evidence_plan_sha256=plan.digest, observers=(evidence.LoadedObserver(identity=identity, assemblies=2),), entries=(entry,), run_ids=("r1",))
    evidence_manifest.write_manifest(tmp_path, manifest)
    written = (tmp_path / evidence.MANIFEST_PATH).read_bytes()
    assert hashlib.sha256(written).hexdigest() == "624f373f72d149d2fb625a9af120343c194be34a623026a47b759f47103a39fe"


@pytest.mark.parametrize(
    ("requirements", "observers", "code"),
    [
        ([_need("context_budget.v1")], [_observer()], "no_provider"),
        ([_need("model_requests.v1")], [_observer(provides=("model_requests.v2",))], "version_incompatible"),
        ([_need("model_requests.v1")], [_observer(approved=False)], "not_approved"),
        ([_need("model_requests.v1", scope=("lead", "subagent"))], [_observer()], "scope_not_covered"),
        ([_need("model_requests.v1")], [_observer(), _observer("fixture:other")], "ambiguous_provider"),
        ([_need("model_requests.v1", provider="fixture:other"), _need("model_requests.v1", by="b", provider="fixture:third")], [_observer(), _observer("fixture:other")], "conflicting_request"),
        ([_need("model_requests.v1", provider="fixture:absent")], [_observer()], "no_provider"),
    ],
)
def test_evidence_resolution_refuses_required_gaps_before_assembly(requirements, observers, code):
    with pytest.raises(evidence.EvidenceResolutionError) as caught:
        evidence.resolve_evidence([*requirements, _need("run_events.v1")], _catalog(*observers))
    assert [problem.code for problem in caught.value.problems] == [code]
    # The same gap on optional evidence is recorded with its reason and the plan stands.
    optional = [item.model_copy(update={"required": False}) for item in requirements]
    plan = evidence.resolve_evidence(optional, _catalog(*observers))
    assert {entry.reason for entry in plan.entries} == {code} and plan.observers == ()


def test_evidence_resolution_reports_every_required_gap_at_once_and_disambiguates_by_name():
    with pytest.raises(evidence.EvidenceResolutionError) as caught:
        evidence.resolve_evidence([_need("context_budget.v1"), _need("model_requests.v1")], _catalog(_observer(approved=False)))
    assert [(problem.evidence, problem.code) for problem in caught.value.problems] == [("context_budget.v1", "no_provider"), ("model_requests.v1", "not_approved")]
    chosen = evidence.resolve_evidence([_need("model_requests.v1", provider="fixture:other")], _catalog(_observer(), _observer("fixture:other")))
    assert [item["name"] for item in chosen.observers] == ["fixture:other"]
    with pytest.raises(ValueError, match="evidence id"):
        _need("model_requests")


def test_evidence_contract_placements_are_the_extension_api_placements():
    assert set(ObserverPlacement.__args__) == {item.value for item in _ExtensionPlacement} - {"standard"}


def test_loaded_observers_must_match_the_plan_exactly():
    plan = _model_requests_plan()
    identity = plan.observers[0]
    assert evidence.check_loaded_observers(plan, [evidence.LoadedObserver(identity=identity, assemblies=2)]) == []
    assert evidence.check_loaded_observers(plan, []) == [f"observer {observer_fixture.OBSERVER_NAME} is planned and was not loaded"]
    assert "mounted 2 times in one assembly" in evidence.check_loaded_observers(plan, [evidence.LoadedObserver(identity=identity, assemblies=1, max_mounts=2)])[0]
    assert "another params" in evidence.check_loaded_observers(plan, [evidence.LoadedObserver(identity={**identity, "params": {"markers": {"x": "y"}}}, assemblies=1)])[0]
    stranger = evidence.LoadedObserver(identity={**identity, "name": "fixture:stranger"}, assemblies=1)
    assert "is not in the evidence plan" in evidence.check_loaded_observers(plan, [evidence.LoadedObserver(identity=identity, assemblies=1), stranger])[0]


def test_model_request_facts_hold_digests_and_ignore_generated_ids():
    secret = "the uploaded quarterly numbers"
    first = evidence.model_request_facts([HumanMessage(content=secret)], system=["Agent run 1b4e28ba-2fa1-11d2-883f-0016d3cca427 started.", "Rules."], tools=[{"name": "read_file"}], markers={"durable": "<durable_context>"})
    second = evidence.model_request_facts([HumanMessage(content=secret)], system=["Agent run 6fa459ea-ee8a-3ca4-894e-db77e160355e started.", "Rules."], tools=[{"name": "read_file"}], markers={"durable": "<durable_context>"})
    assert first == second and first.system_blocks == 2 and first.markers == {"durable": 0}
    assert secret not in json.dumps(first.model_dump(mode="json"))
    # Block order is part of the digest.
    swapped = evidence.model_request_facts([HumanMessage(content=secret)], system=["Rules.", "Agent run 1b4e28ba-2fa1-11d2-883f-0016d3cca427 started."])
    assert swapped.system_sha256 != first.system_sha256
    with_tool = evidence.model_request_facts(
        [AIMessage(content="", tool_calls=[{"name": "read_file", "args": {}, "id": "call_0"}]), ToolMessage(content="<durable_context>x", tool_call_id="call_0")], markers={"durable": "<durable_context>"}
    )
    assert [item.tool_call_ids for item in with_tool.messages] == [("call_0",), ("call_0",)] and with_tool.markers == {"durable": 1}


def _collect(tmp_path: Path, plan: evidence.EvidencePlan, calls: list[tuple[str, int]], *, register: bool = True, mounts: int = 1) -> Path:
    """Record one request per ``(caller, logical_call_opened)`` item through a real collector."""
    directory = tmp_path / "trial"
    collector = collector_module.ObservationCollector(directory, _TRIAL, plan)
    if register:
        collector.register(plan.observers[0], mounts=mounts)
    collector.note_run("run-01")
    for caller, opens in calls:
        if opens:
            collector.begin_logical_call(caller)
        logical, attempt, _ = collector.next_attempt(caller)
        facts = evidence.model_request_facts([HumanMessage(content="hi")])
        collector.record("model_requests.v1", observer_fixture.OBSERVER_NAME, evidence.CallIdentity(run_id="run-01", caller=caller, logical_call=logical, attempt=attempt, placement="model_physical"), facts.model_dump(mode="json"))
    collector.close(["run-01"])
    return directory


def test_collector_numbers_logical_calls_and_attempts_and_reads_back_offline(tmp_path: Path):
    callers = ("lead", "subagent")
    plan = evidence.resolve_evidence([_need("model_requests.v1", scope=callers), _need("run_events.v1")], _catalog(observer_fixture.descriptor(scope=callers)))
    directory = _collect(tmp_path, plan, [("lead", 1), ("lead", 0), ("lead", 1), ("subagent:general", 1)])
    reader = evidence.open_evidence(directory, _TRIAL, plan, ["model_requests.v1"])
    view = reader.get("model_requests.v1")
    assert view.status == "available" and view.complete
    assert [(r.call.caller, r.call.logical_call, r.call.attempt, r.call.turn, r.seq) for r in view.records] == [
        ("lead", 1, 1, 1, 1),
        ("lead", 1, 2, 1, 2),
        ("lead", 2, 1, 1, 3),
        ("subagent:general", 1, 1, 1, 4),
    ]
    with pytest.raises(evidence.EvidenceAccessError):
        reader.get("context_budget.v1")
    with pytest.raises(evidence.EvidenceAccessError):
        evidence.open_evidence(directory, _TRIAL, plan, ["run_events.v1"]).get("run_events.v1")


def test_collector_without_a_logical_boundary_marks_the_attempt_numbers_unseparated(tmp_path: Path):
    plan = _model_requests_plan()
    directory = tmp_path / "trial"
    collector = collector_module.ObservationCollector(directory, _TRIAL, plan)
    collector.register(plan.observers[0])
    numbers = [collector.next_attempt("lead")[:2] for _ in range(2)]
    collector.note_gap("model_requests.v1", collector_module.NO_LOGICAL_BOUNDARY)
    collector.close([])
    assert numbers == [(1, 1), (2, 1)]
    view = evidence.open_evidence(directory, _TRIAL, plan, ["model_requests.v1"]).get("model_requests.v1")
    assert (view.status, view.complete, view.reason) == ("available", False, collector_module.NO_LOGICAL_BOUNDARY)


def test_unobserved_and_unrequested_evidence_never_read_as_empty(tmp_path: Path):
    # Observer mounted, no call reached it: available with zero records.
    plan = _model_requests_plan()
    quiet = evidence.open_evidence(_collect(tmp_path / "quiet", plan, []), _TRIAL, plan, ["model_requests.v1"]).get("model_requests.v1")
    assert (quiet.status, quiet.records, quiet.complete) == ("available", (), True)
    # Observer never mounted: unobserved, with the reason; ``require`` refuses to give a list.
    absent = evidence.open_evidence(_collect(tmp_path / "absent", plan, [], register=False), _TRIAL, plan, ["model_requests.v1"]).get("model_requests.v1")
    assert (absent.status, absent.reason) == ("unobserved", collector_module.NOT_LOADED)
    with pytest.raises(evidence.EvidenceIntegrityError):
        absent.require()
    # Optional evidence the plan could not provide.
    optional = evidence.resolve_evidence([_need("context_budget.v1", required=False)], _catalog())
    view = evidence.open_evidence(tmp_path / "none", _TRIAL, optional, ["context_budget.v1"]).get("context_budget.v1")
    assert view.status == "unobserved" and view.reason.startswith("no_provider")
    # A plan that never asked.
    asked = evidence.open_evidence(tmp_path / "none", _TRIAL, optional, ["model_requests.v1"]).get("model_requests.v1")
    assert asked.status == "not_requested"


def test_collector_refuses_records_outside_the_plan(tmp_path: Path):
    plan = _model_requests_plan()
    collector = collector_module.ObservationCollector(tmp_path / "trial", _TRIAL, plan)
    call = evidence.CallIdentity(caller="lead", logical_call=1, attempt=1, placement="model_physical")
    with pytest.raises(ValueError, match="not observed"):
        collector.record("context_budget.v1", observer_fixture.OBSERVER_NAME, call, {})
    with pytest.raises(ValueError, match="planned from"):
        collector.record("model_requests.v1", "fixture:other", call, evidence.model_request_facts([]).model_dump(mode="json"))
    for change in ({"caller": "subagent:other"}, {"placement": "model_logical"}):
        with pytest.raises(ValueError, match="planned"):
            collector.record("model_requests.v1", observer_fixture.OBSERVER_NAME, call.model_copy(update=change), evidence.model_request_facts([]).model_dump(mode="json"))
    subagents = evidence.resolve_evidence([_need("model_requests.v1", scope=("subagent",))], _catalog(_observer(scope=("subagent",))))
    subcollector = collector_module.ObservationCollector(tmp_path / "subagent", _TRIAL, subagents)
    subcollector.record("model_requests.v1", observer_fixture.OBSERVER_NAME, call.model_copy(update={"caller": "subagent:research"}), evidence.model_request_facts([]).model_dump(mode="json"))
    for caller in ("middleware:summary", "lead:other", "subagent", "subagent:", "subagent: "):
        with pytest.raises(ValueError):
            evidence.CallIdentity(caller=caller, logical_call=1, attempt=1, placement="model_physical")
        with pytest.raises(ValueError):
            evidence.EventIdentity(caller=caller, run_id="run-01", thread_id="thread-01", host_task_id="run-01")
        with pytest.raises(ValueError):
            subcollector.record("model_requests.v1", observer_fixture.OBSERVER_NAME, call.model_copy(update={"caller": caller}), evidence.model_request_facts([]).model_dump(mode="json"))
    with collector_module.activate(collector):
        assert collector_module.active() is collector
        with pytest.raises(RuntimeError), collector_module.activate(collector):
            pass
    assert collector_module.active() is None


def _rewrite_line(path: Path, update: dict[str, Any]) -> None:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[0] = {**rows[0], **update}
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8", newline="\n")


@pytest.mark.parametrize(
    ("tamper", "reason"),
    [
        (lambda d: (d / "model_requests.v1.jsonl").unlink(), "was recorded and is missing"),
        (lambda d: (d / "model_requests.v1.jsonl").write_text("", encoding="utf-8"), "was changed after the collector closed"),
        (lambda d: (d / "extra.jsonl").write_text("{}\n", encoding="utf-8"), "was added"),
        (lambda d: (d / "manifest.json").unlink(), "manifest.json is missing"),
        (lambda d: (d / "manifest.json").write_text("{", encoding="utf-8"), "cannot be read"),
    ],
)
def test_manifest_verification_refuses_lost_replaced_and_added_members(tmp_path: Path, tamper, reason):
    plan = _model_requests_plan()
    directory = _collect(tmp_path, plan, [("lead", 1)])
    assert evidence.verify_manifest(directory, _TRIAL, plan) is None
    tamper(evidence_manifest.observations_dir(directory))
    found = evidence.verify_manifest(directory, _TRIAL, plan)
    assert found is not None and reason in found
    with pytest.raises(evidence.EvidenceIntegrityError):
        evidence.open_evidence(directory, _TRIAL, plan, ["model_requests.v1"])


def test_manifest_verification_ties_records_to_the_trial_the_plan_and_the_observer(tmp_path: Path):
    plan = _model_requests_plan()
    directory = _collect(tmp_path, plan, [("lead", 1), ("lead", 1)])
    assert "names trial" in evidence.verify_manifest(directory, _TRIAL.model_copy(update={"arm": "treatment"}), plan)
    assert "another evidence plan" in evidence.verify_manifest(directory, _TRIAL, _model_requests_plan(markers={"x": "y"}))
    observed = evidence.resolve_evidence([_need("run_events.v1")], _catalog())
    assert "observes nothing" in evidence.verify_manifest(directory, _TRIAL, observed)
    # A record moved in from another trial, then re-stamped so its digest matches.
    records = evidence_manifest.observations_dir(directory) / "model_requests.v1.jsonl"
    row = json.loads(records.read_text(encoding="utf-8").splitlines()[0])
    _rewrite_line(records, {"trial": {**row["trial"], "rep": 2}})
    assert evidence.restamp_manifest(directory) == ["observations/model_requests.v1.jsonl"]
    assert "names another trial" in evidence.verify_manifest(directory, _TRIAL, plan)
    # A doubly mounted observer recorded every call twice; that never verifies.
    assert "mounted 2 times" in evidence.verify_manifest(_collect(tmp_path / "twice", plan, [("lead", 1)], mounts=2), _TRIAL, plan)
    # A trial directory without observations does not verify under a plan that observes.
    assert "is missing" in evidence.verify_manifest(tmp_path / "empty", _TRIAL, plan)


_COMPACTION = "context_compaction.v1"
_COMPACTION_PROVIDER = "fixture:context-compaction"
_RUNS = ("run-01", "run-02", "run-03")
_THREAD = "thread-01"
_SUMMARY = "Fixed synthetic summary"


def _compaction_observer(**kwargs: Any) -> evidence.ProviderDescriptor:
    fields = {"version": "1", "kind": "observer", "provides": (_COMPACTION,), "digest": "c" * 64, "registration": "context_compaction_observer", "approved": True}
    return evidence.ProviderDescriptor(name=_COMPACTION_PROVIDER, **{**fields, **kwargs})


def _compaction_plan(*, with_requests: bool = False) -> evidence.EvidencePlan:
    needs = [_need(_COMPACTION), _need("run_events.v1"), _need("conversation_state.v1")]
    observers = [_compaction_observer()]
    if with_requests:
        needs.append(_need("model_requests.v1"))
        observers.append(observer_fixture.descriptor())
    return evidence.resolve_evidence(needs, _catalog(*observers))


def _event_row(seq: int = 1, *, sources: tuple[str, ...] = ("U1", "A1", "U2", "A2"), output: str = _SUMMARY, **identity: Any) -> dict[str, Any]:
    event = {"run_id": "run-03", "turn": 3, "thread_id": _THREAD, "host_task_id": identity.get("run_id", "run-03"), "caller": "lead"} | identity
    facts = {
        "transform_kind": "summarization",
        "transform_version": "2",
        "source_content_hashes": [evidence.canonical_sha256(text) for text in sources],
        "output_content_hash": evidence.canonical_sha256(output),
        "compacted_message_count": len(sources),
        "kept_message_count": 2,
    }
    return {"record_version": 1, "evidence": _COMPACTION, "provider": _COMPACTION_PROVIDER, "seq": seq, "trial": _TRIAL.model_dump(mode="json"), "event": event, "facts": facts}


_TURNS = (("run-01", "llm.human.input", "human", "U1"), ("run-01", "llm.ai.response", "ai", "A1"), ("run-02", "llm.human.input", "human", "U2"), ("run-02", "llm.ai.response", "ai", "A2"))


def _journal(*passes: tuple[str, int]) -> list[dict[str, Any]]:
    """A run journal with the first two runs' messages and one ``summary_result`` per ``(run, count)``."""
    rows = [{"run_id": run, "thread_id": _THREAD, "event_type": "run.start", "content": {}} for run in _RUNS]
    rows += [{"run_id": run, "thread_id": _THREAD, "event_type": kind, "content": {"type": role, "content": text}} for run, kind, role, text in _TURNS]
    rows += [{"run_id": run, "thread_id": _THREAD, "event_type": "middleware:summarize", "content": {"action": "summary_result", "changes": {"summarized_message_count": count}}} for run, count in passes]
    return [{**row, "seq": seq} for seq, row in enumerate(rows, 1)]


def _event_trial(
    root: Path,
    rows: list[dict[str, Any]],
    *,
    journal: list[dict[str, Any]] | None = None,
    summary: str | None = _SUMMARY,
    status: str = "complete",
    expected: int | None = None,
    basis: tuple[str, ...] = (evidence.SUMMARY_RESULT, evidence.SUMMARY_TEXT),
    reason: str = "",
) -> tuple[Path, evidence.EvidencePlan]:
    """A trial directory with event records and the manifest a collector would write for them."""
    plan = _compaction_plan()
    directory = root / "trial"
    observations = evidence_manifest.observations_dir(directory)
    observations.mkdir(parents=True)
    content = "".join(json.dumps(row) + "\n" for row in rows).encode("utf-8")
    (observations / f"{_COMPACTION}.jsonl").write_bytes(content)
    events = _journal(("run-03", 4)) if journal is None else journal
    (directory / EVENTS_FILE).write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8", newline="\n")
    values: dict[str, Any] = {"messages": []} | ({"summary_text": summary} if summary is not None else {})
    write_json(directory / STATE_FILE, {"values": values})
    entry = evidence.ManifestEntry(
        evidence=_COMPACTION,
        provider=_COMPACTION_PROVIDER,
        status=status,
        reason=reason,
        records=len(rows),
        file=f"{_COMPACTION}.jsonl",
        sha256=hashlib.sha256(content).hexdigest(),
        bytes=len(content),
        expected=len(rows) if expected is None else expected,
        basis=basis,
    )
    manifest = evidence.ObservationManifest(trial=_TRIAL, evidence_plan_sha256=plan.digest, observers=(evidence.LoadedObserver(identity=plan.observers[0], assemblies=3),), entries=(entry,), run_ids=_RUNS)
    evidence_manifest.write_manifest(directory, manifest)
    return directory, plan


def test_event_records_verify_by_the_host_ids_and_a_complete_count_by_the_sealed_files(tmp_path: Path):
    assert (evidence_manifest.EVENTS_FILE, evidence_manifest.STATE_FILE) == (EVENTS_FILE, STATE_FILE)
    # One compaction in turn 3, and a confirmed zero: both verify, with and without the caller's run order.
    one, plan = _event_trial(tmp_path / "one", [_event_row()])
    assert evidence.verify_manifest(one, _TRIAL, plan, run_ids=_RUNS, thread_id=_THREAD) is None
    assert evidence.verify_manifest(one, _TRIAL, plan) is None
    zero, _ = _event_trial(tmp_path / "zero", [], journal=_journal(), summary=None)
    assert evidence.verify_manifest(zero, _TRIAL, plan, run_ids=_RUNS, thread_id=_THREAD) is None

    # A record that parses and does not belong to the trial fails, also in a partial entry.
    foreign = {
        "another thread": ({"thread_id": "thread-09"}, "another thread"),
        "a run of another trial": ({"run_id": "run-09"}, "not one of the trial's"),
        "unplanned caller": ({"caller": "subagent:other", "host_task_id": "task-09"}, "planned scope"),
        "a host task that is not the lead run": ({"host_task_id": "task-09"}, "not its lead run"),
        "the wrong turn": ({"turn": 2}, "turn 3"),
    }
    for case, (identity, found) in foreign.items():
        for status in ("complete", "partial"):
            directory, _ = _event_trial(tmp_path / f"{case}-{status}", [_event_row(**identity)], status=status, reason="" if status == "complete" else "unconfirmed")
            reason = evidence.verify_manifest(directory, _TRIAL, plan, run_ids=_RUNS, thread_id=_THREAD)
            assert reason is not None and found in reason, (case, status)
    # Only a complete entry needs its turns; a partial one of a collector that never closed has none.
    unturned, _ = _event_trial(tmp_path / "unturned", [_event_row(turn=None)], status="partial", reason="not closed")
    assert evidence.verify_manifest(unturned, _TRIAL, plan, run_ids=_RUNS, thread_id=_THREAD) is None
    out_of_order, _ = _event_trial(tmp_path / "order", [_event_row(1), _event_row(2, run_id="run-02", turn=2)], journal=_journal(("run-03", 4), ("run-02", 4)))
    assert "out of run order" in evidence.verify_manifest(out_of_order, _TRIAL, plan, run_ids=_RUNS, thread_id=_THREAD)


def test_a_complete_event_entry_cannot_claim_more_than_the_sealed_files_support(tmp_path: Path):
    plan = _compaction_plan()
    claims = {
        # The observer lost the event and the collector still claimed a confirmed zero.
        "a lost event": (_event_trial(tmp_path / "lost", [], expected=0), "1 completed compaction passes and the observer recorded 0"),
        # The same count with a summary that was never committed.
        "a same-count replacement": (_event_trial(tmp_path / "replaced", [_event_row(output="Another summary")]), "output hash"),
        "another number of messages": (_event_trial(tmp_path / "count", [_event_row(sources=("U1", "A1"))]), "counts 2 compacted messages"),
        "a count that the records do not hold": (_event_trial(tmp_path / "expected", [_event_row()], expected=2), "establishes 2"),
        "another basis": (_event_trial(tmp_path / "basis", [_event_row()], basis=(evidence.SUMMARY_RESULT,)), "the sealed files establish 1"),
        "no basis at all": (_event_trial(tmp_path / "none", [_event_row()], basis=()), "no basis"),
        "a pass the state did not commit": (_event_trial(tmp_path / "state", [_event_row()], summary=None), "holds no summary"),
        "a summary without a pass": (_event_trial(tmp_path / "pass", [], journal=_journal(), expected=0), "reports no compaction pass"),
    }
    for case, ((directory, _), found) in claims.items():
        reason = evidence.verify_manifest(directory, _TRIAL, plan, run_ids=_RUNS, thread_id=_THREAD)
        assert reason is not None and found in reason, case
    # The files the count rests on are read, never assumed.
    gone, _ = _event_trial(tmp_path / "gone", [_event_row()])
    (gone / EVENTS_FILE).unlink()
    assert "run events are missing" in evidence.verify_manifest(gone, _TRIAL, plan, run_ids=_RUNS, thread_id=_THREAD)
    torn, _ = _event_trial(tmp_path / "torn", [_event_row()])
    (torn / STATE_FILE).write_text("{", encoding="utf-8")
    assert "cannot be read" in evidence.verify_manifest(torn, _TRIAL, plan, run_ids=_RUNS, thread_id=_THREAD)
    # A partial entry is believed as such, with its reason and the count the sources established.
    partial, _ = _event_trial(tmp_path / "partial", [], status="partial", expected=1, reason="the run journal reports 1 completed compaction passes and the observer recorded 0")
    assert evidence.verify_manifest(partial, _TRIAL, plan, run_ids=_RUNS, thread_id=_THREAD) is None
    # Request evidence never claims a count from other sources.
    requests = _model_requests_plan()
    directory = _collect(tmp_path / "requests", requests, [("lead", 1)])
    manifest = evidence.read_manifest(directory)
    evidence_manifest.write_manifest(directory, manifest.model_copy(update={"entries": (manifest.entries[0].model_copy(update={"expected": 1}),)}))
    assert "claims a count from other sources" in evidence.verify_manifest(directory, _TRIAL, requests)


def _write_observations(directory: Path, trial: evidence.TrialIdentity, plan: evidence.EvidencePlan, members: dict[str, dict[str, Any]], *, run_ids: tuple[str, ...]) -> None:
    """Write record files and the manifest a collector would close with.

    ``members`` maps an evidence id to its ``rows`` (record dicts without the
    trial, which is filled in) and the other manifest entry fields. An entry
    with ``status: missing`` gets no file, and its observer is left unloaded.
    """
    observations = evidence_manifest.observations_dir(directory)
    observations.mkdir(parents=True, exist_ok=True)
    entries, loaded = [], []
    for planned in plan.observed():
        member = dict(members[planned.evidence])
        rows = [{**row, "trial": trial.model_dump(mode="json")} for row in member.pop("rows", [])]
        provider = next(item for item in plan.observers if item["name"] == planned.provider)
        if member.get("status") == "missing":
            entries.append(evidence.ManifestEntry(evidence=planned.evidence, provider=str(planned.provider), records=0, **member))
            continue
        loaded.append(evidence.LoadedObserver(identity=provider, assemblies=len(run_ids)))
        content = "".join(json.dumps(row) + "\n" for row in rows).encode("utf-8")
        (observations / f"{planned.evidence}.jsonl").write_bytes(content)
        fields = {"status": "complete", "records": len(rows), "file": f"{planned.evidence}.jsonl", "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)} | member
        entries.append(evidence.ManifestEntry(evidence=planned.evidence, provider=str(planned.provider), **fields))
    manifest = evidence.ObservationManifest(trial=trial, evidence_plan_sha256=plan.digest, observers=tuple(loaded), entries=tuple(entries), run_ids=run_ids)
    evidence_manifest.write_manifest(directory, manifest)


@pytest.mark.parametrize(
    "task_id,damage,failed",
    [
        ("system-stable-tool-result", "wrong-layer", None),
        ("system-stable-tool-result", "wrong-caller", None),
        ("system-stable-tool-result", "drift", "retry-observed"),
        ("system-stable-tool-result", "receipt", "tool-result-seen"),
        ("system-stable-first-durable", "receipt", "tool-result-seen"),
    ],
)
def test_source_tasks_bind_the_request_and_exclude_missed_scenarios(tmp_path: Path, task_id: str, damage: str, failed: str | None):
    task = load_tasks([task_id])[0]
    if damage == "drift":
        # This variant requires a retry as a precondition for comparing the two prompts.
        next(check for check in task.checks if check.id == "retry-observed").precondition = True
    plan = synthetic.write_plan(tmp_path, [task])
    plan.evidence_plan = _model_requests_plan()
    write_json(tmp_path / EXPERIMENT_FILE, plan)
    for arm in ("control", "treatment"):
        example = read_json(task.reference_dir / "evidence.json")
        rows = example["model_requests.v1"]
        if arm == "treatment":
            if damage == "wrong-layer":
                rows[-1]["call"]["placement"] = "model_logical"
            elif damage == "wrong-caller":
                rows[0]["call"]["caller"] = "subagent:other"
            elif damage == "drift":
                rows.pop()
            else:
                for row in rows:
                    for message in row["facts"]["messages"]:
                        if message["role"] == "tool":
                            message["tool_call_ids"] = ["other-call"]
        run_ids = tuple(dict.fromkeys(row["call"]["run_id"] for row in rows))
        events, runs = [], []
        for run_id in run_ids:
            log = synthetic.EventLog(run_id=run_id)
            log.start("go")
            log.ai("done")
            log.finish()
            events.extend(log.events)
            runs.append(synthetic.run_record(log.events))
        directory = synthetic.write_trial(tmp_path, task_id=task.id, arm=arm, events=events, runs=runs, state=example["conversation_state.v1"], seal=False)
        trial = evidence.TrialIdentity(execution_id=plan.execution_id, task_id=task.id, arm=arm, rep=1)
        _write_observations(directory, trial, plan.evidence_plan, {"model_requests.v1": {"rows": rows}}, run_ids=run_ids)
        seal_trial(tmp_path, directory)
    control, treatment = grade_output(tmp_path)
    assert control.passed is True
    paired = build_report(tmp_path)["paired"]
    if failed is None:
        assert treatment.triage == "eval_error" and treatment.passed is None and "observations_broken" in treatment.flags
        assert paired["pairs"] == 0 and paired["pass_rate_delta_pp"] is None
        return
    assert failed in [c.id for c in treatment.checks if not c.passed]
    if damage == "drift":
        assert treatment.triage == "eval_error" and treatment.passed is None and "scenario_missed" in treatment.flags
        assert paired["pairs"] == 0 and paired["pass_rate_delta_pp"] is None
    else:
        assert treatment.triage == "behavior" and treatment.passed is False
        assert paired["pairs"] == 1 and paired["pass_rate_delta_pp"] == -100


def _compaction_events(*, compacted: bool) -> list[dict[str, Any]]:
    log = synthetic.EventLog()
    log.start("go")
    if compacted:
        # The messages the compaction removed are in the journal before its pass.
        for _, kind, role, text in _TURNS:
            log.add(kind, "message", {"type": role, "content": text}, {"usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}} if role == "ai" else None)
        log.add("middleware:summarize", "middleware", {"name": "DeerFlowSummarizationMiddleware", "hook": "before_model", "action": "summary_result", "changes": {"summarized_message_count": 4, "noop": False}})
    log.ai("Done.")
    log.finish(delivered=[])
    return log.events


def _compaction_state(*, compacted: bool) -> dict[str, Any]:
    state = synthetic.thread_state()
    if compacted:
        state["values"]["summary_text"] = _SUMMARY
    return state


_COMPACTION_PROBE = """
def compactions(ctx):
    view = ctx.evidence.get("context_compaction.v1")
    records = view.require()
    return {"passed": len(records) == view.expected, "fields": {"records": len(records), "expected": view.expected, "state": view.state}, "detail": ""}
"""


@pytest.mark.parametrize("damage", ["missing", "malformed", "event", "caller"])
def test_unconfirmed_compaction_excludes_only_its_own_pair(tmp_path: Path, damage: str):
    task = _make_task_dir(tmp_path / "tasks", "compaction-task", checks=[{"id": "compactions", "kind": "python", "fn": "probe:compactions", "requires": [_COMPACTION]}], probe_code=_COMPACTION_PROBE)
    out = tmp_path / "run"
    plan = synthetic.write_plan(out, [task], trials=2)
    plan.evidence_plan = evidence.resolve_evidence([_need(_COMPACTION, by="compaction-task/compactions")], _catalog(_compaction_observer()))
    write_json(out / EXPERIMENT_FILE, plan)
    for arm in ("control", "treatment"):
        for rep in (1, 2):
            events = _compaction_events(compacted=True)
            state = _compaction_state(compacted=True)
            row = _event_row(run_id=synthetic.RUN_ID, turn=1, thread_id=synthetic.THREAD_ID)
            if (arm, rep) == ("treatment", 1):
                if damage == "event":
                    events[0]["event_type"] = []
                elif damage == "caller":
                    row["event"].update(caller="subagent:other", host_task_id="other")
                elif damage == "missing":
                    del state["values"]["messages"]
                else:
                    state["values"]["messages"] = [{}]
            directory = synthetic.write_trial(out, task_id=task.id, arm=arm, rep=rep, events=events, state=state, seal=False)
            identity = evidence.TrialIdentity(execution_id=plan.execution_id, task_id=task.id, arm=arm, rep=rep)
            member = {"rows": [row], "expected": 1, "basis": (evidence.SUMMARY_RESULT, evidence.SUMMARY_TEXT)}
            _write_observations(directory, identity, plan.evidence_plan, {_COMPACTION: member}, run_ids=(synthetic.RUN_ID,))
            seal_trial(out, directory)

    failed = [g for g in grade_output(out) if g.passed is not True]
    assert [(g.arm, g.rep, g.triage, g.passed) for g in failed] == [("treatment", 1, "eval_error", None)]
    assert "observations_broken" in failed[0].flags
    paired = build_report(out)["paired"]
    assert (paired["pairs"], paired["pass_rate_delta_pp"]) == (1, 0)


def test_report_selects_only_named_numeric_facts_and_marks_excluded_peers(tmp_path: Path):
    task = _make_task_dir(
        tmp_path / "tasks",
        "trigger",
        checks=[{"id": "observe", "kind": "python", "fn": "probe:observe", "report_fields": ["counts.hits", "seen", "counts.absent", "name"]}],
        probe_code="""
def observe(ctx):
    return {"passed": True, "fields": {"counts": {"hits": 0, "private": 123456}, "seen": True, "name": "private-prompt"}, "detail": "unpublished"}
""",
    )
    out = tmp_path / "run"
    synthetic.write_plan(out, [task], trials=2)
    for arm, rep in (("control", 1), ("treatment", 1), ("control", 2)):
        synthetic.write_trial(out, task_id=task.id, arm=arm, rep=rep, events=synthetic.delivery_events("go", []))
    grade_output(out)
    report = build_report(out)
    rows = report["trial_checks"]
    assert len(rows) == 3 and {(r["arm"], r["rep"]) for r in rows if not r["included"]} == {("control", 2)}
    assert all(r["facts"] == {"observe.counts.hits": 0, "observe.seen": True, "observe.counts.absent": None, "observe.name": None} for r in rows)
    markdown = (out / REPORT_MD_FILE).read_text(encoding="utf-8")
    assert "observe.counts.hits=0" in markdown and "observe.counts.absent=n/a" in markdown and "observe.seen=true" in markdown
    assert "private-prompt" not in markdown and "counts.private" not in markdown and "unpublished" not in markdown
    assert "1/2" in markdown and "excluded" in markdown


def test_grade_and_report_tell_the_five_states_of_event_evidence_apart(tmp_path: Path):
    from scripts.benchmark.agent_tasks.cli.presentation.grade import render_grade
    from scripts.benchmark.agent_tasks.cli.presentation.report import render_summary

    task = _make_task_dir(tmp_path / "tasks", "compaction-task", checks=[{"id": "compactions", "kind": "python", "fn": "probe:compactions", "requires": [_COMPACTION]}], probe_code=_COMPACTION_PROBE)
    out = tmp_path / "run"
    plan = synthetic.write_plan(out, [task], trials=3)
    plan.evidence_plan = evidence.resolve_evidence([_need(_COMPACTION, by="compaction-task/compactions")], _catalog(_compaction_observer()))
    write_json(out / EXPERIMENT_FILE, plan)
    one = {"rows": [_event_row(run_id=synthetic.RUN_ID, turn=1, thread_id=synthetic.THREAD_ID)], "expected": 1, "basis": (evidence.SUMMARY_RESULT, evidence.SUMMARY_TEXT)}
    lost = "the run journal reports 1 completed compaction passes and the observer recorded 0"
    cases = {
        ("control", 1): ("compacted", True, one),
        ("treatment", 1): ("compacted", True, one),
        ("control", 2): ("zero", False, {"rows": [], "expected": 0, "basis": (evidence.SUMMARY_RESULT, evidence.SUMMARY_TEXT)}),
        ("treatment", 2): ("missing", True, {"status": "missing", "reason": collector_module.NOT_LOADED}),
        ("control", 3): ("partial", True, {"rows": [], "status": "partial", "reason": lost, "expected": 1, "basis": (evidence.SUMMARY_RESULT, evidence.SUMMARY_TEXT)}),
        # The collector claims a confirmed zero and the sealed journal shows a pass.
        ("treatment", 3): ("forged", True, {"rows": [], "expected": 0, "basis": (evidence.SUMMARY_RESULT, evidence.SUMMARY_TEXT)}),
    }
    for (arm, rep), (_, compacted, member) in cases.items():
        directory = synthetic.write_trial(out, task_id=task.id, arm=arm, rep=rep, events=_compaction_events(compacted=compacted), state=_compaction_state(compacted=compacted), seal=False)
        identity = evidence.TrialIdentity(execution_id=plan.execution_id, task_id=task.id, arm=arm, rep=rep)
        _write_observations(directory, identity, plan.evidence_plan, {_COMPACTION: member}, run_ids=(synthetic.RUN_ID,))
        seal_trial(out, directory)

    graded, summary = grade_module.grade_with_summary(out)
    grades = {(grade.arm, grade.rep): grade for grade in graded}
    by_case = {cases[key][0]: grade for key, grade in grades.items()}
    for case in ("compacted", "zero"):
        grade = by_case[case]
        assert grade.triage == "behavior" and grade.passed is True, case
        assert grade.checks[0].fields == {"records": 1 if case == "compacted" else 0, "expected": 1 if case == "compacted" else 0, "state": "complete"}
    # Missing and partial evidence leave the check unscored, keep the reason and stay apart.
    missing, partial, forged = by_case["missing"], by_case["partial"], by_case["forged"]
    assert (missing.triage, missing.passed, partial.triage, partial.passed) == ("eval_error", None, "eval_error", None)
    assert missing.checks[0].error == f"unobserved: {_COMPACTION} ({collector_module.NOT_LOADED})" and "unobserved" in missing.flags and "partial_evidence" not in missing.flags
    assert partial.checks[0].error == f"partial: {_COMPACTION} ({lost})" and "partial_evidence" in partial.flags and "unobserved" not in partial.flags
    # A claim the sealed files do not support is an integrity error, never a confirmed zero.
    assert (forged.triage, forged.passed) == ("eval_error", None) and "observations_broken" in forged.flags
    # Each gap points to the manifest that holds its reason, and the reason stays off the terminal.
    shown = render_grade(summary, True)
    assert shown.count(f"Open  {evidence.MANIFEST_PATH}") == 3 and "partial_evidence" in shown
    assert lost not in render_grade(summary, False)

    # A task's fixture of event evidence reads as a confirmed count of its rows.
    tree = tmp_path / "fixture"
    tree.mkdir()
    fixture = evidence.TrialIdentity(execution_id="0" * 32, task_id=task.id, arm="fixture", rep=1).model_dump(mode="json")
    write_json(tree / "evidence.json", {_COMPACTION: [{**_event_row(), "trial": fixture}]})
    view = _FixtureReader(tree, task.id, task.checks[0]).get(_COMPACTION)
    assert (len(view.records), view.expected, view.state) == (1, 1, "complete")
    write_json(tree / "evidence.json", {_COMPACTION: [{**_event_row(), "trial": fixture, "call": {"caller": "lead", "logical_call": 1, "attempt": 1, "placement": "model_physical"}}]})
    with pytest.raises(ValueError):
        _FixtureReader(tree, task.id, task.checks[0])

    report = build_report(out)
    rows = {(row["arm"], row["rep"]): row for row in report["observations"]}
    assert {cases[key][0]: (row["status"], row["records"], row.get("expected")) for key, row in rows.items()} == {
        "compacted": ("observed", 1, 1),
        "zero": ("no_events_confirmed", 0, 0),
        "missing": ("unobserved", None, None),
        # A partial row of event evidence shows its records next to the expected count.
        "partial": ("partial", 0, 1),
        "forged": ("unverified", None, None),
    }
    assert rows[("control", 3)]["reason"] == lost and rows[("treatment", 2)]["reason"] == collector_module.NOT_LOADED and "reason" not in rows[("control", 2)]
    markdown = (out / REPORT_MD_FILE).read_text(encoding="utf-8")
    assert "| Reason |" in markdown and f"| partial | 0 | {lost} |" in markdown
    for verbose in (False, True):
        text = render_summary(report, out, None, None, verbose=verbose)
        assert "2 observed (2 compaction events)" in text and "1 with zero compaction events, confirmed" in text
        assert "1 unobserved" in text and "1 partial" in text and "1 unverified" in text
        # Zero compactions never read as zero model calls, and no manifest reason reaches the terminal.
        assert "calls" not in text and lost not in text


def test_a_report_of_request_evidence_without_gaps_keeps_its_old_rows_and_table(tmp_path: Path):
    """A coverage row gets a reason and the table a reason column only when a row has one, so old reports stay byte-identical."""
    out = tmp_path / "run"
    plan = synthetic.write_plan(out, load_tasks([SALES]))
    plan.evidence_plan = _model_requests_plan()
    write_json(out / EXPERIMENT_FILE, plan)
    for arm in ("control", "treatment"):
        directory = synthetic.write_trial(out, task_id=SALES, arm=arm, events=synthetic.delivery_events("go", []), seal=False)
        identity = evidence.TrialIdentity(execution_id=plan.execution_id, task_id=SALES, arm=arm, rep=1)
        collector = collector_module.ObservationCollector(directory, identity, plan.evidence_plan)
        collector.register(plan.evidence_plan.observers[0])
        call = evidence.CallIdentity(run_id=synthetic.RUN_ID, caller="lead", logical_call=1, attempt=1, placement="model_physical")
        collector.record("model_requests.v1", observer_fixture.OBSERVER_NAME, call, evidence.model_request_facts([]).model_dump(mode="json"))
        collector.close([synthetic.RUN_ID])
        seal_trial(out, directory)
    grade_output(out)
    report = build_report(out)
    assert report["observations"] == [{"task_id": SALES, "arm": arm, "rep": 1, "evidence": "model_requests.v1", "status": "observed", "records": 1} for arm in ("control", "treatment")]
    table = [
        "## Observation coverage",
        "",
        "| Task | Arm | Rep | Evidence | Status | Records |",
        "| --- | --- | ---: | --- | --- | ---: |",
        f"| {SALES} | control | 1 | model_requests.v1 | observed | 1 |",
        f"| {SALES} | treatment | 1 | model_requests.v1 | observed | 1 |",
        "",
    ]
    markdown = (out / REPORT_MD_FILE).read_text(encoding="utf-8").splitlines()
    start = markdown.index(table[0])
    assert markdown[start : start + len(table)] == table and "Reason" not in "\n".join(markdown)


def test_request_and_event_evidence_share_a_trial_and_read_apart(tmp_path: Path):
    plan = _compaction_plan(with_requests=True)
    assert [item["name"] for item in plan.observers] == [_COMPACTION_PROVIDER, observer_fixture.OBSERVER_NAME]
    call = evidence.CallIdentity(run_id="run-03", turn=3, caller="lead", logical_call=1, attempt=1, placement="model_physical")
    request = {"record_version": 1, "evidence": "model_requests.v1", "provider": observer_fixture.OBSERVER_NAME, "seq": 1, "call": call.model_dump(mode="json"), "facts": evidence.model_request_facts([]).model_dump(mode="json")}
    directory = tmp_path / "trial"
    (directory).mkdir()
    (directory / EVENTS_FILE).write_text("".join(json.dumps(event) + "\n" for event in _journal(("run-03", 4))), encoding="utf-8", newline="\n")
    write_json(directory / STATE_FILE, {"values": {"summary_text": _SUMMARY, "messages": []}})
    members = {
        _COMPACTION: {"rows": [_event_row()], "expected": 1, "basis": (evidence.SUMMARY_RESULT, evidence.SUMMARY_TEXT)},
        "model_requests.v1": {"rows": [request, {**request, "seq": 2, "call": {**request["call"], "attempt": 2}}]},
    }
    _write_observations(directory, _TRIAL, plan, members, run_ids=_RUNS)
    manifest = json.loads((directory / evidence.MANIFEST_PATH).read_text(encoding="utf-8"))
    request_entry = next(entry for entry in manifest["entries"] if entry["evidence"] == "model_requests.v1")
    assert "expected" not in request_entry and "basis" not in request_entry
    reader = evidence.open_evidence(directory, _TRIAL, plan, [_COMPACTION, "model_requests.v1"], run_ids=_RUNS, thread_id=_THREAD)
    events, requests = reader.get(_COMPACTION), reader.get("model_requests.v1")
    # Each evidence numbers its own records and keeps its own identity and completeness basis.
    assert [(r.seq, r.event.turn, r.call) for r in events.records] == [(1, 3, None)] and (events.expected, events.basis, events.state) == (1, (evidence.SUMMARY_RESULT, evidence.SUMMARY_TEXT), "complete")
    assert [(r.seq, r.call.attempt, r.event) for r in requests.records] == [(1, 1, None), (2, 2, None)] and (requests.expected, requests.basis, requests.state) == (None, (), "complete")
    # A record of one kind in the other's file is refused.
    misplaced = tmp_path / "misplaced"
    shutil.copytree(directory, misplaced)
    swapped = {**members, "model_requests.v1": {"rows": [{**_event_row(), "evidence": "model_requests.v1", "provider": observer_fixture.OBSERVER_NAME}]}}
    _write_observations(misplaced, _TRIAL, plan, swapped, run_ids=_RUNS)
    assert "not an observation record" in evidence.verify_manifest(misplaced, _TRIAL, plan, run_ids=_RUNS, thread_id=_THREAD)
    # An optional event evidence the plan could not provide is not selected, never an empty list.
    optional = evidence.resolve_evidence([_need(_COMPACTION, required=False)], _catalog())
    view = evidence.open_evidence(tmp_path / "none", _TRIAL, optional, [_COMPACTION]).get(_COMPACTION)
    assert (view.status, view.state) == ("unobserved", "not_selected") and view.reason.startswith("no_provider")
    with pytest.raises(evidence.EvidenceIntegrityError):
        view.require()


def test_restamp_after_redaction_keeps_counts_and_a_salvaged_trial_reads_as_partial(tmp_path: Path):
    plan = _model_requests_plan()
    directory = _collect(tmp_path, plan, [("lead", 1)])
    records = evidence_manifest.observations_dir(directory) / "model_requests.v1.jsonl"
    records.write_text(records.read_text(encoding="utf-8").replace("run-01", "$RUN_ID"), encoding="utf-8", newline="\n")
    assert evidence.restamp_manifest(directory) == ["observations/model_requests.v1.jsonl"]
    assert evidence.verify_manifest(directory, _TRIAL, plan) is None and evidence.read_manifest(directory).entries[0].records == 1
    assert evidence.restamp_manifest(directory) == []

    # The process died after two records and before close; a torn third line is dropped.
    crashed = tmp_path / "crashed"
    collector = collector_module.ObservationCollector(crashed, _TRIAL, plan)
    for _ in range(2):
        collector.begin_logical_call("lead")
        logical, attempt, _ = collector.next_attempt("lead")
        collector.record("model_requests.v1", observer_fixture.OBSERVER_NAME, evidence.CallIdentity(caller="lead", logical_call=logical, attempt=attempt, placement="model_physical"), evidence.model_request_facts([]).model_dump(mode="json"))
    with (evidence_manifest.observations_dir(crashed) / "model_requests.v1.jsonl").open("a", encoding="utf-8") as handle:
        handle.write('{"evidence": "model_req')
    manifest = collector_module.salvage_manifest(crashed, _TRIAL, plan)
    assert manifest is not None and (manifest.entries[0].status, manifest.entries[0].records) == ("partial", 2)
    view = evidence.open_evidence(crashed, _TRIAL, plan, ["model_requests.v1"]).get("model_requests.v1")
    assert (view.status, view.complete, len(view.records), view.reason) == ("available", False, 2, collector_module.NOT_CLOSED)


def _unwrapped(middleware):
    from deerflow.extensions.isolation import IsolatedMiddleware

    return middleware.inner if isinstance(middleware, IsolatedMiddleware) else middleware


def _stack_from(extensions):
    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig

    return build_middlewares(config={"configurable": {}}, model_name="gpt-4o", app_config=AppConfig(sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider")), extensions=extensions)


def _lead_stack_with_observer(provider: evidence.ProviderDescriptor):
    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.extensions.registry import ExtensionRegistry

    contributor = observer_fixture.ObserverContributor(provider)
    registry = ExtensionRegistry()
    with registry.attributed_to("fixture:install"):
        registry.middlewares(contributor)
    stack = build_middlewares(
        config={"configurable": {}},
        model_name="gpt-4o",
        app_config=AppConfig(sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider")),
        extensions=registry.build(),
    )
    return stack, contributor


def test_fixture_observer_mounts_through_the_extension_api_and_records_each_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from langchain.agents.middleware.types import ModelRequest, ModelResponse

    from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
    from deerflow.extensions.isolation import IsolatedMiddleware
    from deerflow.extensions.stack import middleware_implements
    from scripts.benchmark.agent_tasks.runtime.scripted_model import ScriptedChatModel, ScriptedProviderError

    plan = _model_requests_plan(markers={"durable": "<durable_context>"})
    collector = collector_module.ObservationCollector(tmp_path / "trial", _TRIAL, plan)
    with collector_module.activate(collector):
        stack, contributor = _lead_stack_with_observer(observer_fixture.descriptor(markers={"durable": "<durable_context>"}))
    inner = [middleware.inner if isinstance(middleware, IsolatedMiddleware) else middleware for middleware in stack]
    logical = next(i for i, m in enumerate(inner) if isinstance(m, observer_fixture.LogicalBoundary))
    retry = next(i for i, m in enumerate(inner) if isinstance(m, LLMErrorHandlingMiddleware))
    physical = next(i for i, m in enumerate(inner) if isinstance(m, observer_fixture.PhysicalObserver))
    assert logical < retry < physical and contributor.contributions == 1
    assert [type(m).__name__ for m in inner[physical + 1 :] if middleware_implements(m, "wrap_model_call")] == []

    # Drive the real retry middleware between the two placements; only the provider call and the clock are replaced.
    error_handling = stack[retry]
    monkeypatch.setattr(error_handling, "_build_retry_delay_ms", lambda *args, **kwargs: 0)
    sent: list[Any] = []
    failures = iter([ScriptedProviderError("busy", status_code=503)])

    def provider(request):
        sent.append(request)
        failure = next(failures, None)
        if failure is not None:
            raise failure
        return ModelResponse(result=[AIMessage(content="done")])

    def chain(request):
        return stack[logical].wrap_model_call(request, lambda r: error_handling.wrap_model_call(r, lambda q: stack[physical].wrap_model_call(q, provider)))

    messages = [HumanMessage(content="edit the file"), ToolMessage(content="<durable_context>ok", tool_call_id="call_0")]
    request = ModelRequest(model=ScriptedChatModel(), messages=list(messages), system_message=SystemMessage(content="System."), tools=[], runtime=SimpleNamespace(context={"run_id": "run-01"}))
    with collector_module.activate(collector):
        collector.note_run("run-01")
        chain(request)
        chain(request)
    collector.close()

    # The observer passed the same request on, unchanged, on every attempt.
    assert len(sent) == 3 and all(item.messages == messages for item in sent)
    records = evidence.open_evidence(tmp_path / "trial", _TRIAL, plan, ["model_requests.v1"]).get("model_requests.v1").require()
    assert [(r.call.logical_call, r.call.attempt, r.call.turn, r.call.run_id) for r in records] == [(1, 1, 1, "run-01"), (1, 2, 1, "run-01"), (2, 1, 1, "run-01")]
    assert {r.facts["markers"]["durable"] for r in records} == {1} and len({r.facts["system_sha256"] for r in records}) == 1
    # The token split is counted the way the context guard counts it.
    from langchain_core.messages.utils import count_tokens_approximately

    assert records[0].facts["tokens"] == {
        "system": count_tokens_approximately([SystemMessage(content="System.")]),
        "history": 0,
        "protected": count_tokens_approximately(messages),
        "total": count_tokens_approximately([SystemMessage(content="System."), *messages]),
        "tools": 0,
        "guard_total": count_tokens_approximately([SystemMessage(content="System.")]) + count_tokens_approximately(messages),
    }
    assert evidence.model_request_facts(messages).tokens is None


def test_fixture_observer_installs_as_a_plugin_and_the_preflight_stops_a_wrong_mount(tmp_path: Path):
    from deerflow.extensions.loader import ExtensionSpec, load_extensions

    plan = _model_requests_plan(markers={"durable": "<durable_context>"})
    spec = ExtensionSpec(name="fixture-model-requests", use="support.agent_tasks_observer:install", required=True, config={"identity": plan.observers[0]})
    loaded, diagnostics = load_extensions([spec])
    assert not [item for item in diagnostics if item.level == "error"]
    collector = collector_module.ObservationCollector(tmp_path / "trial", _TRIAL, plan)
    with collector_module.activate(collector):
        assert collector.loaded() == () and collector.preflight() == [f"observer {observer_fixture.OBSERVER_NAME} is planned and was not loaded"]
        with pytest.raises(collector_module.ObserverPreflightError):
            collector.require_planned_observers()
        stack = _stack_from(loaded)
        assert sum(isinstance(_unwrapped(m), observer_fixture.PhysicalObserver) for m in stack) == 1
        assert [item.identity for item in collector.loaded()] == [plan.observers[0]]
        collector.require_planned_observers()
    # The same plugin with other parameters is another identity; the preflight refuses it.
    other, _ = load_extensions([spec.model_copy(update={"config": {"identity": {**plan.observers[0], "params": {"markers": {}}}}})])
    # A preview registers and checks, and writes nothing.
    preview = collector_module.ObservationCollector(None, _TRIAL, plan, persist=False)
    with collector_module.activate(preview):
        _stack_from(other)
        assert "another params" in preview.preflight()[0]
        with pytest.raises(RuntimeError, match="preview"):
            preview.record("model_requests.v1", observer_fixture.OBSERVER_NAME, evidence.CallIdentity(caller="lead", logical_call=1, attempt=1, placement="model_physical"), {})
    assert preview.close() is None and not (tmp_path / "trial" / "observations" / "manifest.json").exists()
    from deerflow.extensions.loader import ExtensionLoadError

    with pytest.raises(ExtensionLoadError, match="failed to install"):
        load_extensions([spec.model_copy(update={"config": {"identity": {**plan.observers[0], "name": "fixture:other"}}})])


def test_ordinary_grade_and_report_of_an_archived_run_name_the_archive_form_and_its_versions(tmp_path: Path, capsys):
    import shlex

    from scripts.benchmark.agent_tasks.cli import build_parser
    from scripts.benchmark.agent_tasks.core.archive import VERSION

    design, run_event, first, second, report = (uuid4().hex for _ in range(5))
    # A path with a space and a quote must survive the copy into a shell.
    root = tmp_path / "it's archived"
    run = root / "runs" / design
    synthetic.write_trial(run, task_id="t", arm="control")
    entries = [
        {"id": run_event, "stage": "run", "status": "partial", "exit": 1, "run": design, "recorded": 1, "completed": 1, "planned": 2},
        {"id": first, "stage": "grade", "status": "complete", "exit": 0, "run": design, "grade": first, "passed": 1, "failed": 0, "unscored": 0},
        {"id": report, "stage": "report", "status": "complete", "exit": 0, "run": design, "grade": first, "pairs": 0},
        # A version can carry fields that the listing must not repeat.
        {"id": second, "stage": "grade", "status": "complete", "exit": 0, "run": design, "grade": second, "passed": 0, "failed": 1, "unscored": 0, "reason": "sk-made-up-secret"},
    ]
    (root / "index.json").write_text(json.dumps({"version": VERSION, "entries": entries, "selected": {}}), encoding="utf-8")

    def files():
        return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    before = files()

    def commands(text: str) -> list[list[str]]:
        found = [shlex.split(line.split("scripts.benchmark.agent_tasks ", 1)[1]) for line in text.splitlines() if "uv run python -m scripts.benchmark.agent_tasks " in line]
        for argv in found:
            build_parser().parse_args(argv)
        return found

    assert cli.main(["report", str(run)]) == 2
    refused = capsys.readouterr()
    # Several grades: each is named with the command that reports it, and none is chosen.
    assert refused.out == "" and f"is a run of the archive {root}" in refused.err and "never picks one" in refused.err
    assert commands(refused.err) == [["report", str(run), "--archive", str(root), "--grade-id", grade] for grade in (first, second)]
    assert f"reports {report[:8]}" in refused.err and "no report yet" in refused.err and "sk-made-up" not in refused.err

    assert cli.main(["grade", str(run)]) == 2
    refused = capsys.readouterr()
    assert "Reading experiment plan" not in refused.err and "sk-made-up" not in refused.err
    assert commands(refused.err)[-1] == ["grade", str(run), "--archive", str(root)]
    # The wrong archive is named with the right one.
    other = tmp_path / "other"
    other.mkdir()
    assert cli.main(["grade", str(run), "--archive", str(other)]) == 2
    assert commands(capsys.readouterr().err) == [["grade", str(run), "--archive", str(root)]]

    # Without a complete grade, a report points to grading first.
    (root / "index.json").write_text(json.dumps({"version": VERSION, "entries": entries[:1], "selected": {}}), encoding="utf-8")
    before[root / "index.json"] = (root / "index.json").read_bytes()
    assert cli.main(["report", str(run)]) == 2
    refused = capsys.readouterr()
    assert "no complete grade yet" in refused.err and commands(refused.err) == [["grade", str(run), "--archive", str(root)]]
    assert files() == before and not (run / "grades.jsonl").exists() and not (run / "report.json").exists()
