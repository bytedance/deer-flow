"""The run side of the agent task evals: config merge, plan, and trials through the real Gateway.

Every trial starts its own process with a real Gateway app, so the suite keeps
the number of real trials small: one paired experiment, one timeout, and the
failure paths. The scripted model is the only double.

The trials that do run are also graded and reported here, because that is the
only place where the grader meets evidence a real run wrote.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from support.symlinks import symlink_or_skip

from scripts.benchmark.agent_tasks import core
from scripts.benchmark.agent_tasks.cli import main as cli_main
from scripts.benchmark.agent_tasks.core import plan as plan_module
from scripts.benchmark.agent_tasks.core import run as run_module
from scripts.benchmark.agent_tasks.core import synthetic
from scripts.benchmark.agent_tasks.core.bundle import (
    ARM_FILE,
    EVENTS_FILE,
    EXPERIMENT_FILE,
    STATE_FILE,
    USER_DATA_MANIFEST_FILE,
    ArmRecord,
    ExperimentRecord,
    TrialBundle,
    arm_dir,
    iter_trials,
    read_experiment,
    read_grades,
    read_json,
    seal_trial,
    staged_scripts_dir,
    staged_tasks_dir,
    trial_dir,
    user_data_manifest,
    user_data_path,
    verify_seal,
)
from scripts.benchmark.agent_tasks.core.config import BACKEND_DIR, INHERITED_ENV, PINS, SCRIPTED_MODEL_USE, deep_merge, env_references, isolated_env, prepare_home, trial_budget, trial_config, trial_context, trial_model_name
from scripts.benchmark.agent_tasks.core.grade import grade_output
from scripts.benchmark.agent_tasks.core.interventions.base import resolve_intervention
from scripts.benchmark.agent_tasks.core.plan import PlanRefused, check_lever, check_supported, descriptor_diff, git_provenance, literal_secrets, plan_experiment
from scripts.benchmark.agent_tasks.core.report import build_report
from scripts.benchmark.agent_tasks.core.run import run_experiment, schedule
from scripts.benchmark.agent_tasks.core.spec import SCRIPTS_DIR, Budget, ExperimentSpec, load_experiment, load_task, load_tasks, resolve_experiment, script_path
from scripts.benchmark.agent_tasks.runtime import assembly as assembly_module
from scripts.benchmark.agent_tasks.runtime import gateway as gateway_module
from scripts.benchmark.agent_tasks.runtime import process as process_module
from scripts.benchmark.agent_tasks.runtime import scripted_model, worker
from scripts.benchmark.agent_tasks.runtime import trial as trial_module
from scripts.benchmark.agent_tasks.runtime.assembly import ASSEMBLY_FILE
from scripts.benchmark.agent_tasks.runtime.process import run_trial
from scripts.benchmark.agent_tasks.runtime.scripted_model import ID_PREFIX, SCRIPT_ENV, ScriptedChatModel, ScriptedProviderError, ScriptError, load_script
from scripts.benchmark.agent_tasks.runtime.worker import BUDGET_FROM_RUN_ENV, FAULT_ENV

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


def _planned(out: Path, task, *, spec: ExperimentSpec | None = None):
    """Write a plan for ``task`` into ``out``, as ``plan`` would, and return its staged copy.

    ``run_trial`` runs a trial only under a plan: the record repeats its
    execution id and the seal names it.
    """
    # No fingerprints: this plan assembled nothing, and the trial under it assembles a real agent.
    plan = synthetic.write_plan(out, [task], experiment=(spec or _spec()).name, fingerprints=False)
    return load_task(staged_tasks_dir(out) / task.id), plan


def _run_trial(spec: ExperimentSpec, task, arm: str, rep: int, *, out: Path, **kwargs):
    """``run_trial`` under a plan: one is written first when ``out`` has none, and the trial plays the staged task."""
    if read_experiment(Path(out).absolute()) is None:
        task, _ = _planned(Path(out), task, spec=spec)
    return run_trial(spec, task, arm, rep, out=out, **kwargs)


def _sealed(directory: Path) -> None:
    """The trial in ``directory`` is sealed against the plan of its output directory."""
    out = directory.parents[3]
    assert verify_seal(out, directory, read_experiment(out)) is None


def _log(directory: Path) -> str:
    return (directory / "gateway.log").read_text(encoding="utf-8", errors="replace")


def _wait_for(condition, what: str, timeout: float = 120.0) -> None:
    """Wait for a condition another process makes true. The timeout only bounds a broken run."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.05)


def _wait_for_log_then(monkeypatch: pytest.MonkeyPatch, log: Path, marker: str, *, interrupt: bool = False) -> None:
    """Make ``run_trial``'s wait start only once the trial process logged ``marker``.

    A trial's kill timer then starts after the child is known to be up, so a
    slow interpreter start cannot decide the test. With ``interrupt`` the wait
    raises ``KeyboardInterrupt`` instead, as Ctrl-C in the parent does.
    """
    real_popen = subprocess.Popen

    class Popen(real_popen):  # type: ignore[misc, valid-type]
        def wait(self, timeout: float | None = None) -> int:
            if timeout is not None:
                _wait_for(lambda: log.is_file() and marker in log.read_text(encoding="utf-8", errors="replace"), marker)
                if interrupt:
                    raise KeyboardInterrupt
            return super().wait(timeout)

    monkeypatch.setattr(process_module.subprocess, "Popen", Popen)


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

    assert config.run_events.backend == "db" and config.run_events.track_token_usage is True
    assert config.memory.enabled is False and config.title.enabled is False
    assert config.memory.backend_config == {"token_counting": "char"}, "no tokenizer download at Gateway start"
    assert (config.plugins, config.acp_agents, config.voice_input, config.guardrails.enabled) == ([], {}, None, False)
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


def test_local_environment_never_invokes_docker_and_accepts_legacy_settings(tmp_path, monkeypatch):
    from scripts.benchmark.agent_tasks.core.environment import checked_resources, load_profile
    from scripts.benchmark.agent_tasks.runtime.environments import preflight
    from scripts.benchmark.agent_tasks.runtime.environments.attempt import Attempt

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected subprocess"))
    profile = preflight(load_profile(None))
    first = Attempt(tmp_path, profile, {"arm": "control"})
    assert not first.env and first.prefix is None and first.finish() is None
    receipt = read_json(tmp_path / "environment.json")
    assert checked_resources(profile, receipt, {"arm": "control"}) == (receipt["attempt_id"],)
    assert "container_id" not in receipt


def test_docker_probe_runs_only_selected_capabilities_and_passes_pins_as_data(tmp_path, monkeypatch):
    import sqlite3

    from scripts.benchmark.agent_tasks.core import environment
    from scripts.benchmark.agent_tasks.core.spec import EnvironmentSpec
    from scripts.benchmark.agent_tasks.runtime.environments import aio_docker

    profile = environment.load_profile(EnvironmentSpec(profile="data-analysis-v1"))
    assert profile.versions == {"python.duckdb": "1.5.2", "python.openpyxl": "3.1.5"}
    monkeypatch.setattr(environment, "PROFILES_DIR", tmp_path)
    data = profile.model_dump(exclude_none=True) | {"profile": "sqlite", "capabilities": ["files", "shell", "python", "python.sqlite3"], "versions": {"python.sqlite3": sqlite3.sqlite_version}}
    path = tmp_path / "sqlite" / "profile.yaml"
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(data), encoding="utf-8", newline="\n")
    selected = environment.load_profile(EnvironmentSpec(profile="sqlite"))
    *_, code, pins = aio_docker.probe_command(selected)
    assert json.loads(pins) == {"capabilities": ["python", "python.sqlite3"], "versions": selected.versions}
    assert sqlite3.sqlite_version not in code
    result = subprocess.run([sys.executable, "-B", "-c", code, pins], check=True, capture_output=True, text=True)
    assert result.stdout.splitlines() == ["python", "python.sqlite3"]
    bad = selected.model_copy(update={"versions": {"python.sqlite3": "x'); raise Exception('injected') #"}})
    *_, same_code, bad_pins = aio_docker.probe_command(bad)
    assert same_code == code and json.loads(bad_pins)["versions"] == bad.versions
    result = subprocess.run([sys.executable, "-B", "-c", code, bad_pins], capture_output=True, text=True)
    assert result.returncode != 0 and result.stdout.splitlines()[-1] == "python.sqlite3"
    minimal = environment.FrozenEnvironment.model_validate(data | {"capabilities": ["files", "shell"], "versions": {}})
    assert "python" not in " ".join(aio_docker.probe_command(minimal))


def test_new_python_dependency_only_needs_a_profile(tmp_path, monkeypatch):
    from importlib.metadata import version

    from scripts.benchmark.agent_tasks.core import environment
    from scripts.benchmark.agent_tasks.core.spec import EnvironmentSpec
    from scripts.benchmark.agent_tasks.runtime.environments import aio_docker

    # The PyYAML distribution has a different name from the import. The package
    # is present in the test interpreter, which stands in for the image here.
    base = environment.load_profile(EnvironmentSpec(profile="data-analysis-v1"))
    data = base.model_dump(exclude_none=True) | {
        "profile": "with-yaml",
        "capabilities": ["shell", "python.yaml", "python", "files"],
        "versions": {"python.yaml": version("PyYAML")},
    }
    path = tmp_path / "with-yaml/profile.yaml"
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(data), encoding="utf-8", newline="\n")
    monkeypatch.setattr(environment, "PROFILES_DIR", tmp_path)
    profile = environment.load_profile(EnvironmentSpec(profile="with-yaml"))
    task = load_tasks(["deliver-csv-summary"])[0].model_copy(update={"sandbox": "docker", "requires": ["python.yaml"]})
    check_supported([task], profile)
    with pytest.raises(PlanRefused, match=r"missing capabilities: python\.yaml"):
        check_supported([task], base)
    assert environment.FrozenEnvironment.model_validate_json(profile.model_dump_json()) == profile

    def probe(selected):
        *_, code, payload = aio_docker.probe_command(selected)
        return code, subprocess.run([sys.executable, "-B", "-c", code, payload], capture_output=True, text=True)

    code, result = probe(profile)
    assert result.returncode == 0 and result.stdout.splitlines() == ["python", "python.yaml"]
    for changes, marker in [
        ({"versions": {"python.yaml": "0'); print(123) #"}}, "python.yaml"),
        ({"versions": {"python.json": "0"}, "capabilities": ["files", "shell", "python", "python.json"]}, "python.json"),
        ({"versions": {}, "capabilities": ["files", "shell", "python", "python.nonexistent_bench_module"]}, "python.nonexistent_bench_module"),
    ]:
        other, result = probe(environment.FrozenEnvironment.model_validate(data | changes))
        assert code == other and result.returncode != 0
        assert result.stdout.splitlines() == ["python", marker]

    for name in ("python.", "python.-bad", "python.from", "python._private", "python.a.b", "python.x/y", "python.a;exit()", "python.a\\b", "python.x\n", "shell.curl"):
        with pytest.raises(ValueError):
            environment.FrozenEnvironment.model_validate(data | {"capabilities": ["files", "shell", "python", name], "versions": {}})


def test_docker_preflight_uses_one_offline_probe_and_names_the_failure(monkeypatch):
    from scripts.benchmark.agent_tasks.core.environment import load_profile
    from scripts.benchmark.agent_tasks.core.spec import EnvironmentSpec
    from scripts.benchmark.agent_tasks.runtime.environments import aio_docker

    profile = load_profile(EnvironmentSpec(profile="data-analysis-small-v1"))
    runs = []
    removed = []
    leaked = []
    cid = "d" * 64

    def docker(endpoint, command, *args):
        if command == "version":
            return "28.0.0"
        if command == "image":
            return "sha256:" + ("a" if args[-1] == profile.image else "b") * 64
        if command == "container":
            if args[0] == "ls":
                assert "label=" + runs[-1][runs[-1].index("--label") + 1] in args
                return "\n".join(leaked)
            assert args == ("rm", "--force", cid)
            removed.append(leaked.pop())
            return cid
        assert command == "run"
        runs.append(args)
        if len(runs) == 2:
            raise subprocess.CalledProcessError(1, command, output="files\npython\npython.duckdb\n", stderr="private failure")
        if len(runs) == 3:
            leaked.append(cid)
            raise subprocess.TimeoutExpired(command, 30, output=b"files\npython\npython.openpyxl\n")
        return ""

    monkeypatch.setattr(aio_docker, "_endpoint", lambda: "unix:///test")
    monkeypatch.setattr(aio_docker, "_docker", docker)
    adapter = aio_docker.AioDocker(profile)
    frozen = adapter.preflight()
    entrypoint, *args = aio_docker.probe_command(profile)
    assert len(runs) == 1
    command = runs[0]
    assert {"--pull=never", "--network=none", "--rm"}.issubset(command)
    assert command[command.index("--entrypoint") :] == ("--entrypoint", entrypoint, frozen.image_id, *args)
    assert frozen.proxy_image_id == "sha256:" + "b" * 64
    env = aio_docker.AioDocker(frozen).worker_env("dfbench" + "0" * 32)
    assert (env["DEER_FLOW_SANDBOX_CPUS"], env["DEER_FLOW_SANDBOX_MEMORY"]) == ("1", "2g")
    with pytest.raises(PlanRefused, match=r"python\.duckdb") as error:
        adapter.preflight()
    assert len(runs) == 2 and "private" not in str(error.value)
    with pytest.raises(PlanRefused, match=r"python\.openpyxl"):
        adapter.preflight()
    assert removed == [cid] and not leaked
    assert command[command.index("--cpus") + 1] == "1"
    assert command[command.index("--memory") + 1] == "2g"
    assert len({args[args.index("--label") + 1] for args in runs}) == len(runs)


@pytest.mark.parametrize("changed", ["image", "proxy_image"])
def test_replay_rejects_changed_image_before_running_probe(monkeypatch, changed):
    from scripts.benchmark.agent_tasks.core.environment import load_profile
    from scripts.benchmark.agent_tasks.core.spec import EnvironmentSpec
    from scripts.benchmark.agent_tasks.runtime.environments import aio_docker

    record = load_profile(EnvironmentSpec(profile="data-analysis-small-v1")).model_copy(update={"image_id": "sha256:" + "a" * 64, "proxy_image_id": "sha256:" + "b" * 64})

    def docker(endpoint, command, *args):
        if command == "version":
            return "28.0.0"
        if command == "image":
            if args[-1] == getattr(record, changed):
                return "sha256:" + "c" * 64
            return record.image_id if args[-1] == record.image else record.proxy_image_id
        pytest.fail(f"unexpected Docker operation before verifying both pinned IDs: {command}")

    monkeypatch.setattr(aio_docker, "_endpoint", lambda: "unix:///test")
    monkeypatch.setattr(aio_docker, "_docker", docker)
    with pytest.raises(PlanRefused, match="environment drift"):
        aio_docker.AioDocker(record).preflight()


def test_docker_attempt_fails_closed_on_foreign_daemon_or_generation(tmp_path, monkeypatch):
    from scripts.benchmark.agent_tasks.core.environment import load_profile
    from scripts.benchmark.agent_tasks.core.spec import EnvironmentSpec
    from scripts.benchmark.agent_tasks.runtime.environments import aio_docker
    from scripts.benchmark.agent_tasks.runtime.environments.attempt import Attempt

    profile = load_profile(EnvironmentSpec(profile="data-analysis-v1")).model_copy(update={"image_id": "sha256:" + "a" * 64, "proxy_image_id": "sha256:" + "b" * 64})
    commands = []
    daemon = "local"
    running = {}

    def docker(endpoint, *args):
        commands.append(args)
        if args[0] == "info":
            return daemon
        if args[1] == "ls":
            return running.get(args[0], "")
        if args[1] == "inspect":
            return json.dumps({"deerflow.bench_prefix": attempt.prefix, "deerflow.role": "sandbox" if args[0] == "container" else "network"})
        assert args[1] == "rm"
        assert args[-1] == running.pop(args[0])
        return args[-1]

    monkeypatch.setattr(aio_docker, "_endpoint", lambda: "unix:///bench.sock")
    monkeypatch.setattr(aio_docker, "_docker", docker)
    attempt = Attempt(tmp_path, profile, {})
    assert attempt.env["DOCKER_HOST"] == "unix:///bench.sock"
    running.update(container="1" * 64, network="3" * 64)
    for foreign, recorded in [(True, "1" * 64), (False, "9" * 64)]:
        daemon = "other" if foreign else "local"
        with pytest.raises(ValueError):
            aio_docker.cleanup("unix:///bench.sock", "local", attempt.prefix, {"container_id": recorded})
        assert not any(cmd[1] == "rm" for cmd in commands)

    # A process may die after resource creation but before the admission receipt.
    assert attempt.finish() == "EnvironmentRecovery"
    assert not running
    assert read_json(tmp_path / "environment.json")["cleanup"] == {"status": "confirmed", "recovered": ["container_id", "network_id"]}
    assert ("container", "rm", "--force", "1" * 64) in commands
    assert ("network", "rm", "3" * 64) in commands
    (tmp_path / "retry").mkdir()
    retry = Attempt(tmp_path / "retry", profile, {})
    assert retry.prefix != attempt.prefix
    running["container"] = "2" * 64
    (retry.journal / "instance.json").write_text("{", encoding="utf-8")
    assert retry.finish() == "EnvironmentCleanupPending"
    assert running["container"] == "2" * 64
    running.clear()
    (tmp_path / "missing-daemon").mkdir()
    retry = Attempt(tmp_path / "missing-daemon", profile, {})
    daemon = "unknown"
    assert retry.finish() == "EnvironmentCleanupPending"
    assert read_json(tmp_path / "missing-daemon/environment.json")["cleanup"]["status"] == "pending"


def test_environment_cleanup_stops_scheduling_after_sealing_even_if_error_is_replaced(tmp_path, monkeypatch):
    from scripts.benchmark.agent_tasks.runtime.environments.local import LocalFiles

    def unavailable(self):
        raise OSError("cannot verify cleanup")

    _fake_assembly(monkeypatch)
    monkeypatch.setattr(LocalFiles, "check_cleanup", unavailable)
    monkeypatch.setattr(worker, "module_command", lambda *args: [str(tmp_path / "missing-worker")])
    monkeypatch.setattr(process_module, "redact", lambda *args: {})
    spec = load_experiment(resolve_experiment("smoke"))
    with pytest.raises(ValueError, match="cleanup unconfirmed"):
        run_experiment(spec, load_tasks(spec.tasks), out=tmp_path)
    (bundle,) = iter_trials(tmp_path)
    assert bundle.record.error.type == "RecordUnredactable"
    assert read_json(bundle.directory / "environment.json")["cleanup"]["status"] == "pending"
    _sealed(bundle.directory)


def test_docker_admission_persists_failures_even_if_a_tool_catches_them(tmp_path, monkeypatch):
    from scripts.benchmark.agent_tasks.runtime.environments import aio_provider

    backend = object.__new__(aio_provider._TrialBackend)
    backend.directory = tmp_path
    monkeypatch.setattr(backend, "_restricted_resources_status", lambda sid: "compatible")
    with pytest.raises(RuntimeError, match="adopt"):
        backend.discover("stale")
    assert (tmp_path / "violation").is_file()
    monkeypatch.setattr(aio_provider, "_trial_mounts", lambda *args: {"/mnt/skills/public": (tmp_path, False)})
    with pytest.raises(RuntimeError, match="mount"):
        backend.create("thread", "sid", [(str(tmp_path), "/mnt/skills/public", False)], user_id="user")
    assert not (tmp_path / "intent.json").exists()


