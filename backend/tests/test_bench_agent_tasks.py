"""Offline contracts of the agent task evals: definitions and the evidence bundle."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from support.symlinks import symlink_or_skip

from scripts.benchmark.agent_tasks import cli, synthetic, trial
from scripts.benchmark.agent_tasks.bundle import (
    EXPERIMENT_FILE,
    GRADES_FILE,
    USER_DATA_MANIFEST_FILE,
    CheckResult,
    ExperimentRecord,
    GradeRecord,
    TaskDigests,
    TrialBundle,
    TrialError,
    TrialKey,
    iter_trials,
    read_experiment,
    read_grades,
    read_json,
    stray_trial_directories,
    trial_dir,
    user_data_path,
    write_json,
    write_jsonl,
)
from scripts.benchmark.agent_tasks.cli import build_parser
from scripts.benchmark.agent_tasks.scripted_model import ScriptError, ScriptFault, load_script
from scripts.benchmark.agent_tasks.spec import (
    ExperimentSpec,
    TaskSpec,
    is_task_id,
    load_experiment,
    load_task,
    load_tasks,
    require_unique_tasks,
    task_grader_digest,
    task_input_digest,
)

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
    task = load_tasks(["deliver-csv-summary"])[0]
    with pytest.raises(ValueError, match="more than once: deliver-csv-summary"):
        require_unique_tasks([task, task.model_copy()])


@pytest.mark.parametrize("spelling", ["./deliver-csv-summary", "deliver-csv-summary/", "../tasks/deliver-csv-summary"])
def test_a_task_is_named_by_its_id_and_never_by_a_path(spelling: str):
    # Each spelling loads the directory of ``deliver-csv-summary``, so beside
    # the id it would run the task twice and keep one pair.
    assert not is_task_id(spelling) and not is_task_id(str(load_tasks(["deliver-csv-summary"])[0].root)) and is_task_id("deliver-csv-summary")
    with pytest.raises(ValueError, match="not a task id"):
        load_tasks(["deliver-csv-summary", spelling])
    with pytest.raises(ValidationError, match="not a task id"):
        ExperimentSpec.model_validate(EXPERIMENT | {"tasks": ["deliver-csv-summary", spelling]})


def test_the_input_digest_hashes_exactly_the_files_the_agent_is_given(tmp_path: Path):
    source = load_tasks(["deliver-csv-summary"])[0].root
    assert source is not None
    root = tmp_path / "deliver-csv-summary"
    shutil.copytree(source, root, ignore=shutil.ignore_patterns("__pycache__"))
    before = task_input_digest(load_task(root))
    uploads = root / "seed" / "uploads"
    (uploads / ".DS_Store").write_bytes(b"\0")
    (uploads / "nested").mkdir()
    (uploads / "nested" / "deep.csv").write_text("a,b\n", encoding="utf-8")
    (root / "seed" / "notes.txt").write_text("beside uploads", encoding="utf-8")
    symlink_or_skip(uploads / "link.csv", uploads / "sales.csv")

    task = load_task(root)

    # None of the four is uploaded, so none may change the digest; the three a
    # task author could have meant for the agent are reported.
    assert [path.name for path in task.seed_uploads()] == ["sales.csv"]
    assert task_input_digest(task) == before
    assert [path.relative_to(root / "seed").as_posix() for path in task.seed_strays()] == ["notes.txt", "uploads/link.csv", "uploads/nested/deep.csv"]

    (uploads / "second.csv").write_text("a,b\n", encoding="utf-8")
    assert [path.name for path in load_task(root).seed_uploads()] == ["sales.csv", "second.csv"]
    assert task_input_digest(load_task(root)) != before
    assert [task.seed_strays() for task in load_tasks()] == [[], [], []]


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


def test_a_record_is_written_whole_and_survives_text_that_has_no_utf8_form(tmp_path: Path):
    # A model can write the escape of a lone surrogate into its output, and a
    # probe can copy the decoded character into a grade.
    grade = GradeRecord(experiment="demo", task_id="t", arm="control", rep=1, triage="behavior", passed=False, checks=[CheckResult(id="c", kind="python", passed=False, fields={"seen": "a\ud800b", "名": "值"})])
    write_jsonl(tmp_path / GRADES_FILE, [grade])
    write_json(tmp_path / "one.json", grade)

    assert read_grades(tmp_path) == [grade]
    assert GradeRecord.model_validate(read_json(tmp_path / "one.json")) == grade
    # Text that has a UTF-8 form is still written as it is.
    plain = grade.model_copy(update={"checks": [CheckResult(id="c", kind="python", passed=True, fields={"名": "值"})]})
    write_jsonl(tmp_path / GRADES_FILE, [plain])
    assert "值" in (tmp_path / GRADES_FILE).read_text(encoding="utf-8")
    assert sorted(path.name for path in tmp_path.iterdir()) == [GRADES_FILE, "one.json"]


def test_a_failed_write_keeps_the_previous_file(tmp_path: Path):
    write_json(tmp_path / "kept.json", {"version": 1})

    with pytest.raises(TypeError):
        write_json(tmp_path / "kept.json", {"version": 2, ("not", "a key"): 0})

    assert read_json(tmp_path / "kept.json") == {"version": 1}
    assert [path.name for path in tmp_path.iterdir()] == ["kept.json"]


def test_a_plan_that_cannot_be_read_is_an_error_and_a_missing_one_is_not(tmp_path: Path):
    assert read_experiment(tmp_path) is None

    record = ExperimentRecord(
        name="demo", declared_lever="tool_search.enabled", spec=EXPERIMENT, spec_sha256="0" * 64, tasks={"t": TaskDigests(input="a", grader="b")}, trials=1, model={"name": "scripted"}, started_at="2026-01-01T00:00:00Z"
    )
    write_json(tmp_path / EXPERIMENT_FILE, record)
    assert read_experiment(tmp_path) == record

    # The shape before the digest was split: one string per task. Reading on
    # without it would skip the comparison of the task files.
    write_json(tmp_path / EXPERIMENT_FILE, record.model_dump(mode="json") | {"tasks": {"t": "a"}})
    with pytest.raises(ValueError, match="not an experiment record this version can read"):
        read_experiment(tmp_path)
    (tmp_path / EXPERIMENT_FILE).write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="not an experiment record this version can read"):
        read_experiment(tmp_path)


def test_a_directory_that_is_not_named_for_a_repetition_is_not_a_trial(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    first = synthetic.write_trial(tmp_path, task_id="deliver-csv-summary", arm="control", rep=1, status="harness_error", error=TrialError(phase="setup", type="RuntimeError", message="x"))
    # Copies someone left beside the trial: a backup, a zero-padded name, a signed one.
    for name in ("1.bak", "01", "+1", "0"):
        shutil.copytree(first, first.parent / name)

    assert [bundle.directory.name for bundle in iter_trials(tmp_path)] == ["1"]
    assert [path.name for path in stray_trial_directories(tmp_path)] == ["+1", "0", "01", "1.bak"]
    # Grading goes on with the one trial, and the command names what it left out.
    assert cli.main(["grade", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert "1 trials graded: 1 blocked" in captured.out
    assert captured.err.count("not a trial directory") == 4 and str(first.parent / "1.bak") in captured.err


def test_a_trial_bundle_gives_the_manifest_written_at_collection(tmp_path: Path):
    synthetic.write_trial(tmp_path, task_id="t", files={"outputs/a.json": "{}"})
    bundle = TrialBundle(trial_dir(tmp_path, "t", "control", 1))

    assert [(item["path"], item["bytes"]) for item in bundle.manifest["files"]] == [("outputs/a.json", 2)]
    (bundle.directory / USER_DATA_MANIFEST_FILE).unlink()
    assert bundle.manifest is None


def test_a_script_that_is_wrong_is_told_apart_from_an_error_it_asks_for(tmp_path: Path):
    # ``raise: <message>`` is an error the script asks for. A script that cannot
    # be read is the fault of the test double, and a grader must not count it
    # against the agent.
    assert issubclass(ScriptFault, ScriptError)
    script = tmp_path / "script.yaml"
    script.write_text("turns: []\n", encoding="utf-8")
    with pytest.raises(ScriptFault):
        load_script(script)
    script.write_text("turns:\n- - raise: boom\n", encoding="utf-8")
    assert load_script(script) == [[{"raise": "boom"}]]


def test_run_exits_nonzero_when_no_trial_got_past_the_harness(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    # A caller that reads only the exit code must not take a run in which nothing ran for a result.
    outcomes = iter([["harness_error", "harness_error"], ["harness_error", "completed"], []])
    monkeypatch.setattr(cli, "_load", lambda experiment: (None, []))
    monkeypatch.setattr(trial, "run_experiment", lambda spec, tasks, *, out, live: [SimpleNamespace(status=status) for status in next(outcomes)])

    assert cli.main(["run", "demo", "--out", "x"]) == 1
    assert "every trial failed in the harness" in capsys.readouterr().err
    assert cli.main(["run", "demo", "--out", "x"]) == 0
    assert cli.main(["run", "demo", "--out", "x"]) == 0


def test_cli_exposes_the_pipeline_stages():
    parser = build_parser()

    # A trial process runs in its own directory, so a relative path is made absolute once, here.
    run = parser.parse_args(["run", "demo", "--out", "x"])
    assert run.live is False and run.out == Path("x").resolve() and run.out.is_absolute()
    assert parser.parse_args(["plan", "demo"]).out is None
    assert parser.parse_args(["plan", "demo", "--out", "x"]).out == Path("x").resolve()
    assert parser.parse_args(["validate-tasks"]).tasks == []
    for stage in ("grade", "report"):
        assert parser.parse_args([stage, "x"]).out == Path("x").resolve()
