"""Offline contracts of the agent task evals: definitions and the evidence bundle."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from scripts.benchmark.agent_tasks import synthetic
from scripts.benchmark.agent_tasks.bundle import (
    GRADES_FILE,
    USER_DATA_MANIFEST_FILE,
    CheckResult,
    GradeRecord,
    TrialError,
    TrialKey,
    iter_trials,
    read_grades,
    read_json,
    user_data_path,
    write_jsonl,
)
from scripts.benchmark.agent_tasks.cli import build_parser
from scripts.benchmark.agent_tasks.spec import ExperimentSpec, TaskSpec, load_experiment, load_task, load_tasks, task_grader_digest, task_input_digest

pytestmark = pytest.mark.benchmark

EXPERIMENT = {
    "name": "demo",
    "declared_lever": "tool_search.enabled",
    "model": {"name": "scripted", "use": "pkg:Model", "model": "scripted"},
    "tasks": ["*"],
    "arms": {"control": {"config": {"tool_search": {"enabled": False}}}, "treatment": {"config": {"tool_search": {"enabled": True}}}},
}


def test_every_committed_task_loads_with_its_directory_name_as_id():
    tasks = load_tasks()

    assert tasks, "no task directories found"
    for task in tasks:
        assert task.root is not None and task.root.name == task.id
        assert task.turns and task.checks

    sample = next(task for task in tasks if task.id == "deliver-csv-summary")
    assert [path.name for path in sample.seed_uploads()] == ["sales.csv"]
    assert [(check.id, check.kind) for check in sample.checks] == [("delivered", "delivered"), ("parses", "json_file"), ("totals", "python")]
    assert sample.checks[0].params == {"path": "outputs/summary.json"}


def test_task_rejects_duplicate_check_ids_and_unknown_fields():
    base = {"id": "t", "type": "artifact_delivery", "turns": ["do it"]}

    with pytest.raises(ValidationError, match="unique"):
        TaskSpec.model_validate(base | {"checks": [{"id": "a", "kind": "file_exists", "path": "x"}, {"id": "a", "kind": "file_exists", "path": "y"}]})
    with pytest.raises(ValidationError):
        TaskSpec.model_validate(base | {"checks": [{"id": "a", "kind": "file_exists"}], "surprise": 1})
    with pytest.raises(ValidationError):
        TaskSpec.model_validate(base | {"checks": []})


def test_experiment_needs_exactly_control_and_treatment(tmp_path: Path):
    spec = ExperimentSpec.model_validate(EXPERIMENT)
    assert spec.trials == 3
    assert spec.arms["treatment"].config == {"tool_search": {"enabled": True}}

    with pytest.raises(ValidationError, match="control"):
        ExperimentSpec.model_validate(EXPERIMENT | {"arms": {"control": {}, "candidate": {}}})

    path = tmp_path / "from-file.yaml"
    path.write_text("declared_lever: x\nmodel: {name: m}\ntasks: ['*']\narms: {control: {}, treatment: {}}\n", encoding="utf-8", newline="\n")
    assert load_experiment(path).name == "from-file"


def test_a_task_listed_twice_is_refused():
    # Both copies would be written into the same trial directory.
    with pytest.raises(ValidationError, match="more than once: deliver-csv-summary"):
        ExperimentSpec.model_validate(EXPERIMENT | {"tasks": ["deliver-csv-summary", "join-inventory-csv", "deliver-csv-summary"]})
    with pytest.raises(ValueError, match="more than once: deliver-csv-summary"):
        load_tasks(["deliver-csv-summary", "deliver-csv-summary"])


def _edit(path: Path, suffix: str) -> None:
    path.write_text(path.read_text(encoding="utf-8") + suffix, encoding="utf-8", newline="\n")


@pytest.mark.parametrize(
    ("change", "input_changes", "grader_changes"),
    [
        (lambda root: _edit(root / "seed/uploads/sales.csv", "9999,north,1,paid\n"), True, False),
        (lambda root: (root / "seed/uploads/extra.txt").write_text("more", encoding="utf-8"), True, False),
        (lambda root: _edit(root / "task.yaml", "budget: {wall_seconds: 30}\n"), True, False),
        (lambda root: _edit(root / "probe.py", "\n# a fixed check\n"), False, True),
        (lambda root: _edit(root / "hidden/expected.json", "\n"), False, True),
        # The description, the validation fixtures and files an editor leaves
        # behind change neither what the agent is given nor how it is graded.
        (lambda root: _edit(root / "task.yaml", "tier: regression\n"), False, False),
        (lambda root: _edit(root / "reference/outputs/summary.json", "\n"), False, False),
        (lambda root: _edit(root / "negative/missing-file/expect.json", "\n"), False, False),
        (lambda root: (root / "seed/uploads/.DS_Store").write_bytes(b"\0"), False, False),
        (lambda root: (root / "hidden/.DS_Store").write_bytes(b"\0"), False, False),
    ],
)
def test_the_two_task_digests_cover_the_agent_input_and_the_grader_apart(tmp_path: Path, change, input_changes: bool, grader_changes: bool):
    source = load_tasks(["deliver-csv-summary"])[0].root
    assert source is not None
    root = tmp_path / "deliver-csv-summary"
    shutil.copytree(source, root, ignore=shutil.ignore_patterns("__pycache__"))
    before = load_task(root)
    digests = task_input_digest(before), task_grader_digest(before)
    assert digests == (task_input_digest(load_tasks(["deliver-csv-summary"])[0]), task_grader_digest(load_tasks(["deliver-csv-summary"])[0]))

    change(root)

    after = load_task(root)
    assert (task_input_digest(after) != digests[0], task_grader_digest(after) != digests[1]) == (input_changes, grader_changes)


def test_changing_a_check_in_task_yaml_changes_only_the_grader_digest():
    task = load_tasks(["deliver-csv-summary"])[0]
    edited = task.model_copy(update={"checks": [check.model_copy(update={"id": f"{check.id}-2"}) for check in task.checks]})
    reworded = task.model_copy(update={"turns": [task.turns[0] + " Please."]})

    assert (task_input_digest(edited), task_grader_digest(edited) != task_grader_digest(task)) == (task_input_digest(task), True)
    assert (task_input_digest(reworded) != task_input_digest(task), task_grader_digest(reworded)) == (True, task_grader_digest(task))


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("/mnt/user-data/outputs/a.json", "outputs/a.json"),
        ("outputs/a.json", "outputs/a.json"),
        ("./outputs//a.json", "outputs/a.json"),
        ("outputs/sub/../a.json", "outputs/a.json"),
        # Paths that name nothing in the user data keep a form no file there has.
        ("/etc/passwd", "/etc/passwd"),
        ("/mnt/user-data-other/a.json", "/mnt/user-data-other/a.json"),
        ("/mnt/user-data/../etc/passwd", "../etc/passwd"),
        ("outputs/../../a.json", "../a.json"),
        ("/mnt/user-data", ""),
        (".", ""),
        ("  ", ""),
    ],
)
def test_user_data_path_normalizes_and_never_maps_an_outside_path_inside(given: str, expected: str):
    assert user_data_path(given) == expected


def test_synthetic_trial_round_trips_through_the_bundle_reader(tmp_path: Path):
    events = synthetic.delivery_events("summarize", ["outputs/summary.json"])
    synthetic.write_trial(tmp_path, task_id="deliver-csv-summary", arm="treatment", rep=2, events=events, files={"outputs/summary.json": '{"grand_total": 1400}'})
    synthetic.write_trial(
        tmp_path,
        task_id="deliver-csv-summary",
        arm="control",
        rep=10,
        status="harness_error",
        error=TrialError(phase="setup", type="RuntimeError", message="gateway did not start"),
    )
    synthetic.write_trial(tmp_path, task_id="deliver-csv-summary", arm="control", rep=9)

    bundles = list(iter_trials(tmp_path))

    assert [bundle.key for bundle in bundles] == [
        TrialKey("deliver-csv-summary", "control", 9),
        TrialKey("deliver-csv-summary", "control", 10),
        TrialKey("deliver-csv-summary", "treatment", 2),
    ]
    failed, delivered = bundles[1], bundles[2]
    assert failed.record.error is not None and failed.record.error.phase == "setup"
    assert failed.runs == [] and failed.events == [] and failed.state is None

    assert [event["seq"] for event in delivered.events] == list(range(1, len(events) + 1))
    assert delivered.events[-1]["event_type"] == "run.terminal"
    delivery = next(event for event in delivered.events if event["event_type"] == "run.delivery")
    assert [user_data_path(path) for path in delivery["content"]["paths"]] == ["outputs/summary.json"]
    assert delivery["content"]["stage"] == "presented" and delivery["content"]["matched_paths"] == delivery["content"]["paths"]
    # Shapes a real run produces and a reader must survive: an unnamed tool
    # result, and a successful result without deerflow_tool_meta.
    results = [event["content"] for event in delivered.events if event["event_type"] == "llm.tool.result"]
    assert [(result["name"], "deerflow_tool_meta" in result["additional_kwargs"], result["status"]) for result in results] == [("write_file", False, "success"), (None, False, "success")]
    assert delivered.record.run_ids == [delivered.runs[0]["run_id"]]
    assert delivered.runs[0]["llm_call_count"] == 3
    assert delivered.runs[0]["total_tokens"] == 3300

    content = (delivered.user_data / "outputs/summary.json").read_bytes()
    manifest = read_json(delivered.directory / USER_DATA_MANIFEST_FILE)
    assert manifest == {"files": [{"path": "outputs/summary.json", "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}]}


def test_synthetic_failures_have_the_shape_of_real_failed_runs():
    failed = synthetic.model_failure_events("p", error_type="RateLimitError")
    assert [event["event_type"] for event in failed] == ["run.start", "llm.human.input", "llm.error", "run.end", "run.delivery", "run.terminal"]
    assert failed[2]["metadata"]["error_type"] == "RateLimitError" and failed[-1]["content"] == {"status": "error"}

    cancelled = synthetic.cancelled_events("p")
    assert [event["event_type"] for event in cancelled] == ["run.start", "llm.human.input", "run.error", "run.error", "run.delivery", "run.terminal"]
    assert cancelled[2]["metadata"] == {"error_type": "CancelledError"} and cancelled[-1]["content"] == {"status": "interrupted"}


def test_grades_round_trip_and_keep_excluded_trials_without_a_verdict(tmp_path: Path):
    graded = GradeRecord(
        experiment="demo",
        task_id="t",
        arm="control",
        rep=1,
        triage="behavior",
        passed=False,
        checks=[CheckResult(id="totals", kind="python", passed=False, fields={"grand_total": 1530}, detail="expected 1400")],
        flags=["wrong_value"],
    )
    blocked = GradeRecord(experiment="demo", task_id="t", arm="treatment", rep=1, triage="blocked", triage_reason="provider rate limit", passed=None)
    write_jsonl(tmp_path / GRADES_FILE, [graded, blocked])

    assert read_grades(tmp_path) == [graded, blocked]


def test_cli_exposes_the_pipeline_stages():
    parser = build_parser()

    run = parser.parse_args(["run", "demo", "--out", "x"])
    assert run.live is False and run.out == Path("x")
    assert parser.parse_args(["plan", "demo"]).out is None
    assert parser.parse_args(["validate-tasks"]).tasks == []
    for stage in ("grade", "report"):
        assert parser.parse_args([stage, "x"]).out == Path("x")