@pytest.mark.skipif(os.environ.get("AGENT_TASKS_TEST_DOCKER") != "1", reason="requires local Docker Engine and AIO images")
def test_delivery_in_isolated_docker(tmp_path):
    """A private marker must survive two calls, but never survive between trials."""
    task = load_tasks(["deliver-csv-summary"])[0].model_copy(update={"sandbox": "docker"})
    spec = _spec(tasks=[task.id], trials=2, environment={"profile": "data-analysis-v1"})
    steps = yaml.safe_load(script_path(task, SCRIPTS_DIR).read_bytes())["turns"][0]
    for pos, command in [(0, "mkdir /tmp/agent-tasks-probe && echo fresh"), (2, "test -d /tmp/agent-tasks-probe && echo persisted")]:
        steps.insert(pos, {"tool_calls": [{"name": "bash", "args": {"description": "Check isolation", "command": command}}]})
    scripts = tmp_path / "scripts"
    _write_script(scripts, task.id, [steps])
    out = tmp_path / "out"
    records = run_experiment(spec, [task], out=out, scripts_dir=scripts)
    assert [r.status for r in records] == ["completed"] * 4
    receipts = []
    for bundle in iter_trials(out):
        receipt = read_json(bundle.directory / "environment.json")
        assert receipt["isolation_verified"] and receipt["cleanup"] == {"status": "confirmed", "recovered": []}
        receipts.append(receipt)
        shell = [e["content"] for e in bundle.events if e["event_type"] == "llm.tool.result" and e["content"]["name"] == "bash"]
        assert len(shell) == 2 and "fresh" in shell[0]["content"] and "persisted" in shell[1]["content"]
    for key in ("attempt_id", "container_id", "proxy_id", "network_id", "egress_id"):
        assert len({receipt[key] for receipt in receipts}) == 4
    assert all(grade.passed for grade in grade_output(out))
    assert build_report(out)["paired"]["pairs"] == 2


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
    monkeypatch.setattr(process_module.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(process_module.subprocess, "run", lambda *a, **k: started.append(a))
    spec = _spec(model={"name": "gpt", "use": "langchain_openai:ChatOpenAI", "model": "gpt-5", "api_key": "$OPENAI_API_KEY"})

    with pytest.raises(ValueError, match="call a provider.*live.*'gpt'"):
        run_experiment(spec, load_tasks(["deliver-csv-summary"]), out=tmp_path / "out")
    # spec.model is scripted, but a task or arm patch replaces the models.
    provider = [{"name": "gpt", "use": "langchain_openai:ChatOpenAI", "model": "gpt-5", "api_key": "$OPENAI_API_KEY"}]
    task_patched = load_task(_write_task(tmp_path / "tasks", "patched", config={"models": provider}))
    with pytest.raises(ValueError, match="call a provider.*'gpt'.*in patched/control"):
        run_experiment(_spec(), [task_patched], out=tmp_path / "out", scripts_dir=tmp_path)
    arm_patched = _spec(arms={"control": {"config": {"tool_search": {"enabled": False}}}, "treatment": {"config": {"tool_search": {"enabled": True}, "models": provider}}})
    with pytest.raises(ValueError, match="call a provider.*in deliver-csv-summary/treatment"):
        run_experiment(arm_patched, load_tasks(["deliver-csv-summary"]), out=tmp_path / "out")

    assert started == []
    assert not (tmp_path / "out").exists()


def test_scripted_run_without_a_script_is_refused_before_any_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    started: list[object] = []
    monkeypatch.setattr(process_module.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(process_module.subprocess, "run", lambda *a, **k: started.append(a))

    with pytest.raises(ValueError, match="no script for: deliver-csv-summary"):
        run_experiment(_spec(), load_tasks(["deliver-csv-summary"]), out=tmp_path / "out", scripts_dir=tmp_path / "empty")

    assert started == []


def test_literal_credentials_are_refused_before_any_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    started: list[object] = []
    monkeypatch.setattr(process_module.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(process_module.subprocess, "run", lambda *a, **k: started.append(a))
    model = {"name": "gpt", "use": "langchain_openai:ChatOpenAI", "model": "gpt-5", "api_key": "sk-live-123", "max_tokens": 4096, "default_headers": {"X-Auth-Token": "abc"}}
    spec = _spec(model=model)
    tasks = load_tasks(["deliver-csv-summary"])

    assert literal_secrets(model) == ["api_key", "default_headers.X-Auth-Token"]
    assert literal_secrets({"api_key": "$OPENAI_API_KEY", "max_tokens": 4096, "access_token": ""}) == []
    with pytest.raises(PlanRefused, match="model.api_key, model.default_headers.X-Auth-Token"):
        plan_experiment(spec, tasks, out=tmp_path / "plan")
    with pytest.raises(PlanRefused, match="literal values"):
        run_experiment(spec, tasks, out=tmp_path / "run", live=True)
    task_secret = load_task(_write_task(tmp_path / "tasks", "secret", config={"models": [{"name": "x", "use": "a:b", "api_key": "plain"}]}))
    with pytest.raises(PlanRefused, match=r"tasks.secret.arms.control.models\[0\].api_key"):
        plan_experiment(_spec(), [task_secret])
    arm_secret = _spec(arms={"control": {"config": {"tool_search": {"enabled": False}}}, "treatment": {"config": {"tool_search": {"enabled": True}, "models": [{"name": "x", "api_key": "plain"}]}}})
    with pytest.raises(PlanRefused, match=r"arms.treatment.config.models\[0\].api_key"):
        plan_experiment(arm_secret, tasks)

    assert started == []
    assert not (tmp_path / "plan").exists() and not (tmp_path / "run" / EXPERIMENT_FILE).exists()


def test_credentials_are_refused_in_headers_lists_urls_bearer_values_and_context(tmp_path: Path):
    hidden = ["sk-live-header", "sk-in-list", "hunter2", "sk-bearer", "sk-ctx", "pw-task", "cookie-val", "jwt-val"]
    model = {
        "name": "gpt",
        "use": "langchain_openai:ChatOpenAI",
        "api_key": "$OPENAI_API_KEY",
        "max_tokens": 4096,
        "streaming": True,
        "default_headers": {"Authorization": "Bearer sk-live-header", "X-Session-Cookie": "cookie-val"},
        "api_keys": ["sk-in-list", "$SECOND_KEY"],
        "base_url": "https://user:hunter2@api.example.com/v1",
    }
    arms = {
        "control": {"config": {"tool_search": {"enabled": False}}, "context": {"note": "Bearer sk-bearer", "credentials": {"jwt": "jwt-val"}}},
        "treatment": {"config": {"tool_search": {"enabled": True}}, "context": {"session_token": "sk-ctx"}},
    }
    task = load_task(_write_task(tmp_path / "tasks", "ctx", context={"db_password": "pw-task"}))

    with pytest.raises(PlanRefused) as refused:
        plan_experiment(_spec(model=model, arms=arms), [task], out=tmp_path / "out")

    message = str(refused.value)
    for path in (
        "model.default_headers.Authorization (a bearer token",
        "model.default_headers.X-Session-Cookie",
        "model.api_keys[0]",
        "model.base_url (a URL with user info",
        "arms.control.context.note (a bearer token",
        "arms.control.context.credentials.jwt",
        "arms.treatment.context.session_token",
        "tasks.ctx.context.db_password",
    ):
        assert path in message
    assert "model.api_keys[1]" not in message and "max_tokens" not in message and "streaming" not in message
    assert not any(value in message for value in hidden), "a refusal never repeats the value"
    assert not (tmp_path / "out").exists()
    # The loader resolves only a whole-value $NAME, so an embedded reference is refused too.
    assert literal_secrets({"Authorization": "Bearer $TOKEN", "url": "postgresql://u:$PW@db/x"}) == [
        "Authorization (a bearer token; put the whole header value in a variable)",
        "url (a URL with user info; put the whole URL in a variable)",
    ]
    assert literal_secrets({"Authorization": "$AUTH_HEADER", "url": "$DATABASE_URL", "base_url": "https://api.example.com", "auth": {"enabled": True}}) == []
    # A key is read word by word, and a key that describes a credential holds none.
    described = {"api_key_env": "OPENAI_API_KEY", "token_counting": "tiktoken", "token_url": "https://idp.example/token", "token_endpoint_auth_method": "client_secret_post", "auth_type": "oauth"}
    assert literal_secrets(described | {"author": "someone", "keywords": "a,b", "oauth_scope": "read", "tokenizer": "cl100k"}) == []
    held = {"apiKey": "v", "X-Api-Key": "v", "client_secret": "v", "access_tokens": ["v"], "Proxy-Authorization": "v", "db_passwd": "v", "private_key_pem": "v"}
    assert literal_secrets(held) == ["apiKey", "X-Api-Key", "client_secret", "access_tokens[0]", "Proxy-Authorization", "db_passwd", "private_key_pem"]


def test_plan_and_run_refuse_an_output_directory_that_is_not_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    started: list[object] = []
    monkeypatch.setattr(process_module.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(process_module.subprocess, "run", lambda *a, **k: started.append(a))
    used = tmp_path / "used"
    used.mkdir()
    (used / "grades.jsonl").write_text('{"stale": true}\n', encoding="utf-8", newline="\n")
    a_file = tmp_path / "file"
    a_file.write_text("x", encoding="utf-8", newline="\n")

    for target in (used, a_file):
        assert cli_main(["plan", "smoke", "--out", str(target)]) == 2
        assert "must be new or empty" in capsys.readouterr().err
        assert cli_main(["run", "smoke", "--out", str(target)]) == 2
        assert "must be new or empty" in capsys.readouterr().err

    assert started == []
    assert sorted(path.name for path in used.iterdir()) == ["grades.jsonl"]


def test_provenance_hash_counts_untracked_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # The developer's git config (signing, a global ignore file, identity) must not reach the test.
    home = tmp_path / "git-home"
    home.mkdir()
    for key, value in {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / "xdg"),
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }.items():
        monkeypatch.setenv(key, value)
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-q")
    (repo / ".gitignore").write_text("ignored.py\n", encoding="utf-8", newline="\n")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
    git("add", ".")
    git("commit", "-q", "-m", "init")
    head, clean = git_provenance(repo)
    assert head and clean == hashlib.sha256(b"").hexdigest()

    (repo / "ignored.py").write_text("ignored\n", encoding="utf-8", newline="\n")
    assert git_provenance(repo)[1] == clean, "ignored files are not part of the tree"
    (repo / "new_module.py").write_text("y = 2\n", encoding="utf-8", newline="\n")
    with_new = git_provenance(repo)[1]
    assert with_new != clean
    (repo / "new_module.py").write_text("y = 3\n", encoding="utf-8", newline="\n")
    assert git_provenance(repo)[1] not in (clean, with_new), "the content of an untracked file counts"


@pytest.mark.parametrize(
    ("lever", "arms", "refusal"),
    [
        # A whole list swapped under a narrower lever.
        ("tools.max_results", {"control": {"config": {"tools": [{"name": "ls", "use": "a:b"}]}}, "treatment": {"config": {"tools": [{"name": "bash", "use": "c:d"}]}}}, "outside.*: tools$"),
        # A parent mapping wiped in one arm.
        ("tool_search.enabled", {"control": {"config": {"tool_search": None}}, "treatment": {"config": {"tool_search": {"enabled": True}}}}, "outside.*: tool_search$"),
        # The same key changed in config and in the run context.
        (
            "subagent_enabled",
            {"control": {"config": {"subagent_enabled": False}, "context": {"subagent_enabled": False}}, "treatment": {"config": {"subagent_enabled": True}, "context": {"subagent_enabled": True}}},
            "both config and run context",
        ),
        # "context" names every context key.
        ("context", {"control": {"context": {"a": 1}}, "treatment": {"context": {"b": 2}}}, "does not name one"),
        # A context-only lever does not cover a config path of the same name.
        ("context.subagent_enabled", {"control": {"config": {"subagent_enabled": False}}, "treatment": {"config": {"subagent_enabled": True}}}, "outside.*: subagent_enabled$"),
        # 1 and True are different settings, so this stray difference counts.
        ("tool_search.enabled", {"control": {"config": {"tool_search": {"enabled": False}, "title": {"enabled": 1}}}, "treatment": {"config": {"tool_search": {"enabled": True}, "title": {"enabled": True}}}}, "outside.*: title.enabled$"),
    ],
)
def test_lever_guard_refuses_parent_overrides_and_split_levers(lever: str, arms: dict, refusal: str):
    with pytest.raises(PlanRefused, match=refusal):
        check_lever(_spec(declared_lever=lever, arms=arms))


def test_lever_guard_accepts_an_empty_patch_against_a_context_lever():
    # 0 and False differ in type, so the arms differ at the lever.
    check_lever(_spec(arms={"control": {"config": {"tool_search": {"enabled": 0}}}, "treatment": {"config": {"tool_search": {"enabled": False}}}}))
    check_lever(_spec(declared_lever="subagent_enabled", arms={"control": {}, "treatment": {"context": {"subagent_enabled": True}}}))
    check_lever(_spec(declared_lever="context.subagent_enabled", arms={"control": {"context": {}}, "treatment": {"context": {"subagent_enabled": True}}}))
    check_lever(_spec(declared_lever="tool_search", arms={"control": {"config": {}}, "treatment": {"config": {"tool_search": {"enabled": True}}}}))


def test_trial_environment_is_an_allowlist_plus_the_config_references(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    hostile = {
        "LANGSMITH_TRACING": "true",
        "LANGSMITH_API_KEY": "ls-secret",
        "LANGFUSE_SECRET_KEY": "lf",
        "GATEWAY_WORKERS": "4",
        "WEB_CONCURRENCY": "4",
        "ENVIRONMENT": "production",
        "PYTHON_DOTENV_DISABLED": "1",
        "AUTH_JWT_SECRET": "jwt",
        "DEER_FLOW_CONFIG_PATH": "/host/config.yaml",
        "DEERMEM_DATA_DIR": "/host/deermem",
        "PYTHONPATH": "/host/site",
        "SOME_FUTURE_DEERFLOW_SWITCH": "on",
    }
    for key, value in {**hostile, "OPENAI_API_KEY": "sk-from-env", "HTTPS_PROXY": "http://proxy:1", "PATH": "/usr/bin", "TMPDIR": "/host/tmp"}.items():
        monkeypatch.setenv(key, value)
    config = trial_config(_spec(model={"name": "gpt", "use": "x:y", "api_key": "$OPENAI_API_KEY", "base_url": "$OPENAI_BASE_URL"}), load_tasks(["deliver-csv-summary"])[0], _spec().arms["control"], tmp_path / "home")
    paths = prepare_home(tmp_path / "home", config)

    assert env_references(config) == {"OPENAI_API_KEY", "OPENAI_BASE_URL"}
    env = isolated_env(paths, references=env_references(config))

    assert (set(hostile) - {"DEER_FLOW_CONFIG_PATH", "DEERMEM_DATA_DIR", "PYTHONPATH"}) & set(env) == set()
    assert env["OPENAI_API_KEY"] == "sk-from-env" and "OPENAI_BASE_URL" not in env, "an unset reference stays unset"
    assert env["HTTPS_PROXY"] == "http://proxy:1" and env["PATH"] == "/usr/bin"
    assert env["DEER_FLOW_CONFIG_PATH"] == str(paths["config"]) and env["DEERMEM_DATA_DIR"] == str(paths["deermem"])
    assert env["PYTHONPATH"] == str(BACKEND_DIR)
    assert env["TMPDIR"] == env["TMP"] == env["TEMP"] == str(paths["tmp"]), "a library cache in the temporary directory is the trial's own"
    own = {"HOME", "DEER_FLOW_HOME", "DEER_FLOW_PROJECT_ROOT", "DEER_FLOW_CONFIG_PATH", "DEER_FLOW_EXTENSIONS_CONFIG_PATH", "DEER_FLOW_ENV_FILE", "DEERMEM_DATA_DIR", "PYTHONPATH", "PYTHONUNBUFFERED", "TMPDIR", "TMP", "TEMP"}
    assert set(env) <= INHERITED_ENV | own | {"OPENAI_API_KEY"}


def _no_process(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Record any attempt to start a trial or assembly process instead of starting it."""
    started: list[object] = []
    monkeypatch.setattr(process_module.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(process_module.subprocess, "run", lambda *a, **k: started.append(a))
    return started


def test_plan_refuses_patches_that_reach_runner_owned_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    started = _no_process(monkeypatch)
    lever = TOOL_SEARCH_ARMS
    owned = {
        # F5: a store shared between trials.
        "database": {"sqlite_dir": str(tmp_path / "shared")},
        # F1, F9: the token totals vanish from one arm.
        "run_events": {"track_token_usage": False},
        # F2: DeerMem builds its own chat model outside models:.
        "memory": {"enabled": True, "backend_config": {"model": {"provider": "openai", "model": "gpt-x"}}},
        # Replacing the parent of a runner-owned path.
        "skills": None,
        "plugins": [{"use": "x:y"}],
    }
    spec = _spec(arms={"control": {"config": {**lever["control"]["config"], **owned}}, "treatment": lever["treatment"]})
    task = load_task(_write_task(tmp_path / "tasks", "sandboxed", config={"sandbox": {"use": "other:Provider"}}))

    with pytest.raises(PlanRefused) as refused:
        plan_experiment(spec, [task], out=tmp_path / "out")

    message = str(refused.value)
    control = ("database.sqlite_dir", "run_events.track_token_usage", "memory.enabled", "memory.backend_config.model.provider", "skills", "plugins")
    for path in (*(f"arms.control.config.{path}" for path in control), "tasks.sandboxed.config.sandbox.use"):
        assert path in message
    assert "runner-owned memory: a background model built outside models:" in message
    assert started == [] and not (tmp_path / "out").exists()
    # The merged config is checked too, for a caller that skips plan.
    with pytest.raises(ValueError, match="changed runner-owned settings: database, run_events, sandbox, skills.path, memory, plugins"):
        trial_config(spec, task, spec.arms["control"], tmp_path / "home")


def test_plan_refuses_a_key_that_is_not_a_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    started = _no_process(monkeypatch)
    # AppConfig keeps an unknown top-level key without complaint; a dotted key is one unknown key.
    arms = {"control": {"config": {"tool_search": {"enabled": False}, "tool_search.enabled": True}}, "treatment": {"config": {"tool_search": {"enabled": True}, "tool_serach": {"x": 1}}}}

    with pytest.raises(PlanRefused, match=r'not fields of AppConfig.*arms.control.config\["tool_search.enabled"\], arms.treatment.config.tool_serach'):
        plan_experiment(_spec(arms=arms), load_tasks(["deliver-csv-summary"]))
    # The Gateway does read uploads.max_files; the refusal stands and no longer claims the key would change nothing.
    task = load_task(_write_task(tmp_path / "tasks", "uploads", config={"uploads": {"max_files": 1}}))
    with pytest.raises(PlanRefused) as refused:
        plan_experiment(_spec(), [task])
    assert "tasks.uploads.config.uploads" in str(refused.value) and "the Gateway reads a few of them" in str(refused.value)
    assert "change nothing" not in str(refused.value)
    assert started == []


@pytest.mark.parametrize(
    ("patch", "refusal"),
    [
        # R13: an approval nobody answers ends the run waiting_for_input.
        ({"hitl_approval": {"enabled": True, "tools": ["write_file"]}}, r"hitl_approval.enabled \(runner-owned hitl_approval: a tool approval pauses the run for a person"),
        # R16a: computer use acts on the desktop of the machine that runs the trial.
        ({"computer_use": {"enabled": True}}, r"computer_use.enabled \(runner-owned computer_use: a trial may not reach the machine that runs it"),
        # L1: the step limit is the trial's budget, sent with every run.
        ({"recursion_limit": 5}, r"recursion_limit \(runner-owned recursion_limit: the step limit is the trial's budget.max_steps"),
        ({"max_recursion_limit": 50}, r"max_recursion_limit \(runner-owned max_recursion_limit"),
        # The grader reads the Gateway's retry warning from the trial's log.
        ({"log_level": "error"}, r"log_level \(runner-owned log_level: the trial's log is evidence"),
        ({"logging": {"format": "json"}}, r"logging.format \(runner-owned logging: the trial's log is evidence"),
        # R16a list: an authorization provider is a class imported with Gateway privileges.
        ({"authorization": {"enabled": True}}, r"authorization.enabled \(runner-owned authorization"),
        # R16a list: a tool class can start a browser, reach the network or call a model outside models:.
        ({"tools": [{"name": "web_search", "group": "web", "use": "deerflow.community.ddg_search.tools:web_search_tool"}]}, r"config.ALLOWED_USE.*tasks.patched.config.tools\[0\].use"),
        ({"safety_finish_reason": {"detectors": [{"use": "some.module:Detector"}]}}, r"config.ALLOWED_USE.*tasks.patched.config.safety_finish_reason.detectors\[0\].use"),
    ],
)
def test_plan_refuses_a_patch_that_waits_for_a_person_reaches_the_host_or_moves_the_step_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patch: dict, refusal: str):
    started = _no_process(monkeypatch)
    task = load_task(_write_task(tmp_path / "tasks", "patched", config=patch))

    with pytest.raises(PlanRefused, match=refusal):
        plan_experiment(_spec(), [task], out=tmp_path / "out")

    assert started == [] and not (tmp_path / "out").exists()
    # The merged config is checked too, for a caller that skips plan.
    with pytest.raises(ValueError, match="runner-owned settings|outside ALLOWED_USE"):
        trial_config(_spec(), task, _spec().arms["control"], tmp_path / "home")


def test_a_patch_may_still_reconfigure_the_file_tools(tmp_path: Path):
    tools = [{"name": "ls", "group": "file:read", "use": "deerflow.sandbox.tools:ls_tool"}, {"name": "grep", "group": "file:read", "use": "deerflow.sandbox.tools:grep_tool", "max_results": 5}]
    task = load_task(_write_task(tmp_path / "tasks", "fewer", config={"tools": tools}))

    plan_module.check_patches(_spec(), [task])
    assert trial_config(_spec(), task, _spec().arms["control"], tmp_path / "home")["tools"] == tools


def test_the_loaded_config_is_checked_for_every_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from deerflow.config import app_config as app_config_module
    from deerflow.config.app_config import AppConfig

    config = trial_config(_spec(), load_tasks(["deliver-csv-summary"])[0], _spec().arms["control"], tmp_path)
    monkeypatch.setattr(app_config_module, "get_app_config", lambda: AppConfig.model_validate(config))
    assembly_module.check_pins()
    # A pin that did not reach the Gateway (an environment override, a renamed field) is a harness fault.
    for override, shown in (({"hitl_approval": {"enabled": True}}, "hitl_approval.enabled=True"), ({"computer_use": {"enabled": True}}, "computer_use.enabled=True"), ({"max_recursion_limit": 100}, "max_recursion_limit=100")):
        loaded = AppConfig.model_validate(deep_merge(config, override))
        monkeypatch.setattr(app_config_module, "get_app_config", lambda loaded=loaded: loaded)
        with pytest.raises(RuntimeError, match=f"did not load the runner's pins: {re.escape(shown)}"):
            assembly_module.check_pins()


def test_plan_refuses_a_seed_file_the_gateway_would_not_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # R2a: the upload endpoint skips this name and still answers with success.
    started = _no_process(monkeypatch)
    root = _write_task(tmp_path / "tasks", "bad-seed")
    (root / "seed" / "uploads").mkdir(parents=True)
    (root / "seed" / "uploads" / "bad:name.csv").write_text("a\n", encoding="utf-8", newline="\n")
    (root / "seed" / "uploads" / "good.csv").write_text("b\n", encoding="utf-8", newline="\n")

    with pytest.raises(PlanRefused, match=r"bad-seed: seed/uploads/bad:name.csv: the Gateway refuses this file name"):
        plan_experiment(_spec(), [load_task(root)], out=tmp_path / "out")
    assert started == [] and not (tmp_path / "out").exists()


def test_seed_upload_problems_compare_the_answer_and_the_stored_bytes(tmp_path: Path):
    stored = tmp_path / "uploads"
    stored.mkdir()
    (stored / "a.csv").write_bytes(b"a\n")
    (stored / "b.csv").write_bytes(b"changed\n")
    sent = {"a.csv": b"a\n", "b.csv": b"b\n"}
    answer = {"success": True, "files": [{"filename": "a.csv"}, {"filename": "b.csv"}], "skipped_files": []}

    assert gateway_module.seed_upload_problems(answer, {"a.csv": b"a\n"}, stored) == []
    assert gateway_module.seed_upload_problems(answer, sent, stored) == ["b.csv is stored with other bytes than were sent"]
    skipped = {"success": True, "files": [{"filename": "a.csv"}], "skipped_files": ["c:d.csv"]}
    assert gateway_module.seed_upload_problems(skipped, {"a.csv": b"a\n", "c:d.csv": b"c"}, stored) == [
        "the Gateway skipped ['c:d.csv']",
        "the answer does not list ['c:d.csv'] under their own names",
        "c:d.csv is not stored in the thread's uploads",
    ]
    assert gateway_module.seed_upload_problems(["not", "a", "mapping"], sent, stored) == ["the upload answer is not a mapping"]


def test_plan_refuses_a_referenced_value_that_occurs_in_a_staged_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # R4a: redaction rewrote the staged script, so both arms played a script nobody wrote.
    started = _no_process(monkeypatch)
    monkeypatch.setenv("AGENT_TASKS_CANARY_KEY", "grand_total")
    spec = _spec(model={**SCRIPTED, "api_key": "$AGENT_TASKS_CANARY_KEY"})
    out = tmp_path / "out"

    with pytest.raises(PlanRefused) as refused:
        plan_experiment(spec, load_tasks(["deliver-csv-summary"]), out=out)

    message = str(refused.value)
    assert "$AGENT_TASKS_CANARY_KEY in staged/scripts/deliver-csv-summary.yaml" in message
    assert "$AGENT_TASKS_CANARY_KEY in staged/tasks/deliver-csv-summary/hidden/expected.json" in message
    assert "grand_total" not in message, "a refusal never repeats the value"
    assert started == [] and not (out / "staged").exists() and not (out / EXPERIMENT_FILE).exists()


@pytest.mark.parametrize(
    ("text", "refusal"),
    [
        ("turns: [", "the script cannot be read"),
        (yaml.safe_dump({"turns": [[{"tool_calls": [{"args": {}}]}]]}), "'tool_calls' is a non-empty list of calls, each with a 'name'"),
    ],
)
def test_plan_and_run_refuse_a_script_that_cannot_be_played(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, refusal: str):
    # R12a: such a script ran, failed at its step, and was graded as a failure of the agent.
    started = _no_process(monkeypatch)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "deliver-csv-summary.yaml").write_text(text, encoding="utf-8", newline="\n")
    tasks = load_tasks(["deliver-csv-summary"])

    with pytest.raises(PlanRefused, match=re.escape(refusal)):
        plan_experiment(_spec(), tasks, out=tmp_path / "plan", scripts_dir=scripts)
    with pytest.raises(PlanRefused, match=re.escape(refusal)):
        run_experiment(_spec(), tasks, out=tmp_path / "run", scripts_dir=scripts)
    assert started == [] and not (tmp_path / "plan").exists() and not (tmp_path / "run").exists()


def test_a_credential_key_refuses_numbers_and_booleans_and_a_count_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # R9a: the meaning of the key decides, not the type of the value.
    found = literal_secrets(
        {
            "api_key": 12345678,
            "client_secret": True,
            "max_tokens": 4096,
            "max_completion_tokens": 1.5,
            "auth": {"enabled": True, "token_limit": 3},
            "default_headers": {"X-Auth": 123, "X-Retry-Count": 3, "X-Ref": "$HEADER_VALUE"},
        }
    )
    assert found == ["api_key", "client_secret", "default_headers.X-Auth", "default_headers.X-Retry-Count"]
    started = _no_process(monkeypatch)
    with pytest.raises(PlanRefused, match=r"literal values: model.api_key,") as refused:
        plan_experiment(_spec(model={**SCRIPTED, "api_key": 123456789012345}), load_tasks(["deliver-csv-summary"]), out=tmp_path / "out")
    assert "123456789012345" not in str(refused.value)
    assert started == [] and not (tmp_path / "out").exists()


def test_redaction_keeps_the_proxy_password_and_the_password_of_a_referenced_url():
    from scripts.benchmark.agent_tasks.core.config import check_redactable, redact_text, redaction_values

    # R9b: a referenced variable named like the proxy password's derived name took the name, and the password stayed.
    env = {"HTTPS_PROXY": "http://fake:proxyfake123@localhost", "HTTPS_PROXY_PASSWORD": "differentfakepass"}
    assert redact_text("proxyfake123 differentfakepass", redaction_values(["HTTPS_PROXY_PASSWORD"], env)) == "$HTTPS_PROXY_PASSWORD_2 $HTTPS_PROXY_PASSWORD"
    assert redact_text("proxyfake123", redaction_values([], env)) == "$HTTPS_PROXY_PASSWORD"
    # R9b: only the whole URL was redacted, not its password where it stands alone.
    url = {"AGENT_TASKS_DSN": "https://user:password1234@db.invalid/x"}
    values = redaction_values(["AGENT_TASKS_DSN"], url)
    assert redact_text("auth failed for password1234; dsn https://user:password1234@db.invalid/x", values) == "auth failed for $AGENT_TASKS_DSN_PASSWORD; dsn $AGENT_TASKS_DSN"
    # A password too short to find safely is refused, like a short value.
    with pytest.raises(ValueError, match=r"the password in \$AGENT_TASKS_DSN"):
        check_redactable({"AGENT_TASKS_DSN": "https://user:pw@db.invalid/x"})


def test_lever_paths_are_tuples_of_keys():
    # F1: a literal dotted key used to overwrite the nested setting it spells,
    # so the nested difference below was invisible.
    arms = {
        "control": {"config": {"tool_search": {"enabled": False, "auto_promote_top_k": 1}, "tool_search.auto_promote_top_k": 2}},
        "treatment": {"config": {"tool_search": {"enabled": True, "auto_promote_top_k": 2}, "tool_search.auto_promote_top_k": 2}},
    }
    with pytest.raises(PlanRefused, match=r"outside the declared lever 'tool_search.enabled': tool_search.auto_promote_top_k$"):
        check_lever(_spec(arms=arms))
    # A dotted key never counts as the lever it spells.
    dotted = {"control": {"config": {"tool_search.enabled": False}}, "treatment": {"config": {"tool_search.enabled": True}}}
    with pytest.raises(PlanRefused, match=r'outside the declared lever .*: \["tool_search.enabled"\]'):
        check_lever(_spec(arms=dotted))


def test_literal_secrets_follow_ancestry_headers_userinfo_and_reference_syntax():
    found = literal_secrets(
        {
            "auth": {"basic": "plain"},
            "api_keys": {"prod": "plain", "dev": ["plain"]},
            "url": "https://token@example.invalid",
            "api_key": "$",
            "client_secret": "$1",
            "X-Auth-Header": "plain",
            "default_headers": {"X-Request-Source": "plain", "X-Ref": "$HEADER_VALUE"},
            "prompt_cache_key": "abc",
            "token_counting": "char",
            "auth_type": "oauth",
        }
    )
    assert [item.split(" ")[0] for item in found] == ["auth.basic", "api_keys.prod", "api_keys.dev[0]", "url", "api_key", "client_secret", "X-Auth-Header", "default_headers.X-Request-Source", "prompt_cache_key"]
    assert "user info" in found[3]
    # The refusal says how to proceed.
    with pytest.raises(PlanRefused, match=r"prompt_cache_key; set a variable to the value and write \$NAME in its place"):
        plan_module.check_credentials(_spec(model={**SCRIPTED, "prompt_cache_key": "abc"}), load_tasks(["deliver-csv-summary"]))


def test_redaction_replaces_values_in_text_and_json_and_removes_binary_files(tmp_path: Path):
    from scripts.benchmark.agent_tasks.core.config import check_redactable, redact, redact_text, redact_tree

    values = {"CANARY_URL": 'https://u:CANARY"url@host', "CANARY_KEY": "CANARYKEY-123"}
    assert redact_text('GET https://u:CANARY"url@host/v1 with CANARYKEY-123', values) == "GET $CANARY_URL/v1 with $CANARY_KEY"
    assert redact({"a": ["x CANARYKEY-123"], "CANARYKEY-123": 1}, values) == {"a": ["x $CANARY_KEY"], "$CANARY_KEY": 1}
    (tmp_path / "log.txt").write_text('error at https://u:CANARY"url@host\n', encoding="utf-8", newline="\n")
    (tmp_path / "rec.json").write_text(json.dumps({"message": values["CANARY_URL"]}), encoding="utf-8", newline="\n")
    (tmp_path / "db.sqlite").write_bytes(b"\xff\xfe\x00CANARYKEY-123\x00")
    (tmp_path / "clean.txt").write_text("nothing", encoding="utf-8", newline="\n")

    touched = redact_tree(tmp_path, values)

    assert sorted(path.name for path in touched) == ["db.sqlite", "log.txt", "rec.json"]
    assert (tmp_path / "log.txt").read_text(encoding="utf-8") == "error at $CANARY_URL\n"
    assert json.loads((tmp_path / "rec.json").read_text(encoding="utf-8")) == {"message": "$CANARY_URL"}
    assert not (tmp_path / "db.sqlite").exists()
    # A value too short to find safely is refused, not replaced.
    with pytest.raises(ValueError, match=r"\$SHORT are shorter than 8 characters"):
        check_redactable({"SHORT": "gpt-5", "LONG": "long-enough"})


def test_plan_refuses_a_referenced_value_too_short_to_redact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    started = _no_process(monkeypatch)
    monkeypatch.setenv("AGENT_TASKS_SHORT_NAME", "s")

    with pytest.raises(ValueError, match=r"AGENT_TASKS_SHORT_NAME are shorter than 8"):
        plan_experiment(_spec(model={**SCRIPTED, "name": "$AGENT_TASKS_SHORT_NAME"}), load_tasks(["deliver-csv-summary"]), out=tmp_path / "out")
    assert started == [] and not (tmp_path / "out").exists()


def test_plan_and_run_refuse_two_tasks_with_one_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    started = _no_process(monkeypatch)
    task = load_tasks(["deliver-csv-summary"])[0]

    with pytest.raises(ValueError, match="more than once: deliver-csv-summary"):
        plan_experiment(_spec(), [task, task])
    with pytest.raises(ValueError, match="more than once: deliver-csv-summary"):
        run_experiment(_spec(), [task, task], out=tmp_path / "out")
    assert started == [] and not (tmp_path / "out").exists()


def test_run_trial_refuses_a_trial_directory_that_holds_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    started = _no_process(monkeypatch)
    task = load_tasks(["deliver-csv-summary"])[0]
    directory = trial_dir(tmp_path, task.id, "control", 1)
    directory.mkdir(parents=True)
    (directory / "trial.json").write_text("{}", encoding="utf-8", newline="\n")

    with pytest.raises(ValueError, match="already holds files"):
        _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path, planned_fingerprint=None, script=None)
    assert started == [] and (directory / "trial.json").read_text(encoding="utf-8") == "{}"


def test_the_output_directory_is_claimed_when_it_is_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # F19: a second run that checks the directory while the first one assembles
    # must find it taken, not empty.
    out = tmp_path / "out"
    second: list[BaseException] = []

    def assemble(directory, config, context, *, text, salt, **kwargs):
        try:
            plan_experiment(load_experiment(resolve_experiment("smoke")), load_tasks(["deliver-csv-summary"]), out=out)
        except PlanRefused as exc:
            second.append(exc)
        return {"fingerprint": str(directory), "descriptor": {}, "resolved": str(directory)}

    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", assemble)
    plan_experiment(load_experiment(resolve_experiment("smoke")), load_tasks(["deliver-csv-summary"]), out=out)

    assert second and all("not empty" in str(exc) for exc in second)
    assert sorted(path.name for path in out.iterdir()) == [plan_module.OWNER_FILE, "arms", EXPERIMENT_FILE, "staged"]

    # Two runs that both saw the directory empty: the exclusive create lets only one through.
    race = tmp_path / "race"
    real_open = os.open

    def other_run_claims_first(path, flags, mode=0o777):
        if Path(path).name == plan_module.OWNER_FILE:
            os.close(real_open(path, os.O_CREAT | os.O_WRONLY, 0o644))
        return real_open(path, flags, mode)

    monkeypatch.setattr(plan_module.os, "open", other_run_claims_first)
    with pytest.raises(PlanRefused, match="claimed by another run"):
        plan_module.claim_output(race)


def _experiment_directory(root: Path) -> Path:
    """Use an existing ID with different inputs to catch either kind of fallback."""
    task = load_tasks(["deliver-csv-summary"])[0]
    directory = root / "external case"
    target = shutil.copytree(task.root, directory / "tasks" / task.id)
    (target / "seed/uploads/sales.csv").write_bytes(b"synthetic,local\n")
    (directory / "experiment.yaml").write_text(yaml.safe_dump(_spec().model_dump(mode="json")), encoding="utf-8", newline="\n")
    _write_script(directory / "scripted", task.id, [[{"text": "Local reply."}]])
    return directory


def test_directory_plan_has_local_tasks_and_scripts_without_host_paths(tmp_path: Path, monkeypatch, capsys):
    directory = _experiment_directory(tmp_path)
    _fake_assembly(monkeypatch)
    monkeypatch.chdir(tmp_path)
    spec = load_experiment(resolve_experiment(directory.name))
    assert [t.id for t in spec.load_tasks()] == ["deliver-csv-summary"]
    assert cli_main(["validate-tasks", "--experiment", directory.name]) == 0
    assert capsys.readouterr().out.strip() == "deliver-csv-summary: ok"
    assert cli_main(["validate-tasks", "--experiment", directory.name, "other"]) == 2
    out = tmp_path / "plan"
    assert cli_main(["plan", directory.name, "--out", str(out), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert list(document["tasks"]) == ["deliver-csv-summary"] and str(directory) not in json.dumps(document)
    assert (out / "staged/tasks/deliver-csv-summary/seed/uploads/sales.csv").read_bytes() == b"synthetic,local\n"
    assert (out / "staged/scripts/deliver-csv-summary.yaml").read_bytes() == (directory / "scripted/deliver-csv-summary.yaml").read_bytes()
    # A standalone file in the same parent still selects installed data.
    standalone = directory / "old.yaml"
    shutil.copyfile(resolve_experiment("smoke"), standalone)
    legacy = load_experiment(standalone)
    assert legacy.load_tasks()[0].root == load_tasks(["deliver-csv-summary"])[0].root
    assert legacy.scripts_dir == SCRIPTS_DIR


def test_directory_pipeline_regrades_after_sources_move(tmp_path: Path, capsys):
    directory = _experiment_directory(tmp_path)
    task = directory / "tasks" / "deliver-csv-summary"
    local = task.rename(task.with_name("receipt"))
    script = directory / "scripted/deliver-csv-summary.yaml"
    script.rename(script.with_name("receipt.yaml"))
    archive = tmp_path / "archive"
    args = ["pipeline", str(directory), "--archive", str(archive), "--batch", "smoke"]
    # The next command must validate this directory rather than a built-in task ID.
    reference = local / "reference/outputs/summary.json"
    correct = reference.read_bytes()
    reference.write_bytes(b"{}")
    assert cli_main(args) == 2
    assert ["validate-tasks", "--experiment", str(directory)] in _next_commands(capsys.readouterr().out)
    reference.write_bytes(correct)
    assert cli_main([*args, "--json"]) == 0
    validation, plan, run, grade, report = json.loads(capsys.readouterr().out)["events"]
    assert validation["tasks"] == report["pairs"] == 1
    assert all(str(directory) not in str(event) for event in (validation, plan, run, grade, report))
    directory.rename(tmp_path / "moved")
    execution = archive / "runs" / run["run"]
    assert cli_main(["grade", str(execution), "--archive", str(archive), "--json"]) == 0
    renewed = json.loads(capsys.readouterr().out)["events"][0]
    assert renewed["grade"] != grade["grade"] and renewed["evidence_sha256"] == grade["evidence_sha256"]
    assert cli_main(["report", str(execution), "--archive", str(archive), "--grade-id", renewed["grade"], "--json"]) == 0
    latest = json.loads(capsys.readouterr().out)["events"][0]
    assert latest["id"] != report["id"] and latest["pairs"] == 1
    for version in (grade, renewed):
        # The local script deliberately replies without delivering a file.
        rows = read_grades(archive / "grades" / version["grade"])
        assert [(g.task_id, g.passed, g.triage) for g in rows] == [("receipt", False, "behavior")] * 2


@pytest.mark.parametrize(
    ("member", "drift"),
    [
        ("experiment.yaml", "definition"),
        ("tasks/deliver-csv-summary/seed/uploads/sales.csv", "task or evaluator"),
        ("tasks/deliver-csv-summary/probe.py", "task or evaluator"),
        ("scripted/deliver-csv-summary.yaml", "script"),
    ],
)
def test_directory_freeze_checks_local_drift_before_execution(tmp_path: Path, monkeypatch, member, drift):
    _fake_assembly(monkeypatch)
    directory = _experiment_directory(tmp_path)
    archive = tmp_path / "archive"
    assert cli_main(["plan", str(directory), "--archive", str(archive), "--batch", "smoke"]) == 0
    design = next((archive / "designs").iterdir())
    monkeypatch.setattr(process_module, "run_trial", lambda *a, **k: pytest.fail("drift reached a worker"))
    source = directory / member
    source.write_bytes(source.read_bytes() + b"\n")
    assert cli_main(["run", str(directory), "--from-plan", str(design)]) == 2
    assert read_json(archive / "index.json")["entries"][-1]["drift"] == [drift]
    assert not list((archive / "runs").iterdir())


@pytest.mark.parametrize("member", ["experiment.yaml", "tasks", "tasks/deliver-csv-summary", "tasks/deliver-csv-summary/probe.py", "scripted", "scripted/deliver-csv-summary.yaml"])
def test_directory_refuses_missing_or_linked_inputs(tmp_path: Path, monkeypatch, member):
    _fake_assembly(monkeypatch)
    directory = _experiment_directory(tmp_path)
    path = directory / member
    original = path.rename(tmp_path / "moved")
    if member != "tasks/deliver-csv-summary/probe.py":
        with pytest.raises(ValueError):
            spec = load_experiment(directory)
            plan_experiment(spec, spec.load_tasks())
    symlink_or_skip(path, original, target_is_directory=original.is_dir())
    with pytest.raises(ValueError):
        spec = load_experiment(directory)
        plan_experiment(spec, spec.load_tasks())


def _fake_assembly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let ``plan`` assemble without a process: each arm gets a fingerprint of its own."""

    def assemble(directory, config, context, *, text, salt, **kwargs):
        return {"fingerprint": Path(directory).name, "descriptor": {}, "resolved": Path(directory).name}

    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", assemble)


@pytest.mark.parametrize(
    ("spec", "difference"),
    [
        (_spec(), "tool_search.enabled"),
        (_spec(declared_lever="subagent_enabled", arms={"control": {}, "treatment": {"context": {"subagent_enabled": True}}}), "context.subagent_enabled"),
    ],
)
def test_frozen_config_verifies_the_declared_difference_without_reassembly(tmp_path: Path, monkeypatch, spec, difference):
    _fake_assembly(monkeypatch)
    tasks = load_tasks(["deliver-csv-summary"])
    plan_experiment(spec, tasks, out=tmp_path)
    plan = read_experiment(tmp_path)
    plan.batch = "pilot"
    assert plan.comparison.kind == "config"
    assert plan.comparison.differences == [difference]
    assert not {"subjects", "previews"} & plan.model_dump().keys()
    assert "intervention" not in plan.spec
    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", lambda *a, **k: pytest.fail("unexpected assembly"))
    plan_module.check_frozen_plan(tmp_path, plan, spec, tasks, live=False)
    plan.comparison.differences[:] = ["unrelated.enabled"]
    with pytest.raises(PlanRefused, match="intervention drift"):
        plan_module.check_frozen_plan(tmp_path, plan, spec, tasks, live=False)
    plan.comparison.differences[:] = [difference]
    plan.fingerprints["treatment"] = plan.fingerprints["control"].copy()
    with pytest.raises(PlanRefused, match="identical frozen assemblies"):
        plan_module.check_frozen_plan(tmp_path, plan, spec, tasks, live=False)


def test_frozen_policy_is_required_and_cannot_relax_the_registered_rules(tmp_path: Path, monkeypatch):
    _fake_assembly(monkeypatch)
    plan = plan_experiment(_spec(), load_tasks(["deliver-csv-summary"]), out=tmp_path)
    data = read_json(tmp_path / EXPERIMENT_FILE)
    rule = data["comparison"]
    policy = {"policy_version": 1, "distinct_assembly": True, "descriptor_paths": None}
    assert rule["version"] == 2 and rule["policy"] == policy
    assert data == plan.model_dump(mode="json")
    for change in ({"version": 1}, {"version": 3}, {"policy": None}, {"differences": ["unrelated"]}, {"kind": "skill_content"}):
        with pytest.raises(ValueError):
            ExperimentRecord.model_validate(data | {"comparison": rule | change})
    for key in ("version", "kind", "policy"):
        with pytest.raises(ValueError):
            ExperimentRecord.model_validate(data | {"comparison": {k: v for k, v in rule.items() if k != key}})
    for change in ({"policy_version": 2}, {"policy_version": True}, {"distinct_assembly": False}, {"distinct_assembly": 1}, {"descriptor_paths": []}, {"validator": "untrusted"}):
        with pytest.raises(ValueError):
            ExperimentRecord.model_validate(data | {"comparison": rule | {"policy": policy | change}})
    for key in policy:
        with pytest.raises(ValueError):
            ExperimentRecord.model_validate(data | {"comparison": rule | {"policy": {k: v for k, v in policy.items() if k != key}}})


def test_new_default_keeps_prior_policy_and_legacy_pairing(tmp_path: Path, monkeypatch):
    from scripts.benchmark.agent_tasks.core.comparison import pair_reason
    from scripts.benchmark.agent_tasks.core.interventions import Rules, registry
    from scripts.benchmark.agent_tasks.core.spec import ComparisonPolicy

    _fake_assembly(monkeypatch)
    spec = _spec()
    tasks = load_tasks(["deliver-csv-summary"])
    plan = plan_experiment(spec, tasks, out=tmp_path / "prior")
    original = registry.builtin("config")
    with pytest.raises(ValueError, match="increasing order"):
        registry.Builtin(original.planner, (original.current, original.current))
    # A synthetic successor changes pairing. Earlier records must still use v1.
    changed = Rules(ComparisonPolicy(policy_version=2, distinct_assembly=False, descriptor_paths=None), original.current.validate)
    monkeypatch.setitem(registry._BUILTINS, "config", registry.Builtin(original.planner, (*original.versions, changed)))
    current = plan_experiment(spec, tasks, out=tmp_path / "current")
    assert current.comparison.policy == changed.policy
    assert pair_reason(current.comparison, "same", "same") is None
    assert pair_reason(None, "same", "same") == "identical_assembly"
    prior = read_experiment(tmp_path / "prior")
    assert prior == plan
    legacy = prior.model_dump(mode="json")
    legacy["comparison"].pop("policy")
    legacy["comparison"]["version"] = 1
    for record in (prior, ExperimentRecord.model_validate(legacy)):
        assert pair_reason(record.comparison, "same", "same") == "identical_assembly"
        record.batch = "smoke"
        plan_module.check_frozen_plan(tmp_path / "prior", record, spec, tasks, live=False)
        record.fingerprints["treatment"] = record.fingerprints["control"].copy()
        with pytest.raises(PlanRefused, match="identical frozen assemblies"):
            plan_module.check_frozen_plan(tmp_path / "prior", record, spec, tasks, live=False)


def test_plan_cli_previews_the_run_and_reports_each_assembly_before_it_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    def assemble(directory, config, context, **kwargs):
        arm = directory.name
        progress = capsys.readouterr()
        assert not progress.out
        assert f"[{1 if arm == 'control' else 2}/2]" in progress.err
        assert arm in progress.err and "deliver-csv-summary" in progress.err
        assert "\r" not in progress.err and "\x1b" not in progress.err
        return {"fingerprint": arm, "descriptor": {"effective_policies": {"deferred_tools": config["tool_search"]}}, "resolved": arm}

    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", assemble)
    path = tmp_path / "example.yaml"
    path.write_text(yaml.safe_dump(_spec(tasks=["deliver-csv-summary"], trials=3).model_dump()), encoding="utf-8")
    out = tmp_path / "preview"
    assert cli_main(["plan", str(path), "--out", str(out)]) == 0
    summary = capsys.readouterr().out
    assert "tool_search.enabled" in summary and "false" in summary and "true" in summary
    assert "config" in summary and "differ on 1/1" in summary
    assert "local-files-v1" in summary and "provider local" in summary
    assert "effective_policies.deferred_tools" in summary and "deliver-csv-summary" in summary
    assert "6 trials" in summary and "3 repetitions" in summary
    assert str(out / EXPERIMENT_FILE) in summary and "--live" not in summary
    assert "spec_sha256" not in summary and "\x1b" not in summary
    assert read_experiment(out).trials == 3


@pytest.mark.parametrize("kind", ["source_patch", "skill_content"])
def test_plan_and_frozen_run_describe_the_same_materials_without_another_assembly(tmp_path: Path, monkeypatch, capsys, kind: str):
    import shlex

    from scripts.benchmark.agent_tasks.cli.presentation.locations import Locations
    from scripts.benchmark.agent_tasks.cli.presentation.plan import plan_summary
    from scripts.benchmark.agent_tasks.cli.presentation.progress import Progress
    from scripts.benchmark.agent_tasks.cli.presentation.run import RunView
    from scripts.benchmark.agent_tasks.core.progress import ProgressEvent

    spec = _source_spec(tmp_path) if kind == "source_patch" else _skill_spec(tmp_path, monkeypatch)
    tasks = load_tasks(spec.tasks)
    where = Locations(root=tmp_path / "trial's archive", design_id="a" * 32)
    record = plan_experiment(spec, tasks, out=where.design)
    record.batch = "formal"
    preview = plan_summary(record, spec, tasks, spec.name, where.design, where=where)
    assert shlex.split(preview.splitlines()[-1])[-4:] == ["run", spec.name, "--from-plan", str(where.design)]
    with Progress(enabled=True) as display:
        view = RunView(display, spec, tasks, where.run, where=where)
        view(ProgressEvent("planned", plan=record))
    log = capsys.readouterr().err
    assert log.count("Agent tasks / Run /") == 1 and "Frozen plan" in log
    assert "assemblies in" not in log and "Assembling" not in log and view.summary.plan_seconds is None
    assert str(where.run) in log and view.summary.mode == "scripted"
    for text in (preview, log):
        assert "Scripted" in text and "--live" not in text and "provider charges" not in text
        assert kind in text and spec.tasks[0] in text and "2 trials" in text and "local-files-v1" in text
        assert all(path in text for path in record.comparison.differences)
        if kind == "source_patch":
            assert "control=baseline" in text and "treatment=change.patch" in text
            assert "same on 1/1" in text and "allowed by the plan" in text
        else:
            assert all(f"{arm}={record.materials[arm][0].revision[:12]}" in text for arm in spec.arms)
            assert "effective_policies.skill_catalog_hash" in text and "differ on 1/1" in text


@pytest.mark.parametrize(("cpus", "memory"), [(2, "4g"), (1, "2g")])
def test_run_cli_shows_resources_only_after_planned_and_uses_the_frozen_values(tmp_path, monkeypatch, capsys, cpus, memory):
    from scripts.benchmark.agent_tasks.cli.presentation.plan import plan_summary
    from scripts.benchmark.agent_tasks.cli.presentation.progress import Progress
    from scripts.benchmark.agent_tasks.cli.presentation.run import RunView
    from scripts.benchmark.agent_tasks.core import environment
    from scripts.benchmark.agent_tasks.core.progress import ProgressEvent

    spec = _spec()
    tasks = load_tasks(["deliver-csv-summary"])
    record = synthetic.write_plan(tmp_path, tasks)
    monkeypatch.setattr(environment, "PROFILES_DIR", tmp_path / "not-available")
    assert "Environment" not in plan_summary(record, spec, tasks, spec.name, None)
    record.environment = environment.FrozenEnvironment(
        contract=2,
        profile="synthetic-profile",
        provider="aio-docker",
        cpus=cpus,
        memory=memory,
        network="isolated",
        capabilities=["files", "shell", "python", "python.example"],
        versions={"python.example": "3.1.2"},
        image="synthetic",
        proxy_image="proxy",
        image_id="sha256:" + "a" * 64,
        proxy_image_id="sha256:" + "b" * 64,
    )
    with Progress(enabled=True) as display:
        view = RunView(display, spec, tasks, tmp_path)
        view(ProgressEvent("planning"))
        before = capsys.readouterr().err
        assert "Agent tasks / Run /" in before and "Environment" not in before
        view(ProgressEvent("planned", plan=record))
    after = capsys.readouterr().err
    assert "Agent tasks / Run /" not in after and "assemblies in" in after
    for text in (after, plan_summary(record, spec, tasks, spec.name, None)):
        assert "synthetic-profile" in text and "aio-docker" in text and f"{cpus} CPU" in text and memory in text
        assert "python.example==3.1.2" in text


def test_plan_cli_json_is_the_full_record_without_progress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    _fake_assembly(monkeypatch)
    out = tmp_path / "preview"
    assert cli_main(["plan", "smoke", "--json", "--out", str(out)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == read_json(out / EXPERIMENT_FILE)


def test_plan_cli_live_requirement_uses_arm_overrides_and_keeps_model_config_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    _fake_assembly(monkeypatch)
    monkeypatch.setenv("PLAN_PROVIDER_KEY", "PRIVATE-PROVIDER-VALUE")
    live_model = {"name": "external", "use": "langchain_openai:ChatOpenAI", "api_key": "$PLAN_PROVIDER_KEY"}
    spec = _spec(tasks=["deliver-csv-summary"], declared_lever="models", arms={"control": {}, "treatment": {"config": {"models": [live_model]}}})
    path = tmp_path / "override.yaml"
    path.write_text(yaml.safe_dump(spec.model_dump()), encoding="utf-8")
    assert cli_main(["plan", str(path)]) == 0
    result = capsys.readouterr()
    assert "--live" in result.out and "models" in result.out
    assert "Mixed" in result.out and "scripted" in result.out and "external" in result.out and "provider charges" in result.out
    assert "PRIVATE-PROVIDER-VALUE" not in result.out + result.err and "api_key" not in result.out


def test_plan_cli_resolves_provider_mode_without_running_the_model(tmp_path, monkeypatch, capsys):
    _fake_assembly(monkeypatch)
    spec = _spec(tasks=["deliver-csv-summary"], model={"name": "external", "use": "langchain_openai:ChatOpenAI"})
    path = tmp_path / "live.yaml"
    path.write_text(yaml.safe_dump(spec.model_dump()), encoding="utf-8", newline="\n")
    assert cli_main(["plan", str(path)]) == 0
    result = capsys.readouterr().out
    assert "LIVE" in result and "external" in result and "Mixed" not in result
    assert "0 model calls" in result and "provider charges may apply" in result and "--live" in result


def test_plan_cli_clears_terminal_progress_on_interrupt(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm")

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", interrupt)
    assert cli_main(["plan", "smoke"]) == 130
    output = capsys.readouterr()
    assert not output.out
    assert "\r" in output.err and "control" in output.err
    assert "interrupted" in output.err.rsplit("\r", 1)[-1]
    assert "trials that did not run" not in output.err


def test_plan_cli_terminal_frames_fit_stderr_and_leave_a_clean_summary(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    _fake_assembly(monkeypatch)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "fileno", lambda: 2)
    original_size = os.get_terminal_size
    monkeypatch.setattr(os, "get_terminal_size", lambda fd=1: os.terminal_size((35, 20)) if fd == 2 else original_size(fd))
    assert cli_main(["plan", "smoke"]) == 0
    output = capsys.readouterr()
    assert "\r" in output.err and "[2/2]" in output.err and output.err.endswith("\r")
    assert max(map(len, output.err.split("\r"))) < 35
    assert "\x1b" not in output.out and "2 trials" in output.out


@pytest.mark.parametrize("change", ["seed", "script"])
def test_a_staged_copy_that_changed_during_the_run_stops_it_and_names_the_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str):
    root = tmp_path / "tasks" / "copy"
    shutil.copytree(load_tasks(["deliver-csv-summary"])[0].root, root, ignore=shutil.ignore_patterns("__pycache__"))
    scripts = tmp_path / "scripts"
    _write_script(scripts, "copy", [[{"text": "planned"}]])
    out = tmp_path / "out"
    _fake_assembly(monkeypatch)
    played: list[tuple[Path, Path]] = []

    def trial(spec, task, arm, rep, *, script, **kwargs):
        played.append((task.root, script))
        # Between the arms, the plan's copy changes on disk.
        if change == "seed":
            (task.root / "seed" / "uploads" / "sales.csv").write_text("region,amount\nnorth,1\n", encoding="utf-8", newline="\n")
        else:
            script.write_text(yaml.safe_dump({"turns": [[{"text": "edited"}]]}), encoding="utf-8", newline="\n")
        return SimpleNamespace(task_id=task.id, arm=arm, rep=rep, assembly_fingerprint=arm)

    monkeypatch.setattr(process_module, "run_trial", trial)

    refusal = "the plan's copy of task copy was changed after planning" if change == "seed" else "the plan's copy of the script of task copy was changed"
    with pytest.raises(ValueError, match=refusal):
        run_experiment(_spec(), [load_task(root)], out=out, scripts_dir=scripts)

    assert played == [(staged_tasks_dir(out) / "copy", staged_scripts_dir(out) / "copy.yaml")], "every trial plays the staged copies, and the second arm does not run on a changed one"
    experiment = read_experiment(out)
    assert experiment.scripts == {"copy": hashlib.sha256((scripts / "copy.yaml").read_bytes()).hexdigest()}
    assert experiment.fingerprints == {"control": {"copy": "control"}, "treatment": {"copy": "treatment"}}
    assert len(experiment.execution_id) == 32


def test_plan_without_an_output_directory_stages_into_a_place_that_ends_with_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _fake_assembly(monkeypatch)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(plan_module.tempfile, "tempdir", str(scratch))
    task = load_tasks(["deliver-csv-summary"])[0]

    record = plan_experiment(_spec(), [task])

    assert record.tasks[task.id].input == plan_module.task_input_digest(task)
    assert record.scripts == {task.id: hashlib.sha256(script_path(task, SCRIPTS_DIR).read_bytes()).hexdigest()}
    assert list(scratch.iterdir()) == [], "nothing staged outlives the plan"


# --------------------------------------------------------------------------
# The trial process against a fake Gateway: turns, cancel, evidence, assembly
# --------------------------------------------------------------------------


class _Clock:
    """The trial loop's clock: ``sleep`` advances it, nothing waits."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(gateway_module, "_monotonic", fake.monotonic)
    monkeypatch.setattr(gateway_module, "_sleep", fake.sleep)
    return fake


class _FakeGateway:
    """Runs scripted per turn: the statuses ``run`` returns poll by poll, and the run's stop reason."""

    def __init__(self, runs: list[list[str]], *, stop_reasons: list[str | None] | None = None, terminal_event: bool = True, cancel_conflict: bool = False, state_error: bool = False, start_conflicts: int = 0):
        self.plans = runs
        self.stop_reasons = stop_reasons or [None] * len(runs)
        self.started: list[str] = []
        self.polls: dict[str, list[str]] = {}
        self.cancelled: list[str] = []
        self.terminal_event = terminal_event
        self.cancel_conflict = cancel_conflict
        self.state_error = state_error
        self.start_conflicts = start_conflicts
        self.limits: list[int] = []
        self.user_id = "u"

    def start_run(self, thread_id: str, text: str, context: dict, recursion_limit: int) -> str:
        self.limits.append(recursion_limit)
        if self.start_conflicts:
            self.start_conflicts -= 1
            raise gateway_module.GatewayHTTPError(409, "Thread t already has an active run")
        run_id = f"r{len(self.started) + 1}"
        self.polls[run_id] = list(self.plans[len(self.started)])
        self.started.append(run_id)
        return run_id

    def run(self, thread_id: str, run_id: str) -> dict:
        polls = self.polls[run_id]
        status = polls.pop(0) if len(polls) > 1 else polls[0]
        return {"run_id": run_id, "thread_id": thread_id, "status": status, "stop_reason": self.stop_reasons[int(run_id[1:]) - 1]}

    def cancel(self, thread_id: str, run_id: str) -> None:
        if self.cancel_conflict:
            self.polls[run_id] = ["success"]
            raise gateway_module.GatewayHTTPError(409, "not_cancellable")
        self.cancelled.append(run_id)
        self.polls[run_id] = ["interrupted"]

    def has_terminal_event(self, thread_id: str, run_id: str) -> bool:
        return self.terminal_event

    def events(self, thread_id: str, run_id: str) -> list:
        return [{"seq": 1, "event_type": "run.terminal", "run_id": run_id}]

    def state(self, thread_id: str) -> dict:
        if self.state_error:
            raise gateway_module.GatewayHTTPError(500, "state failed")
        return {"values": {}}


def _turns(directory: Path, gateway: _FakeGateway, turns: list[str], *, seconds: float = 30) -> tuple:
    directory.mkdir(parents=True, exist_ok=True)
    progress = gateway_module.TrialProgress(directory)
    progress.thread_id = "t"
    deadline = gateway_module._monotonic() + seconds
    return gateway_module.run_turns(gateway, progress, {"turns": turns, "context": {}, "recursion_limit": 7}, deadline, seconds), progress


def test_a_run_that_finishes_as_the_budget_runs_out_is_not_a_harness_error(tmp_path: Path, clock: _Clock):
    # Still "running" at the deadline, then finished before the cancel lands: 409.
    gateway = _FakeGateway([["running"]], cancel_conflict=True)

    (status, error), progress = _turns(tmp_path / "a", gateway, ["go"], seconds=1)

    assert (status, error) == ("completed", None)
    assert gateway.cancelled == [] and progress.run_ids == ["r1"]
    assert clock.now == pytest.approx(1.0)

    # A 409 while the run is still active is not that race.
    gateway = _FakeGateway([["running"]], cancel_conflict=True)
    gateway.run = lambda thread_id, run_id: {"status": "running"}
    with pytest.raises(gateway_module.GatewayHTTPError):
        _turns(tmp_path / "b", gateway, ["go"], seconds=1)


def test_a_finished_run_without_its_terminal_event_is_incomplete_evidence(tmp_path: Path, clock: _Clock):
    (status, error), _ = _turns(tmp_path, _FakeGateway([["success"]], terminal_event=False), ["go"])

    assert status == "harness_error"
    assert error is not None and (error.phase, error.type) == ("collect", "IncompleteEvidence")
    assert clock.now >= gateway_module.EVIDENCE_WAIT_SECONDS


@pytest.mark.parametrize(
    ("status", "stop_reason"),
    [("error", None), ("interrupted", None), ("waiting_for_input", None), ("success", "loop_capped"), ("success", "model_stream_interrupted")],
)
def test_turns_stop_after_a_turn_that_did_not_end_normally(tmp_path: Path, clock: _Clock, status: str, stop_reason: str | None):
    gateway = _FakeGateway([[status], ["success"]], stop_reasons=[stop_reason, None])

    result, progress = _turns(tmp_path, gateway, ["one", "two"])

    assert result == ("completed", None)
    assert progress.run_ids == ["r1"], "a second turn would bury the first turn's outcome"
    assert gateway.limits == [7], "every run is started with the trial's step limit"


def test_no_turn_starts_once_the_wall_budget_is_spent(tmp_path: Path, clock: _Clock):
    # Turn 1 finishes on the poll at which the budget runs out.
    polls_to_deadline = round(1.0 / gateway_module.POLL_SECONDS)
    gateway = _FakeGateway([["running"] * polls_to_deadline + ["success"], ["success"]])

    (status, error), progress = _turns(tmp_path, gateway, ["one", "two"], seconds=1)

    assert status == "timeout" and error is not None and error.type == "WallBudgetExceeded" and "before turn 2" in error.message
    assert gateway.started == ["r1"] and progress.run_ids == ["r1"]


def test_a_later_turn_waits_for_the_previous_run_to_finish_finalizing(tmp_path: Path, clock: _Clock):
    gateway = _FakeGateway([["success"], ["success"]])
    progress = gateway_module.TrialProgress(tmp_path)
    progress.thread_id = "t"
    far = 10**6
    assert gateway_module._start_turn(gateway, progress, "one", {}, later=False, deadline=far) == "r1"

    gateway.start_conflicts = 3
    assert gateway_module._start_turn(gateway, progress, "two", {}, later=True, deadline=far) == "r2"
    assert clock.now == pytest.approx(3 * gateway_module.POLL_SECONDS)

    # The first turn has no previous run, so its 409 is an error; a later turn gives up after the wait.
    gateway.start_conflicts = 1
    with pytest.raises(gateway_module.GatewayHTTPError):
        gateway_module._start_turn(gateway, progress, "one", {}, later=False, deadline=far)
    gateway.start_conflicts = 10**6
    with pytest.raises(gateway_module.GatewayHTTPError):
        gateway_module._start_turn(gateway, progress, "three", {}, later=True, deadline=far)
    assert clock.now >= gateway_module.FINALIZING_WAIT_SECONDS


def test_a_later_turn_never_starts_after_the_deadline(tmp_path: Path, clock: _Clock):
    # F16: the finalizing retry used to run on its own 30-second clock and
    # start turn 2 after the trial's deadline.
    gateway = _FakeGateway([["success"], ["success"]])
    real_start = gateway.start_run
    starts: list[float] = []

    def start_run(thread_id: str, text: str, context: dict, recursion_limit: int) -> str:
        if gateway.started:
            raise gateway_module.GatewayHTTPError(409, "Thread t is finalizing")
        starts.append(clock.now)
        return real_start(thread_id, text, context, recursion_limit)

    gateway.start_run = start_run

    (status, error), progress = _turns(tmp_path, gateway, ["one", "two"], seconds=1)

    assert status == "timeout" and error is not None and (error.phase, error.type) == ("run", "WallBudgetExceeded")
    assert "waited for the previous run" in error.message
    assert starts == [0.0] and progress.run_ids == ["r1"], "the evidence of the first turn is kept for collection"
    assert clock.now == pytest.approx(1.0), "no wait runs past the deadline"


def test_events_are_read_page_by_page(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(gateway_module, "EVENTS_PAGE", 2)

    class Client:
        def __init__(self, count: int):
            self.events = [{"seq": seq, "event_type": "x"} for seq in range(1, count + 1)]
            self.requests: list[dict] = []

        def request(self, method: str, path: str, headers: dict, params: dict) -> SimpleNamespace:
            self.requests.append(dict(params))
            after = params.get("after_seq", 0)
            page = [event for event in self.events if event["seq"] > after][: params["limit"]]
            return SimpleNamespace(status_code=200, content=b"x", json=lambda: page, text="")

    for count, afters in ((5, [None, 2, 4]), (4, [None, 2, 4]), (0, [None])):
        client = Client(count)
        assert [event["seq"] for event in gateway_module.Gateway(client).events("t", "r")] == list(range(1, count + 1))
        assert [request.get("after_seq") for request in client.requests] == afters


def test_collect_keeps_the_files_when_the_thread_state_cannot_be_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import deerflow.config.paths as paths_module
    from scripts.benchmark.agent_tasks.core.bundle import EVENTS_FILE, RUNS_FILE, STATE_FILE

    source = tmp_path / "sandbox"
    (source / "outputs").mkdir(parents=True)
    (source / "outputs" / "summary.json").write_text("{}", encoding="utf-8", newline="\n")
    monkeypatch.setattr(paths_module, "get_paths", lambda: SimpleNamespace(sandbox_user_data_dir=lambda thread_id, user_id=None: source))
    out = tmp_path / "trial"
    out.mkdir()
    progress = gateway_module.TrialProgress(out)
    progress.thread_id, progress.run_ids = "t", ["r1"]

    gateway = _FakeGateway([["success"]], state_error=True)
    gateway.start_run("t", "go", {}, 1000)

    trial_module._collect(gateway, out, progress)

    assert (out / "user-data" / "outputs" / "summary.json").is_file()
    assert read_json(out / USER_DATA_MANIFEST_FILE)["files"]
    assert (out / RUNS_FILE).is_file() and (out / EVENTS_FILE).is_file()
    assert not (out / STATE_FILE).exists()


def test_subagent_assemblies_are_kept_apart_from_the_lead_agent(monkeypatch: pytest.MonkeyPatch):
    from deerflow.agents import assembly_descriptor

    def fake_build(**kwargs):
        template = kwargs.get("prompt_template_id", "deerflow-lead-agent-v1")
        return SimpleNamespace(fingerprint=kwargs["fingerprint"], effective_policies={"prompt_template_id": template})

    monkeypatch.setattr(assembly_descriptor, "build_assembly_descriptor", fake_build)
    captured = assembly_module.capture_descriptors()
    assembly_descriptor.build_assembly_descriptor(fingerprint="lead")
    assembly_descriptor.build_assembly_descriptor(fingerprint="sub", prompt_template_id="deerflow-subagent-v1")

    assert [d.fingerprint for d in captured.lead] == ["lead"]
    assert [d.fingerprint for d in captured.subagents] == ["sub"]
    lead = sorted({d.fingerprint for d in captured.lead})
    assert assembly_module.assembly_verdict("completed", None, "lead", lead, True) == ("completed", None)


def test_the_wrong_agent_is_a_harness_error_even_when_the_trial_timed_out():
    from scripts.benchmark.agent_tasks.core.bundle import TrialError

    timeout = TrialError(phase="run", type="WallBudgetExceeded", message="m")

    status, error = assembly_module.assembly_verdict("timeout", timeout, "planned", ["other"], True)
    assert status == "harness_error" and error is not None and error.type == "AssemblyMismatch"
    assert assembly_module.assembly_verdict("timeout", timeout, "planned", ["planned"], True) == ("timeout", timeout)
    assert assembly_module.assembly_verdict("timeout", timeout, "planned", [], False) == ("timeout", timeout), "no run, no assembly to check"


def test_user_data_is_copied_without_following_symbolic_links(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    host = tmp_path / "host_secret.txt"
    host.write_text("TOP_SECRET", encoding="utf-8", newline="\n")
    source = tmp_path / "user-data"
    (source / "outputs" / "nested").mkdir(parents=True)
    (source / "workspace").mkdir()
    (source / "outputs" / "real.json").write_text("{}", encoding="utf-8", newline="\n")
    symlink_or_skip(source / "outputs" / "leak.txt", host)
    symlink_or_skip(source / "outputs" / "inside.json", source / "outputs" / "real.json")
    symlink_or_skip(source / "outputs" / "nested" / "dir-link", tmp_path, target_is_directory=True)
    symlink_or_skip(source / "uploads", tmp_path, target_is_directory=True)
    target = tmp_path / "copy"

    trial_module._copy_user_data(source, target)

    copied = sorted(path.relative_to(target).as_posix() for path in target.rglob("*"))
    assert copied == ["outputs", "outputs/nested", "outputs/real.json", "uploads", "workspace"]
    assert not any(path.is_symlink() for path in target.rglob("*"))
    log = capsys.readouterr().err
    for link in ("outputs/leak.txt", "outputs/inside.json", "outputs/nested/dir-link", "uploads"):
        assert f"skipped symbolic link {source / link}" in log


def test_the_trial_records_the_model_a_task_patch_selects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    patched = [{"name": "other-scripted", "use": SCRIPTED_MODEL_USE, "model": "scripted"}, SCRIPTED]
    task = load_task(_write_task(tmp_path / "tasks", "patched", config={"models": patched}))
    assert trial_model_name({"models": patched}, {}) == "other-scripted"
    assert trial_model_name({"models": patched}, {"model_name": "scripted"}) == "scripted"
    assert trial_model_name({"models": patched}, {"model_name": "absent"}) == "other-scripted", "an unknown model falls back to the first"
    # R5b: the lead agent matches the resolved name, and the record keeps the reference.
    aliased = {"models": [{"name": "first"}, {"name": "$AGENT_TASKS_OTHER_MODEL"}]}
    assert trial_model_name(aliased, {"model_name": "second-model"}, {"AGENT_TASKS_OTHER_MODEL": "second-model"}) == "$AGENT_TASKS_OTHER_MODEL"
    # A trial process that dies at once: the parent writes the record.
    monkeypatch.setattr(worker, "module_command", lambda *args: [sys.executable, "-c", "raise SystemExit(3)"])

    record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path / "out", planned_fingerprint=None, script=None)

    assert record.status == "harness_error" and record.error is not None and record.error.type == "TrialProcessExited"
    assert record.model_name == "other-scripted"
    assert read_json(trial_dir(tmp_path / "out", "patched", "control", 1) / worker.INPUT_FILE)["model_name"] == "other-scripted"
    # The parent's record carries the execution and the code it saw, and is sealed.
    assert (record.execution_id, record.exit_code) == (read_experiment(tmp_path / "out").execution_id, 3)
    _sealed(trial_dir(tmp_path / "out", "patched", "control", 1))


def _child(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    """Make the trial process a real Python process that runs ``code`` in the trial home."""
    monkeypatch.setattr(worker, "module_command", lambda *args: [sys.executable, "-c", code])


# A small worker that finishes normally with a record matching its input.
_COMPLETED_CHILD = """
import json
from pathlib import Path

inputs = json.loads(Path("../trial-input.json").read_bytes())
record = {key: inputs[key] for key in ("experiment", "execution_id", "task_id", "arm", "rep", "order", "interaction", "model_name", "budget", "started_at")}
record.update(status="completed", finished_at=inputs["started_at"], wall_seconds=0)
Path("../trial.json").write_bytes(json.dumps(record).encode())
"""


@pytest.mark.parametrize("ignored", [True, False], ids=["ignored", "custom"])
def test_trial_respects_caller_sigint_handler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ignored: bool):
    task = load_tasks(["deliver-csv-summary"])[0]
    _child(monkeypatch, _COMPLETED_CHILD)
    events = []
    wait = subprocess.Popen.wait

    def handle(signum, frame):
        events.append(signum)

    def signal_during_wait(process, timeout=None):
        if timeout is not None and not events:
            events.append("before")
            signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGINT)
            events.append("after")
        return wait(process, timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", signal_during_wait)
    handler = signal.SIG_IGN if ignored else handle
    previous = signal.signal(signal.SIGINT, handler)
    try:
        record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path, planned_fingerprint=None, script=None)
        assert signal.getsignal(signal.SIGINT) is handler
    except KeyboardInterrupt:
        pytest.fail("the runner interrupted a trial despite the caller's SIGINT handler")
    finally:
        signal.signal(signal.SIGINT, previous)

    assert events == (["before", "after"] if ignored else ["before", signal.SIGINT, signal.SIGINT, "after"])
    directory = trial_dir(tmp_path, task.id, "control", 1)
    assert record.status == "completed" and record.exit_code == 0
    assert TrialBundle(directory).record == record
    _sealed(directory)


@pytest.fixture
def default_sigint():
    # A background test runner may itself have inherited SIG_IGN.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


@pytest.mark.usefixtures("default_sigint")
def test_sigint_after_worker_exit_preserves_completed_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    task = load_tasks(["deliver-csv-summary"])[0]
    _child(monkeypatch, _COMPLETED_CHILD)
    popen = subprocess.Popen
    exits = []

    def launch(*args, **kwargs):
        with popen(*args, **kwargs) as child:
            exits.append(child.wait())
            signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGINT)
        return child

    monkeypatch.setattr(subprocess, "Popen", launch)
    with pytest.raises(KeyboardInterrupt):
        _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path, planned_fingerprint=None, script=None)

    assert exits == [0]
    directory = trial_dir(tmp_path, task.id, "control", 1)
    record = TrialBundle(directory).record
    assert record.status == "completed" and record.exit_code == 0 and record.error is None
    _sealed(directory)


@pytest.mark.usefixtures("default_sigint")
@pytest.mark.parametrize("step", ["launch", "wait", "failed_launch"])
def test_sigint_before_or_during_wait_cannot_leave_a_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str):
    task = load_tasks(["deliver-csv-summary"])[0]
    spec = _spec(model={**SCRIPTED, "base_url": "$TRIAL_CANARY"}, budget={"wall_seconds": 5})
    canary = "private-trial-value"
    monkeypatch.setenv("TRIAL_CANARY", canary)
    directory = trial_dir(tmp_path, task.id, "control", 1)
    # The child cannot write the marker until released. Even on a broken
    # runner the test owns the pipe and can always unblock and reap it.
    _child(monkeypatch, 'import os, sys\nfrom pathlib import Path\nprint(os.environ["TRIAL_CANARY"], flush=True)\nsys.stdin.read()\nPath("survived").touch()')
    real_popen = subprocess.Popen
    children = []
    delivered = []

    def interrupt():
        for _ in range(2):
            signal.raise_signal(signal.SIGINT)
            delivered.append(step)

    class Child(real_popen):
        def wait(self, timeout=None):
            if step == "wait" and timeout is not None and not delivered:
                interrupt()
            return super().wait(timeout)

    def launch(*args, **kwargs):
        if step == "failed_launch":
            interrupt()
            raise OSError("worker unavailable")
        child = Child(*args, stdin=subprocess.PIPE, **kwargs)
        children.append(child)
        _wait_for(lambda: canary in _log(directory), "worker output")
        if step == "launch":
            interrupt()
        return child

    monkeypatch.setattr(subprocess, "Popen", launch)
    previous = signal.getsignal(signal.SIGINT)
    try:
        with pytest.raises(KeyboardInterrupt):
            _run_trial(spec, task, "control", 1, order=0, out=tmp_path, planned_fingerprint=None, script=None, kill_grace_seconds=0)
        for child in children:
            assert child.returncode is not None, "the runner must reap the child before raising"
    finally:
        for child in children:
            child.stdin.close()
            if child.poll() is None:
                child.kill()
            child.wait()

    assert delivered == [step, step], "SIGINT must return normally even inside Popen and wait"
    assert signal.getsignal(signal.SIGINT) is previous
    assert not (directory / worker.HOME_DIR / "survived").exists()
    _sealed(directory)
    record = TrialBundle(directory).record
    assert record.status == "harness_error" and record.exit_code is None
    if step == "failed_launch":
        assert not children and record.error.type == "TrialNotStarted"
    else:
        assert len(children) == 1 and record.error.type == "Interrupted"
        assert "$TRIAL_CANARY" in _log(directory)
        assert not [path for path in tmp_path.rglob("*") if path.is_file() and canary.encode() in path.read_bytes()]


@pytest.mark.usefixtures("default_sigint")
@pytest.mark.parametrize("step", ["_end_process_group", "finalizing", "redact_tree", "write_json", "seal_trial", "trial_finished", "reap", "thread"])
def test_interrupt_during_finalization_seals_before_stopping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str):
    from concurrent.futures import ThreadPoolExecutor

    _fake_assembly(monkeypatch)
    monkeypatch.setattr(plan_module, "git_provenance", lambda: (None, None))
    task = load_tasks(["deliver-csv-summary"])[0]
    spec = _spec(model={**SCRIPTED, "base_url": "$TRIAL_CANARY"})
    out = tmp_path / "out"
    directory = trial_dir(out, task.id, "control", 1)
    canary = "private-trial-value"
    monkeypatch.setenv("TRIAL_CANARY", canary)
    child = 'import os\nprint(os.environ["TRIAL_CANARY"], flush=True)\n'
    injected = []
    events = []

    def interrupt():
        injected.append(step)
        signal.raise_signal(signal.SIGINT)
        signal.raise_signal(signal.SIGINT)

    if step == "reap":
        # The first interrupt hits a running process. Interrupt its final wait again.
        _child(monkeypatch, child + "import threading; threading.Event().wait()")
        _wait_for_log_then(monkeypatch, directory / "gateway.log", canary, interrupt=True)
        wait = subprocess.Popen.wait

        def interrupt_wait(process, timeout=None):
            if timeout is None:
                interrupt()
            return wait(process, timeout)

        monkeypatch.setattr(subprocess.Popen, "wait", interrupt_wait)
    else:
        _child(monkeypatch, child + _COMPLETED_CHILD)

    if step in {"_end_process_group", "redact_tree", "write_json", "seal_trial"}:
        original = getattr(process_module, step)

        def interrupt_step(*args, **kwargs):
            if step != "write_json" or args[0].name == "trial.json":
                interrupt()
            return original(*args, **kwargs)

        monkeypatch.setattr(process_module, step, interrupt_step)

    def observe(event):
        if event.phase == "finalizing" and step in {"finalizing", "thread"}:
            injected.append(step)
            raise KeyboardInterrupt
        if event.phase == "trial_finished":
            if step == "trial_finished":
                interrupt()
            events.append(event.record)

    previous = signal.getsignal(signal.SIGINT)
    with pytest.raises(KeyboardInterrupt):
        if step == "thread":
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(run_experiment, spec, [task], out=out, progress=observe).result()
        else:
            run_experiment(spec, [task], out=out, progress=observe)

    assert injected == [step]
    assert signal.getsignal(signal.SIGINT) is previous
    assert not trial_dir(out, task.id, "treatment", 1).exists()
    _sealed(directory)
    record = TrialBundle(directory).record
    assert events == [record]
    if step == "reap":
        assert record.status == "harness_error" and record.error.type == "Interrupted" and record.exit_code is None
    else:
        assert record.status == "completed" and record.exit_code == 0
    assert "$TRIAL_CANARY" in _log(directory)
    assert not [path for path in out.rglob("*") if path.is_file() and canary.encode() in path.read_bytes()]


@pytest.mark.parametrize("command", ["plan", "run"])
@pytest.mark.parametrize("missing", [True, False], ids=["closed", "no-isatty"])
def test_cli_summary_without_progress_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str, missing: bool):
    _fake_assembly(monkeypatch)
    _child(monkeypatch, _COMPLETED_CHILD)
    out = tmp_path / "out"
    writes = []
    monkeypatch.setattr(sys, "stderr", None if missing else SimpleNamespace(write=writes.append, flush=lambda: None))

    args = ["plan", "smoke"] if command == "plan" else ["run", "smoke", "--out", str(out)]
    assert cli_main(args) == 0
    summary = capsys.readouterr().out
    assert not writes and "Loading experiment" not in summary
    if command == "plan":
        assert "Plan ready" in summary and "2 trials" in summary
    else:
        assert "2/2 trials recorded" in summary
        assert [bundle.record.status for bundle in iter_trials(out)] == ["completed", "completed"]


@pytest.mark.parametrize("stream", [None, object()], ids=["closed", "no-write"])
def test_unavailable_stderr_preserves_run_failure_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stream):
    _fake_assembly(monkeypatch)
    _child(monkeypatch, "raise SystemExit(3)")
    monkeypatch.setattr(sys, "stderr", stream)
    assert cli_main(["run", "smoke", "--out", str(tmp_path / "out")]) == 1
    summary = capsys.readouterr().out
    assert "2/2 trials recorded" in summary and "error: every trial" not in summary


@pytest.mark.parametrize("error", [OSError, RuntimeError])
def test_run_cli_reports_assembly_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error):
    def fail(*args, **kwargs):
        raise error("assembly unavailable")

    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", fail)
    assert cli_main(["run", "smoke", "--out", str(tmp_path / "out")]) == 1
    assert "error: run failed: assembly unavailable" in capsys.readouterr().err


