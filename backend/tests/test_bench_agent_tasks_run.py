"""The run side of the agent task evals: config merge, plan, and trials through the real Gateway.

Every trial starts its own process with a real Gateway app, so the suite keeps
the number of real trials small: one paired experiment, one timeout, and the
failure paths. The scripted model is the only double.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from scripts.benchmark.agent_tasks import trial as trial_module
from scripts.benchmark.agent_tasks.bundle import (
    ARM_FILE,
    EXPERIMENT_FILE,
    USER_DATA_MANIFEST_FILE,
    ArmRecord,
    ExperimentRecord,
    TrialBundle,
    arm_dir,
    iter_trials,
    read_json,
    trial_dir,
    user_data_path,
)
from scripts.benchmark.agent_tasks.cli import main as cli_main
from scripts.benchmark.agent_tasks.config import PINS, SCRIPTED_MODEL_USE, deep_merge, trial_budget, trial_config, trial_context
from scripts.benchmark.agent_tasks.plan import BY_TASK_FILE, PlanRefused, check_lever, check_supported, descriptor_diff, git_provenance, literal_secrets, plan_experiment
from scripts.benchmark.agent_tasks.scripted_model import ID_PREFIX
from scripts.benchmark.agent_tasks.spec import Budget, ExperimentSpec, load_experiment, load_task, load_tasks, resolve_experiment
from scripts.benchmark.agent_tasks.trial import ASSEMBLY_FILE, FAULT_ENV, run_experiment, run_trial, schedule

pytestmark = pytest.mark.benchmark

SCRIPTED = {"name": "scripted", "use": SCRIPTED_MODEL_USE, "model": "scripted"}
TOOL_SEARCH_ARMS = {"control": {"config": {"tool_search": {"enabled": False}}}, "treatment": {"config": {"tool_search": {"enabled": True}}}}


def _spec(**overrides) -> ExperimentSpec:
    data = {"name": "t", "declared_lever": "tool_search.enabled", "model": SCRIPTED, "trials": 1, "tasks": ["*"], "arms": TOOL_SEARCH_ARMS}
    return ExperimentSpec.model_validate(data | overrides)


def _write_task(root: Path, task_id: str, **fields) -> Path:
    directory = root / task_id
    directory.mkdir(parents=True)
    data = {"type": "artifact_delivery", "turns": ["Say hello."], "checks": [{"id": "said", "kind": "event", "type": "run.terminal"}]} | fields
    (directory / "task.yaml").write_text(yaml.safe_dump(data), encoding="utf-8", newline="\n")
    return directory


def _write_script(root: Path, task_id: str, turns: list) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{task_id}.yaml"
    path.write_text(yaml.safe_dump({"turns": turns}), encoding="utf-8", newline="\n")
    return path


def _log(directory: Path) -> str:
    return (directory / "gateway.log").read_text(encoding="utf-8", errors="replace")


# --------------------------------------------------------------------------
# Offline: merge, schedule, refusals
# --------------------------------------------------------------------------


def test_config_merges_baseline_then_task_then_arm_and_replaces_lists(tmp_path: Path):
    task = load_task(
        _write_task(
            tmp_path,
            "merge",
            config={"tool_search": {"enabled": True, "auto_promote_top_k": 2}, "tools": [{"name": "ls", "group": "file:read", "use": "deerflow.sandbox.tools:ls_tool"}]},
            context={"thinking_enabled": False, "is_plan_mode": True},
            budget={"wall_seconds": 100, "max_tokens": 10},
        )
    )
    spec = _spec(arms={"control": {"config": {"tool_search": {"enabled": False}}, "context": {"is_plan_mode": False}}, "treatment": {"config": {"tool_search": {"enabled": True}}}})
    home = tmp_path / "home"

    control = trial_config(spec, task, spec.arms["control"], home)

    assert control["tool_search"] == {"enabled": False, "auto_promote_top_k": 2}
    assert [tool["name"] for tool in control["tools"]] == ["ls"], "a task's list replaces the baseline list"
    assert control["run_events"] == PINS["run_events"] and control["memory"] == PINS["memory"]
    assert control["models"] == [SCRIPTED]
    assert control["database"] == {"backend": "sqlite", "sqlite_dir": str(home / "db")}
    assert trial_context(task, spec.arms["control"]) == {"thinking_enabled": False, "is_plan_mode": False}
    assert trial_context(task, spec.arms["treatment"]) == {"thinking_enabled": False, "is_plan_mode": True}
    assert trial_budget(spec, task) == Budget(wall_seconds=100, max_tokens=10)
    assert trial_budget(_spec(budget={"wall_seconds": 5}), task) == Budget(wall_seconds=5)
    assert deep_merge({"a": {"b": 1, "c": [1]}}, {"a": {"c": [2]}}) == {"a": {"b": 1, "c": [2]}}


def test_baseline_names_validate_against_app_config(tmp_path: Path):
    from deerflow.config.app_config import AppConfig

    config = AppConfig.model_validate(trial_config(_spec(), load_tasks(["deliver-csv-summary"])[0], _spec().arms["control"], tmp_path))

    assert config.run_events.backend == "db"
    assert config.memory.enabled is False and config.title.enabled is False
    assert config.sandbox.use == "deerflow.sandbox.local:LocalSandboxProvider"
    assert sorted(tool.name for tool in config.tools) == ["glob", "grep", "ls", "read_file", "str_replace", "write_file"]
    assert config.skills.path == str(tmp_path / "skills")


def test_arms_alternate_which_goes_first_between_repetitions(tmp_path: Path):
    tasks = [load_task(_write_task(tmp_path, name)) for name in ("a", "b")]

    order = [(task.id, arm, rep) for task, arm, rep in schedule(_spec(trials=2), tasks)]

    assert order == [
        ("a", "control", 1),
        ("a", "treatment", 1),
        ("b", "control", 1),
        ("b", "treatment", 1),
        ("a", "treatment", 2),
        ("a", "control", 2),
        ("b", "treatment", 2),
        ("b", "control", 2),
    ]


def test_plan_refuses_unsupported_tasks_and_stray_differences(tmp_path: Path):
    autonomous = load_task(_write_task(tmp_path, "auto", interaction="autonomous"))
    docker = load_task(_write_task(tmp_path, "shell", sandbox="docker"))

    with pytest.raises(PlanRefused, match="autonomous.*auto.*docker.*shell"):
        check_supported([autonomous, docker])
    with pytest.raises(PlanRefused, match="outside the declared lever.*title.enabled"):
        check_lever(_spec(arms={"control": {"config": {"tool_search": {"enabled": False}}}, "treatment": {"config": {"tool_search": {"enabled": True}, "title": {"enabled": True}}}}))
    with pytest.raises(PlanRefused, match="do not differ"):
        check_lever(_spec(arms={"control": {}, "treatment": {}}))
    check_lever(_spec(declared_lever="subagent_enabled", arms={"control": {"context": {"subagent_enabled": False}}, "treatment": {"context": {"subagent_enabled": True}}}))


def test_descriptor_diff_names_the_entries_that_differ():
    left = {"tools": [{"name": "ls", "schema_hash": "a"}, {"name": "grep", "schema_hash": "b"}], "middlewares": [{"name": "A"}, {"name": "B"}], "effective_policies": {"x": 1, "y": 2}, "build": {"v": 1}}
    right = {"tools": [{"name": "ls", "schema_hash": "c"}], "middlewares": [{"name": "B"}, {"name": "A"}], "effective_policies": {"x": 1, "y": 3}, "build": {"v": 2}}

    assert descriptor_diff(left, right) == ["effective_policies.y", "middlewares.order", "tools.grep", "tools.ls"]


def test_provider_model_without_live_is_refused_before_any_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    started: list[object] = []
    monkeypatch.setattr(trial_module.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(trial_module.subprocess, "run", lambda *a, **k: started.append(a))
    spec = _spec(model={"name": "gpt", "use": "langchain_openai:ChatOpenAI", "model": "gpt-5", "api_key": "$OPENAI_API_KEY"})

    with pytest.raises(ValueError, match="calls a provider.*live"):
        run_experiment(spec, load_tasks(["deliver-csv-summary"]), out=tmp_path / "out")

    assert started == []
    assert not (tmp_path / "out").exists()


def test_scripted_run_without_a_script_is_refused_before_any_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    started: list[object] = []
    monkeypatch.setattr(trial_module.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(trial_module.subprocess, "run", lambda *a, **k: started.append(a))

    with pytest.raises(ValueError, match="no script for: deliver-csv-summary"):
        run_experiment(_spec(), load_tasks(["deliver-csv-summary"]), out=tmp_path / "out", scripts_dir=tmp_path / "empty")

    assert started == []


def test_literal_credentials_are_refused_before_any_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    started: list[object] = []
    monkeypatch.setattr(trial_module.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(trial_module.subprocess, "run", lambda *a, **k: started.append(a))
    model = {"name": "gpt", "use": "langchain_openai:ChatOpenAI", "model": "gpt-5", "api_key": "sk-live-123", "max_tokens": 4096, "default_headers": {"X-Auth-Token": "abc"}}
    spec = _spec(model=model)
    tasks = load_tasks(["deliver-csv-summary"])

    assert literal_secrets(model) == ["api_key", "default_headers.X-Auth-Token"]
    assert literal_secrets({"api_key": "$OPENAI_API_KEY", "max_tokens": 4096, "access_token": ""}) == []
    with pytest.raises(PlanRefused, match="model.api_key, model.default_headers.X-Auth-Token"):
        plan_experiment(spec, tasks, out=tmp_path / "plan")
    with pytest.raises(PlanRefused, match="literal values"):
        run_experiment(spec, tasks, out=tmp_path / "run", live=True)
    arm_secret = _spec(arms={"control": {"config": {"tool_search": {"enabled": False}}}, "treatment": {"config": {"tool_search": {"enabled": True}, "models": [{"name": "x", "api_key": "plain"}]}}})
    with pytest.raises(PlanRefused, match=r"arms.treatment.config.models\[0\].api_key"):
        plan_experiment(arm_secret, tasks)

    assert started == []
    assert not (tmp_path / "plan").exists() and not (tmp_path / "run" / EXPERIMENT_FILE).exists()


def test_provenance_hash_counts_untracked_files(tmp_path: Path):
    import subprocess

    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "init")
    head, clean = git_provenance(tmp_path)
    assert head and clean == hashlib.sha256(b"").hexdigest()

    (tmp_path / "ignored.py").write_text("ignored\n", encoding="utf-8")
    assert git_provenance(tmp_path)[1] == clean, "ignored files are not part of the tree"
    (tmp_path / "new_module.py").write_text("y = 2\n", encoding="utf-8")
    with_new = git_provenance(tmp_path)[1]
    assert with_new != clean
    (tmp_path / "new_module.py").write_text("y = 3\n", encoding="utf-8")
    assert git_provenance(tmp_path)[1] not in (clean, with_new), "the content of an untracked file counts"


# --------------------------------------------------------------------------
# Real assembly and real Gateway trials
# --------------------------------------------------------------------------


def test_plan_cli_refuses_arms_that_assemble_to_the_same_agent(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    # Title generation is off in the baseline, so its word limit reaches no
    # part of the assembled agent.
    experiment = tmp_path / "same.yaml"
    experiment.write_text(
        yaml.safe_dump(
            {
                "declared_lever": "title.max_words",
                "model": SCRIPTED,
                "tasks": ["deliver-csv-summary"],
                "arms": {"control": {"config": {"title": {"max_words": 6}}}, "treatment": {"config": {"title": {"max_words": 7}}}},
            }
        ),
        encoding="utf-8",
        newline="\n",
    )

    assert cli_main(["plan", str(experiment), "--out", str(tmp_path / "out")]) == 2

    assert "both arms assemble to the same agent" in capsys.readouterr().err
    assert not (tmp_path / "out" / EXPERIMENT_FILE).exists()


def test_scripted_experiment_runs_both_arms_through_the_gateway_and_writes_the_contract(tmp_path: Path):
    spec = load_experiment(resolve_experiment("smoke"))
    # A second task whose own config patch drops tools, so each arm assembles
    # a different agent for it than for the first task. Its trials must be
    # checked against their own task's plan, not against arm.json.
    patched = load_task(_write_task(tmp_path / "tasks", "say-hello", config={"tools": [{"name": "ls", "group": "file:read", "use": "deerflow.sandbox.tools:ls_tool"}]}))
    tasks = [*load_tasks(spec.tasks), patched]
    scripts = tmp_path / "scripts"
    _write_script(scripts, "say-hello", [[{"text": "Hello."}]])
    (scripts / "deliver-csv-summary.yaml").write_bytes(trial_module.script_path(tasks[0], trial_module.SCRIPTS_DIR).read_bytes())
    out = tmp_path / "out"

    records = run_experiment(spec, tasks, out=out, scripts_dir=scripts)

    assert [(record.task_id, record.arm, record.order, record.status) for record in records] == [
        ("deliver-csv-summary", "control", 0, "completed"),
        ("deliver-csv-summary", "treatment", 1, "completed"),
        ("say-hello", "control", 2, "completed"),
        ("say-hello", "treatment", 3, "completed"),
    ]
    experiment = ExperimentRecord.model_validate(read_json(out / EXPERIMENT_FILE))
    assert experiment.descriptor_diff, "the smoke arms must assemble differently"
    arms = {arm: ArmRecord.model_validate(read_json(arm_dir(out, arm) / ARM_FILE)) for arm in ("control", "treatment")}
    assert arms["control"].fingerprint != arms["treatment"].fingerprint
    by_task = {arm: read_json(arm_dir(out, arm) / BY_TASK_FILE) for arm in arms}
    for arm, arm_record in arms.items():
        assert by_task[arm]["deliver-csv-summary"] == arm_record.fingerprint
        assert by_task[arm]["say-hello"] != arm_record.fingerprint, "the task patch must change the assembly"
    for record in records[2:]:
        assert record.assembly_fingerprint == by_task[record.arm]["say-hello"]

    bundles = {bundle.key.arm: bundle for bundle in iter_trials(out) if bundle.key.task_id == "deliver-csv-summary"}
    assert set(bundles) == {"control", "treatment"}
    for arm, bundle in bundles.items():
        record = bundle.record
        # The agent the Gateway really assembled is the one plan assembled.
        assert record.assembly_fingerprint == arms[arm].fingerprint
        assert read_json(bundle.directory / ASSEMBLY_FILE)["matches_plan"] is True

        (run,) = bundle.runs
        assert record.run_ids == [run["run_id"]] and record.thread_id == run["thread_id"]
        assert run["status"] == "success"

        events = bundle.events
        seqs = [event["seq"] for event in events]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
        types = [event["event_type"] for event in events]
        assert types[-1] == "run.terminal" and events[-1]["content"] == {"status": "success"}
        responses = [event for event in events if event["event_type"] == "llm.ai.response"]
        # The scripted model played its four steps in order, each with usage.
        assert [event["content"]["id"] for event in responses] == [f"{ID_PREFIX}0:{step}" for step in range(4)]
        assert all(event["metadata"]["usage"]["input_tokens"] > 0 for event in responses)
        assert run["llm_call_count"] == 4
        assert run["total_tokens"] == sum(event["metadata"]["usage"]["total_tokens"] for event in responses)
        results = [event["content"] for event in events if event["event_type"] == "llm.tool.result"]
        assert [result["status"] for result in results] == ["success"] * 3
        (delivery,) = [event for event in events if event["event_type"] == "run.delivery"]
        assert [user_data_path(path) for path in delivery["content"]["paths"]] == ["outputs/summary.json"]

        summary = json.loads((bundle.user_data / "outputs" / "summary.json").read_text(encoding="utf-8"))
        expected = read_json(tasks[0].hidden_dir / "expected.json")
        assert summary == {"totals": expected["totals"], "grand_total": expected["grand_total"]}
        assert (bundle.user_data / "uploads" / "sales.csv").read_bytes() == (tasks[0].root / "seed" / "uploads" / "sales.csv").read_bytes()
        manifest = read_json(bundle.directory / USER_DATA_MANIFEST_FILE)
        content = (bundle.user_data / "outputs" / "summary.json").read_bytes()
        assert {"path": "outputs/summary.json", "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()} in manifest["files"]
        assert bundle.state is not None and bundle.state["values"]["messages"]
        assert bundle.gateway_log.stat().st_size > 0


def test_wall_budget_cancels_the_run_and_still_writes_the_evidence(tmp_path: Path):
    task = load_task(_write_task(tmp_path / "tasks", "slow"))
    script = _write_script(tmp_path / "scripts", "slow", [[{"block": True}]])
    spec = _spec(budget={"wall_seconds": 20})

    record = run_trial(spec, task, "control", 1, order=0, out=tmp_path / "out", planned_fingerprint=None, script=script)

    assert record.status == "timeout"
    assert record.error is not None and (record.error.phase, record.error.type) == ("run", "WallBudgetExceeded")
    bundle = TrialBundle(trial_dir(tmp_path / "out", "slow", "control", 1))
    (run,) = bundle.runs
    assert run["status"] == "interrupted" and record.run_ids == [run["run_id"]]
    assert bundle.events[-1]["event_type"] == "run.terminal"
    assert bundle.record == record


@pytest.mark.parametrize(
    ("fault", "status", "error_type"),
    [("seed:raise", "harness_error", "RuntimeError"), ("run:exit", "harness_error", "TrialProcessExited")],
)
def test_a_failing_trial_process_leaves_a_record_with_its_phase(tmp_path: Path, fault: str, status: str, error_type: str):
    task = load_tasks(["deliver-csv-summary"])[0]
    script = trial_module.script_path(task, trial_module.SCRIPTS_DIR)

    record = run_trial(_spec(), task, "treatment", 1, order=3, out=tmp_path, planned_fingerprint=None, script=script, extra_env={FAULT_ENV: fault})

    directory = trial_dir(tmp_path, task.id, "treatment", 1)
    assert f"agent-tasks: injected fault {fault}" in _log(directory)
    assert (record.status, record.order, record.error.phase, record.error.type) == (status, 3, fault.split(":")[0], error_type)
    assert record.thread_id is not None, "the thread was created before the fault"
    assert TrialBundle(directory).record == record


def test_a_hung_trial_process_is_killed_and_recorded_as_a_timeout(tmp_path: Path):
    task = load_tasks(["deliver-csv-summary"])[0]

    record = run_trial(_spec(budget={"wall_seconds": 1}), task, "control", 1, order=0, out=tmp_path, planned_fingerprint=None, script=None, kill_grace_seconds=1, extra_env={FAULT_ENV: "setup:hang"})

    directory = trial_dir(tmp_path, task.id, "control", 1)
    assert "agent-tasks: injected fault setup:hang" in _log(directory)
    assert record.status == "timeout"
    assert record.error is not None and (record.error.phase, record.error.type) == ("setup", "TrialKilled")
    assert TrialBundle(directory).record == record


def test_an_agent_that_differs_from_the_plan_makes_the_trial_a_harness_error(tmp_path: Path):
    task = load_tasks(["deliver-csv-summary"])[0]
    script = trial_module.script_path(task, trial_module.SCRIPTS_DIR)

    record = run_trial(_spec(), task, "control", 1, order=0, out=tmp_path, planned_fingerprint="0" * 64, script=script)

    assert record.status == "harness_error"
    assert record.error is not None and (record.error.phase, record.error.type) == ("run", "AssemblyMismatch")
    assembly = read_json(trial_dir(tmp_path, task.id, "control", 1) / ASSEMBLY_FILE)
    assert assembly["matches_plan"] is False and record.assembly_fingerprint == assembly["fingerprints"][0] != "0" * 64


def test_a_pair_whose_arms_ran_the_same_agent_fails_the_run():
    from scripts.benchmark.agent_tasks.bundle import TrialRecord

    def record(arm: str, rep: int, fingerprint: str) -> TrialRecord:
        clock = "2026-01-01T00:00:00+00:00"
        fields = {"experiment": "t", "task_id": "a", "order": 0, "status": "completed", "interaction": "interactive", "model_name": "m", "budget": Budget()}
        return TrialRecord(arm=arm, rep=rep, assembly_fingerprint=fingerprint, started_at=clock, finished_at=clock, wall_seconds=1, **fields)

    trial_module._refuse_identical_pairs([record("control", 1, "x"), record("treatment", 1, "y")])
    with pytest.raises(ValueError, match="same agent in: a rep 2"):
        trial_module._refuse_identical_pairs([record("control", 1, "x"), record("treatment", 1, "y"), record("treatment", 2, "x"), record("control", 2, "x")])