def test_run_cli_survives_progress_write_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    _fake_assembly(monkeypatch)
    _child(monkeypatch, _COMPLETED_CHILD)
    writes = []

    def disconnected(text):
        writes.append(text)
        raise OSError("terminal disconnected")

    monkeypatch.setattr(sys, "stderr", SimpleNamespace(isatty=lambda: False, write=disconnected))
    assert cli_main(["run", "smoke", "--out", str(tmp_path / "out")]) == 0
    assert writes and "2/2 trials recorded" in capsys.readouterr().out


def test_run_cli_reports_only_execution_outcomes_and_next_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    _fake_assembly(monkeypatch)
    _child(monkeypatch, 'print("private log message")\nraise SystemExit(3)')
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    out = tmp_path / "out"
    assert cli_main(["run", "smoke", "--out", str(out)]) == 1
    result = capsys.readouterr()
    assert "Loading experiment" in result.err and "Checking smoke" in result.err and "Scripted" in result.err
    assert "[1/2] Assembling control" in result.err and "[2/2] Assembling treatment" in result.err
    assert "control  rep 1/1" in result.err and "Sealing evidence" in result.err
    assert "100%" in result.err and "every trial failed in the harness" in result.err
    assert "control=false" in result.err and "treatment=true" in result.err and "local-files-v1" in result.err
    assert result.err.count("Agent tasks / Run /") == 1 and "own plan" in result.out and "2 unavailable" in result.out
    assert "\r" not in result.err and "\x1b" not in result.err + result.out
    assert "2/2 trials recorded" in result.out and "harness_error" in result.out and "exit 3" in result.out
    assert "gateway.log" in result.out and "N/A" in result.out and "private log message" not in result.out + result.err
    assert "Next" not in result.out and "PASS" not in result.out and "FAIL" not in result.out


def test_run_cli_json_keeps_summary_on_stdout_and_stays_silent_during_trials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    _fake_assembly(monkeypatch)
    _child(monkeypatch, "raise SystemExit(3)")
    out = tmp_path / "out"
    assert cli_main(["run", "smoke", "--out", str(out), "--json"]) == 1
    result = capsys.readouterr()
    data = json.loads(result.out)
    assert result.err.count("\n") == 1 and "every trial failed" in result.err
    assert data["mode"] == "scripted" and data["planned"] == data["started"] == data["recorded"] == 2
    assert data["overall"]["harness_error"] == 2 and data["overall"]["total_tokens"] is None
    assert not data["interrupted"] and not data["overall"]["usage_complete"]
    assert data["fingerprints"]["unavailable"] == 2
    assert [issue["exit_code"] for issue in data["issues"]] == [3, 3]
    assert all(Path(issue["log"]).is_file() for issue in data["issues"])


def test_run_cli_checks_overridden_models_before_showing_the_header(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    _fake_assembly(monkeypatch)
    _child(monkeypatch, "raise SystemExit(3)")
    monkeypatch.setenv("TEST_RUN_KEY", "PRIVATE-PROVIDER-VALUE")
    provider = {"name": "external", "use": "langchain_openai:ChatOpenAI", "api_key": "$TEST_RUN_KEY"}
    spec = _spec(tasks=["deliver-csv-summary"], declared_lever="models", arms={"control": {}, "treatment": {"config": {"models": [provider]}}})
    path = tmp_path / "mixed.yaml"
    path.write_text(yaml.safe_dump(spec.model_dump()), encoding="utf-8", newline="\n")
    out = tmp_path / "out"
    args = ["run", str(path), "--out", str(out)]
    assert cli_main(args) == 2
    refusal = capsys.readouterr()
    assert "--live" in refusal.err and not out.exists()
    assert cli_main([*args, "--live"]) == 1
    result = capsys.readouterr()
    assert "LIVE" in result.err and "provider charges" in result.err and "external" in result.err
    assert "Mixed" in result.err
    assert "estimates for scripted calls" in result.out
    assert "PRIVATE-PROVIDER-VALUE" not in refusal.err + result.out + result.err


def test_run_cli_interrupt_clears_the_panel_and_counts_the_sealed_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    import threading

    _fake_assembly(monkeypatch)
    monkeypatch.setattr(plan_module, "git_provenance", lambda: (None, None))
    _child(monkeypatch, 'import time\nprint("ready", flush=True)\ntime.sleep(600)')
    out = tmp_path / "out"
    log = trial_dir(out, "deliver-csv-summary", "control", 1) / "gateway.log"
    _wait_for_log_then(monkeypatch, log, "ready", interrupt=True)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "fileno", lambda: 2)
    monkeypatch.setattr(os, "get_terminal_size", lambda fd=1: os.terminal_size((35, 8)))
    assert cli_main(["run", "smoke", "--out", str(out)]) == 130
    result = capsys.readouterr()
    assert "control  rep 1/1" in result.err and "\r" in result.err
    assert "interrupted" in result.err.rsplit("\r", 1)[-1]
    assert "1/2 trials recorded" in result.out and "Interrupted" in result.out and "Not started  1" in result.out
    assert "Next" not in result.out and "\x1b" not in result.out
    assert not any(thread.name == "agent-tasks-progress" for thread in threading.enumerate())
    assert verify_seal(out, log.parent, read_experiment(out)) is None


@pytest.mark.skipif(os.name == "nt", reason="Windows uses plain stage messages")
def test_run_panel_uses_recorded_usage_and_observed_trial_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: _Clock, capsys: pytest.CaptureFixture[str]):
    from scripts.benchmark.agent_tasks.cli.presentation import progress, run
    from scripts.benchmark.agent_tasks.cli.presentation.run_summary import render_summary
    from scripts.benchmark.agent_tasks.core.progress import ProgressEvent

    monkeypatch.setattr(run, "time", clock)
    monkeypatch.setattr(progress, "time", clock)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(sys.stderr, "fileno", lambda: 2)
    monkeypatch.setattr(os, "get_terminal_size", lambda fd=1: os.terminal_size((90, 20)))
    spec = _spec(tasks=["deliver-csv-summary"], trials=2)
    tasks = load_tasks(spec.tasks)
    task = tasks[0]
    with progress.Progress(enabled=True) as display:
        view = run.RunView(display, spec, tasks, tmp_path)
        clock.sleep(120)  # Loading and planning must not inflate the ETA.
        for index, (_, arm, rep) in enumerate(schedule(spec, tasks), 1):
            directory = trial_dir(tmp_path, task.id, arm, rep)
            directory.mkdir(parents=True)
            child = gateway_module.TrialProgress(directory)
            child.run_ids.append("private-run-id")
            child.enter("run")
            view(ProgressEvent("trial_started", task_id=task.id, arm=arm, rep=rep, turns=2, current=index, total=4))
            frames = capsys.readouterr().err
            assert "Running turn 1/2" in frames and "private-run-id" not in frames
            if index <= 2:
                assert "ETA --" in frames
            if index == 3:
                assert "2/4" in frames and "50%" in frames and "Elapsed 2m20s" in frames and "ETA 20.0s" in frames
                assert "Recent trials" in frames and "Tokens >=2,400" in frames
            clock.sleep(10)
            events = synthetic.EventLog()
            events.ai(input_tokens=1000, output_tokens=200)
            runs = [] if index == 1 else None  # Later complete trials cannot fill the first gap.
            directory = synthetic.write_trial(tmp_path, task_id=task.id, arm=arm, rep=rep, events=events.events, runs=runs, status="timeout" if index == 2 else "completed")
            capsys.readouterr()
            view(ProgressEvent("finalizing"))
            # A stale poll would immediately replace this frame with the old turn.
            assert "Sealing evidence" in capsys.readouterr().err
            view(ProgressEvent("trial_finished", record=TrialBundle(directory).record))
    result = view.summary.data(160, False)
    assert result["overall"]["completed"] == 3 and result["overall"]["timeout"] == 1
    assert result["overall"]["total_tokens"] == 4800 and not result["overall"]["usage_complete"]
    assert result["arms"]["control"]["total_tokens"] == 2400 and not result["arms"]["control"]["usage_complete"]
    assert result["arms"]["treatment"]["usage_complete"]
    output = render_summary(view.summary, 160, False)
    assert ">=4,800" in output and f"grade {tmp_path}" in output


def test_run_progress_tracks_the_plan_and_sealed_trials_even_if_an_observer_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _fake_assembly(monkeypatch)
    _child(monkeypatch, "raise SystemExit(3)")
    spec = load_experiment(resolve_experiment("smoke"))
    tasks = load_tasks(spec.tasks)
    out = tmp_path / "out"
    events = []
    seals = []

    def observe(event):
        events.append(event)
        if event.phase == "trial_finished":
            record = event.record
            seals.append(verify_seal(out, trial_dir(out, record.task_id, record.arm, record.rep), read_experiment(out)))
        if event.phase == "trial_started":
            raise OSError("output stream closed")

    records = run_experiment(spec, tasks, out=out, progress=observe)

    phases = [event.phase for event in events]
    assert phases[:2] == ["checking", "planning"]
    assert phases.count("assembling") == 2
    assert phases[-7:] == ["planned", *(["trial_started", "finalizing", "trial_finished"] * 2)]
    assert events[-7].plan == read_experiment(out)
    assert [(event.current, event.total, event.task_id, event.arm, event.rep, event.turns) for event in events if event.phase == "trial_started"] == [
        (index, 2, task.id, arm, rep, len(task.turns)) for index, (task, arm, rep) in enumerate(schedule(spec, tasks), 1)
    ]
    assert [event.record for event in events if event.phase == "trial_finished"] == records
    assert [record.exit_code for record in records] == [3, 3]
    assert seals == [None, None]


def test_trial_progress_exposes_only_phase_and_turn_count(tmp_path: Path):
    assert process_module.trial_progress(tmp_path) == (None, 0)
    progress = gateway_module.TrialProgress(tmp_path)
    assert process_module.trial_progress(tmp_path) == ("setup", 0)
    progress.thread_id = "private"
    progress.run_ids = ["one", "two"]
    progress.enter("run")
    assert process_module.trial_progress(tmp_path) == ("run", 2)
    # Valid JSON that would expose a turn if the poll read beyond its 1 MiB budget.
    progress.path.write_bytes(json.dumps({"phase": "run", "run_ids": ["x" * (1024 * 1024)]}).encode())
    assert process_module.trial_progress(tmp_path) == (None, 0)
    progress.path.write_text("{", encoding="utf-8", newline="\n")
    assert process_module.trial_progress(tmp_path) == (None, 0)


def test_trial_progress_ignores_non_regular_files(tmp_path: Path):
    progress = gateway_module.TrialProgress(tmp_path)
    target = progress.path.rename(tmp_path / "target.json")
    if os.name == "posix":
        os.mkfifo(progress.path)
        assert process_module.trial_progress(tmp_path) == (None, 0)
        progress.path.unlink()
    symlink_or_skip(progress.path, target)
    assert process_module.trial_progress(tmp_path) == (None, 0)


def test_the_parent_leaves_a_record_when_the_process_cannot_start_or_tears_its_progress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    task = load_tasks(["deliver-csv-summary"])[0]

    # F15: an executable that does not exist.
    monkeypatch.setattr(worker, "module_command", lambda *args: [str(tmp_path / "no-such-python")])
    record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path / "a", planned_fingerprint=None, script=None)
    assert record.status == "harness_error" and record.error is not None and (record.error.phase, record.error.type) == ("setup", "TrialNotStarted")
    assert TrialBundle(trial_dir(tmp_path / "a", task.id, "control", 1)).record == record
    assert record.exit_code is None and record.execution_id == read_experiment(tmp_path / "a").execution_id
    _sealed(trial_dir(tmp_path / "a", task.id, "control", 1))

    # F15: a process that tears its progress file and dies.
    _child(monkeypatch, 'from pathlib import Path\nPath("../progress.json").write_text("{")\nraise SystemExit(72)')
    record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path / "b", planned_fingerprint=None, script=None)
    assert record.status == "harness_error" and record.error is not None and (record.error.phase, record.error.type) == ("setup", "TrialProcessExited")
    assert "exited with code 72" in record.error.message and "progress.json could not be read" in record.error.message
    assert record.exit_code == 72
    _sealed(trial_dir(tmp_path / "b", task.id, "control", 1))


def test_a_progress_file_of_the_wrong_shape_still_leaves_a_redacted_sealed_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # R8: fields of the wrong type made the parent raise TypeError, with no record and an unredacted log.
    task = load_tasks(["deliver-csv-summary"])[0]
    monkeypatch.setenv("AGENT_TASKS_CANARY_KEY", "CANARY-R8-KEY-41c0")
    spec = _spec(model={**SCRIPTED, "api_key": "$AGENT_TASKS_CANARY_KEY"})
    shapes = {
        "a": '{"phase": [], "thread_id": {"x": 1}, "run_ids": "r1"}',
        "b": '{"phase": "run", "thread_id": "t", "run_ids": ["r1", 2]}',
        "c": "[" * 100_000 + "]" * 100_000,
    }
    for name, progress in shapes.items():
        source = tmp_path / f"progress-{name}.json"
        source.write_text(progress, encoding="utf-8", newline="\n")
        _child(monkeypatch, f"import os, shutil\nprint(os.environ['AGENT_TASKS_CANARY_KEY'], flush=True)\nshutil.copy({str(source)!r}, '../progress.json')\nraise SystemExit(72)")

        record = _run_trial(spec, task, "control", 1, order=0, out=tmp_path / name, planned_fingerprint=None, script=None)

        directory = trial_dir(tmp_path / name, task.id, "control", 1)
        assert record.status == "harness_error" and record.error is not None and record.error.type == "TrialProcessExited" and record.exit_code == 72
        assert TrialBundle(directory).record == record
        assert "$AGENT_TASKS_CANARY_KEY" in _log(directory) and "CANARY-R8" not in _log(directory)
        assert "gateway.log" in record.redacted_files
        _sealed(directory)
    assert TrialBundle(trial_dir(tmp_path / "a", task.id, "control", 1)).record.error.phase == "setup"
    assert "wrong shape: phase, thread_id, run_ids" in TrialBundle(trial_dir(tmp_path / "a", task.id, "control", 1)).record.error.message
    assert TrialBundle(trial_dir(tmp_path / "b", task.id, "control", 1)).record.run_ids == ["r1"]
    assert "could not be read: RecursionError" in TrialBundle(trial_dir(tmp_path / "c", task.id, "control", 1)).record.error.message


def test_a_trial_record_or_log_that_is_no_regular_file_is_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # The parent writes the record and appends to the log; neither may follow a link the process left.
    task = load_tasks(["deliver-csv-summary"])[0]
    host = tmp_path / "host.log"
    host.write_text("host\n", encoding="utf-8", newline="\n")
    nested = tmp_path / "nested.json"
    nested.write_text('{"a": ' * 50_000 + "1" + "}" * 50_000, encoding="utf-8", newline="\n")
    _child(
        monkeypatch,
        f"import os, shutil\nos.mkdir('../trial.json')\nos.remove('../gateway.log')\nos.symlink({str(host)!r}, '../gateway.log')\nshutil.copy({str(nested)!r}, '../state.json')\nraise SystemExit(5)",
    )

    record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path / "out", planned_fingerprint=None, script=None)

    directory = trial_dir(tmp_path / "out", task.id, "control", 1)
    assert record.status == "harness_error" and record.exit_code == 5
    assert "removed trial.json: not a regular file" in record.error.message and "removed gateway.log: a symbolic link" in record.error.message
    assert host.read_text(encoding="utf-8") == "host\n" and TrialBundle(directory).record == record
    _sealed(directory)


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX")
def test_an_interrupt_while_the_progress_file_is_torn_still_leaves_a_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    task = load_tasks(["deliver-csv-summary"])[0]
    _child(monkeypatch, 'import time\nfrom pathlib import Path\nPath("../progress.json").write_text("{")\nprint("torn", flush=True)\ntime.sleep(600)')
    log = trial_dir(tmp_path, task.id, "control", 1) / "gateway.log"
    _wait_for_log_then(monkeypatch, log, "torn", interrupt=True)

    events = []
    with pytest.raises(KeyboardInterrupt):
        _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path, planned_fingerprint=None, script=None, progress=events.append)

    record = TrialBundle(log.parent).record
    assert [event.phase for event in events] == ["finalizing", "trial_finished"]
    assert events[-1].record == record
    assert record.status == "harness_error" and record.error is not None and (record.error.phase, record.error.type) == ("run", "Interrupted")
    assert record.exit_code is None, "the parent ended the process; it exited with no code of its own"
    _sealed(log.parent)


def test_a_record_is_accepted_only_for_the_trial_the_parent_started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from scripts.benchmark.agent_tasks.core.bundle import TrialRecord

    task = load_tasks(["deliver-csv-summary"])[0]
    clock = "2026-01-01T00:00:00+00:00"
    plans = {name: _planned(tmp_path / name, task)[1] for name in ("a", "b", "c")}
    fields = {"experiment": "t", "task_id": task.id, "order": 0, "status": "completed", "interaction": "interactive", "model_name": "scripted", "budget": Budget()}
    own = TrialRecord(arm="control", rep=1, execution_id=plans["b"].execution_id, started_at=clock, finished_at=clock, wall_seconds=1, **fields)

    def child_writes(record: TrialRecord, code: int) -> str:
        source = tmp_path / f"record-{record.arm}-{record.rep}-{code}.json"
        source.write_text(record.model_dump_json(), encoding="utf-8", newline="\n")
        return f"import shutil\nshutil.copy({str(source)!r}, '../trial.json')\nraise SystemExit({code})"

    # F15: a record that names another trial is not this trial's evidence.
    _child(monkeypatch, child_writes(own.model_copy(update={"arm": "treatment", "rep": 2, "execution_id": plans["a"].execution_id}), 0))
    record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path / "a", planned_fingerprint=None, script=None)
    assert record.status == "harness_error" and record.error is not None and record.error.type == "TrialProcessExited"
    assert "names another trial" in record.error.message and (record.arm, record.rep) == ("control", 1)

    # A non-zero exit after an acceptable record: the record stands and the log keeps the code.
    _child(monkeypatch, child_writes(own, 78))
    record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path / "b", planned_fingerprint=None, script=None)
    assert record == own.model_copy(update={"exit_code": 78}), "the record stands and keeps the code the parent saw"
    assert "exited with code 78 after writing trial.json" in _log(trial_dir(tmp_path / "b", task.id, "control", 1))
    _sealed(trial_dir(tmp_path / "b", task.id, "control", 1))
    summary = core.summarize_run(tmp_path / "b", [record])
    assert summary.overall.completed == 1
    assert [(issue.arm, issue.status, issue.exit_code) for issue in summary.issues] == [("control", "completed", 78)]

    # A record of another execution of the same experiment is not this trial's evidence either.
    _child(monkeypatch, child_writes(own, 0))
    record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path / "c", planned_fingerprint=None, script=None)
    assert record.status == "harness_error" and "names another trial" in record.error.message and record.execution_id == plans["c"].execution_id


def test_a_referenced_value_the_trial_process_prints_is_redacted_from_every_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from scripts.benchmark.agent_tasks.core.bundle import TrialRecord

    task = load_tasks(["deliver-csv-summary"])[0]
    canary = "https://user:CANARY-LOG-5b1e@provider.invalid/v1"
    monkeypatch.setenv("AGENT_TASKS_CANARY_BASE", canary)
    # No config references the proxy, and the trial inherits it all the same.
    monkeypatch.setenv("HTTPS_PROXY", "http://proxyuser:CANARY-PROXY-7c2d@127.0.0.1:9")
    spec = _spec(model={**SCRIPTED, "base_url": "$AGENT_TASKS_CANARY_BASE"})
    clock = "2026-01-01T00:00:00+00:00"
    record = TrialRecord(experiment="t", task_id=task.id, arm="control", rep=1, order=0, status="harness_error", interaction="interactive", model_name="scripted", budget=Budget(), started_at=clock, finished_at=clock, wall_seconds=1)
    template = tmp_path / "record.json"
    template.write_text(record.model_dump_json(), encoding="utf-8", newline="\n")
    # The trial process sees the resolved value, as a provider client does, and
    # prints it to its log, its error message and a binary store, as a
    # connection error can.
    _child(
        monkeypatch,
        "import json, os\n"
        "value = os.environ['AGENT_TASKS_CANARY_BASE']\n"
        "print('connection error to', value, flush=True)\n"
        "proxy = os.environ['HTTPS_PROXY']\n"
        "print('proxy', proxy, 'refused; credentials', proxy.split('//')[1].split('@')[0], 'password', proxy.split(':')[2].split('@')[0], flush=True)\n"
        f"record = json.loads(open({str(template)!r}).read())\n"
        "record['error'] = {'phase': 'run', 'type': 'ConnectError', 'message': 'cannot reach ' + value}\n"
        "record['execution_id'] = json.loads(open('../trial-input.json').read())['execution_id']\n"
        "open('../trial.json', 'w').write(json.dumps(record))\n"
        "open('db/store.bin', 'wb').write(b'\\xff\\x00' + value.encode())\n"
        # A file the agent wrote, and the manifest collection wrote for it.
        "import hashlib\n"
        "note = ('see ' + value + '\\r\\n').encode()\n"
        "os.makedirs('../user-data/outputs')\n"
        "open('../user-data/outputs/note.txt', 'wb').write(note)\n"
        "manifest = {'files': [{'path': 'outputs/note.txt', 'bytes': len(note), 'sha256': hashlib.sha256(note).hexdigest()}]}\n"
        "open('../user-data.manifest.json', 'w').write(json.dumps(manifest))\n",
    )

    result = _run_trial(spec, task, "control", 1, order=0, out=tmp_path / "out", planned_fingerprint=None, script=None)

    directory = trial_dir(tmp_path / "out", task.id, "control", 1)
    assert result.error is not None and result.error.message == "cannot reach $AGENT_TASKS_CANARY_BASE"
    assert "connection error to $AGENT_TASKS_CANARY_BASE" in _log(directory)
    assert not (directory / worker.HOME_DIR / "db" / "store.bin").exists() and "removed home/db/store.bin" in _log(directory)
    # The agent's file is redacted byte for byte around the value, and the
    # manifest describes the file that is there, which is what the grader checks.
    bundle = TrialBundle(directory)
    assert (bundle.user_data / "outputs" / "note.txt").read_bytes() == b"see $AGENT_TASKS_CANARY_BASE\r\n"
    assert bundle.manifest == user_data_manifest(bundle.user_data)
    assert "proxy $HTTPS_PROXY refused; credentials $HTTPS_PROXY_USER_INFO password $HTTPS_PROXY_PASSWORD" in _log(directory)
    assert [path for path in (tmp_path / "out").rglob("*") if path.is_file() and (b"CANARY-LOG" in path.read_bytes() or b"CANARY-PROXY" in path.read_bytes())] == []
    # R4b: every file whose content redaction changed is named, the agent's file among them, and the
    # seal covers the files as redaction left them.
    assert result.redacted_files == ["gateway.log", "home/db/store.bin", "trial.json", "user-data/outputs/note.txt"]
    assert bundle.record == result
    _sealed(directory)


def test_wall_seconds_are_measured_on_the_monotonic_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: _Clock):
    from datetime import UTC, datetime

    task = load_tasks(["deliver-csv-summary"])[0]
    _child(monkeypatch, "raise SystemExit(3)")
    wait = subprocess.Popen.wait
    monkeypatch.setattr(process_module, "time", clock)
    # The wall clock jumps a day during the trial, while only three seconds elapse.
    monkeypatch.setattr(process_module, "now_utc", lambda: datetime.fromtimestamp(clock.now + (86400 if clock.now else 0), UTC).isoformat())

    def timed_wait(process, timeout=None):
        code = wait(process, timeout)
        clock.sleep(3)
        return code

    def observe(event):
        if event.phase == "finalizing":
            clock.sleep(10)

    monkeypatch.setattr(subprocess.Popen, "wait", timed_wait)
    record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path, planned_fingerprint=None, script=None, progress=observe)

    assert record.wall_seconds == 3
    assert record.finished_at == "1970-01-02T00:00:03+00:00"
    assert clock.now == 13


def _script_file(tmp_path: Path, name: str, data: object) -> Path:
    path = tmp_path / f"{name}.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8", newline="\n")
    return path


def _scripted(monkeypatch: pytest.MonkeyPatch, path: Path | None) -> ScriptedChatModel:
    if path is None:
        monkeypatch.delenv(SCRIPT_ENV, raising=False)
    else:
        monkeypatch.setenv(SCRIPT_ENV, str(path))
    return ScriptedChatModel()


def test_scripted_model_fails_loudly_and_plays_every_raise_form(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from langchain_core.messages import AIMessage, HumanMessage

    monkeypatch.setattr(scripted_model, "_FAILED_CALLS", {})
    hello = [HumanMessage("go")]

    with pytest.raises(ScriptError, match=f"needs \\${SCRIPT_ENV}"):
        _scripted(monkeypatch, None).invoke(hello)
    with pytest.raises(ScriptError, match="no script at"):
        _scripted(monkeypatch, tmp_path / "missing.yaml").invoke(hello)

    plain = _script_file(tmp_path, "plain", {"turns": [[{"text": "Hi."}]]})
    for tag in ("middleware:summarize", "subagent:general"):
        with pytest.raises(ScriptError, match=f"lead agent only; {tag}"):
            _scripted(monkeypatch, plain).invoke(hello, config={"tags": [tag]})
    with pytest.raises(ScriptError, match="the script has 1 turns; a call asked for turn 2"):
        _scripted(monkeypatch, plain).invoke([*hello, AIMessage("Hi.", id=f"{ID_PREFIX}0:0"), HumanMessage("again")])

    with pytest.raises(ScriptError, match="script says no"):
        _scripted(monkeypatch, _script_file(tmp_path, "message", {"turns": [[{"raise": "script says no"}]]})).invoke(hello)
    with pytest.raises(ScriptedProviderError, match="busy") as provider:
        _scripted(monkeypatch, _script_file(tmp_path, "status", {"turns": [[{"raise": {"status": 503, "code": "overloaded", "message": "busy"}}]]})).invoke(hello)
    assert (provider.value.status_code, provider.value.code) == (503, "overloaded")
    with pytest.raises(TimeoutError):
        _scripted(monkeypatch, _script_file(tmp_path, "timeout", {"turns": [[{"raise": {"error": "timeout"}}]]})).invoke(hello)
    with pytest.raises(ConnectionError):
        _scripted(monkeypatch, _script_file(tmp_path, "connection", {"turns": [[{"raise": {"error": "connection"}}]]})).invoke(hello)

    # The failure count is per process, keyed by position; a trial process plays one script.
    scripted_model._FAILED_CALLS.clear()
    model = _scripted(monkeypatch, _script_file(tmp_path, "times", {"turns": [[{"raise": {"status": 429, "times": 2}, "text": "Recovered."}]]}))
    for _ in range(2):
        with pytest.raises(ScriptedProviderError):
            model.invoke(hello)
    answer = model.invoke(hello)
    assert (answer.content, answer.id) == ("Recovered.", f"{ID_PREFIX}0:0")


@pytest.mark.asyncio
async def test_scripted_summary_is_opt_in_and_independent_of_lead_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from deerflow_extension_api import canonical_hash

    monkeypatch.setattr(scripted_model, "_FAILED_CALLS", {})
    monkeypatch.setattr(scripted_model, "_LEDGER", [])
    text = "Fixed synthetic summary"
    turns = [[{"raise": {"times": 1, "status": 503}, "text": "Recovered."}], [{"text": "Done."}]]
    path = _script_file(tmp_path, "summary", {"position": "ledger", "turns": turns, "summary": {"text": text, "markers": {"heading": "## ACTIVE USER REQUIREMENTS", "absent": "dummy"}}})
    model = _scripted(monkeypatch, path)
    config = {"tags": ["middleware:summarize", "nostream"], "metadata": {"lc_source": "summarization", "model_name": "scripted"}}
    with pytest.raises(ScriptedProviderError):
        model.invoke("first")
    prompt = "## ACTIVE USER REQUIREMENTS\n<messages>\n<new_messages>\nHuman: ## ACTIVE USER REQUIREMENTS\n</new_messages>"
    response = await model.ainvoke(prompt, config=config)
    assert response.content == text and not response.id.startswith(ID_PREFIX)
    assert response.response_metadata["scripted_summary"] == {"input_sha256": canonical_hash(prompt), "output_sha256": canonical_hash(text), "markers": {"heading": 1, "absent": 0}}
    quoted = model.invoke("Old template\n<messages>\nHuman: ## ACTIVE USER REQUIREMENTS", config=config)
    assert quoted.response_metadata["scripted_summary"]["markers"] == {"heading": 0, "absent": 0}
    # Custom templates may interpolate the history directly, including on the same line.
    history = "<new_messages>\nHuman: ## ACTIVE USER REQUIREMENTS\n</new_messages>"
    carry = "<existing_summary>\n## ACTIVE USER REQUIREMENTS\n</existing_summary>\n"
    for prefix, count in (("Summarize: ", 0), ("## ACTIVE USER REQUIREMENTS\n", 1)):
        for body in (history, carry + history):
            reply = model.invoke(prefix + body, config=config)
            assert reply.response_metadata["scripted_summary"]["markers"] == {"heading": count, "absent": 0}
    unknown = model.invoke("Human: ## ACTIVE USER REQUIREMENTS", config=config)
    assert unknown.response_metadata["scripted_summary"]["markers"] == {}
    unmarked = _scripted(monkeypatch, _script_file(tmp_path, "unmarked", {"turns": turns, "summary": {"text": text}}))
    assert unmarked.invoke(prompt, config=config).response_metadata["scripted_summary"]["markers"] == {}
    for tags in (["middleware:other"], ["middleware:summarize", "subagent:general"], ["middleware:summarize", "middleware:other"]):
        with pytest.raises(scripted_model.ScriptFault):
            model.invoke(prompt, config={**config, "tags": tags})
    with pytest.raises(scripted_model.ScriptFault):
        model.invoke(prompt, config={"tags": ["middleware:summarize"]})
    with pytest.raises(scripted_model.ScriptFault):
        _scripted(monkeypatch, _script_file(tmp_path, "plain", {"turns": turns})).invoke(prompt, config=config)
    assert model.invoke("first").content == "Recovered."
    assert model.invoke("second").content == "Done."
    assert [(entry["turn"], entry["attempt"]) for entry in scripted_model._LEDGER] == [(0, 1), (0, 2), (1, 1)]
    assert scripted_model._FAILED_CALLS == {(0, 0): 1}


def test_scripted_ledger_position_survives_trimmed_history_and_tells_retries_from_new_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    monkeypatch.setattr(scripted_model, "_FAILED_CALLS", {})
    monkeypatch.setattr(scripted_model, "_LEDGER", [])
    ledger_file = tmp_path / "script-progress.jsonl"
    monkeypatch.setenv(scripted_model.LEDGER_ENV, str(ledger_file))
    script = {
        "position": "ledger",
        "turns": [
            [{"tool_calls": [{"name": "read_file", "args": {"path": "/mnt/user-data/uploads/a.txt"}}]}, {"raise": {"status": 503, "times": 1}, "text": "Read it."}],
            [{"text": "Second turn."}],
        ],
    }
    path = _script_file(tmp_path, "ledger", script)
    assert scripted_model.load_script_position(path) == "ledger" and scripted_model.load_script_position(_script_file(tmp_path, "plain", {"turns": [[{"text": "x"}]]})) == "history"
    model = _scripted(monkeypatch, path)
    first = [HumanMessage("go")]
    assert model.invoke(first).id == f"{ID_PREFIX}0:0"
    # The same input again is a retry of the same step.
    assert model.invoke(first).id == f"{ID_PREFIX}0:0"
    # A middleware under test dropped the AI message that carried the scripted id.
    trimmed = [HumanMessage("go"), ToolMessage("contents", tool_call_id="call_0_0_0")]
    assert scripted_model.next_position(trimmed, scripted_model.load_script(path)) == (0, 0)
    with pytest.raises(ScriptedProviderError):
        model.invoke(trimmed)
    assert model.invoke(trimmed).id == f"{ID_PREFIX}0:1"
    assert model.invoke([HumanMessage("go"), AIMessage("Read it."), HumanMessage("again")]).content == "Second turn."

    rows = [json.loads(line) for line in ledger_file.read_text(encoding="utf-8").splitlines()]
    assert rows == scripted_model._LEDGER
    assert [(row["call"], row["turn"], row["step"], row["attempt"], row["outcome"]) for row in rows] == [
        (1, 0, 0, 1, "answered"),
        (2, 0, 0, 2, "answered"),
        (3, 0, 1, 1, "raised"),
        (4, 0, 1, 2, "answered"),
        (5, 1, 0, 1, "answered"),
    ]
    assert rows[0]["input_sha256"] == rows[1]["input_sha256"] == scripted_model.input_digest(first)
    # The token split of the request the model saw: the trimmed call has no history left.
    assert rows[3]["tokens"]["history"] == 0 and rows[4]["tokens"]["history"] > 0
    assert all(row["tokens"]["total"] >= row["tokens"]["protected"] > 0 for row in rows)


@pytest.mark.parametrize(
    ("data", "refusal"),
    [
        ([], "needs 'turns'"),
        ({"turns": []}, "needs 'turns'"),
        ({"turns": [[]]}, "needs 'turns'"),
        ({"turns": [[{"note": "x"}]]}, "needs text, tool_calls, block or raise"),
        ({"turns": [[{"raise": {"message": "x"}}]]}, "integer 'status' or 'error'"),
        ({"turns": [[{"raise": {"status": True}}]]}, "integer 'status' or 'error'"),
        ({"turns": [[{"raise": {"error": "dns"}}]]}, "integer 'status' or 'error'"),
        ({"turns": [[{"raise": {"status": 503, "times": 1}}]]}, "'times' is a positive integer"),
        ({"turns": [[{"raise": {"status": 503, "times": 0}, "text": "x"}]]}, "'times' is a positive integer"),
        ({"turns": [[{"raise": {"status": 503, "times": True}, "text": "x"}]]}, "'times' is a positive integer"),
        ({"position": "transcript", "turns": [[{"text": "x"}]]}, "'position' is one of history, ledger"),
        ({"turns": [[{"text": "x"}]], "summary": {"text": "  "}}, "summary"),
        ({"turns": [[{"text": "x"}]], "summary": {"text": "x", "tool_calls": []}}, "summary"),
        ({"turns": [[{"text": "x"}]], "summary": True}, "summary"),
        ({"turns": [[{"text": "x"}]], "summary": {"text": "x", "markers": {"heading": ""}}}, "summary"),
        ({"turns": [[{"text": "x"}]], "summary": {"text": "x", "markers": {"heading": 1}}}, "summary"),
    ],
)
def test_load_script_refuses_malformed_scripts(tmp_path: Path, data: object, refusal: str):
    with pytest.raises(ScriptError, match=refusal):
        load_script(_script_file(tmp_path, "bad", data))


# --------------------------------------------------------------------------
# Real assembly and real Gateway trials
# --------------------------------------------------------------------------


def test_plan_cli_refuses_a_lever_the_descriptor_does_not_show(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    # The retry delay can decide a wall-budget outcome, and no part of the
    # assembly descriptor shows it, so nothing can check that it took effect.
    experiment = tmp_path / "same.yaml"
    experiment.write_text(
        yaml.safe_dump(
            {
                "declared_lever": "llm_call.retry_base_delay_ms",
                "model": SCRIPTED,
                "tasks": ["deliver-csv-summary"],
                "arms": {"control": {"config": {"llm_call": {"retry_base_delay_ms": 3000}}}, "treatment": {"config": {"llm_call": {"retry_base_delay_ms": 30000}}}},
            }
        ),
        encoding="utf-8",
        newline="\n",
    )

    assert cli_main(["plan", str(experiment), "--out", str(tmp_path / "out")]) == 2

    err = capsys.readouterr().err
    assert "the same descriptor" in err and "cannot check that the declared lever 'llm_call.retry_base_delay_ms' took effect" in err
    assert not (tmp_path / "out" / EXPERIMENT_FILE).exists()


def test_scripted_experiment_runs_both_arms_through_the_gateway_and_writes_the_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Host variables that break or redirect a Gateway that inherits them: the
    # trial and plan processes must not see them.
    for key, value in {"GATEWAY_WORKERS": "4", "PYTHON_DOTENV_DISABLED": "1", "LANGSMITH_TRACING": "true", "LANGSMITH_API_KEY": "ls-x", "ENVIRONMENT": "production"}.items():
        monkeypatch.setenv(key, value)
    # A cold temporary directory and a proxy that refuses every connection: a
    # tokenizer download at Gateway start would have to fail or leave a cache.
    cold = tmp_path / "cold-tmp"
    cold.mkdir()
    for key, value in {"TMPDIR": str(cold), "HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9"}.items():
        monkeypatch.setenv(key, value)
    # Credentials given the documented way, as references. Their values must
    # never reach a file under the output directory.
    canaries = {"AGENT_TASKS_CANARY_AUTH": "Bearer CANARY-AUTH-1f3a", "AGENT_TASKS_CANARY_URL": "https://user:CANARY-URL-9c2e@scripted.invalid/v1", "AGENT_TASKS_CANARY_KEY": "CANARY-KEY-77d0"}
    for key, value in canaries.items():
        monkeypatch.setenv(key, value)
    spec = load_experiment(resolve_experiment("smoke"))
    spec.model.update(default_headers={"Authorization": "$AGENT_TASKS_CANARY_AUTH"}, base_url="$AGENT_TASKS_CANARY_URL", api_key="$AGENT_TASKS_CANARY_KEY")
    # A second task whose own config patch drops tools, so each arm assembles
    # a different agent for it than for the first task. Its trials must be
    # checked against their own task's plan, not against arm.json.
    patched = load_task(_write_task(tmp_path / "tasks", "say-hello", config={"tools": [{"name": "ls", "group": "file:read", "use": "deerflow.sandbox.tools:ls_tool"}]}))
    tasks = [*load_tasks(spec.tasks), patched]
    scripts = tmp_path / "scripts"
    _write_script(scripts, "say-hello", [[{"text": "Hello."}]])
    (scripts / "deliver-csv-summary.yaml").write_bytes(script_path(tasks[0], SCRIPTS_DIR).read_bytes())
    # A relative output path names the same place in the trial processes, which run in their own homes.
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "out"

    records = core.run_experiment(spec, tasks, out=Path("out"), scripts_dir=Path("scripts"))

    assert [(record.task_id, record.arm, record.order, record.status) for record in records] == [
        ("deliver-csv-summary", "control", 0, "completed"),
        ("deliver-csv-summary", "treatment", 1, "completed"),
        ("say-hello", "control", 2, "completed"),
        ("say-hello", "treatment", 3, "completed"),
    ]
    experiment = ExperimentRecord.model_validate(read_json(out / EXPERIMENT_FILE))
    summary = core.summarize_run(out, records)
    assert summary.overall.completed == summary.planned == 4
    assert summary.fingerprints == {"matched": 4, "mismatched": 0, "unavailable": 0}
    assert summary.overall.total_tokens == sum(arm.total_tokens for arm in summary.arms.values()) > 0
    assert experiment.descriptor_diff, "the smoke arms must assemble differently"
    arms = {arm: ArmRecord.model_validate(read_json(arm_dir(out, arm) / ARM_FILE)) for arm in ("control", "treatment")}
    assert arms["control"].fingerprint != arms["treatment"].fingerprint
    by_task = experiment.fingerprints
    assert experiment.scripts == {task.id: hashlib.sha256((scripts / f"{task.id}.yaml").read_bytes()).hexdigest() for task in tasks}
    assert sorted(path.name for path in staged_tasks_dir(out).iterdir()) == ["deliver-csv-summary", "say-hello"]
    for arm, arm_record in arms.items():
        assert by_task[arm]["deliver-csv-summary"] == arm_record.fingerprint
        assert by_task[arm]["say-hello"] != arm_record.fingerprint, "the task patch must change the assembly"
    for record in records[2:]:
        assert record.assembly_fingerprint == by_task[record.arm]["say-hello"]
    # The published fingerprint is the redacted descriptor's, computed by the one function plan and trial share.
    for arm_record in arms.values():
        assert assembly_module.assembly_fingerprint(arm_record.descriptor) == arm_record.fingerprint
        assert arm_record.descriptor["model_parameters"]["base_url"] == "$AGENT_TASKS_CANARY_URL"
        assert arm_record.descriptor["model_parameters"]["default_headers"] == {"Authorization": "$AGENT_TASKS_CANARY_AUTH"}

    bundles = {bundle.key.arm: bundle for bundle in iter_trials(out) if bundle.key.task_id == "deliver-csv-summary"}
    assert set(bundles) == {"control", "treatment"}
    for bundle in iter_trials(out):
        # Both records carry the execution, and each trial is sealed against the plan.
        assert bundle.record.execution_id == experiment.execution_id and bundle.record.exit_code == 0
        assert not [path for path in bundle.record.redacted_files if path.startswith("user-data/")], "redaction changed nothing the agent wrote"
        _sealed(bundle.directory)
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
        # No tokenizer download: the warm-up is skipped, and the trial's own temporary directory holds no cache.
        assert "token_counting='char'; tiktoken not used, skipping warm-up" in bundle.gateway_log.read_text(encoding="utf-8")
        assert not list((bundle.directory / worker.HOME_DIR / "tmp").rglob("data-gym-cache"))
    assert not list(cold.iterdir()), "the host's temporary directory is never used"
    # No file the run left holds a resolved credential.
    leaks = {path.relative_to(out).as_posix() for path in out.rglob("*") if path.is_file() for value in canaries.values() for form in (value, json.dumps(value)[1:-1]) if form.encode() in path.read_bytes()}
    assert leaks == set()

    # The grader reads what the runner wrote: every trial had a fair attempt,
    # passes its checks, and its metrics are the ones the run recorded.
    shutil.copytree(tasks[0].root, tmp_path / "tasks" / tasks[0].id, ignore=shutil.ignore_patterns("__pycache__"))
    grades = {(grade.task_id, grade.arm): grade for grade in grade_output(out, tasks_dir=tmp_path / "tasks")}
    assert {key: (grade.triage, grade.passed) for key, grade in grades.items()} == {(record.task_id, record.arm): ("behavior", True) for record in records}
    for arm, bundle in bundles.items():
        metrics = grades["deliver-csv-summary", arm].metrics
        assert (metrics.llm_calls, metrics.lead_turns, metrics.tool_calls, metrics.tool_errors) == (4, 4, 3, 0)
        assert metrics.total_tokens == bundle.runs[0]["total_tokens"]

    report = core.build_report(out)
    paired = report["paired"]
    assert (paired["pairs"], paired["control_passes"], paired["treatment_passes"], paired["pass_rate_delta_pp"]) == (2, 2, 2, 0)
    assert paired["excluded_pairs"] == [] and paired["identical_assembly_pairs"] == []
    assert {arm: summary["included_pairs"] for arm, summary in report["arms"].items()} == {"control": 2, "treatment": 2}
    assert (out / "report.md").read_text(encoding="utf-8").startswith("# Agent Task Eval Report: smoke")

    # The plan's record is what the grader and the report compare against: the
    # checks are the planned ones, and every planned pair has its trials.
    assert all(grade.grader_digest == experiment.tasks[grade.task_id].grader and "grader_changed" not in grade.flags for grade in grades.values())
    assert (paired["planned_pairs"], paired["pairs_with_trials"]) == (2, 2)
    assert not [caveat for caveat in report["caveats"] if "planned" in caveat or "grader" in caveat]
    # A real run's records agree with its events, so every included pair has
    # its cost, every row is a planned one, and neither arm lost a trial.
    assert all(grade.metrics.usage_complete and "usage_incomplete" not in grade.flags for grade in grades.values())
    assert (paired["cost_pairs"], paired["cost_excluded_pairs"], report["unexpected_rows"]) == (2, 0, [])
    assert {arm: lost["total"] for arm, lost in paired["excluded_trials_by_arm"].items()} == {"control": 0, "treatment": 0}

    # What the grader requires of a run is what the runner collects. Take the
    # delivery receipt out of one real trial: it is no longer scored, its pair
    # is excluded, and the report says that the arms lost different numbers.
    damaged = tmp_path / "damaged"
    shutil.copytree(out, damaged)
    events_file = trial_dir(damaged, "deliver-csv-summary", "control", 1) / EVENTS_FILE
    kept = [line for line in events_file.read_text(encoding="utf-8").splitlines() if json.loads(line)["event_type"] != "run.delivery"]
    events_file.write_text("\n".join(kept) + "\n", encoding="utf-8", newline="\n")
    # Evidence that changed after the run is not read at all: the seal no longer holds.
    edited = {(grade.task_id, grade.arm): grade for grade in grade_output(damaged, tasks_dir=tmp_path / "tasks")}
    assert (edited["deliver-csv-summary", "control"].triage, edited["deliver-csv-summary", "control"].flags) == ("eval_error", ["seal_broken"])
    assert "events.jsonl was changed after the trial was sealed" in edited["deliver-csv-summary", "control"].triage_reason
    # Sealed again, it stands for a trial whose runner collected no receipt.
    seal_trial(damaged, events_file.parent)
    regraded = {(grade.task_id, grade.arm): grade for grade in grade_output(damaged, tasks_dir=tmp_path / "tasks")}
    assert regraded["deliver-csv-summary", "control"].triage == "blocked" and {"incomplete_evidence", "missing_delivery_receipt"} <= set(regraded["deliver-csv-summary", "control"].flags)
    assert {key: grade.triage for key, grade in regraded.items() if key != ("deliver-csv-summary", "control")} == {key: "behavior" for key in grades if key != ("deliver-csv-summary", "control")}
    uneven = build_report(damaged)
    assert (uneven["paired"]["pairs"], uneven["paired"]["excluded_trials_by_arm"]["control"]["total"], uneven["paired"]["excluded_trials_by_arm"]["treatment"]["total"]) == (1, 1, 0)
    assert [caveat for caveat in uneven["caveats"] if "Uneven trial exclusion" in caveat]

    # A run that stopped after the first task: the second pair is planned and
    # has no trial, and the report says so instead of shrinking its scope.
    for arm in spec.arms:
        shutil.rmtree(trial_dir(out, "say-hello", arm, 1))
    grade_output(out, tasks_dir=tmp_path / "tasks")
    stopped = build_report(out)
    assert (stopped["paired"]["planned_pairs"], stopped["paired"]["pairs_with_trials"], stopped["paired"]["pairs"]) == (2, 1, 1)
    assert [(pair["task_id"], pair["rep"], pair["control_triage"], pair["treatment_triage"]) for pair in stopped["paired"]["excluded_pairs"]] == [("say-hello", 1, "missing", "missing")]
    assert sorted(stopped["tasks"]) == ["deliver-csv-summary", "say-hello"]
    assert "1 planned pair(s) have no trial on either arm." in stopped["caveats"]


def test_wall_budget_cancels_the_run_and_still_writes_the_evidence(tmp_path: Path):
    task = load_task(_write_task(tmp_path / "tasks", "slow"))
    script = _write_script(tmp_path / "scripts", "slow", [[{"block": True}]])
    spec = _spec(budget={"wall_seconds": 2})

    # The budget starts with the run phase, so process start-up cannot spend it.
    record = _run_trial(spec, task, "control", 1, order=0, out=tmp_path / "out", planned_fingerprint=None, script=script, extra_env={BUDGET_FROM_RUN_ENV: "1"})

    assert f"{BUDGET_FROM_RUN_ENV} is set" in _log(trial_dir(tmp_path / "out", "slow", "control", 1))
    assert record.status == "timeout"
    assert record.error is not None and (record.error.phase, record.error.type) == ("run", "WallBudgetExceeded")
    bundle = TrialBundle(trial_dir(tmp_path / "out", "slow", "control", 1))
    (run,) = bundle.runs
    assert run["status"] == "interrupted" and record.run_ids == [run["run_id"]]
    assert bundle.events[-1]["event_type"] == "run.terminal"
    assert bundle.record == record and record.exit_code == 0
    _sealed(bundle.directory)
    # The agent ran out of time on its own run, so the trial counts.
    (grade,) = grade_output(tmp_path / "out", tasks_dir=tmp_path / "tasks")
    assert grade.triage == "budget" and "timeout" in grade.flags


@pytest.mark.parametrize(
    ("name", "step", "flag"),
    [
        # A status with no class of its own, and a response without content: the Gateway retries both.
        ("http-507", {"raise": {"status": 507, "message": "HTTP 507"}}, "provider_error"),
        ("empty", {"text": ""}, "empty_response"),
    ],
)
def test_a_wall_budget_that_ends_during_a_retry_is_the_providers_failure_on_a_real_gateway(tmp_path: Path, name: str, step: dict, flag: str):
    # The grader knows that a retry was pending from one line the Gateway logs.
    # This run makes a real Gateway write that line, so a reworded warning
    # fails here and not silently, as a failure counted against the agent.
    task = load_task(_write_task(tmp_path / "tasks", name, config={"llm_call": {"retry_base_delay_ms": 30000, "retry_cap_delay_ms": 30000}}))
    script = _write_script(tmp_path / "scripts", name, [[step]])

    record = _run_trial(_spec(budget={"wall_seconds": 2}), task, "control", 1, order=0, out=tmp_path / "out", planned_fingerprint=None, script=script, extra_env={BUDGET_FROM_RUN_ENV: "1"})

    assert record.status == "timeout" and record.error is not None and record.error.type == "WallBudgetExceeded"
    assert "retrying in 30000ms" in _log(trial_dir(tmp_path / "out", name, "control", 1))
    (grade,) = grade_output(tmp_path / "out")
    assert (grade.triage, grade.passed) == ("blocked", None) and {"provider_error", "retry_pending", flag} <= set(grade.flags)


def test_a_collect_failure_after_the_wall_budget_is_a_harness_error(tmp_path: Path):
    task = load_task(_write_task(tmp_path / "tasks", "slow"))
    script = _write_script(tmp_path / "scripts", "slow", [[{"block": True}]])

    record = _run_trial(_spec(budget={"wall_seconds": 2}), task, "control", 1, order=0, out=tmp_path / "out", planned_fingerprint=None, script=script, extra_env={FAULT_ENV: "collect:raise", BUDGET_FROM_RUN_ENV: "1"})

    log = _log(trial_dir(tmp_path / "out", "slow", "control", 1))
    assert "agent-tasks: injected fault collect:raise" in log and f"{BUDGET_FROM_RUN_ENV} is set" in log
    assert record.status == "harness_error"
    assert record.error is not None and (record.error.phase, record.error.type) == ("collect", "RuntimeError")
    assert "after the wall budget was exceeded" in record.error.message and "was cancelled" in record.error.message


def test_a_provider_failure_on_a_real_gateway_ends_the_run_in_error_with_the_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    task = load_task(_write_task(tmp_path / "tasks", "unavailable", turns=["go"]))
    script = _write_script(tmp_path / "scripts", "unavailable", [[{"raise": {"status": 503, "message": "upstream unavailable"}}]])
    # Relative paths: the trial process runs in its own home, so run_trial makes them absolute.
    monkeypatch.chdir(tmp_path)

    record = _run_trial(_spec(), task, "control", 1, order=0, out=Path("out"), planned_fingerprint=None, script=script.relative_to(tmp_path))

    assert (record.status, record.error) == ("completed", None)
    bundle = TrialBundle(trial_dir(tmp_path / "out", "unavailable", "control", 1))
    (run,) = bundle.runs
    assert (run["status"], run["llm_call_count"], run["total_tokens"]) == ("error", 0, 0)
    assert [event["event_type"] for event in bundle.events] == ["run.start", "llm.human.input", "llm.error", "llm.error", "llm.error", "run.delivery", "run.end", "run.terminal"]
    assert bundle.events[-2]["metadata"]["status"] == run["status"]
    errors = [event for event in bundle.events if event["event_type"] == "llm.error"]
    assert all(event["metadata"]["error_type"] == "ScriptedProviderError" and event["content"] == "upstream unavailable" for event in errors)
    assert bundle.events[-1]["content"] == {"status": "error"}
    fallback = bundle.state["values"]["messages"][-1]["additional_kwargs"]
    assert fallback["deerflow_error_fallback"] is True and fallback["error_status_code"] == 503

    # The grader reads the same marker: the provider's failure is not the agent's.
    (grade,) = grade_output(tmp_path / "out", tasks_dir=tmp_path / "tasks")
    assert (grade.triage, grade.passed) == ("blocked", None) and {"provider_error", "server_error"} <= set(grade.flags)
    # The state is evidence for its own thread only. The real state names the
    # thread in the paths of its thread data; with another thread's paths it is
    # not read, and the failure cannot be attributed.
    state = read_json(bundle.directory / STATE_FILE)
    assert all(f"/threads/{record.thread_id}/user-data/" in path for path in state["values"]["thread_data"].values())
    foreign = json.loads(json.dumps(state).replace(record.thread_id, "00000000-0000-4000-8000-000000000000"))
    (bundle.directory / STATE_FILE).write_text(json.dumps(foreign), encoding="utf-8", newline="\n")
    # Sealed again each time: the case is a trial that collected this state, not evidence edited after the run.
    seal_trial(tmp_path / "out", bundle.directory)
    (grade,) = grade_output(tmp_path / "out", tasks_dir=tmp_path / "tasks")
    assert (grade.triage, grade.passed) == ("blocked", None) and {"incomplete_evidence", "state_thread_mismatch"} <= set(grade.flags)
    # The events alone carry no status. Without the collected state the failure
    # cannot be attributed, so it is still kept out of the pass rate.
    (bundle.directory / STATE_FILE).unlink()
    seal_trial(tmp_path / "out", bundle.directory)
    (grade,) = grade_output(tmp_path / "out", tasks_dir=tmp_path / "tasks")
    assert (grade.triage, grade.passed) == ("blocked", None) and {"incomplete_evidence", "state_missing"} <= set(grade.flags)


def test_a_two_turn_trial_recovers_from_a_provider_failure_on_a_real_gateway(tmp_path: Path):
    task = load_task(_write_task(tmp_path / "tasks", "two-turns", turns=["one", "two"]))
    script = _write_script(tmp_path / "scripts", "two-turns", [[{"raise": {"status": 503, "times": 2}, "text": "One."}], [{"text": "Two."}]])

    record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path / "out", planned_fingerprint=None, script=script)

    assert (record.status, record.error) == ("completed", None)
    bundle = TrialBundle(trial_dir(tmp_path / "out", "two-turns", "control", 1))
    assert [run["status"] for run in bundle.runs] == ["success", "success"] and record.run_ids == [run["run_id"] for run in bundle.runs]
    by_run = {run_id: [event for event in bundle.events if event["run_id"] == run_id] for run_id in record.run_ids}
    first, second = (by_run[run_id] for run_id in record.run_ids)
    assert [event["event_type"] for event in first if event["event_type"].startswith("llm.") and event["event_type"] != "llm.human.input"] == ["llm.error", "llm.error", "llm.ai.response"]
    assert [event["content"]["id"] for event in second if event["event_type"] == "llm.ai.response"] == [f"{ID_PREFIX}1:0"]
    assert all(events[-1]["event_type"] == "run.terminal" and events[-1]["content"] == {"status": "success"} for events in (first, second))

    # A failure the retry recovered does not exclude the trial, and the metrics
    # cover both turns.
    (grade,) = grade_output(tmp_path / "out", tasks_dir=tmp_path / "tasks")
    assert (grade.triage, grade.passed, grade.flags) == ("behavior", True, [])
    assert (grade.metrics.llm_calls, grade.metrics.lead_turns, grade.metrics.stop_reason) == (2, 2, None)
    assert grade.metrics.total_tokens == sum(run["total_tokens"] for run in bundle.runs) > 0


@pytest.mark.parametrize(
    ("fault", "status", "error_type"),
    [
        ("setup:raise", "harness_error", "RuntimeError"),
        ("seed:raise", "harness_error", "RuntimeError"),
        ("run:exit", "harness_error", "TrialProcessExited"),
        ("collect:raise", "harness_error", "RuntimeError"),
    ],
)
def test_a_failing_trial_process_leaves_a_record_with_its_phase(tmp_path: Path, fault: str, status: str, error_type: str):
    task = load_tasks(["deliver-csv-summary"])[0]
    script = script_path(task, SCRIPTS_DIR)

    record = _run_trial(_spec(), task, "treatment", 1, order=3, out=tmp_path, planned_fingerprint=None, script=script, extra_env={FAULT_ENV: fault})

    directory = trial_dir(tmp_path, task.id, "treatment", 1)
    assert f"agent-tasks: injected fault {fault}" in _log(directory)
    assert (record.status, record.order, record.error.phase, record.error.type) == (status, 3, fault.split(":")[0], error_type)
    assert (record.thread_id is not None) == (fault != "setup:raise"), "the thread is created after setup"
    assert TrialBundle(directory).record == record
    assert record.exit_code == (70 if fault == "run:exit" else 0)
    _sealed(directory)
    (grade,) = grade_output(tmp_path)
    assert (grade.triage, grade.passed) == ("blocked", None)


def test_a_hung_trial_process_is_killed_and_recorded_as_a_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    task = load_tasks(["deliver-csv-summary"])[0]
    _wait_for_log_then(monkeypatch, trial_dir(tmp_path, task.id, "control", 1) / "gateway.log", "injected fault setup:hang")
    wait = subprocess.Popen.wait
    requests = []

    def observe_wait(process, timeout=None):
        if timeout is not None:
            requests.append(timeout)
        return wait(process, timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", observe_wait)
    record = _run_trial(_spec(budget={"wall_seconds": 1}), task, "control", 1, order=0, out=tmp_path, planned_fingerprint=None, script=None, kill_grace_seconds=1, extra_env={FAULT_ENV: "setup:hang"})

    directory = trial_dir(tmp_path, task.id, "control", 1)
    assert "agent-tasks: injected fault setup:hang" in _log(directory)
    # Check the requested blocking intervals, independent of scheduler delays.
    assert requests and max(requests) <= 0.1
    assert record.status == "timeout"
    assert record.error is not None and (record.error.phase, record.error.type) == ("setup", "TrialKilled")
    assert TrialBundle(directory).record == record and record.exit_code is None
    _sealed(directory)
    # The agent never ran, so the trial is excluded instead of counted as a failure.
    (grade,) = grade_output(tmp_path)
    assert (grade.triage, grade.passed) == ("blocked", None) and "harness_timeout" in grade.flags


def test_the_cli_reports_an_interrupted_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(core, "run_experiment", interrupted)

    assert cli_main(["run", "smoke", "--out", str(tmp_path / "out")]) == 130
    assert "interrupted" in capsys.readouterr().err


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX")
def test_an_interrupted_trial_ends_its_process_group_and_leaves_a_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    task = load_tasks(["deliver-csv-summary"])[0]

    # A real trial process, interrupted in setup: the record keeps the phase.
    _wait_for_log_then(monkeypatch, trial_dir(tmp_path / "a", task.id, "control", 1) / "gateway.log", "injected fault setup:hang", interrupt=True)
    with pytest.raises(KeyboardInterrupt):
        _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path / "a", planned_fingerprint=None, script=None, extra_env={FAULT_ENV: "setup:hang"})
    record = TrialBundle(trial_dir(tmp_path / "a", task.id, "control", 1)).record
    assert record.status == "harness_error" and record.error is not None and (record.error.phase, record.error.type) == ("setup", "Interrupted")
    (grade,) = grade_output(tmp_path / "a")
    assert (grade.triage, grade.passed) == ("blocked", None)

    # A process that leaves a grandchild and writes no progress: the group ends, the phase defaults to run.
    child = "import subprocess, sys, time; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)']); print(f'grandchild {c.pid}', flush=True); time.sleep(600)"
    monkeypatch.setattr(worker, "module_command", lambda *args: [sys.executable, "-c", child])
    log = trial_dir(tmp_path / "b", task.id, "control", 1) / "gateway.log"
    _wait_for_log_then(monkeypatch, log, "grandchild", interrupt=True)
    with pytest.raises(KeyboardInterrupt):
        _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path / "b", planned_fingerprint=None, script=None)
    record = TrialBundle(log.parent).record
    assert record.error is not None and (record.error.phase, record.error.type) == ("run", "Interrupted")
    grandchild = int(log.read_text(encoding="utf-8").split("grandchild ")[1].split()[0])

    def gone() -> bool:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            return True
        return False

    _wait_for(gone, f"grandchild {grandchild} to end")


def test_an_agent_that_differs_from_the_plan_makes_the_trial_a_harness_error(tmp_path: Path):
    task = load_tasks(["deliver-csv-summary"])[0]
    script = script_path(task, SCRIPTS_DIR)

    record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path, planned_fingerprint="0" * 64, script=script)

    assert record.status == "harness_error"
    assert record.error is not None and (record.error.phase, record.error.type) == ("run", "AssemblyMismatch")
    assembly = read_json(trial_dir(tmp_path, task.id, "control", 1) / ASSEMBLY_FILE)
    assert assembly["matches_plan"] is False and record.assembly_fingerprint == assembly["fingerprints"][0] != "0" * 64


def test_a_pair_whose_arms_ran_the_same_agent_fails_the_run():
    from scripts.benchmark.agent_tasks.core.bundle import TrialRecord

    def record(arm: str, rep: int, fingerprint: str) -> TrialRecord:
        clock = "2026-01-01T00:00:00+00:00"
        fields = {"experiment": "t", "task_id": "a", "order": 0, "status": "completed", "interaction": "interactive", "model_name": "m", "budget": Budget()}
        return TrialRecord(arm=arm, rep=rep, assembly_fingerprint=fingerprint, started_at=clock, finished_at=clock, wall_seconds=1, **fields)

    run_module._refuse_identical_pairs([record("control", 1, "x"), record("treatment", 1, "y")])
    with pytest.raises(ValueError, match="same agent in: a rep 2"):
        run_module._refuse_identical_pairs([record("control", 1, "x"), record("treatment", 1, "y"), record("treatment", 2, "x"), record("control", 2, "x")])


def test_a_source_change_during_the_run_reaches_no_trial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # R2b, R3: the run read tasks/ and the source script while it ran, so the two arms could get different inputs.
    root = tmp_path / "tasks" / "deliver-csv-summary"
    shutil.copytree(load_tasks(["deliver-csv-summary"])[0].root, root, ignore=shutil.ignore_patterns("__pycache__"))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "deliver-csv-summary.yaml").write_bytes(script_path(load_task(root), SCRIPTS_DIR).read_bytes())
    seed = root / "seed" / "uploads" / "sales.csv"
    planned = seed.read_bytes()
    real_popen = subprocess.Popen

    def popen(argv, **kwargs):
        if "trial" in argv and "/treatment/" in str(argv[-1]):
            # Between the arms, the source seed file and the source script change.
            seed.write_bytes(planned.replace(b"120", b"999"))
            (scripts / "deliver-csv-summary.yaml").write_text(yaml.safe_dump({"turns": [[{"text": "edited"}]]}), encoding="utf-8", newline="\n")
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(process_module.subprocess, "Popen", popen)
    out = tmp_path / "out"

    records = run_experiment(_spec(), [load_task(root)], out=out, scripts_dir=scripts)

    assert seed.read_bytes() != planned, "the source did change during the run"
    assert [(record.arm, record.status) for record in records] == [("control", "completed"), ("treatment", "completed")]
    for bundle in iter_trials(out):
        assert (bundle.user_data / "uploads" / "sales.csv").read_bytes() == planned, f"{bundle.key.arm} was given the staged bytes"
        assert sorted(path.name for path in (bundle.user_data / "uploads").iterdir()) == ["sales.csv"], "the Gateway derives no file from a CSV upload"
        assert bundle.runs[0]["llm_call_count"] == 4, f"{bundle.key.arm} played the staged script"
        _sealed(bundle.directory)


def test_a_seed_file_the_gateway_skips_is_a_harness_error_in_the_seed_phase(tmp_path: Path):
    # R2a: the upload endpoint skipped the file and answered with success; the trial ran without it.
    root = _write_task(tmp_path / "tasks", "bad-seed")
    (root / "seed" / "uploads").mkdir(parents=True)
    (root / "seed" / "uploads" / "bad:name.csv").write_text("not seen\n", encoding="utf-8", newline="\n")
    (root / "seed" / "uploads" / "good.csv").write_text("seen\n", encoding="utf-8", newline="\n")
    script = _write_script(tmp_path / "scripts", "bad-seed", [[{"text": "Hello."}]])

    record = _run_trial(_spec(), load_task(root), "control", 1, order=0, out=tmp_path / "out", planned_fingerprint=None, script=script)

    assert record.status == "harness_error" and record.error is not None and (record.error.phase, record.error.type) == ("seed", "SeedNotStored")
    assert "the Gateway skipped ['bad:name.csv']" in record.error.message and record.run_ids == []
    _sealed(trial_dir(tmp_path / "out", "bad-seed", "control", 1))


def test_every_run_is_started_with_the_trial_step_limit(tmp_path: Path):
    # L1: without recursion_limit a run got the Gateway's default of 100 steps and a real model was cut off.
    task = load_task(_write_task(tmp_path / "tasks", "steps", budget={"max_steps": 12}))
    call = {"tool_calls": [{"name": "ls", "args": {"description": "List", "path": "/mnt/user-data"}}]}
    script = _write_script(tmp_path / "scripts", "steps", [[call] * 30 + [{"text": "Done."}]])

    record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path / "out", planned_fingerprint=None, script=script)

    bundle = TrialBundle(trial_dir(tmp_path / "out", "steps", "control", 1))
    (run,) = bundle.runs
    assert record.status == "completed" and record.budget.max_steps == 12
    assert run["kwargs"]["config"]["recursion_limit"] == 12, "the run record shows the limit that was sent"
    assert run["stop_reason"] == "recursion_capped"
    assert 0 < run["llm_call_count"] < 30
    _sealed(bundle.directory)


def test_plan_refuses_arms_that_name_one_value_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # R5: the redacted descriptors differed ($A against $B), and the arms were the same agent.
    for name in ("AGENT_TASKS_ALIAS_A", "AGENT_TASKS_ALIAS_B"):
        monkeypatch.setenv(name, "same-deployment")
    arms = {arm: {"config": {"models": [dict(SCRIPTED, model=f"${name}")]}} for arm, name in (("control", "AGENT_TASKS_ALIAS_A"), ("treatment", "AGENT_TASKS_ALIAS_B"))}
    spec = _spec(declared_lever="models", arms=arms)
    tasks = load_tasks(["deliver-csv-summary"])
    out = tmp_path / "out"

    with pytest.raises(PlanRefused, match="differ only before the references in them are resolved.*deliver-csv-summary"):
        plan_experiment(spec, tasks, out=out)
    assert not (out / EXPERIMENT_FILE).exists()

    # Two values under two names are a lever, and nothing derived from them is written.
    monkeypatch.setenv("AGENT_TASKS_ALIAS_B", "other-deployment")
    out = tmp_path / "accepted"
    record = plan_experiment(spec, tasks, out=out)
    assert record.descriptor_diff == ["model_parameters.model"]
    assert set(read_json(arm_dir(out, "control") / ARM_FILE)) == set(ArmRecord.model_fields)
    assert not [path for path in out.rglob("*") if path.is_file() and (b"same-deployment" in path.read_bytes() or b"other-deployment" in path.read_bytes())]


def test_the_trial_records_the_model_the_assembly_shows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # R5b: with two models the record named the first one, and the run used the second.
    monkeypatch.setenv("AGENT_TASKS_OTHER_MODEL", "second-model")
    models = [dict(SCRIPTED, name="first"), dict(SCRIPTED, name="$AGENT_TASKS_OTHER_MODEL")]
    task = load_task(_write_task(tmp_path / "tasks", "two-models", config={"models": models}, context={"model_name": "second-model"}))
    script = _write_script(tmp_path / "scripts", "two-models", [[{"text": "Hello."}]])

    record = _run_trial(_spec(), task, "control", 1, order=0, out=tmp_path / "out", planned_fingerprint=None, script=script)

    directory = trial_dir(tmp_path / "out", "two-models", "control", 1)
    assert record.status == "completed"
    assert read_json(directory / ASSEMBLY_FILE)["descriptors"][0]["effective_model"] == "$AGENT_TASKS_OTHER_MODEL"
    assert record.model_name == "$AGENT_TASKS_OTHER_MODEL"
    _sealed(directory)


def test_read_before_write_pair_keeps_recovery_separate_from_delivery(tmp_path: Path):
    task = load_task(_write_task(tmp_path / "tasks", "edit", checks=[{"id": "present", "kind": "delivered", "path": "outputs/edit.txt"}]))
    spec = _spec(declared_lever="read_before_write.enabled", arms={arm: {"config": {"read_before_write": {"enabled": enabled}}} for arm, enabled in [("control", False), ("treatment", True)]})
    path = "/mnt/user-data/outputs/edit.txt"

    def call(name, **kwargs):
        return {"tool_calls": [{"name": name, "args": kwargs}]}

    edit = call("write_file", description="Revise", path=path, content="final")
    steps = [call("write_file", description="Draft", path=path, content="draft"), edit, call("read_file", description="Review", path=path), edit, call("present_files", filepaths=[path]), {"text": "Done."}]
    _write_script(tmp_path / "scripts", task.id, [steps])
    out = tmp_path / "out"
    records = run_experiment(spec, [task], out=out, scripts_dir=tmp_path / "scripts")
    assert [r.status for r in records] == ["completed", "completed"]
    blocks = {}
    for bundle in iter_trials(out):
        messages = [msg for msg in bundle.state["values"]["messages"] if msg["type"] == "tool"]
        assert [msg["name"] for msg in messages][:4] == ["write_file", "write_file", "read_file", "write_file"]
        blocks[bundle.record.arm] = [i for i, msg in enumerate(messages) if "deerflow_write_block" in msg["additional_kwargs"]]
        assert (bundle.user_data / "outputs/edit.txt").read_text(encoding="utf-8").strip() == "final"
    assert blocks == {"control": [], "treatment": [1]}
    assert [grade.passed for grade in grade_output(out)] == [True, True]
    assert build_report(out)["paired"]["concordant"]["both_passed"] == 1
    data = read_json(out / EXPERIMENT_FILE)
    assert data["comparison"]["version"] == 2
    assert data["comparison"]["differences"] == ["read_before_write.enabled"]
    assert data["comparison"]["order"] == [["edit", "control", 1], ["edit", "treatment", 1]]
    displaced = tmp_path / "displaced"
    shutil.copytree(out, displaced, ignore=shutil.ignore_patterns("grades.jsonl", "report.*"))
    directory = trial_dir(displaced, "edit", "control", 1)
    wrong = read_json(directory / "trial.json") | {"order": 1}
    (directory / "trial.json").write_bytes(json.dumps(wrong).encode())
    seal_trial(displaced, directory)
    assert "evidence_mismatch" in grade_output(displaced)[0].flags
    assert build_report(displaced)["paired"]["pairs"] == 0
    del data["fingerprints"]["control"]["edit"]
    with pytest.raises(ValueError):
        ExperimentRecord.model_validate(data)


def _skill_definition():
    return ExperimentSpec.model_validate(
        {
            "name": "skill-content",
            "tasks": ["deliver-csv-summary"],
            "model": SCRIPTED,
            "trials": 1,
            "intervention": {"type": "skill_content", "skill": "data-analysis", "control": {"revision": "a" * 40}, "treatment": {"revision": "b" * 40}},
        }
    )


def _skill_spec(root: Path, monkeypatch, mutation=None):
    """Local objects keep the contract tests independent of upstream refs and clone depth."""
    from scripts.benchmark.agent_tasks.core.materials import git as git_material

    repo = root / "repo"
    directory = repo / "skills/public/data-analysis"
    (directory / "scripts").mkdir(parents=True)

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "core.autocrlf=false", *args], cwd=repo, text=True).strip()

    git("init", "-q", "--object-format=sha1")
    monkeypatch.setattr(git_material, "BACKEND", repo / "backend")
    spec = _skill_definition()
    header = "---\nname: data-analysis\ndescription: Synthetic analyst\n---\n"
    for arm in ("control", "treatment"):
        body = "Control instructions.\n"
        script = "# shared\n"
        if arm == "treatment":
            if mutation != "identical":
                body = "Consult the synthetic dictionary.\n"
            if mutation == "metadata":
                header = header.replace("Synthetic", "New")
            if mutation == "script":
                script = "# different\n"
        (directory / "SKILL.md").write_text(header + body, encoding="utf-8")
        (directory / "scripts/analyze.py").write_text(script, encoding="utf-8")
        git("add", "skills")
        getattr(spec.intervention, arm).revision = git("commit-tree", git("write-tree"), "-m", arm)
    return spec


def _fixed_skill_config_spec(root: Path, monkeypatch):
    skill_spec = _skill_spec(root, monkeypatch)
    repo = root / "repo"
    second = repo / "skills/public/code-review"
    second.mkdir(parents=True)
    (second / "SKILL.md").write_text("---\nname: code-review\ndescription: Synthetic reviewer\n---\nReview the change.\n", encoding="utf-8")
    subprocess.check_call(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "add", "skills"], cwd=repo)
    subprocess.check_call(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-q", "-m", "catalog"], cwd=repo)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    data = skill_spec.model_dump(mode="json")
    data.pop("intervention")
    data["declared_lever"] = "tool_search.enabled"
    data["arms"] = TOOL_SEARCH_ARMS
    data["controls"] = {"skills": [{"name": "data-analysis", "revision": revision}, {"name": "code-review", "revision": revision}]}
    return ExperimentSpec.model_validate(data)


def test_fixed_skill_catalog_is_frozen_for_config_interventions(tmp_path: Path, monkeypatch):
    spec = _fixed_skill_config_spec(tmp_path, monkeypatch)

    def assemble(directory, config, context, *, text, salt, **kwargs):
        names = [tree.name for tree in kwargs["prepared"].trees]
        return {"fingerprint": Path(directory).name, "descriptor": {"enabled_skills": names}, "resolved": Path(directory).name}

    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", assemble)
    out = tmp_path / "out"
    plan = plan_experiment(spec, spec.load_tasks(), out=out)

    assert plan.comparison.policy.model_dump(mode="json") == {"policy_version": 1, "distinct_assembly": True, "descriptor_paths": None}
    expected = [("code-review", spec.controls.skills[0].revision), ("data-analysis", spec.controls.skills[1].revision)]
    assert all([(tree.name, tree.revision) for tree in plan.materials[arm]] == expected for arm in spec.arms)
    assert (out / "staged/materials/control/skills/public/data-analysis/SKILL.md").is_file()
    assert (out / "staged/materials/treatment/skills/public/data-analysis/SKILL.md").is_file()

    plan.batch = "smoke"
    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", lambda *args, **kwargs: pytest.fail("unexpected assembly"))
    plan_module.check_frozen_plan(out, plan, spec, spec.load_tasks(), live=False)

    event = {"event_type": "middleware:skill_activation", "content": {"action": "activate", "changes": {"skill_name": "data-analysis", "category": "public", "content_hash": plan.materials["control"][1].content_sha256}}}
    assert plan.bindings.trial_problem(out, "control", "deliver-csv-summary", tmp_path, lambda: [event]) is None

    damaged = plan.model_dump(mode="json")
    damaged["materials"]["control"][0]["revision"] = "0" * 40
    with pytest.raises(ValueError, match="fixed Skill catalog disagrees"):
        ExperimentRecord.model_validate(damaged)


def test_fixed_skill_catalog_is_installed_in_real_config_trials(tmp_path: Path, monkeypatch):
    spec = _fixed_skill_config_spec(tmp_path, monkeypatch)
    out = tmp_path / "out"
    records = run_experiment(spec, spec.load_tasks(), out=out)

    assert [record.status for record in records] == ["completed", "completed"]
    plan = read_experiment(out)
    assert [tree.name for tree in plan.materials["control"]] == ["code-review", "data-analysis"]
    assert [tree.name for tree in plan.materials["treatment"]] == ["code-review", "data-analysis"]
    assert [grade.passed for grade in grade_output(out)] == [True, True]


def test_fixed_skill_catalog_is_attached_to_source_patch_interventions(tmp_path: Path, monkeypatch):
    spec = _source_spec(tmp_path)
    spec.controls = spec.controls.__class__.model_validate({"skills": [{"name": "data-analysis", "revision": spec.subject.harness.revision}]})
    prepared = resolve_intervention(spec).apply(tmp_path / "prepared")

    assert all(item.source is not None for item in prepared.values())
    assert all([tree.name for tree in item.trees] == ["data-analysis"] for item in prepared.values())
    for arm, item in prepared.items():
        item.trees[0].verify(tmp_path / "prepared", arm)


def test_controls_skills_are_canonical_and_do_not_mix_with_skill_content(tmp_path: Path, monkeypatch):
    spec = _skill_spec(tmp_path, monkeypatch)
    data = spec.model_dump(mode="json")
    data["controls"] = {
        "skills": [
            {"name": "data-analysis", "revision": spec.intervention.control.revision},
            {"name": "data-analysis", "revision": spec.intervention.control.revision},
        ]
    }
    with pytest.raises(ValueError, match="duplicate names"):
        ExperimentSpec.model_validate(data)
    data["controls"] = {"skills": [{"name": "data-analysis", "revision": spec.intervention.control.revision}]}
    with pytest.raises(ValueError, match="cannot be combined"):
        ExperimentSpec.model_validate(data)


def test_skill_content_frozen_activation_and_offline_grading(tmp_path: Path, monkeypatch):
    from scripts.benchmark.agent_tasks.core.materials import skill

    spec = _skill_spec(tmp_path, monkeypatch)
    tasks = spec.load_tasks()
    tasks[0].turns[0] = "/data-analysis " + tasks[0].turns[0]
    out = tmp_path / "out"
    records = run_experiment(spec, tasks, out=out)
    assert [r.status for r in records] == ["completed", "completed"]
    plan = read_experiment(out)
    assert not plan.subjects and not plan.previews
    assert plan.comparison.differences == ["skills/public/data-analysis/SKILL.md"]
    assert plan.comparison.policy.model_dump(mode="json") == {"policy_version": 1, "distinct_assembly": True, "descriptor_paths": ["effective_policies.skill_catalog_hash"]}
    weakened = plan.model_dump(mode="json")
    weakened["comparison"]["policy"]["descriptor_paths"] = None
    with pytest.raises(ValueError, match="policy disagrees"):
        ExperimentRecord.model_validate(weakened)
    assert plan.descriptor_diff == ["effective_policies.skill_catalog_hash"]
    for field, value in (("materials", {}), ("descriptor_diff", ["tools"]), ("subjects", {"control": {}})):
        with pytest.raises(ValueError):
            ExperimentRecord.model_validate(plan.model_dump() | {field: value})
    aliased = plan.model_dump()
    aliased["fingerprints"]["treatment"] = aliased["fingerprints"]["control"]
    with pytest.raises(ValueError, match="identical planned assemblies"):
        ExperimentRecord.model_validate(aliased)
    left, right = (plan.materials[arm][0] for arm in ("control", "treatment"))
    assert left.files["scripts/analyze.py"] == right.files["scripts/analyze.py"]
    assert left.content_sha256 != right.content_sha256
    for bundle in iter_trials(out):
        arm = bundle.record.arm
        material = plan.materials[arm][0]
        assert verify_seal(out, bundle.directory, plan) is None
        assert bundle.record.assembly_fingerprint == plan.fingerprints[arm][tasks[0].id]
        activations = [e["content"]["changes"] for e in bundle.events if e["event_type"] == "middleware:skill_activation"]
        assert [item["content_hash"] for item in activations] == [material.content_sha256]
    assert [g.passed for g in grade_output(out)] == [True, True]
    assert build_report(out)["paired"]["pairs"] == 1

    monkeypatch.setattr(skill, "export_tree", lambda *a, **k: pytest.fail("unexpected export"))
    plan.batch = "smoke"
    plan_module.check_frozen_plan(out, plan, spec, tasks, live=False)
    old = plan.model_dump(mode="json")
    old["comparison"].pop("policy")
    old["comparison"]["version"] = 1
    legacy = ExperimentRecord.model_validate(old)
    assert legacy.model_dump(mode="json") == old
    plan_module.check_frozen_plan(out, legacy, spec, tasks, live=False)
    control = trial_dir(out, tasks[0].id, "control", 1)
    events = TrialBundle(control).events
    activation = next(e for e in events if e["event_type"] == "middleware:skill_activation")
    activation["content"]["changes"]["content_hash"] = right.content_sha256
    (control / EVENTS_FILE).write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    seal_trial(out, control)
    assert [g.arm for g in grade_output(out) if "material_mismatch" in g.flags] == ["control"]
    assert build_report(out)["paired"]["pairs"] == 0
    snapshot = right.snapshot(out, "treatment")
    (snapshot / "scripts/analyze.py").write_text("# drift\n", encoding="utf-8")
    with pytest.raises(ValueError, match="skill material drift"):
        plan_module.check_frozen_plan(out, plan, spec, tasks, live=False)
    assert all("material_mismatch" in g.flags for g in grade_output(out))


@pytest.mark.parametrize(("mutation", "reason"), [("metadata", "front matter"), ("script", "only the SKILL.md"), ("identical", "only the SKILL.md")])
def test_skill_content_refuses_uncontrolled_changes(tmp_path: Path, monkeypatch, mutation, reason):
    spec = _skill_spec(tmp_path, monkeypatch, mutation)
    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", lambda *a, **k: pytest.fail("unexpected assembly"))
    with pytest.raises(ValueError, match=reason):
        plan_experiment(spec, load_tasks(spec.tasks), out=tmp_path / "out")


def test_skill_content_rejects_catalog_drift_and_linked_material(tmp_path: Path, monkeypatch):
    spec = _skill_spec(tmp_path, monkeypatch)
    prepared = resolve_intervention(spec).apply(tmp_path)["treatment"]
    with pytest.raises(ValueError, match="planned skill catalog"):
        prepared.check_descriptor({"enabled_skills": ["data-analysis", "host-skill"]})
    _fake_assembly(monkeypatch)
    with pytest.raises(PlanRefused, match="expected descriptor differences"):
        plan_experiment(spec, load_tasks(spec.tasks), out=tmp_path / "bad-preview")
    material = prepared.trees[0]
    path = material.snapshot(tmp_path, "treatment")
    original = path.parent.rename(tmp_path / "original")
    symlink_or_skip(path.parent, original, target_is_directory=True)
    with pytest.raises(ValueError, match="linked material"):
        prepared.install(tmp_path / "home")
    assert not (tmp_path / "home").exists()


def test_skill_content_scans_staged_material_before_preview(tmp_path: Path, monkeypatch):
    spec = _skill_spec(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENT_TASKS_CANARY_KEY", "Control instructions")
    spec.model["api_key"] = "$AGENT_TASKS_CANARY_KEY"
    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", lambda *a, **k: pytest.fail("unexpected assembly"))
    out = tmp_path / "out"
    with pytest.raises(PlanRefused, match="AGENT_TASKS_CANARY_KEY in staged/materials/control") as refused:
        plan_experiment(spec, load_tasks(spec.tasks), out=out)
    assert "Control instructions" not in str(refused.value)
    assert not (out / "staged").exists()


def test_skill_content_rejects_paths_mixed_arms_and_aliased_revisions():
    spec = _skill_definition()
    for change in ({"skill": "../escape"}, {"target": "scripts/analyze.py"}, {"control": {"revision": "HEAD"}}, {"control": spec.intervention.treatment}):
        data = spec.model_dump()
        data["intervention"].update(change)
        with pytest.raises(ValueError):
            ExperimentSpec.model_validate(data)
    spec.arms["control"].context["subagent_enabled"] = False
    with pytest.raises(PlanRefused, match="identical settings"):
        check_lever(spec)


def test_prepared_arms_never_replace_checked_settings(tmp_path: Path, monkeypatch):
    _fake_assembly(monkeypatch)
    spec = _spec()
    plan = plan_experiment(spec, load_tasks(["deliver-csv-summary"]), out=tmp_path)
    plan.spec["arms"]["treatment"]["config"]["models"] = [{"name": "unreviewed"}]
    with pytest.raises(ValueError, match="planned settings"):
        plan.prepared_arms(tmp_path, spec)


def _source_spec(root: Path, *, trials=1, patch=None):
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=BACKEND_DIR, text=True).strip()
    if patch is None:
        patch = """diff --git a/backend/packages/harness/deerflow/__init__.py b/backend/packages/harness/deerflow/__init__.py
--- a/backend/packages/harness/deerflow/__init__.py
+++ b/backend/packages/harness/deerflow/__init__.py
@@ -0,0 +1 @@
+SYNTHETIC_TAG = 1
diff --git a/backend/packages/harness/deerflow/tui/__init__.py b/backend/packages/harness/deerflow/tui/__init__.py
--- a/backend/packages/harness/deerflow/tui/__init__.py
+++ b/backend/packages/harness/deerflow/tui/__init__.py
@@ -1 +1,2 @@
 \"\"\"DeerFlow terminal workbench (TUI), embedded over DeerFlowClient.\"\"\"
+SYNTHETIC_TAG = 1
"""
    (root / "change.patch").write_text(patch, encoding="utf-8", newline="\n")
    data = {"model": SCRIPTED, "trials": trials, "tasks": ["deliver-csv-summary"], "subject": {"harness": {"revision": revision}}, "intervention": {"type": "source_patch", "control": {"patch": None}, "treatment": {"patch": "change.patch"}}}
    path = root / "source.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8", newline="\n")
    return load_experiment(path)


def test_source_pair_pins_actual_imports_in_both_orders(tmp_path: Path):
    spec = _source_spec(tmp_path, trials=2)
    out = tmp_path / "out"
    records = run_experiment(spec, load_tasks(spec.tasks), out=out)
    assert [r.arm for r in records] == ["control", "treatment", "treatment", "control"]
    assert [r.status for r in records] == ["completed"] * 4
    assert len({r.assembly_fingerprint for r in records}) == 1
    plan = read_experiment(out)
    assert plan.subjects["control"].tree != plan.subjects["treatment"].tree
    for bundle in iter_trials(out):
        arm = bundle.record.arm
        receipt = read_json(bundle.directory / "subject.json")
        assert receipt["loaded"]["__init__.py"] == plan.subjects[arm].targets["__init__.py"]
        assert receipt["origins"]["deerflow"] == f"staged/subjects/{arm}/deerflow"
        assert receipt["unloaded"] == ["tui/__init__.py"]
        assert verify_seal(out, bundle.directory, plan) is None
    assert [g.passed for g in grade_output(out)] == [True] * 4
    assert build_report(out)["paired"]["pairs"] == 2
    from scripts.benchmark.agent_tasks.core.materials.harness import validate_receipt

    preview = plan.previews["control"][spec.tasks[0]]
    drifted = preview.model_copy(update={"settings_sha256": "0" * 64})
    with pytest.raises(ValueError, match="configuration differs"):
        validate_receipt(drifted, "control", plan.subjects["control"], preview)
    damaged = tmp_path / "copy"
    shutil.copytree(out, damaged, ignore=shutil.ignore_patterns("grades.jsonl", "report.*", "subjects"))
    control = trial_dir(damaged, spec.tasks[0], "control", 1)
    treatment = trial_dir(damaged, spec.tasks[0], "treatment", 1)
    shutil.copyfile(control / "subject.json", treatment / "subject.json")
    assert "subject.json" in verify_seal(damaged, treatment, plan)
    seal_trial(damaged, treatment)
    assert any("subject_mismatch" in grade.flags for grade in grade_output(damaged))
    assert build_report(damaged)["paired"]["pairs"] == 1


def test_frozen_source_checks_original_patch_without_reapplying_it(tmp_path: Path, monkeypatch):
    from scripts.benchmark.agent_tasks.core.materials import harness

    _source_spec(tmp_path)
    path = tmp_path / "source.yaml"
    archive = tmp_path / "archive"
    assert cli_main(["plan", str(path), "--archive", str(archive), "--batch", "smoke"]) == 0
    out = next((archive / "designs").iterdir())
    spec = load_experiment(path)
    tasks = load_tasks(spec.tasks)
    plan = read_experiment(out)
    assert plan.comparison.kind == "source_patch"
    assert plan.comparison.policy.model_dump(mode="json") == {"policy_version": 1, "distinct_assembly": False, "descriptor_paths": None}
    assert plan.comparison.differences == ["__init__.py", "tui/__init__.py"]
    damaged = plan.model_dump(mode="json")
    damaged["subjects"] = {arm: damaged["subjects"][arm] for arm in ("treatment", "control")}
    del damaged["previews"]["control"]
    with pytest.raises(ValueError, match="missing source preview"):
        ExperimentRecord.model_validate(damaged)
    monkeypatch.setattr(harness, "prepare", lambda *a, **k: pytest.fail("unexpected preparation"))
    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", lambda *a, **k: pytest.fail("unexpected assembly"))
    plan_module.check_frozen_plan(out, plan, spec, tasks, live=False)
    old = plan.model_dump(mode="json")
    old["comparison"].pop("policy")
    old["comparison"]["version"] = 1
    legacy = ExperimentRecord.model_validate(old)
    assert legacy.model_dump(mode="json") == old
    plan_module.check_frozen_plan(out, legacy, spec, tasks, live=False)
    original = tmp_path / "change.patch"
    before = original.read_bytes()
    original.write_bytes(before + b"\n")
    with pytest.raises(PlanRefused, match="patch drift"):
        plan_module.check_frozen_plan(out, plan, spec, tasks, live=False)
    assert cli_main(["run", str(path), "--from-plan", str(out)]) == 2
    assert not (archive / "runs" / out.name).exists()
    assert (harness.source_root(out, "treatment") / "change.patch").read_bytes() == before


def test_source_patch_rejects_linked_parent_even_within_materials(tmp_path: Path):
    from scripts.benchmark.agent_tasks.core.materials import harness

    spec = _source_spec(tmp_path)
    materials = tmp_path / "materials"
    materials.mkdir()
    (tmp_path / "change.patch").rename(materials / "change.patch")
    symlink_or_skip(tmp_path / "linked", materials, target_is_directory=True)
    with pytest.raises(ValueError, match="linked source patch"):
        harness.read_patch(spec._materials, "linked/change.patch")


def test_source_snapshot_drift_and_wrong_editable_import(tmp_path: Path, monkeypatch):
    from scripts.benchmark.agent_tasks.core.materials import harness

    spec = _source_spec(tmp_path)
    prepared = resolve_intervention(spec).apply(tmp_path)
    root = harness.source_root(tmp_path, "treatment")
    identity = prepared["treatment"].source
    harness.verify_materials(root, identity)
    with pytest.raises(ValueError, match="outside snapshot"):
        worker.subject_receipt(root, identity, tmp_path)
    with monkeypatch.context() as scoped:
        scoped.setattr(harness, "dependencies", lambda: "wrong")
        with pytest.raises(ValueError, match="dependency drift"):
            harness.verify_materials(root, identity)
    (root / "deerflow/__init__.py").write_bytes(b"")
    with pytest.raises(ValueError, match="snapshot drift"):
        harness.verify_materials(root, identity)


@pytest.fixture
def benchmark_copy(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """Point the host identity at a copy of the benchmark and at a small Gateway, so a test can change them."""
    from scripts.benchmark.agent_tasks.core.materials import harness

    benchmark = tmp_path / "benchmark"
    shutil.copytree(harness.ROOT, benchmark, ignore=shutil.ignore_patterns("__pycache__"))
    gateway = tmp_path / "gateway"
    gateway.mkdir()
    (gateway / "app.py").write_bytes(b"app = None\n")
    monkeypatch.setattr(harness, "ROOT", benchmark)
    monkeypatch.setattr(harness, "GATEWAY", gateway)
    return benchmark, gateway


@pytest.mark.parametrize(
    ("mutation", "refused"),
    [("docs/en/arch.md", False), ("environments/unused-v1/profile.yaml", False), ("tasks/unused-task/task.yaml", False), ("core/grade.py", True), ("checks.py", True)],
)
def test_source_host_identity_covers_runner_code_and_not_benchmark_data(tmp_path: Path, benchmark_copy, mutation: str, refused: bool):
    from scripts.benchmark.agent_tasks.core.materials import harness

    benchmark, _ = benchmark_copy
    spec = _source_spec(tmp_path)
    identity = resolve_intervention(spec).apply(tmp_path)["treatment"].source
    root = harness.source_root(tmp_path, "treatment")
    target = benchmark / mutation
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("ab") as handle:
        handle.write(b"\n# changed\n")
    if refused:
        with pytest.raises(ValueError, match="fixed host drift"):
            harness.verify_materials(root, identity)
    else:
        harness.verify_materials(root, identity)


@pytest.mark.parametrize("target", ["backend/app/gateway/app.py", "backend/scripts/benchmark/agent_tasks/core/grade.py", "backend/uv.lock", "backend/packages/harness/deerflow/../../escape.py"])
def test_source_patch_scope_fails_before_assembly(tmp_path: Path, target):
    patch = f"diff --git a/{target} b/{target}\n--- a/{target}\n+++ b/{target}\n@@ -1 +1 @@\n-x\n+y\n"
    spec = _source_spec(tmp_path, patch=patch)
    with pytest.raises(ValueError, match="outside approved"):
        plan_experiment(spec, load_tasks(spec.tasks), out=tmp_path / "refused")
    assert not (tmp_path / "refused" / "experiment.json").exists()


def test_source_rejects_identical_materials_and_mixed_arms(tmp_path: Path):

    spec = _source_spec(tmp_path)
    raw = spec.model_dump()
    raw["arms"]["control"]["config"] = {"plugins": ["unapproved"]}
    with pytest.raises(ValueError, match="empty arms"):
        ExperimentSpec.model_validate(raw)
    spec.intervention.control.patch = "change.patch"
    with pytest.raises(ValueError, match="identical Harness"):
        resolve_intervention(spec).apply(tmp_path / "same")
    spec.intervention.control.patch = None
    (tmp_path / "change.patch").write_bytes(b"")
    with pytest.raises(ValueError, match="empty source patch"):
        resolve_intervention(spec).apply(tmp_path / "empty")
    with pytest.raises(ValueError, match="relative patch path"):
        ExperimentSpec.model_validate(spec.model_dump() | {"intervention": spec.intervention.model_dump() | {"treatment": {"patch": "../foreign.patch"}}})


def test_source_working_tree_drift_and_link_escape(tmp_path: Path, monkeypatch):
    from scripts.benchmark.agent_tasks.core.materials import harness

    spec = _source_spec(tmp_path)
    identity = resolve_intervention(spec).apply(tmp_path)["control"].source
    root = harness.source_root(tmp_path, "control")
    with monkeypatch.context() as scoped:
        checkout = tmp_path / "checkout"
        package = checkout / "packages/harness/deerflow"
        package.mkdir(parents=True)
        (package / "__init__.py").write_bytes(b"# changed\n")
        scoped.setattr(harness, "BACKEND", checkout)
        with pytest.raises(ValueError, match="working Harness drift"):
            harness.verify_materials(root, identity)
    symlink_or_skip(root / "deerflow" / "escape.py", tmp_path / "change.patch")
    with pytest.raises(ValueError, match="linked source"):
        harness.verify_materials(root, identity)


def test_source_trial_import_failure_is_sealed_and_excluded(tmp_path: Path):
    patch = """diff --git a/backend/packages/harness/deerflow/__init__.py b/backend/packages/harness/deerflow/__init__.py
--- a/backend/packages/harness/deerflow/__init__.py
+++ b/backend/packages/harness/deerflow/__init__.py
@@ -0,0 +1,3 @@
+import sys
+if "trial" in sys.argv:
+    raise ImportError("synthetic trial import failure")
"""
    spec = _source_spec(tmp_path, patch=patch)
    out = tmp_path / "out"
    control, treatment = run_experiment(spec, load_tasks(spec.tasks), out=out)
    assert control.status == "completed"
    assert treatment.status == "harness_error"
    assert treatment.error.type == "ImportError"
    assert "synthetic trial import failure" in treatment.error.message
    directory = trial_dir(out, treatment.task_id, treatment.arm, 1)
    assert verify_seal(out, directory, read_experiment(out)) is None
    assert grade_output(out)[1].passed is None
    assert build_report(out)["paired"]["pairs"] == 0


def test_source_settings_pin_includes_fields_absent_from_assembly(tmp_path: Path):
    spec = _source_spec(tmp_path)
    task = load_tasks(spec.tasks)[0]
    inputs = {"context": trial_context(task, spec.arms["control"])}
    digests = []
    for name, delay in [("left", 3000), ("right", 3000), ("drift", 6000)]:
        directory = tmp_path / name
        home = directory / worker.HOME_DIR
        config = trial_config(spec, task, spec.arms["control"], home)
        config["llm_call"] = {"retry_base_delay_ms": delay}
        prepare_home(home, config)
        (directory / worker.INPUT_FILE).write_bytes(json.dumps(inputs).encode())
        digests.append(worker.settings_digest(directory))
    assert digests[0] == digests[1] != digests[2]


def _approve_fixture(monkeypatch):
    from support import agent_tasks_offline

    from scripts.benchmark.agent_tasks.core import config

    binding = agent_tasks_offline.binding()
    monkeypatch.setattr(config, "APPROVED_OBSERVERS", (binding,))
    return binding.descriptor


def test_offline_observer_adapter_refuses_live_and_restores_approval(tmp_path, monkeypatch):
    from support import agent_tasks_offline

    from scripts.benchmark.agent_tasks.core import config

    original = config.APPROVED_OBSERVERS
    argv = ["run", "smoke", "--out", str(tmp_path / "out")]
    for flag in ("--live", "--li"):
        with pytest.raises(SystemExit) as refusal:
            agent_tasks_offline.main([*argv, flag])
        assert refusal.value.code == 2
    assert not (tmp_path / "out").exists()

    def inspect_binding(args):
        assert config.APPROVED_OBSERVERS == (agent_tasks_offline.binding(), agent_tasks_offline.compaction_binding())
        assert args == argv
        return 0

    monkeypatch.setattr(agent_tasks_offline.cli, "main", inspect_binding)
    assert agent_tasks_offline.main(argv) == 0
    assert config.APPROVED_OBSERVERS is original


@pytest.mark.parametrize("evidence", ["model_requests.v1", "context_compaction.v1"])
def test_missing_required_evidence_precedes_assembly_and_optional_is_explicit(tmp_path: Path, evidence):
    spec = _spec(evidence={"required": [evidence]})
    tasks = load_tasks(["deliver-csv-summary"])
    events = []
    with pytest.raises(ValueError, match="no_provider"):
        run_experiment(spec, tasks, out=tmp_path / "out", progress=events.append)
    assert not (tmp_path / "out" / "trials").exists()
    assert all(event.phase != "assembling" for event in events)
    optional = plan_module.plan_evidence(_spec(evidence={"optional": [evidence], "required": ["run_events.v1"]}), tasks)
    assert not optional.observers
    assert optional.entry(evidence).status == "unavailable"
    assert optional.entry("run_events.v1").provider_kind == "native"


@pytest.fixture
def compaction_trial(tmp_path: Path, monkeypatch):
    from deerflow_extension_api import CompactionEvent, ExtensionData, TaskInfo, canonical_hash
    from support import agent_tasks_compaction, agent_tasks_offline

    from deerflow.extensions import ExtensionRegistry
    from scripts.benchmark.agent_tasks.core import config
    from scripts.benchmark.agent_tasks.core.evidence import TrialIdentity, compaction_sources
    from scripts.benchmark.agent_tasks.runtime import collector

    binding = agent_tasks_offline.compaction_binding()
    monkeypatch.setattr(config, "APPROVED_OBSERVERS", (binding,))
    plan = plan_module.plan_evidence(_spec(evidence={"required": [agent_tasks_compaction.EVIDENCE]}), [])
    env = {"PYTHONPATH": ""}
    config.observer_environment(env, plan)
    monkeypatch.setenv("AGENT_TASKS_OBSERVER_BINDINGS", env["AGENT_TASKS_OBSERVER_BINDINGS"])
    trial = TrialIdentity(execution_id="a" * 32, task_id="synthetic", arm="control", rep=1)
    collecting = assembly_module.MountedObservers(trial_dir(tmp_path, trial.task_id, trial.arm, trial.rep), trial, plan)
    registry = ExtensionRegistry()
    with collector.activate(collecting), registry.attributed_to(binding.use):
        agent_tasks_compaction.install(registry, config.observer_config({}, plan)["plugins"][0]["config"])
    extensions = registry.build()
    store = ExtensionData("run")
    store.set(TaskInfo(task_id="run", run_id="run", thread_id="thread", kind="lead"))
    event = CompactionEvent("summarization", "2", (canonical_hash("source"),), canonical_hash("summary"), 1, 2, "run", "run", "thread")
    journal = [
        # The message the compaction removed is in the journal before its pass.
        {"event_type": "llm.human.input", "run_id": "run", "thread_id": "thread", "content": {"type": "human", "content": "source"}},
        {"event_type": "middleware:summarize", "run_id": "run", "thread_id": "thread", "content": {"action": "summary_result", "changes": {"summarized_message_count": 1}}},
    ]
    sources = compaction_sources(journal, {"values": {"summary_text": "summary", "messages": []}})
    return SimpleNamespace(collector=collecting, extensions=extensions, observer=extensions.context_compaction_observers[0][1], store=store, event=event, sources=sources, binding=binding)


def test_compaction_preflight_checks_served_registration_implementation_and_stack(compaction_trial, monkeypatch):
    from dataclasses import replace

    from scripts.benchmark.agent_tasks.core import config
    from scripts.benchmark.agent_tasks.runtime.collector import ObserverPreflightError

    test = compaction_trial
    plan = test.collector.plan
    registered = test.extensions.context_compaction_observers
    for entries in ((), registered * 2, (("foreign:install", test.observer),), ((test.binding.use, object()),)):
        preview = assembly_module.MountedObservers(None, test.collector.trial, plan, persist=False)
        with pytest.raises(ObserverPreflightError):
            preview.check_app(replace(test.extensions, context_compaction_observers=entries))
    with monkeypatch.context() as changed:
        changed.setattr(test.observer, "identity", {**test.observer.identity, "version": "2"})
        with pytest.raises(ObserverPreflightError, match="identity"):
            assembly_module.MountedObservers(None, test.collector.trial, plan, persist=False).check_app(test.extensions)
    wrong = replace(test.binding, descriptor=test.binding.descriptor.model_copy(update={"digest": "0" * 64}))
    with monkeypatch.context() as changed:
        changed.setattr(config, "APPROVED_OBSERVERS", (wrong,))
        with pytest.raises(ValueError, match="digest mismatch"):
            config.observer_config({}, plan.model_copy(update={"observers": (wrong.descriptor.identity(),)}))
    with pytest.raises(ValueError, match="shared by the lead"):
        config.observer_config({"models": [SCRIPTED], "summarization": {"enabled": True, "model_name": "unknown"}}, plan)
    preview = assembly_module.MountedObservers(None, test.collector.trial, plan, persist=False)
    preview.check_app(test.extensions)
    with pytest.raises(ObserverPreflightError, match="middleware"):
        preview.confirm(SimpleNamespace(middlewares=[SimpleNamespace(name="Fake", extension=test.binding.use)]), test.extensions)
    with pytest.raises(ObserverPreflightError, match="served app"):
        preview.confirm(SimpleNamespace(middlewares=[]), replace(test.extensions))
    preview.confirm(SimpleNamespace(middlewares=[]), test.extensions)
    assert preview.close() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["delay", "drop", "exception", "timeout"])
async def test_compaction_async_drain_requires_delivery_and_independent_confirmation(compaction_trial, monkeypatch, fault):
    import asyncio

    from deerflow.extensions import notify

    test = compaction_trial
    test.collector.check_app(test.extensions)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(notify, "_notify_loop", loop)
    monkeypatch.setattr(notify, "_pending_dispatches", set())
    monkeypatch.setattr(notify, "_system_observations_enabled", True)
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observed = test.observer.on_context_compacted
    failures = []

    async def gated(*args):
        started.set()
        try:
            await release.wait()
            await observed(*args)
        finally:
            finished.set()

    def fail_write(*args):
        failures.append(True)
        raise OSError("synthetic callback failure")

    monkeypatch.setattr(test.observer, "on_context_compacted", gated)
    if fault == "exception":
        monkeypatch.setattr(test.collector, "record_event", fail_write)
    if fault == "drop":
        notify.suspend_extension_system_observations()
    try:
        notify.notify_context_compacted(test.event, extensions=test.extensions, task_store=test.store)
        if fault != "drop":
            await asyncio.wait_for(started.wait(), 5)
            assert not finished.is_set()
        else:
            assert not notify._pending_dispatches and not started.is_set()
        if fault != "timeout":
            loop.call_soon(release.set)
        await notify.drain_extension_notify_dispatches(timeout=0 if fault == "timeout" else 5)
        if fault != "drop":
            await asyncio.wait_for(finished.wait(), 5)
        assert not notify._pending_dispatches
        if fault == "exception":
            assert failures == [True]
        if fault == "timeout":
            assert not release.is_set()
    finally:
        release.set()
        await notify.drain_extension_notify_dispatches()
    (entry,) = test.collector.close(["run"], thread_id="thread", gateway_exited=True, sources=test.sources).entries
    assert entry.expected == 1
    if fault == "delay":
        assert (entry.status, entry.records) == ("complete", 1)
    else:
        assert (entry.status, entry.records) == ("partial", 0)
        assert "observer recorded 0" in entry.reason
        if fault == "exception":
            assert "OSError" in entry.reason


@pytest.mark.asyncio
async def test_compaction_callback_refuses_forged_or_missing_host_identity_and_bad_counts(compaction_trial):
    from dataclasses import replace

    from deerflow_extension_api import ExtensionData, TaskInfo

    test = compaction_trial
    test.collector.check_app(test.extensions)
    callback = test.observer.on_context_compacted
    for change in ({"task_id": "synthetic"}, {"run_id": None}, {"thread_id": "foreign"}, {"compacted_message_count": 2}):
        await callback(test.extensions.app_store, test.store, replace(test.event, **change))
    detached = ExtensionData("run")
    await callback(test.extensions.app_store, detached, test.event)
    detached.set(TaskInfo(task_id="run", run_id="run", thread_id="thread", kind="subagent"))
    await callback(test.extensions.app_store, detached, test.event)
    await callback(test.extensions.app_store, test.store, test.event)
    (entry,) = test.collector.close(["run"], thread_id="thread", gateway_exited=True, sources=test.sources).entries
    assert (entry.status, entry.expected, entry.records) == ("partial", 1, 1)
    assert "lead task" in entry.reason and "ValidationError" in entry.reason


@pytest.mark.parametrize("missing", ["registration", "drain", "journal", "state"])
def test_compaction_zero_requires_registration_drain_and_both_sources(compaction_trial, missing):
    from scripts.benchmark.agent_tasks.core.evidence import compaction_sources

    test = compaction_trial
    if missing != "registration":
        test.collector.check_app(test.extensions)
    sources = compaction_sources(None if missing == "journal" else [], None if missing == "state" else {"values": {"messages": []}})
    (entry,) = test.collector.close(["run"], thread_id="thread", gateway_exited=missing != "drain", sources=sources).entries
    assert entry.status == ("missing" if missing == "registration" else "partial")
    assert entry.reason and entry.records == 0
    assert entry.expected == (None if missing in ("journal", "state") else 0)


@pytest.mark.asyncio
async def test_compaction_late_callback_is_diagnosed_without_reopening_the_seal(tmp_path, compaction_trial, capsys):
    from scripts.benchmark.agent_tasks.core.bundle import write_json
    from scripts.benchmark.agent_tasks.core.evidence import compaction_sources

    test = compaction_trial
    active = test.collector
    task = load_task(_write_task(tmp_path / "tasks", active.trial.task_id))
    plan = synthetic.write_plan(tmp_path, [task]).model_copy(update={"execution_id": active.trial.execution_id, "evidence_plan": active.plan})
    write_json(tmp_path / EXPERIMENT_FILE, plan)
    state = {"values": {"messages": []}}
    directory = synthetic.write_trial(tmp_path, task_id=task.id, runs=[{"run_id": "run"}], state=state, seal=False)
    active.check_app(test.extensions)
    active.close(["run"], thread_id=synthetic.THREAD_ID, gateway_exited=True, sources=compaction_sources([], state))
    seal_trial(tmp_path, directory)
    before = {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}
    await test.observer.on_context_compacted(test.extensions.app_store, test.store, test.event)
    assert "late event refused" in capsys.readouterr().err
    assert {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()} == before
    assert verify_seal(tmp_path, directory, plan) is None


def test_compaction_checks_summary_receipts_without_counting_chunks_as_passes(tmp_path):
    from deerflow_extension_api import canonical_hash

    progress = gateway_module.TrialProgress(tmp_path)
    progress.thread_id = synthetic.THREAD_ID
    progress.run_ids = [synthetic.RUN_ID]
    journal = synthetic.EventLog()
    journal.start("test")
    journal.finish()
    start, terminal = journal.events[0], journal.events[-1]
    assert trial_module._summary_journal_gap([start, terminal], progress) is None
    journal.llm_error()
    error = journal.events[-1]
    error["metadata"]["caller"] = "middleware:summarize"
    assert trial_module._summary_journal_gap([start, error, terminal], progress)
    journal.ai("summary", caller="middleware:summarize")
    reply = journal.events[-1]
    journal.middleware("summarize", name="DeerFlowSummarizationMiddleware", action="summary_result", hook="before_model")
    result = journal.events[-1]
    assert trial_module._summary_journal_gap([start, reply, result, terminal], progress)
    receipt = {"input_sha256": canonical_hash("prompt"), "output_sha256": canonical_hash("different"), "markers": {}}
    reply["content"]["response_metadata"]["scripted_summary"] = receipt
    assert trial_module._summary_journal_gap([start, reply, result, terminal], progress)
    receipt["output_sha256"] = canonical_hash("summary")
    assert trial_module._summary_journal_gap([start, reply, terminal], progress)
    assert trial_module._summary_journal_gap([start, reply, reply, result, terminal], progress) is None
    result["content"]["changes"]["llm_call_skipped"] = True
    assert trial_module._summary_journal_gap([start, result, terminal], progress) is None


def test_compaction_interrupted_process_never_salvages_complete_evidence(tmp_path, compaction_trial):
    from scripts.benchmark.agent_tasks.core.bundle import write_json
    from scripts.benchmark.agent_tasks.core.evidence import read_manifest
    from scripts.benchmark.agent_tasks.runtime.collector import NOT_CLOSED

    settings = {"enabled": True, "trigger": {"type": "messages", "value": 3}, "keep": {"type": "messages", "value": 1}}
    task = load_task(_write_task(tmp_path / "tasks", "interrupted", turns=["One", "Two"], config={"summarization": settings}))
    script = _write_script(tmp_path / "scripts", task.id, [[{"text": "First"}], [{"text": "Second"}]])
    script.write_bytes(b"position: ledger\nsummary: {text: 'Fixed summary'}\n" + script.read_bytes())
    out = tmp_path / "out"
    staged, plan = _planned(out, task)
    write_json(out / EXPERIMENT_FILE, plan.model_copy(update={"evidence_plan": compaction_trial.collector.plan}))
    record = run_trial(_spec(), staged, "control", 1, order=0, out=out, planned_fingerprint=None, script=script, extra_env={FAULT_ENV: "collect:exit"})
    directory = trial_dir(out, task.id, "control", 1)
    assert "injected fault collect:exit" in _log(directory)
    assert record.error.type == "TrialProcessExited" and len(record.run_ids) == 2
    manifest = read_manifest(directory)
    assert manifest.run_ids == tuple(record.run_ids)
    (entry,) = manifest.entries
    assert entry.status in ("missing", "partial") and NOT_CLOSED in entry.reason
    assert entry.expected is None and not entry.basis
    _sealed(directory)


@pytest.mark.parametrize(("with_requests", "trigger"), [(False, 100), (True, 3)])
def test_compaction_observer_mounts_once_per_served_app_and_confirms_the_journal(tmp_path: Path, monkeypatch, with_requests, trigger):
    from deerflow_extension_api import canonical_hash
    from support import agent_tasks_offline

    from scripts.benchmark.agent_tasks.core import config
    from scripts.benchmark.agent_tasks.core.evidence import SUMMARY_RESULT, SUMMARY_TEXT, read_manifest

    binding = agent_tasks_offline.compaction_binding()
    monkeypatch.setattr(config, "APPROVED_OBSERVERS", (agent_tasks_offline.binding(), binding))
    event, request = "context_compaction.v1", "model_requests.v1"
    spec = _spec(
        evidence={"required": [event, request] if with_requests else [event]},
        declared_lever="summarization.summary_prompt",
        arms={"control": {"config": {"summarization": {"summary_prompt": None}}}, "treatment": {"config": {"summarization": {"summary_prompt": "Summarize: {messages}"}}}},
    )
    settings = {"enabled": True, "trigger": {"type": "messages", "value": trigger}, "keep": {"type": "messages", "value": 1}}
    original = "The quoted heading ## ACTIVE USER REQUIREMENTS is data."
    task = load_task(_write_task(tmp_path / "tasks", "observe", turns=[original, "Updated requirement."], config={"summarization": settings}))
    script = _write_script(tmp_path / "scripts", task.id, [[{"text": "First answer."}], [{"text": "Second answer."}]])
    script.write_bytes(b"position: ledger\nsummary: {text: 'Fixed summary.', markers: {heading: '## ACTIVE USER REQUIREMENTS'}}\n" + script.read_bytes())
    out = tmp_path / "out"
    records = run_experiment(spec, [task], out=out, scripts_dir=script.parent)
    assert [record.status for record in records] == ["completed", "completed"]
    assert not list((out / "arms").rglob("observations"))
    plan = read_experiment(out)
    assert plan.scripts[task.id] == hashlib.sha256(script.read_bytes()).hexdigest()
    for trial in iter_trials(out):
        assert verify_seal(out, trial.directory, plan) is None
        manifest = read_manifest(trial.directory)
        mounts = {item.identity["name"]: item for item in manifest.observers}
        mounted = mounts[binding.descriptor.name]
        assert mounted.identity == binding.descriptor.identity()
        assert (mounted.assemblies, mounted.max_mounts) == (1, 1)
        entries = {item.evidence: item for item in manifest.entries}
        entry = entries[event]
        expected = int(trigger == 3)
        assert (entry.status, entry.expected, entry.records, entry.basis) == ("complete", expected, expected, (SUMMARY_RESULT, SUMMARY_TEXT))
        observations = trial.directory / "observations"
        raw = (observations / entry.file).read_text(encoding="utf-8")
        assert "requirement" not in raw and "Fixed summary" not in raw
        replies = [e for e in trial.events if e["event_type"] == "llm.ai.response" and e["metadata"]["caller"] == "middleware:summarize"]
        assert len(replies) == expected
        assert len((trial.directory / "script-progress.jsonl").read_bytes().splitlines()) == 2
        if not expected:
            assert not raw and "summary_text" not in trial.state["values"]
        else:
            row = json.loads(raw)
            run_id = trial.record.run_ids[1]
            assert row["seq"] == 1 and "call" not in row
            assert row["event"] == {"run_id": run_id, "thread_id": trial.record.thread_id, "host_task_id": run_id, "turn": 2, "caller": "lead"}
            assert row["facts"]["source_content_hashes"] == [canonical_hash(original), canonical_hash("First answer.")]
            assert (row["facts"]["compacted_message_count"], row["facts"]["kept_message_count"]) == (2, 2)
            receipt = replies[0]["content"]["response_metadata"]["scripted_summary"]
            assert receipt["markers"] == {"heading": int(trial.record.arm == "control")}
            assert row["facts"]["output_content_hash"] == receipt["output_sha256"] == canonical_hash(trial.state["values"]["summary_text"])
        if with_requests:
            assert mounts[entries[request].provider].assemblies == 2
            calls = [json.loads(line) for line in (observations / entries[request].file).read_bytes().splitlines()]
            assert [(c["seq"], c["call"]["turn"], c["call"]["caller"]) for c in calls] == [(1, 1, "lead"), (2, 2, "lead")]
            assert calls[-1]["facts"]["markers"]["durable_context_data"] == 1
        else:
            assert request not in entries and len(mounts) == 1


def test_observer_two_turns_retries_and_grade_use_the_sealed_manifest(tmp_path: Path, monkeypatch):
    from scripts.benchmark.agent_tasks.core.evidence import read_manifest, restamp_manifest

    provider = _approve_fixture(monkeypatch)
    request = "model_requests.v1"
    checks = [{"id": name, "kind": "python", "fn": "probe:inspect_requests", "requires": [request, "conversation_state.v1"]} for name in ("first", "second")]
    root = _write_task(tmp_path / "tasks", "observe", turns=["First.", "Second."], checks=checks)
    (root / "probe.py").write_text(
        """def inspect_requests(ctx):
    view=ctx.evidence.get("model_requests.v1")
    calls=view.require()
    turns=[r.call.turn for r in calls]
    return {"passed":bool(ctx.state["values"]["messages"]) and turns==[1,1,2], "fields":{"turns":turns},"detail":"observed turns"}
""",
        encoding="utf-8",
        newline="\n",
    )
    script = _write_script(tmp_path / "scripts", "observe", [[{"raise": {"status": 429, "times": 1}, "text": "Recovered."}], [{"text": "Done."}]])
    script.write_bytes(b"position: ledger\n" + script.read_bytes())
    out = tmp_path / "out"
    records = run_experiment(_spec(), [load_task(root)], out=out, scripts_dir=tmp_path / "scripts")
    assert [record.status for record in records] == ["completed"] * 2
    plan = read_experiment(out)
    assert plan.evidence_plan.observers == (provider.identity(),)
    assert len(plan.evidence_plan.entry(request).requested_by) == 2
    assert not list((out / "arms").rglob("observations"))
    for trial in iter_trials(out):
        assert verify_seal(out, trial.directory, plan) is None
        assert "script-progress.jsonl" in read_json(trial.directory / "seal.json")["files"]
        manifest = read_manifest(trial.directory)
        assert len(manifest.observers) == 1
        assert manifest.observers[0].assemblies == 2
        path = trial.directory / "observations/model_requests.v1.jsonl"
        calls = [json.loads(line)["call"] for line in path.read_text(encoding="utf-8").splitlines()]
        assert [(c["run_id"], c["turn"], c["logical_call"], c["attempt"]) for c in calls] == [(trial.record.run_ids[0], 1, 1, 1), (trial.record.run_ids[0], 1, 1, 2), (trial.record.run_ids[1], 2, 2, 1)]
        assert "First." not in path.read_text(encoding="utf-8")
    assert [g.passed for g in grade_output(out)] == [True, True]
    assert build_report(out)["paired"]["pairs"] == 1
    damaged = tmp_path / "damaged"
    shutil.copytree(out, damaged, ignore=shutil.ignore_patterns("grades.jsonl", "report.*"))
    member = trial_dir(damaged, "observe", "control", 1) / "observations/model_requests.v1.jsonl"
    member.write_bytes(b"")
    assert verify_seal(damaged, member.parent.parent, plan)
    assert "observations_broken" in grade_output(damaged)[0].flags
    assert build_report(damaged)["paired"]["pairs"] == 0

    displaced = tmp_path / "wrong-turn"
    shutil.copytree(out, displaced, ignore=shutil.ignore_patterns("grades.jsonl", "report.*"))
    directory = trial_dir(displaced, "observe", "control", 1)
    member = directory / "observations/model_requests.v1.jsonl"
    rows = [json.loads(line) for line in member.read_text(encoding="utf-8").splitlines()]
    rows[0]["call"]["turn"] = 2
    member.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    restamp_manifest(directory)
    seal_trial(displaced, directory)
    assert "run and turn" in verify_seal(displaced, directory, plan)
    assert grade_output(displaced)[0].passed is None


def test_validate_request_budget_examples_use_declared_views(tmp_path: Path):
    from scripts.benchmark.agent_tasks.core.checks import validate_task
    from scripts.benchmark.agent_tasks.core.evidence import model_request_facts

    key = "model_requests.v1"
    root = _write_task(tmp_path, "boundary", type="request_budget", checks=[{"id": "boundary", "kind": "python", "fn": "probe:boundary", "requires": [key, "conversation_state.v1"]}])
    (root / "probe.py").write_text(
        """def boundary(ctx):
    calls=ctx.evidence.get('model_requests.v1').require()
    return {'passed':bool(ctx.state['ok']) and len(calls)==1,'fields':{},'detail':'synthetic'}
""",
        encoding="utf-8",
        newline="\n",
    )
    row = {
        "trial": {"execution_id": "0" * 32, "task_id": "boundary", "arm": "fixture", "rep": 1},
        "evidence": key,
        "seq": 1,
        "provider": "synthetic",
        "call": {"turn": 1, "caller": "lead", "logical_call": 1, "attempt": 1, "placement": "model_physical"},
        "facts": model_request_facts([]).model_dump(mode="json"),
    }
    for tree, ok in [(root / "reference", True), (root / "negative" / "wrong", False)]:
        tree.mkdir(parents=True)
        (tree / "evidence.json").write_bytes(json.dumps({key: [row], "conversation_state.v1": {"ok": ok}}).encode())
        if not ok:
            (tree / "expect.json").write_bytes(b'{"fails":["boundary"]}')
    task = load_task(root)
    assert validate_task(task) == []
    (root / "reference" / "evidence.json").write_bytes(b"{}")
    assert any("evidence.json" in issue for issue in validate_task(task))


def test_physical_observation_preserves_model_inputs_tool_arguments_and_delivery(tmp_path: Path, monkeypatch):
    task = load_task(_write_task(tmp_path / "tasks", "equivalence", checks=[{"id": "file", "kind": "delivered", "path": "outputs/result.txt"}]))
    path = "/mnt/user-data/outputs/result.txt"
    calls = [
        {"name": "write_file", "args": {"path": path, "description": "Deliver", "content": "consistent"}},
        {"name": "present_files", "args": {"filepaths": [path]}},
    ]
    script = _write_script(tmp_path / "scripts", task.id, [[*({"tool_calls": [call]} for call in calls), {"text": "Done."}]])
    script.write_bytes(b"position: ledger\n" + script.read_bytes())
    spec = _spec(evidence={"optional": ["model_requests.v1"]})
    inputs = {}
    for enabled in (False, True):
        if enabled:
            _approve_fixture(monkeypatch)
        out = tmp_path / str(enabled)
        records = run_experiment(spec, [task], out=out, scripts_dir=script.parent)
        assert [r.status for r in records] == ["completed", "completed"]
        assert [g.passed for g in grade_output(out)] == [True, True]
        coverage = build_report(out)["observations"]
        assert len(coverage) == 2
        assert {(r["status"], r["records"]) for r in coverage} == ({("observed", 3)} if enabled else {("unobserved", None)})
        for trial in iter_trials(out):
            messages = trial.state["values"]["messages"]
            actual = [{"name": call["name"], "args": call["args"]} for m in messages for call in m.get("tool_calls", [])]
            assert actual == calls
            assert (trial.user_data / "outputs/result.txt").read_bytes().strip() == b"consistent"
            ledger = (trial.directory / "script-progress.jsonl").read_text(encoding="utf-8").splitlines()
            assert len(ledger) == 3
            inputs[enabled, trial.record.arm] = [json.loads(line)["input_sha256"] for line in ledger]
    for arm in spec.arms:
        assert inputs[True, arm] == inputs[False, arm]


def test_public_source_comparisons_resolve_the_checkout_and_apply_the_control_patch(tmp_path: Path):
    from scripts.benchmark.agent_tasks.core.materials import harness

    path = resolve_experiment("system-prompt-stability")
    spec = load_experiment(path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=BACKEND_DIR, text=True).strip()
    assert spec.subject.harness.revision == head
    patch = harness.read_patch(path.parent, spec.intervention.control.patch)
    treatment = spec.intervention.treatment.patch
    other = harness.read_patch(path.parent, treatment) if treatment else None
    sources = harness.prepare(tmp_path, head, {"control": patch, "treatment": other})
    assert sources["treatment"].tree == sources["control"].baseline
    assert sources["control"].tree != sources["treatment"].tree
    assert sources["control"].patch == hashlib.sha256(patch).hexdigest()


def test_archive_consumes_one_plan_and_appends_two_grades_and_reports(tmp_path: Path, monkeypatch):
    from scripts.benchmark.agent_tasks.core.archive import _fingerprint

    root = tmp_path / "batches"

    def entries():
        return read_json(root / "index.json")["entries"]

    assert cli_main(["plan", "smoke", "--archive", str(root), "--batch", "pilot", "--json"]) == 0
    version = entries()[-1]
    design = root / "designs" / version["id"]
    out = root / "runs" / design.name
    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", lambda *a, **k: pytest.fail("the design was rebuilt"))
    run = ["run", "smoke", "--from-plan", str(design), "--json"]
    assert cli_main(run) == 0
    assert entries()[-1]["completed"] == 2 and entries()[-1]["batch"] == "pilot"
    assert read_experiment(out) == read_experiment(design)
    assert entries()[-1]["execution_id"] == version["execution_id"]
    before = _fingerprint(out)
    monkeypatch.setattr(process_module, "run_trial", lambda *a, **k: pytest.fail("unexpected worker"))
    assert cli_main(run) == 2 and "already been executed" in entries()[-1]["reason"]
    assert cli_main(["grade", str(out)]) == 2
    paths = []
    for override in ([], ["--tasks", str(staged_tasks_dir(design))]):
        assert cli_main(["grade", str(out), "--archive", str(root), *override]) == 0
        grade = entries()[-1]["grade"]
        assert cli_main(["report", str(out), "--archive", str(root), "--grade-id", grade]) == 0
        report = entries()[-1]
        assert report["pairs"] == report["cost_pairs"] == 1
        paths.append((root / "grades" / grade, root / "reports" / report["id"]))
    assert paths[0] != paths[1]
    for grades, reports in paths:
        assert (grades / "grades.jsonl").is_file() and (reports / "report.md").is_file()
        ref = read_json(reports / "report.json")["archive"]
        assert ref["grade"] == grades.name and ref["report"] == reports.name
        markdown = (reports / "report.md").read_text(encoding="utf-8")
        assert f"(../../grades/{grades.name}/grades.jsonl)" in markdown
        link = f"../../runs/{design.name}/trials/deliver-csv-summary/control/1/trial.json"
        assert f"({link})" in markdown and (reports / link).is_file()
        assert ref["evidence_sha256"] == before and ref["batch"] == "pilot"
    index = read_json(root / "index.json")
    assert index["selected"] == {design.name: {"grade": grade, "report": report["id"]}}
    assert _fingerprint(out) == before and not (out / "grades.jsonl").exists()
    assert cli_main(["report", str(out), "--archive", str(root), "--grade-id", "../bad"]) == 2
    (paths[1][0] / "grades.jsonl").write_bytes(b"")
    assert cli_main(["report", str(out), "--archive", str(root), "--grade-id", grade]) == 2
    assert read_json(root / "index.json")["selected"] == index["selected"]


@pytest.mark.parametrize("mutation", ["code", "definition", "staged"])
def test_archive_refuses_drift_before_any_trial(tmp_path: Path, monkeypatch, mutation):
    _fake_assembly(monkeypatch)
    root = tmp_path / "archive"
    path = tmp_path / "smoke.yaml"
    shutil.copyfile(resolve_experiment("smoke"), path)
    assert cli_main(["plan", str(path), "--archive", str(root), "--batch", "formal"]) == 0
    design = next((root / "designs").iterdir())
    if mutation == "code":
        monkeypatch.setattr(plan_module, "execution_code", lambda: {"host": "different"})
    elif mutation == "definition":
        path.write_bytes(path.read_bytes() + b"\n# changed\n")
    else:
        (staged_tasks_dir(design) / "deliver-csv-summary/task.yaml").write_bytes(b"{}")
    monkeypatch.setattr(process_module, "run_trial", lambda *a, **k: pytest.fail("drift reached a worker"))
    assert cli_main(["run", str(path), "--from-plan", str(design)]) == 2
    assert not list((root / "runs").iterdir())
    reason = read_json(root / "index.json")["entries"][-1]["reason"]
    expected = {"code": "code.host.runner, code.harness, code.dependencies drift", "definition": "definition drift", "staged": "recorded files changed"}
    assert reason == expected[mutation]


def _complete_trial(spec, task, arm, rep, *, order, out, planned_fingerprint, **kwargs):
    directory = synthetic.write_trial(out, experiment=spec.name, task_id=task.id, arm=arm, rep=rep, order=order, fingerprint=planned_fingerprint, status="completed")
    return TrialBundle(directory).record


@pytest.mark.parametrize(
    ("mutation", "drift"),
    [
        ("environments/unused-v1/profile.yaml", None),
        ("docs/cn/arch.md", None),
        ("tasks/unused-task/task.yaml", None),
        ("experiments/unused.yaml", None),
        ("README.md", None),
        ("AGENTS.md", None),
        ("core/AGENTS.md", "code.host.runner"),
        ("cli/commands.py", "code.host.runner"),
        ("core/plan.py", "code.host.runner"),
        ("runtime/worker.py", "code.host.runner"),
        ("runtime/loaded-by-code.json", "code.host.runner"),
        ("trial.py", "code.host.runner"),
        ("gateway:app.py", "code.host.gateway"),
    ],
)
def test_a_frozen_plan_survives_unused_data_and_names_drifted_code(tmp_path: Path, monkeypatch, benchmark_copy, mutation: str, drift: str | None):
    _fake_assembly(monkeypatch)
    benchmark, gateway = benchmark_copy
    root = tmp_path / "archive"
    assert cli_main(["plan", "smoke", "--archive", str(root), "--batch", "smoke"]) == 0
    design = next((root / "designs").iterdir())
    target = gateway / mutation.removeprefix("gateway:") if mutation.startswith("gateway:") else benchmark / mutation
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("ab") as handle:
        handle.write(b"\n# changed\n")
    monkeypatch.setattr(process_module, "run_trial", _complete_trial if drift is None else lambda *a, **k: pytest.fail("drift reached a worker"))
    exit_code = cli_main(["run", "smoke", "--from-plan", str(design)])
    event = read_json(root / "index.json")["entries"][-1]
    if drift is None:
        assert (exit_code, event["status"], event["completed"]) == (0, "complete", 2)
    else:
        assert (exit_code, event["drift"], event["reason"]) == (2, [drift], f"{drift} drift")
        assert not list((root / "runs").iterdir())


def test_a_plan_event_written_before_the_host_had_parts_is_code_drift(tmp_path: Path, monkeypatch):
    from scripts.benchmark.agent_tasks.core.materials import harness
    from scripts.benchmark.agent_tasks.core.materials.git import tree

    _fake_assembly(monkeypatch)
    root = tmp_path / "archive"
    current = plan_module.execution_code()
    # The base commit hashed the whole benchmark into one host string.
    old_host = harness._hash([tree(harness.GATEWAY), tree(harness.EXTENSION_API), tree(harness.ROOT)])
    with monkeypatch.context() as scoped:
        scoped.setattr(plan_module, "execution_code", lambda: current | {"host": old_host})
        assert cli_main(["plan", "smoke", "--archive", str(root), "--batch", "smoke"]) == 0
    design = next((root / "designs").iterdir())
    assert read_json(root / "index.json")["entries"][-1]["code"]["host"] == old_host
    monkeypatch.setattr(process_module, "run_trial", lambda *a, **k: pytest.fail("drift reached a worker"))
    assert cli_main(["run", "smoke", "--from-plan", str(design)]) == 2
    event = read_json(root / "index.json")["entries"][-1]
    assert (event["status"], event["drift"], event["reason"]) == ("failed", ["code.host.runner"], "code.host.runner drift")


def _frozen_drift(monkeypatch, name: str) -> None:
    """Make exactly one check of ``check_frozen_plan`` see drift; a message carries a made-up secret."""

    def refuse(*args, **kwargs):
        raise ValueError("secret-drift-text")

    if name == "definition or selection":
        monkeypatch.setattr(plan_module, "check_experiment", lambda *a, **k: (_ for _ in ()).throw(PlanRefused("secret-drift-text")))
    elif name == "environment":
        frozen = plan_module.freeze_environment
        monkeypatch.setattr(plan_module, "freeze_environment", lambda spec, **kwargs: frozen(spec, **kwargs).model_copy(update={"profile": "secret-drift-text"}))
    elif name == "script":
        monkeypatch.setattr(plan_module, "file_sha256", lambda path: "0" * 64)
    elif name == "observer":
        monkeypatch.setattr(plan_module, "plan_evidence", lambda spec, tasks: object())
    elif name == "turn schedule":
        monkeypatch.setattr(plan_module, "schedule", lambda task: ["secret-drift-text"])
    elif name == "task or evaluator":
        monkeypatch.setattr(plan_module, "task_input_digest", lambda task: "0" * 64)
    else:
        monkeypatch.setattr(plan_module, "resolve_intervention", lambda spec: SimpleNamespace(verify=refuse))


@pytest.mark.parametrize("name", plan_module.FROZEN_DRIFTS)
def test_each_frozen_plan_drift_reaches_the_archive_as_its_own_code(tmp_path: Path, monkeypatch, name: str):
    _fake_assembly(monkeypatch)
    root = tmp_path / "archive"
    assert cli_main(["plan", "smoke", "--archive", str(root), "--batch", "smoke"]) == 0
    design = next((root / "designs").iterdir())
    _frozen_drift(monkeypatch, name)
    monkeypatch.setattr(process_module, "run_trial", lambda *a, **k: pytest.fail("drift reached a worker"))
    assert cli_main(["run", "smoke", "--from-plan", str(design), "--json"]) == 2
    event = read_json(root / "index.json")["entries"][-1]
    assert (event["drift"], event["reason"]) == ([name], f"{name} drift")
    assert f"{name} drift" in (root / "index.md").read_text(encoding="utf-8")
    assert not list((root / "runs").iterdir())
    assert not any(b"secret-" in f.read_bytes() for f in root.rglob("*") if f.is_file())


@pytest.fixture
def task_copy(tmp_path: Path, monkeypatch) -> Path:
    """Let the archive load the selected tasks from a copy of ``tasks/``, so a test can edit them."""
    from functools import partial

    from scripts.benchmark.agent_tasks.core import spec as spec_module
    from scripts.benchmark.agent_tasks.core.spec import TASKS_DIR

    tasks = tmp_path / "tasks"
    shutil.copytree(TASKS_DIR, tasks, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(spec_module, "load_tasks", partial(load_tasks, tasks_dir=tasks))
    return tasks


@pytest.mark.parametrize(
    ("change", "drift"),
    [
        ({"requires": ["python.duckdb"]}, "task or evaluator"),
        ({"sandbox": "docker"}, "task or evaluator"),
        ({"evidence": {"required": ["model_requests.v1"]}}, "task or evaluator"),
        ({"config": {"models": [{"name": "live", "use": "langchain_openai:ChatOpenAI", "model": "offline-test-only"}]}}, "task or evaluator"),
        ({"turns": [{"text": "Deliver the summary.", "snapshots": ["outputs/summary.json"]}]}, "turn schedule"),
    ],
)
def test_an_edited_task_is_task_drift_before_any_check_that_reads_it(tmp_path: Path, monkeypatch, task_copy: Path, change: dict, drift: str):
    from scripts.benchmark.agent_tasks.runtime import environments

    _fake_assembly(monkeypatch)
    root = tmp_path / "archive"
    assert cli_main(["plan", "smoke", "--archive", str(root), "--batch", "smoke"]) == 0
    design = next((root / "designs").iterdir())
    task_file = task_copy / "deliver-csv-summary/task.yaml"
    task_file.write_text(yaml.safe_dump(yaml.safe_load(task_file.read_text(encoding="utf-8")) | change), encoding="utf-8")
    monkeypatch.setattr(environments, "preflight", lambda profile: pytest.fail("an edited task started a preflight"))
    monkeypatch.setattr(process_module, "run_trial", lambda *a, **k: pytest.fail("drift reached a worker"))
    assert cli_main(["run", "smoke", "--from-plan", str(design)]) == 2
    event = read_json(root / "index.json")["entries"][-1]
    assert (event["drift"], event["reason"]) == ([drift], f"{drift} drift")
    assert not list((root / "runs").iterdir())


@pytest.mark.parametrize(
    ("mutation", "drift"),
    [("trials", "definition"), ("unknown task", "definition"), ("deleted definition", "definition"), ("broken task", "task or evaluator"), ("removed task", "task or evaluator")],
)
def test_a_definition_or_task_that_no_longer_loads_is_drift(tmp_path: Path, monkeypatch, task_copy: Path, mutation: str, drift: str):
    _fake_assembly(monkeypatch)
    path = tmp_path / "exp.yaml"
    shutil.copyfile(resolve_experiment("smoke"), path)
    root = tmp_path / "archive"
    assert cli_main(["plan", str(path), "--archive", str(root), "--batch", "smoke"]) == 0
    design = next((root / "designs").iterdir())
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if mutation == "trials":
        path.write_text(yaml.safe_dump(data | {"trials": "not-an-int"}), encoding="utf-8")
    elif mutation == "unknown task":
        path.write_text(yaml.safe_dump(data | {"tasks": ["nonexistent-task"]}), encoding="utf-8")
    elif mutation == "deleted definition":
        path.unlink()
    elif mutation == "broken task":
        (task_copy / "deliver-csv-summary/task.yaml").write_text("turns: [unclosed-secret\n", encoding="utf-8")
    else:
        shutil.rmtree(task_copy / "deliver-csv-summary")
    monkeypatch.setattr(process_module, "run_trial", lambda *a, **k: pytest.fail("drift reached a worker"))
    assert cli_main(["run", str(path), "--from-plan", str(design)]) == 2
    event = read_json(root / "index.json")["entries"][-1]
    assert (event["drift"], event["reason"]) == ([drift], f"{drift} drift")
    assert not list((root / "runs").iterdir())
    assert not any(word in f.read_bytes() for f in (root / "events").rglob("*") if f.is_file() for word in (b"not-an-int", b"nonexistent-task", b"unclosed-secret"))


def test_a_validation_error_keeps_field_paths_and_types_but_no_value(tmp_path: Path, monkeypatch, capsys):
    secret = "sk-made-up-0123456789abcdef"
    data = yaml.safe_load(resolve_experiment("smoke").read_text(encoding="utf-8"))
    data["trials"] = secret
    data[secret] = secret
    # A key is the author's text even when it looks like a field name, whether it is unknown or names a mapping entry.
    named = "api_key_0123456789abcdef"
    data["environment"] = {"profile": "local-files-v1", named: secret}
    data["arms"][named] = {"config": secret}
    data["arms"]["123456"] = {"config": secret}
    data["arms"]["budget"] = {"config": secret}
    path = tmp_path / "leaky.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    root = tmp_path / "archive"
    assert cli_main(["pipeline", str(path), "--archive", str(root), "--batch", "smoke"]) == 2
    terminal = capsys.readouterr()
    event = read_json(root / "index.json")["entries"][0]
    assert event["stage"] == "validate" and event["reason"].startswith("validate failed (ValidationError): ")
    assert "trials int_parsing" in event["reason"] and "* extra_forbidden" in event["reason"]
    assert "123456" not in event["reason"] and "arms.budget" not in event["reason"]
    assert "environment.* extra_forbidden" in event["reason"] and "arms.*.config dict_type" in event["reason"]
    directory = root / "events" / event["id"]
    for text in (*(directory / name for name in ("event.json", "stdout", "stderr")), root / "index.json", root / "index.md"):
        assert secret not in text.read_text(encoding="utf-8") and named not in text.read_text(encoding="utf-8")
    assert event["reason"] in (directory / "stderr").read_text(encoding="utf-8")
    assert event["reason"] in (root / "index.md").read_text(encoding="utf-8")
    assert secret not in terminal.out + terminal.err and named not in terminal.out + terminal.err and event["reason"] in terminal.err


def test_archive_validation_plan_failures_are_private_and_skip_all_dependants(tmp_path: Path, monkeypatch):
    root = tmp_path / "archive"
    _fake_assembly(monkeypatch)
    args = ["pipeline", "smoke", "--archive", str(root), "--batch", "smoke", "--json"]
    with monkeypatch.context() as patch:
        patch.setattr("scripts.benchmark.agent_tasks.core.archive.validate_task", lambda task: ["secret-validation-text"])
        assert cli_main(args) == 2

    def refused(*args, **kwargs):
        raise ValueError("secret-assembly-text")

    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", refused)
    assert cli_main(args) == 2
    rows = read_json(root / "index.json")["entries"]
    assert [row["status"] for row in rows] == ["failed"] + ["skipped"] * 4 + ["complete", "failed"] + ["skipped"] * 3
    for row in rows:
        directory = root / "events" / row["id"]
        assert row["started"] <= row["ended"] and row["command"]
        assert read_json(directory / "event.json") == row
        assert (directory / "stdout").is_file() and (directory / "stderr").is_file()
    assert not any(b"secret-" in f.read_bytes() for f in (root / "events").rglob("*") if f.is_file())


@pytest.mark.parametrize("stop,exit_code", [("interrupt", 130), ("partial", 1)])
def test_archive_preserves_partial_evidence_and_isolates_batches(tmp_path: Path, monkeypatch, stop, exit_code):
    _fake_assembly(monkeypatch)
    root = tmp_path / "archive"

    def fake(spec, task, arm, rep, *, order, out, planned_fingerprint, **kwargs):
        if order and stop == "interrupt":
            raise KeyboardInterrupt
        directory = synthetic.write_trial(out, experiment=spec.name, task_id=task.id, arm=arm, rep=rep, order=order, fingerprint=planned_fingerprint, status="completed" if order == 0 else "timeout")
        return TrialBundle(directory).record

    monkeypatch.setattr(process_module, "run_trial", fake)
    for batch in ["smoke", "pilot", "formal"]:
        assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", batch]) == exit_code
        rows = read_json(root / "index.json")["entries"][-5:]
        assert [r["batch"] for r in rows] == [batch] * 5
        assert rows[2]["status"] == ("interrupted" if stop == "interrupt" else "partial")
        assert rows[2]["completed"] == 1 and rows[2]["recorded"] == (1 if stop == "interrupt" else 2)
        assert all(r["status"] == "skipped" for r in rows[3:])
        out = root / "runs" / rows[2]["run"]
        assert cli_main(["grade", str(out), "--archive", str(root)]) == 0
    assert len(list((root / "runs").iterdir())) == 3


def test_frozen_archive_never_infers_live_permission_from_formal_batch(tmp_path: Path, monkeypatch, capsys):
    _fake_assembly(monkeypatch)
    model = {"name": "external", "use": "langchain_openai:ChatOpenAI", "model": "offline-test-only"}
    spec = _spec(model=model, tasks=["deliver-csv-summary"])
    path = tmp_path / "review.yaml"
    path.write_bytes(yaml.safe_dump(spec.model_dump()).encode())
    root = tmp_path / "archive"
    assert cli_main(["plan", str(path), "--archive", str(root), "--batch", "formal"]) == 0
    design = next((root / "designs").iterdir())
    monkeypatch.setattr(process_module, "run_trial", lambda *a, **k: pytest.fail("a live call was attempted"))
    capsys.readouterr()
    assert cli_main(["run", str(path), "--from-plan", str(design)]) == 2
    assert "--live" in read_json(root / "index.json")["entries"][-1]["reason"]
    assert not list((root / "runs").iterdir())
    # Nothing ran, so the design is still unused: the next step asks for --live explicitly and warns of charges.
    refused = capsys.readouterr().out
    assert "charges may apply" in refused
    assert _next_commands(refused) == [["run", str(path), "--from-plan", str(design), "--live"]]


_NEXT = "Next  uv run python -m scripts.benchmark.agent_tasks "


def _next_commands(text: str) -> list[list[str]]:
    """Every command a summary or a flow block tells the reader to copy, split as a shell would."""
    import shlex

    from scripts.benchmark.agent_tasks.cli import build_parser

    commands = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(_NEXT.strip()) or line.startswith("uv run python -m scripts.benchmark.agent_tasks "):
            commands.append(shlex.split(line.split("scripts.benchmark.agent_tasks ", 1)[1]))
    for argv in commands:
        build_parser().parse_args(argv)
    return commands


def _scored_trial(spec, task, arm, rep, *, order, out, planned_fingerprint, **kwargs):
    """A clean delivery of the task's reference outputs, with the receipt of the local environment, so that grade scores it."""
    from scripts.benchmark.agent_tasks.runtime.environments.attempt import Attempt

    plan = read_experiment(out)
    # The staged copy holds the task's inputs; its reference outputs stay in the library.
    reference = load_tasks([task.id])[0].reference_dir
    delivered = sorted(path.relative_to(reference).as_posix() for path in (reference / "outputs").rglob("*") if path.is_file())
    events = synthetic.delivery_events(task.turns[0], delivered)
    directory = synthetic.write_trial(out, experiment=spec.name, task_id=task.id, arm=arm, rep=rep, order=order, fingerprint=planned_fingerprint, events=events, user_data=reference, seal=False)
    Attempt(directory, plan.environment, {"experiment": plan.name, "execution_id": plan.execution_id, "task_id": task.id, "arm": arm, "rep": rep}).finish()
    seal_trial(out, directory)
    return TrialBundle(directory).record


def _scripted_archive(monkeypatch, run_trial=None) -> list[int]:
    """Plan without a process and record each trial as the synthetic writer does. Returns the assembly count."""
    calls = []

    def assemble(directory, config, context, *, text, salt, **kwargs):
        calls.append(directory)
        return {"fingerprint": Path(directory).name, "descriptor": {}, "resolved": Path(directory).name}

    monkeypatch.setattr(assembly_module, "assemble_in_subprocess", assemble)
    monkeypatch.setattr(process_module, "run_trial", run_trial or _scored_trial)
    return calls


def test_archive_stages_show_the_ordinary_progress_summaries_and_next_commands(tmp_path: Path, monkeypatch, capsys):
    from scripts.benchmark.agent_tasks.cli import build_parser as parser

    assemblies = _scripted_archive(monkeypatch)
    # A path with a space and a quote must survive the copy into a shell.
    root = tmp_path / "it's an archive"
    assert cli_main(["plan", "smoke", "--archive", str(root), "--batch", "smoke"]) == 0
    planned = capsys.readouterr()
    assert "Checking smoke settings" in planned.err and "Assembling control agent" in planned.err
    assert "Plan ready" in planned.out and "Scripted (offline)" in planned.out and "Archive flow" in planned.out
    entries = read_json(root / "index.json")["entries"]
    design = root / "designs" / entries[-1]["id"]
    assert str(design / "experiment.json") in planned.out
    ((run_argv),) = _next_commands(planned.out)
    assert parser().parse_args(run_argv).from_plan == design
    built = len(assemblies)

    assert cli_main(run_argv) == 0
    ran = capsys.readouterr()
    # A frozen design is never assembled again: the run starts at its plan.
    assert len(assemblies) == built and "Assembling" not in ran.err and "Checking smoke settings" not in ran.err
    assert "[1/2]" in ran.err and "[2/2]" in ran.err
    assert "Run finished" in ran.out and "2/2 trials recorded" in ran.out and "Scripted tokens are estimates" in ran.out
    assert "Recorded 2/2  |  Completed 2  |  Not started 0" in ran.out
    ((grade_argv),) = _next_commands(ran.out)
    assert grade_argv[:2] == ["grade", str(root / "runs" / design.name)] and grade_argv[2:] == ["--archive", str(root)]

    assert cli_main([*grade_argv, "--verbose"]) == 0
    graded = capsys.readouterr()
    grade_id = read_json(root / "index.json")["entries"][-1]["id"]
    assert "Found 2 trials" in graded.err and "Grade complete" in graded.out
    assert str(root / "grades" / grade_id / "grades.jsonl") in graded.out and "Passed 2  |  Failed 0  |  Unscored 0" in graded.out
    ((report_argv),) = _next_commands(graded.out)
    assert report_argv[-2:] == ["--grade-id", grade_id]

    assert cli_main([*report_argv, "--verbose"]) == 0
    reported = capsys.readouterr()
    report_id = read_json(root / "index.json")["entries"][-1]["id"]
    assert "Pairing the arms" in reported.err and "Report ready" in reported.out and "By task" in reported.out
    assert f"Grade {grade_id[:8]}  |  Valid pairs 1" in reported.out and str(root / "reports" / report_id / "report.md") in reported.out
    assert not _next_commands(reported.out)
    # --markdown prints the version that this call published, and nothing else.
    assert cli_main([*report_argv, "--markdown"]) == 0
    markdown = capsys.readouterr()
    latest = read_json(root / "index.json")["entries"][-1]["id"]
    assert latest != report_id and markdown.err == ""
    assert markdown.out == (root / "reports" / latest / "report.md").read_text(encoding="utf-8")
    for text in (planned, ran, graded, reported):
        # A pipe gets plain lines: no control sequence on either stream.
        assert "\x1b" not in text.out + text.err


def test_ci_accepts_only_its_complete_clean_pipeline_and_bound_report(tmp_path: Path, monkeypatch, capsys):
    from support.agent_tasks_ci import verify_pipeline

    from scripts.benchmark.agent_tasks.core.archive import _fingerprint

    _scripted_archive(monkeypatch)
    head = "c" * 40
    monkeypatch.setattr(plan_module, "git_provenance", lambda: (head, hashlib.sha256(b"").hexdigest()))
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    report = result["events"][-1]
    summary = verify_pipeline(root, result, "smoke", head)
    assert summary["report"] == report["id"] and summary["pairs"] == 1
    assert "spec" not in json.dumps(summary) and str(tmp_path) not in json.dumps(summary)
    with pytest.raises(ValueError, match="revision"):
        verify_pipeline(root, result, "smoke", "a" * 40)
    with pytest.raises(ValueError, match="stage"):
        verify_pipeline(root, result | {"events": result["events"][1:]}, "smoke", head)
    for change in ({"grade": "a" * 32}, {"execution_id": "b" * 32}, {"grade_sha256": "c" * 64}, {"id": "../bad"}):
        altered = result | {"events": [*result["events"][:-1], report | change]}
        with pytest.raises(ValueError):
            verify_pipeline(root, altered, "smoke", head)
    path = root / "reports" / report["id"] / "report.json"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="digest"):
        verify_pipeline(root, result, "smoke", head)
    # A writer can seal an inconsistent aggregate even when the individual rows are correct.
    data = read_json(path)
    for change in ({"treatment_passes": 0}, {"control_pass_rate": 0.0}, {"pass_rate_delta_pp": 100.0}, {"pairs": True}):
        path.write_text(json.dumps(data | {"paired": data["paired"] | change}), encoding="utf-8")
        altered = result | {"events": [*result["events"][:-1], report | {"sha256": _fingerprint(path.parent)}]}
        with pytest.raises(ValueError, match="coverage|aggregate"):
            verify_pipeline(root, altered, "smoke", head)
    path.write_text(json.dumps(data), encoding="utf-8")
    altered = result | {"events": [*result["events"][:-1], report | {"pairs": 0, "sha256": _fingerprint(path.parent)}]}
    with pytest.raises(ValueError, match="coverage"):
        verify_pipeline(root, altered, "smoke", head)


@pytest.mark.parametrize("damage", ["missing", "reversed", "bool", "negative-control"])
def test_ci_requires_the_observed_template_contrast_and_confirmed_zero(damage: str):
    from support.agent_tasks_ci import _compaction

    rows = []
    observations = []
    marker = "summary-request.template_markers.active_user_requirements"
    for index, arm in enumerate(("control", "treatment")):
        facts = {"sources.compactions": 1, "sources.turn": 3, "summary-request.summary_calls": 1, marker: index}
        rows.append({"task_id": "compaction-single", "arm": arm, "facts": facts})
        rows.append({"task_id": "compaction-none", "arm": arm, "facts": {"no-compaction.compactions": 0, "no-summary-call.summary_calls": 0}})
        for task, count, status in (("compaction-single", 1, "observed"), ("compaction-none", 0, "no_events_confirmed")):
            observations.append({"task_id": task, "arm": arm, "evidence": "context_compaction.v1", "rep": 1, "expected": count, "records": count, "status": status})
    report = {"trial_checks": rows, "observations": observations}
    _compaction(report)
    if damage == "negative-control":
        observations[-1]["status"] = "missing"
    else:
        rows[2]["facts"][marker] = {"missing": None, "reversed": 0, "bool": True}[damage]
    with pytest.raises(ValueError, match="compaction"):
        _compaction(report)


def test_ci_rejects_a_completed_grade_without_a_valid_pair(tmp_path: Path, monkeypatch, capsys):
    from support.agent_tasks_ci import verify_pipeline

    def damaged(spec, task, arm, rep, **kwargs):
        result = _scored_trial(spec, task, arm, rep, **kwargs)
        if arm == "treatment":
            (trial_dir(kwargs["out"], task.id, arm, rep) / "events.jsonl").write_bytes(b"")
        return result

    _scripted_archive(monkeypatch, damaged)
    head = "c" * 40
    monkeypatch.setattr(plan_module, "git_provenance", lambda: (head, hashlib.sha256(b"").hexdigest()))
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["events"][-1]["pairs"] == 0
    with pytest.raises(ValueError, match="coverage"):
        verify_pipeline(root, result, "smoke", head)


def test_a_pipeline_shows_each_stage_once_and_json_stays_one_document(tmp_path: Path, monkeypatch, capsys):
    assemblies = _scripted_archive(monkeypatch)
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "pilot"]) == 0
    terminal = capsys.readouterr()
    assert len(assemblies) == 2
    for title in ("Plan ready", "Run finished", "Grade complete", "Report ready", "Archive flow"):
        assert terminal.out.count(title) == 1, title
    for stage in ("Validating the selected tasks", "Assembling control agent", "[2/2]", "Found 2 trials", "Pairing the arms"):
        assert stage in terminal.err
    rows = [line.split()[:2] for line in terminal.out.split("Archive flow", 1)[1].splitlines()[1:6]]
    assert rows == [[stage, "complete"] for stage in ("validate", "plan", "run", "grade", "report")]
    # The stages that the pipeline ran itself have no command left to copy.
    assert not _next_commands(terminal.out)
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "formal", "--json"]) == 0
    machine = capsys.readouterr()
    document = json.loads(machine.out)
    assert machine.err == "" and set(document) == {"archive", "events"} and [event["stage"] for event in document["events"]] == ["validate", "plan", "run", "grade", "report"]
    assert document["events"] == read_json(root / "index.json")["entries"][-5:]


@pytest.mark.skipif(os.name == "nt", reason="Windows uses plain stage messages")
def test_a_narrow_terminal_gets_frames_on_stderr_and_plain_results_on_stdout(tmp_path: Path, monkeypatch, capsys):
    import threading

    _scripted_archive(monkeypatch)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "fileno", lambda: 2)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(os, "get_terminal_size", lambda fd=1: os.terminal_size((30, 8)))
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke"]) == 0
    terminal = capsys.readouterr()
    assert "\x1b[" in terminal.err and "\x1b" not in terminal.out
    # The trial panel takes its narrow layout (no "Elapsed" label below 46 columns); the stages do not fail.
    assert " ETA " in terminal.err and "Elapsed" not in terminal.err
    assert "Archive flow" in terminal.out and str(root / "index.md") in terminal.out
    assert [row["status"] for row in read_json(root / "index.json")["entries"]] == ["complete"] * 5
    assert not any(thread.name == "agent-tasks-progress" for thread in threading.enumerate())


def test_a_display_failure_changes_no_stage_of_the_archive(tmp_path: Path, monkeypatch, capsys):
    from scripts.benchmark.agent_tasks.cli.presentation import grade as grade_view
    from scripts.benchmark.agent_tasks.cli.presentation import run as run_view

    _scripted_archive(monkeypatch)

    def broken(*args, **kwargs):
        raise RuntimeError("display broke")

    monkeypatch.setattr(run_view.RunView, "__call__", broken)
    monkeypatch.setattr(grade_view, "render_grade", broken)
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke"]) == 0
    terminal = capsys.readouterr()
    assert [row["status"] for row in read_json(root / "index.json")["entries"]] == ["complete"] * 5
    assert "grade: the summary could not be shown" in terminal.err and "Grade complete" not in terminal.out
    assert "Report ready" in terminal.out and "Passed 2  |  Failed 0" in terminal.out


@pytest.mark.parametrize("lost", ["stdout", "stderr"])
def test_a_reader_that_goes_away_changes_no_stage_of_the_archive(tmp_path: Path, monkeypatch, capsys, lost):
    """``pipeline ... | head -1``: the first line meets a closed pipe while the later stages are still to come."""
    _scripted_archive(monkeypatch)
    read, write = os.pipe()
    os.close(read)
    stream = os.fdopen(write, "w", encoding="utf-8")
    monkeypatch.setattr(sys, lost, stream)
    root = tmp_path / "archive"
    try:
        assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke"]) == 0
        assert [row["status"] for row in read_json(root / "index.json")["entries"]] == ["complete"] * 5
        terminal = capsys.readouterr()
        if lost == "stdout":
            # The stages after the first lost summary still ran and showed their progress.
            assert "Found 2 trials" in terminal.err and "Pairing the arms" in terminal.err
        else:
            assert "Report ready" in terminal.out and "Archive flow" in terminal.out
        # The stream now ends in the null device, so the flush at exit cannot fail and change the exit status.
        stream.flush()
    finally:
        with contextlib.suppress(OSError):
            stream.close()


@pytest.mark.parametrize("machine", [False, True])
def test_a_trial_that_started_without_a_record_is_not_counted_as_never_started(tmp_path: Path, monkeypatch, capsys, machine):
    """Ctrl-C while the first trial waits for its worker: that trial started, and nothing recorded it."""

    def trial(spec, task, arm, rep, **kwargs):
        raise KeyboardInterrupt

    _scripted_archive(monkeypatch, trial)
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke", *(["--json"] if machine else [])]) == 130
    terminal = capsys.readouterr()
    run = read_json(root / "index.json")["entries"][2]
    # One of the two planned trials never started. The other one did, with or without a display to see it.
    assert (run["status"], run["recorded"], run["not_started"]) == ("interrupted", 0, 1)
    if machine:
        assert json.loads(terminal.out)["events"][2]["not_started"] == 1
    else:
        assert "Not started  1  |  Started without a record  1" in terminal.out
        assert "Not started 1" in terminal.out.split("Archive flow", 1)[1]


@pytest.mark.parametrize("state", ["partial", "interrupted", "cleanup", "nothing recorded"])
def test_an_unfinished_run_keeps_its_evidence_and_leads_to_a_new_grade(tmp_path: Path, monkeypatch, capsys, state):
    def trial(spec, task, arm, rep, *, order, out, planned_fingerprint, **kwargs):
        if order and state == "interrupted":
            raise KeyboardInterrupt
        if state == "nothing recorded" or (order and state == "cleanup"):
            raise ValueError("environment cleanup unconfirmed, stopping before the next trial")
        status = "timeout" if order and state == "partial" else "completed"
        directory = synthetic.write_trial(out, experiment=spec.name, task_id=task.id, arm=arm, rep=rep, order=order, fingerprint=planned_fingerprint, status=status)
        return TrialBundle(directory).record

    _scripted_archive(monkeypatch, trial)
    root = tmp_path / "archive"
    code = cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "pilot"])
    terminal = capsys.readouterr()
    rows = read_json(root / "index.json")["entries"]
    run = rows[2]
    assert code == {"partial": 1, "interrupted": 130, "cleanup": 2, "nothing recorded": 2}[state] == run["exit"]
    assert [row["status"] for row in rows[3:]] == ["skipped", "skipped"]
    flow = terminal.out.split("Archive flow", 1)[1]
    assert "grade     skipped" in flow and "report    skipped" in flow
    # The run summary may already name the grade; the flow block does not repeat it.
    commands = _next_commands(terminal.out)
    # A consumed design never runs again: the only run-like command freezes a new design.
    assert not any(argv[0] == "run" for argv in commands)
    if state == "cleanup":
        assert run["reason"] == "run failed: environment cleanup unconfirmed" and "environment.json and gateway.log" in flow
    if state == "nothing recorded":
        assert run["recorded"] == 0 and commands == [["plan", "smoke", "--archive", str(root), "--batch", "pilot"]]
        return
    assert f"Recorded {run['recorded']}/2  |  Completed 1" in flow
    assert ["plan", "smoke", "--archive", str(root), "--batch", "pilot"] in commands
    (grade,) = [argv for argv in commands if argv[0] == "grade"]
    assert cli_main(grade) == 0
    assert read_json(root / "index.json")["entries"][-1]["status"] == "complete"


def test_each_refused_run_names_its_own_legal_next_step(tmp_path: Path, monkeypatch, capsys):
    _scripted_archive(monkeypatch)
    root = tmp_path / "archive"
    path = tmp_path / "smoke.yaml"
    shutil.copyfile(resolve_experiment("smoke"), path)
    assert cli_main(["plan", str(path), "--archive", str(root), "--batch", "formal"]) == 0
    design = root / "designs" / read_json(root / "index.json")["entries"][-1]["id"]
    capsys.readouterr()

    # Drift: the design never runs; the next step freezes a new one from the current files.
    original = path.read_bytes()
    path.write_bytes(original + b"\n# changed\n")
    assert cli_main(["run", str(path), "--from-plan", str(design)]) == 2
    drifted = capsys.readouterr()
    assert "definition drift" in drifted.err and "no longer matches: definition" in drifted.out
    assert _next_commands(drifted.out) == [["plan", str(path), "--archive", str(root), "--batch", "formal"]]
    path.write_bytes(original)

    # Consumed: a second run is refused, and the recorded trials lead to a new grade.
    assert cli_main(["run", str(path), "--from-plan", str(design)]) == 0
    capsys.readouterr()
    assert cli_main(["run", str(path), "--from-plan", str(design)]) == 2
    consumed = capsys.readouterr()
    assert "has been consumed" in consumed.out
    assert _next_commands(consumed.out) == [["grade", str(root / "runs" / design.name), "--archive", str(root)]]

    # A report without a grade version names the versions and never picks one.
    run = root / "runs" / design.name
    for _ in range(2):
        assert cli_main(["grade", str(run), "--archive", str(root), "--json"]) == 0
    capsys.readouterr()
    grades = [row["id"] for row in read_json(root / "index.json")["entries"] if row["stage"] == "grade"]
    assert cli_main(["report", str(run), "--archive", str(root)]) == 2
    unnamed = capsys.readouterr()
    commands = _next_commands(unnamed.out)
    assert [argv[-1] for argv in commands] == grades
    assert not any((root / "reports").glob("*/report.md"))


def test_a_missing_capability_has_a_controlled_reason_and_a_place_to_look(tmp_path: Path, monkeypatch, capsys):
    _scripted_archive(monkeypatch)

    def unsupported(tasks, environment=None):
        raise PlanRefused("unsupported tasks; deliver-csv-summary requires unknown capabilities: secret-capability")

    monkeypatch.setattr(plan_module, "check_supported", unsupported)
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke"]) == 2
    terminal = capsys.readouterr()
    plan = read_json(root / "index.json")["entries"][1]
    assert (plan["stage"], plan["reason"]) == ("plan", "plan failed: missing capability")
    assert "Compare the task's requires with the profile" in terminal.out
    assert _next_commands(terminal.out) == [["plan", "smoke", "--archive", str(root), "--batch", "smoke"]]
    assert not any(b"secret-capability" in path.read_bytes() for path in root.rglob("*") if path.is_file())
    assert "secret-capability" not in terminal.out + terminal.err
    # The ordinary command keeps the harness message, which names the task, and adds the same place to look.
    assert cli_main(["plan", "smoke"]) == 2
    ordinary = capsys.readouterr().err
    assert "missing capability: A task requires a capability" in ordinary and "deliver-csv-summary" in ordinary

    # A refusal the archive keeps only as a class: the flow names the ordinary preview, which prints the cause and writes nothing.
    def refused(tasks, environment=None):
        raise PlanRefused("secret-refusal-text")

    monkeypatch.setattr(plan_module, "check_supported", refused)
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "pilot"]) == 2
    terminal = capsys.readouterr()
    assert read_json(root / "index.json")["entries"][-4]["reason"] == "plan failed (PlanRefused)"
    assert "preview the plan; it prints the refusal and writes nothing" in terminal.out and "secret-refusal-text" not in terminal.out + terminal.err
    assert _commands_in(terminal.out) == [["plan", "smoke"], ["plan", "smoke", "--archive", str(root), "--batch", "pilot"]]


def test_an_offline_regrade_names_its_versions_and_leaves_the_old_ones_unchanged(tmp_path: Path, monkeypatch, capsys):
    _scripted_archive(monkeypatch)
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke", "--json"]) == 0
    first = json.loads(capsys.readouterr().out)["events"]
    run = root / "runs" / first[2]["run"]
    old_grade, old_report = first[3]["id"], first[4]["id"]

    def snapshot():
        return {path: path.read_bytes() for section in ("runs", "grades", "reports") for path in sorted((root / section).rglob("*")) if path.is_file()}

    before = snapshot()
    assert cli_main(["grade", str(run), "--archive", str(root), "--tasks", str(staged_tasks_dir(run))]) == 0
    graded = capsys.readouterr()
    new_grade = read_json(root / "index.json")["entries"][-1]["id"]
    # Both versions are listed with their reports; the next command reports the new one.
    assert old_grade in graded.out and new_grade in graded.out and f"reports {old_report[:8]}" in graded.out
    assert _next_commands(graded.out)[-1][-1] == new_grade
    assert cli_main(["report", str(run), "--archive", str(root), "--grade-id", new_grade]) == 0
    reported = capsys.readouterr()
    new_report = read_json(root / "index.json")["entries"][-1]["id"]
    assert f"Report {new_report[:8]} is a new version for grade {new_grade[:8]}" in reported.out
    assert str(root / "reports" / new_report / "report.md") in reported.out and old_report not in reported.out
    after = snapshot()
    assert {path: data for path, data in after.items() if path in before} == before
    assert read_json(root / "reports" / new_report / "report.json")["archive"]["grade"] == new_grade


def _commands_in(text: str) -> list[list[str]]:
    """Every copyable command in ``text``, the indented version lines included, each accepted by the parser."""
    import shlex

    from scripts.benchmark.agent_tasks.cli import build_parser

    found = [shlex.split(line.split("scripts.benchmark.agent_tasks ", 1)[1]) for line in text.splitlines() if "uv run python -m scripts.benchmark.agent_tasks " in line]
    for argv in found:
        build_parser().parse_args(argv)
    return found


def test_a_next_grade_command_keeps_the_grader_override_or_names_it_as_the_fault(tmp_path: Path, monkeypatch, capsys):
    _scripted_archive(monkeypatch)
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke", "--json"]) == 0
    run = root / "runs" / json.loads(capsys.readouterr().out)["events"][2]["run"]
    # A reviewed grader correction, at a path that needs quoting.
    tasks = tmp_path / "it's fixed tasks"
    shutil.copytree(staged_tasks_dir(run), tasks)
    missing = tmp_path / "no such tasks"
    grade_with = ["grade", str(run), "--archive", str(root), "--tasks", str(tasks)]

    # The ordinary refusal of an archived run, and a wrong --archive, repeat the override.
    for argv in (["grade", str(run), "--tasks", str(tasks)], ["grade", str(run), "--archive", str(tmp_path / "other"), "--tasks", str(tasks)]):
        assert cli_main(argv) == 2
        assert [command for command in _commands_in(capsys.readouterr().err) if command[0] == "grade"] == [grade_with]
    # Following it grades with the override.
    assert cli_main(grade_with) == 0
    capsys.readouterr()
    assert read_json(root / "index.json")["entries"][-1]["grader_source"] == "override"

    # An override that is itself the fault is named, and no grade without it is offered.
    for argv in (["grade", str(run), "--tasks", str(missing)], ["grade", str(run), "--archive", str(root), "--tasks", str(missing)], ["grade", str(run), "--tasks", str(tmp_path)]):
        assert cli_main(argv) == 2
        terminal = capsys.readouterr()
        assert "Correct the override" in terminal.out + terminal.err
        assert not [command for command in _commands_in(terminal.out + terminal.err) if command[0] == "grade"]
    # The private path of an override never reaches the archive.
    assert not any(str(missing).encode() in path.read_bytes() or str(tasks).encode() in path.read_bytes() for path in (root / "events").rglob("*") if path.is_file())


@pytest.mark.skipif(os.name == "nt", reason="Windows uses plain stage messages")
@pytest.mark.parametrize("method", ["show", "_start_timer", "__exit__"])
def test_a_display_that_cannot_start_or_stop_leaves_every_stage_running(tmp_path: Path, monkeypatch, capsys, method: str):
    from scripts.benchmark.agent_tasks.cli.presentation import progress

    _scripted_archive(monkeypatch)
    monkeypatch.setattr(progress, "interactive", lambda stream: True)
    calls = []

    def broken(*args, **kwargs):
        calls.append(method)
        raise RuntimeError("simulated display failure")

    monkeypatch.setattr(progress.Progress, method, broken)
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke"]) == 0
    terminal = capsys.readouterr()
    assert calls, "the injected failure did not fire"
    assert [row["status"] for row in read_json(root / "index.json")["entries"]] == ["complete"] * 5
    assert "Report ready" in terminal.out and "Archive flow" in terminal.out and "archive error" not in terminal.err

    # The stage's own failure still ends the command as before, whatever the display does.
    from scripts.benchmark.agent_tasks.core import archive as archive_module

    monkeypatch.setattr(archive_module.Archive, "record", lambda *a, **k: (_ for _ in ()).throw(OSError("stage failed")))
    assert cli_main(["pipeline", "smoke", "--archive", str(tmp_path / "second"), "--batch", "smoke"]) == 1
    assert "archive error (OSError)" in capsys.readouterr().err


def test_correcting_a_wrong_archive_keeps_a_verified_grade_or_lists_the_grades(tmp_path: Path, monkeypatch, capsys):
    _scripted_archive(monkeypatch)
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke", "--json"]) == 0
    events = json.loads(capsys.readouterr().out)["events"]
    run, grade = root / "runs" / events[2]["run"], events[3]["id"]
    assert cli_main(["grade", str(run), "--archive", str(root), "--json"]) == 0
    second = json.loads(capsys.readouterr().out)["events"][-1]["id"]
    wrong = tmp_path / "missing"
    before = len(read_json(root / "index.json")["entries"])

    assert cli_main(["report", str(run), "--archive", str(wrong), "--grade-id", grade]) == 2
    corrected = _commands_in(capsys.readouterr().err)
    assert corrected == [["report", str(run), "--archive", str(root), "--grade-id", grade]]
    for argv in (["report", str(run), "--archive", str(wrong), "--grade-id", "f" * 32], ["report", str(run), "--archive", str(wrong)]):
        assert cli_main(argv) == 2
        refused = capsys.readouterr().err
        # Never the bare archive report: every grade with its own command, none chosen.
        assert _commands_in(refused) == [["report", str(run), "--archive", str(root), "--grade-id", g] for g in (grade, second)]
    assert len(read_json(root / "index.json")["entries"]) == before
    # The corrected command works as printed.
    assert cli_main(corrected[0]) == 0
    assert read_json(root / "index.json")["entries"][-1]["status"] == "complete"


def test_a_run_that_recorded_nothing_or_is_unknown_is_never_offered_a_grade(tmp_path: Path, monkeypatch, capsys):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    _scripted_archive(monkeypatch, interrupted)
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "pilot"]) == 130
    capsys.readouterr()
    empty = root / "runs" / read_json(root / "index.json")["entries"][2]["run"]
    new_design = ["plan", "smoke", "--archive", str(root), "--batch", "pilot"]
    for argv in (["grade", str(empty)], ["report", str(empty)], ["report", str(empty), "--archive", str(root), "--grade-id", "f" * 32], ["grade", str(empty), "--archive", str(root)]):
        assert cli_main(argv) == 2
        terminal = capsys.readouterr()
        assert "recorded no trial" in terminal.out + terminal.err and "Grade it" not in terminal.out + terminal.err
        assert _commands_in(terminal.out + terminal.err) == [new_design], argv
    # An ID that the index does not know is said to be unknown, with no command. (An ordinary grade or
    # report of such a directory treats it as an ordinary output: Locations.detect needs the index to know the run.)
    unknown = root / "runs" / ("a" * 32)
    unknown.mkdir()
    for argv in (["grade", str(unknown), "--archive", str(root)], ["report", str(unknown), "--archive", str(root)]):
        assert cli_main(argv) == 2
        refused = capsys.readouterr().out
        assert f"has no run {'a' * 32}" in refused and not _commands_in(refused)


def test_a_refusal_never_passes_on_control_characters_or_a_grade_that_core_refuses(tmp_path: Path, monkeypatch, capsys):
    _scripted_archive(monkeypatch)
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke"]) == 0
    capsys.readouterr()
    run = root / "runs" / read_json(root / "index.json")["entries"][2]["run"]
    # A path that the caller typed is quoted in words: its control characters stay off both streams.
    painted = str(tmp_path / "missing-\x1b[31mred\x1b[0m")
    for argv in (["grade", str(run), "--tasks", painted], ["grade", str(run), "--archive", str(root), "--tasks", painted], ["grade", str(run), "--archive", str(tmp_path / "elsewhere"), "--tasks", painted]):
        assert cli_main(argv) == 2
        terminal = capsys.readouterr()
        assert "\x1b" not in terminal.out + terminal.err and "missing-?[31mred" in terminal.out + terminal.err, argv
        # The reports of existing grades may be listed. No grade is offered without the override.
        assert not any(command[0] == "grade" for command in _commands_in(terminal.out + terminal.err))
    # A space that is no control character stays as typed, in the words and in the command.
    for space in ("\u3000", "\u00a0"):
        spaced = tmp_path / f"資料{space}試験-tasks"
        assert cli_main(["grade", str(run), "--tasks", str(spaced)]) == 2
        assert f"資料{space}試験-tasks is not a directory" in capsys.readouterr().err
        shutil.copytree(staged_tasks_dir(run), spaced)
        assert cli_main(["grade", str(run), "--tasks", str(spaced)]) == 2
        offered = capsys.readouterr().err
        assert "Command omitted" not in offered and any(command[0] == "grade" and str(spaced) in command for command in _commands_in(offered)), offered
    # Evidence that a batch froze, beside an index that no longer names it: no flat grade, which core would refuse.
    entries = (root / "index.json").read_text(encoding="utf-8")
    before = {path: path.read_bytes() for path in run.rglob("*") if path.is_file()}
    for damaged in ("{", json.dumps({"version": read_json(root / "index.json")["version"], "entries": []}), None):
        if damaged is None:
            (root / "index.json").unlink()
        else:
            (root / "index.json").write_text(damaged, encoding="utf-8")
        assert cli_main(["report", str(run)]) == 2
        refused = capsys.readouterr()
        assert "no archive index names it" in refused.err and not _commands_in(refused.out + refused.err)
        # What the run allows is for the restored history to say. A grade is illegal for a run without records,
        # and an archive report without a grade ID would append a failed event.
        assert "Restore index.json" in refused.err and "grade RUN" not in refused.err and "--archive" not in refused.err
        # The ordinary grade still meets the refusal of core, and nothing of the evidence changes.
        assert cli_main(["grade", str(run)]) == 2
        assert "--archive ROOT" in capsys.readouterr().err
    assert before == {path: path.read_bytes() for path in run.rglob("*") if path.is_file()}
    # With the index back, the report that the hint asks for lists the choices and appends no event.
    (root / "index.json").write_text(entries, encoding="utf-8")
    archive = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert cli_main(["report", str(run)]) == 2
    assert [command[0] for command in _commands_in(capsys.readouterr().err)] and archive == {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_a_closed_stdout_leaves_the_exit_status_to_the_stage_in_json_and_markdown(tmp_path: Path, monkeypatch, capsys):
    from scripts.benchmark.agent_tasks.core.config import BACKEND_DIR

    _scripted_archive(monkeypatch)
    root = tmp_path / "archive"
    assert cli_main(["pipeline", "smoke", "--archive", str(root), "--batch", "smoke", "--json"]) == 0
    events = json.loads(capsys.readouterr().out)["events"]
    report = ["report", str(root / "runs" / events[2]["run"]), "--archive", str(root), "--grade-id", events[3]["id"]]
    command = [sys.executable, "-m", "scripts.benchmark.agent_tasks", *report]
    env = {key: value for key, value in os.environ.items() if not key.upper().endswith("_PROXY")} | {"PYTHONPATH": str(BACKEND_DIR)}
    for flag in ("--json", "--markdown", "--verbose"):
        read, write = os.pipe()
        os.close(read)
        try:
            result = subprocess.run([*command, flag], cwd=BACKEND_DIR, env=env, stdout=write, stderr=subprocess.PIPE, timeout=120)
        finally:
            os.close(write)
        event = read_json(root / "index.json")["entries"][-1]
        assert (result.returncode, event["status"], event["exit"]) == (0, "complete", 0), (flag, result.stderr.decode())
        assert b"BrokenPipe" not in result.stderr
    # With a reader, --markdown prints the published file byte for byte.
    result = subprocess.run([*command, "--markdown"], cwd=BACKEND_DIR, env=env, capture_output=True, timeout=120)
    event = read_json(root / "index.json")["entries"][-1]
    assert result.returncode == 0 and result.stdout == (root / "reports" / event["id"] / "report.md").read_bytes()


def _editing_scenario(tmp_path: Path, count: int):
    path = "/mnt/user-data/outputs/edit.txt"
    turns = []
    script = []

    def call(name, **kwargs):
        return {"tool_calls": [{"name": name, "args": kwargs}]}

    for n in range(1, count + 1):
        name = f"round-{n}.txt"
        turns.append({"text": f"Integrate {name} into the draft once.", "uploads": [name], "snapshots": ["outputs/edit.txt", f"uploads/{name}", "workspace/absent.txt"]})
        write = call("write_file", description="Revise", path=path, content="\n".join(f"item {i}" for i in range(1, n + 1)))
        steps = [call("ls", description="List uploads", path="/mnt/user-data/uploads"), call("read_file", description="Read addition", path=f"/mnt/user-data/uploads/{name}"), write]
        if n > 1:
            steps.extend([call("read_file", description="Review draft", path=path), write])
        if n == count:
            steps.append(call("present_files", filepaths=[path]))
        script.append([*steps, {"text": "Done."}])
    root = _write_task(tmp_path / "tasks", "edit", turns=turns, checks=[{"id": "present", "kind": "delivered", "path": "outputs/edit.txt"}])
    for relative in ("seed/uploads", "materials", "hidden"):
        (root / relative).mkdir(parents=True)
    (root / "seed/uploads/start.txt").write_bytes(b"start")
    (root / "hidden/answer.txt").write_bytes(b"must stay hidden")
    for n in range(1, count + 1):
        (root / f"materials/round-{n}.txt").write_bytes(f"item {n}".encode())
    script_path = _write_script(tmp_path / "scripts", "edit", script)
    script_path.write_text("position: ledger\n" + script_path.read_text())
    return load_task(root)


@pytest.mark.parametrize("count", [2, 6])
def test_turn_materials_and_persistent_edits(tmp_path: Path, count: int):
    task = _editing_scenario(tmp_path, count)
    spec = _spec(declared_lever="read_before_write.enabled", arms={arm: {"config": {"read_before_write": {"enabled": enabled}}} for arm, enabled in [("control", False), ("treatment", True)]})
    out = tmp_path / "out"
    records = run_experiment(spec, [task], out=out, scripts_dir=tmp_path / "scripts")
    assert [(r.status, r.error) for r in records] == [("completed", None)] * 2
    assert [g.passed for g in grade_output(out)] == [True, True]
    assert build_report(out)["paired"]["concordant"]["both_passed"] == 1
    diagnostics = {}
    for bundle in iter_trials(out):
        _sealed(bundle.directory)
        rows = read_json(bundle.directory / "turns.json")
        assert len(rows) == count
        messages = bundle.state["values"]["messages"]
        tools = [msg for msg in messages if msg["type"] == "tool"]
        listings = [str(msg["content"]) for msg in tools if msg["name"] == "ls"]
        assert len(listings) == count
        visible = {"start.txt": hashlib.sha256(b"start").hexdigest()}
        for n, row in enumerate(rows, 1):
            name = f"round-{n}.txt"
            digest = hashlib.sha256(f"item {n}".encode()).hexdigest()
            visible[name] = digest
            assert row["visible"] == visible
            assert row["uploads"] == {name: digest}
            assert name in listings[n - 1] and f"round-{n + 1}.txt" not in listings[n - 1] and "answer.txt" not in listings[n - 1]
            assert row["missing"] == ["workspace/absent.txt"]
            snapshot = bundle.directory / f"snapshots/{n}"
            assert (snapshot / "uploads" / name).read_bytes() == f"item {n}".encode()
            assert (snapshot / "outputs/edit.txt").read_text().splitlines() == [f"item {i}" for i in range(1, n + 1)]
        final = (bundle.user_data / "outputs/edit.txt").read_bytes()
        assert final == (snapshot / "outputs/edit.txt").read_bytes()
        revisions = []
        calls = [call for msg in messages if msg["type"] == "ai" for call in msg.get("tool_calls", [])]
        assert [c["name"] for c in calls] == [msg["name"] for msg in tools]
        for n in range(2, count + 1):
            offset = 3 + (n - 2) * 5 + 2
            attempt, read, retry = calls[offset : offset + 3]
            assert [attempt["name"], read["name"], retry["name"]] == ["write_file", "read_file", "write_file"]
            revisions.append(
                {
                    "turn": n,
                    "blocked": "deerflow_write_block" in tools[offset]["additional_kwargs"],
                    "read_back": read["args"]["path"] == attempt["args"]["path"] and f"item {n - 1}" in str(tools[offset + 1]["content"]),
                    "retry_same_args": attempt["args"] == retry["args"],
                    "retry_blocked": "deerflow_write_block" in tools[offset + 2]["additional_kwargs"],
                }
            )
        lines = final.splitlines()
        diagnostics[bundle.record.arm] = {"revisions": revisions, "duplicate_lines": len(lines) - len(set(lines))}
    (tmp_path / "editing-diagnostics.json").write_text(json.dumps(diagnostics, indent=2))
    for arm, report in diagnostics.items():
        assert report["duplicate_lines"] == 0
        assert all(r["read_back"] and r["retry_same_args"] and not r["retry_blocked"] for r in report["revisions"])
        assert all(r["blocked"] == (arm == "treatment") for r in report["revisions"])
    out = shutil.copytree(out, tmp_path / "tampered", ignore=shutil.ignore_patterns("grades.jsonl", "report.*"))
    directory = trial_dir(out, "edit", "control", 1)
    (directory / "snapshots/1/outputs/edit.txt").unlink()
    assert "missing, changed or extra snapshot" in verify_seal(out, directory, read_experiment(out))
    assert "seal_broken" in grade_output(out)[0].flags
    assert build_report(out)["paired"]["pairs"] == 0
    directory = trial_dir(out, "edit", "treatment", 1)
    (directory / "turns.json").write_text("[]")
    assert "turns.json was changed" in verify_seal(out, directory, read_experiment(out))


@pytest.mark.parametrize(
    ("field", "name"),
    [
        ("uploads", "../hidden/answer.txt"),
        ("uploads", "hidden/answer"),
        ("uploads", "/absolute"),
        ("uploads", r"..\hidden"),
        ("snapshots", "hidden/answer.txt"),
        ("snapshots", "outputs/../hidden/answer.txt"),
        ("snapshots", "workspace//file"),
        ("snapshots", "/mnt/user-data/outputs/x"),
    ],
)
def test_turn_schedule_rejects_paths_outside_each_area(tmp_path, field, name):
    root = _write_task(tmp_path, "unsafe", turns=[{"text": "edit", field: [name]}])
    with pytest.raises(ValueError, match=field):
        load_task(root)


def test_turn_schedule_freezes_material_bytes_and_rejects_aliases(tmp_path):
    from scripts.benchmark.agent_tasks.core.spec import task_input_digest
    from scripts.benchmark.agent_tasks.core.turns import schedule

    task = _editing_scenario(tmp_path, 2)
    staged, plan = _planned(tmp_path / "out", task)
    material = task.root / "materials/round-2.txt"
    material.write_bytes(b"changed")
    assert task_input_digest(staged) != task_input_digest(task)
    assert schedule(staged) == plan.turn_plans["edit"] != schedule(task)
    material.unlink()
    with pytest.raises(ValueError, match="regular file"):
        task_input_digest(task)
    material.symlink_to(task.root / "hidden/answer.txt")
    with pytest.raises(ValueError, match="without links"):
        task_input_digest(task)
    (task.root / "seed/uploads/round-1.txt").write_bytes(b"visible too early")
    with pytest.raises(ValueError, match="duplicate upload"):
        task_input_digest(task)
    (task.root / "seed/uploads/alias.txt").hardlink_to(task.root / "hidden/answer.txt")
    with pytest.raises(ValueError, match="hard-linked"):
        task_input_digest(task)


@pytest.mark.parametrize("mode", ["failure", "guard", "unconfirmed", "skipped", "linked"])
def test_turn_schedule_stops_before_next_material(tmp_path, clock, monkeypatch, mode):
    from types import SimpleNamespace

    from deerflow.config import paths
    from deerflow.uploads import manager
    from scripts.benchmark.agent_tasks.core.turns import schedule

    root = _write_task(tmp_path, "early", turns=[{"text": "first", "uploads": ["one"], "snapshots": ["workspace/draft"]}, "second", {"text": "end", "uploads": ["future"]}])
    (root / "materials").mkdir()
    for name in ["one", "future"]:
        (root / "materials" / name).write_bytes(name.encode())
    source = tmp_path / "user"
    uploads = source / "uploads"
    uploads.mkdir(parents=True)
    if mode == "linked":
        (source / "workspace").symlink_to(root / "materials", target_is_directory=True)
    monkeypatch.setattr(paths, "get_paths", lambda: SimpleNamespace(sandbox_user_data_dir=lambda *a, **kw: source))
    monkeypatch.setattr(manager, "get_uploads_dir", lambda *a, **kw: uploads)
    gateway = _FakeGateway([["error" if mode == "failure" else "success"]], stop_reasons=["guard" if mode == "guard" else None], terminal_event=mode != "unconfirmed")
    submitted = []

    def upload(thread, sent):
        submitted.extend(sent)
        if mode == "skipped":
            return {"success": True, "skipped_files": ["one"]}
        for name, data in sent.items():
            (uploads / name).write_bytes(data)
        return {"success": True, "files": [{"filename": key} for key in sent]}

    gateway.upload = upload
    task = load_task(root)
    progress = gateway_module.TrialProgress(tmp_path)
    progress.thread_id = "t"
    inputs = {"turns": task.turn_texts, "context": {}, "recursion_limit": 7, "turn_plan": [step.model_dump() for step in schedule(task)], "materials": str(root / "materials")}

    def run():
        return gateway_module.run_turns(gateway, progress, inputs, gateway_module._monotonic() + 30, 30)

    if mode == "skipped":
        with pytest.raises(gateway_module.SeedNotStored, match="turn 1 upload failed.*skipped"):
            run()
        assert progress.phase == "seed" and not gateway.started
    elif mode == "linked":
        with pytest.raises(ValueError, match="snapshot follows a link"):
            run()
        assert progress.phase == "collect"
    elif mode == "unconfirmed":
        status, error = run()
        assert status == "harness_error" and error.type == "IncompleteEvidence"
        assert not (tmp_path / "snapshots").exists()
    else:
        assert run() == ("completed", None)
        assert len(read_json(tmp_path / "turns.json")) == 1
    assert submitted == ["one"] and len(gateway.started) <= 1
    assert not (uploads / "future").exists()
