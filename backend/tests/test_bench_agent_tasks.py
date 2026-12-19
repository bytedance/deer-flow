"""Offline contracts of the agent task evals: definitions and the evidence bundle."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from support.symlinks import symlink_or_skip

from scripts.benchmark.agent_tasks import cli, core
from scripts.benchmark.agent_tasks.cli import build_parser
from scripts.benchmark.agent_tasks.core import synthetic
from scripts.benchmark.agent_tasks.core.bundle import (
    EVENTS_FILE,
    EXPERIMENT_FILE,
    GRADES_FILE,
    RUNS_FILE,
    SEAL_FILE,
    STATE_FILE,
    TRIAL_FILE,
    USER_DATA_DIR,
    USER_DATA_MANIFEST_FILE,
    CheckResult,
    ExperimentRecord,
    GradeRecord,
    TaskDigests,
    TrialBundle,
    TrialError,
    TrialKey,
    iter_trials,
    load_staged_task,
    read_experiment,
    read_grades,
    read_json,
    seal_digest,
    seal_trial,
    staged_tasks_dir,
    stray_trial_directories,
    trial_dir,
    user_data_path,
    verify_seal,
    write_json,
    write_jsonl,
)
from scripts.benchmark.agent_tasks.core.spec import (
    Budget,
    ExperimentSpec,
    TaskSpec,
    is_task_id,
    load_experiment,
    load_task,
    load_tasks,
    require_unique_tasks,
    seed_name_problems,
    stage_task,
    task_grader_digest,
    task_input_digest,
)
from scripts.benchmark.agent_tasks.runtime.scripted_model import ScriptError, ScriptFault, load_script

pytestmark = pytest.mark.benchmark

EXPERIMENT = {
    "name": "demo",
    "declared_lever": "tool_search.enabled",
    "model": {"name": "scripted", "use": "pkg:Model", "model": "scripted"},
    "tasks": ["*"],
    "arms": {"control": {"config": {"tool_search": {"enabled": False}}}, "treatment": {"config": {"tool_search": {"enabled": True}}}},
}


def test_imports_follow_the_execution_layers_even_inside_functions():
    root = Path(core.__file__).parents[1]
    package = "scripts.benchmark.agent_tasks"
    # The declared-evidence modules are contracts too: plan resolves them, the
    # worker's collector writes them and grade reads them.
    contracts = {"core.repository", "core.turns", "core.spec", "core.environment", "core.comparison", "core.materials", "core.config", "core.bundle", "core.progress"}
    contracts |= {f"core.materials.{name}" for name in ("prepared", "git", "harness", "skill")}
    contracts |= {f"core.evidence.{name}" for name in ("compaction", "contract", "records", "resolve", "manifest", "reader")} | {"core.evidence"}
    # Only pure per-kind packages and rules belong to the archive contract.
    contracts |= {"core.interventions", "core.interventions.registry"}
    contracts |= {name for path in (root / "core/interventions").glob("*/rules.py") for name in (f"core.interventions.{path.parent.name}", f"core.interventions.{path.parent.name}.rules")}
    forwarders = {
        "bundle": {"core.bundle"},
        "checks": {"core.checks", "core.grade"},
        "scripted_model": {"runtime.scripted_model"},
        "trial": {"runtime.trial", "runtime.process", "core.spec", "core.run"},
    }
    modules = {name: root / f"{name}.py" for name in forwarders}
    for layer in ("cli", "core", "runtime"):
        for path in (root / layer).rglob("*.py"):
            name = ".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__")
            modules[name] = path

    def dependencies(name, path):
        parent = name if path.stem == "__init__" else name.rpartition(".")[0]
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                yield from (item.name for item in node.names)
            elif isinstance(node, ast.ImportFrom):
                target = resolve_name("." * node.level + (node.module or ""), f"{package}.{parent}" if parent else package)
                for item in node.names:
                    child = f"{target}.{item.name}"
                    yield child if target == package or child.removeprefix(package + ".") in modules else target

    graph = {}
    for name, path in modules.items():
        graph[name] = set()
        for target in dependencies(name, path):
            if target.startswith("app.gateway"):
                assert name.startswith("runtime."), (name, target)
            if not target.startswith(package + "."):
                continue
            dep = target.removeprefix(package + ".")
            assert dep in modules and dep not in forwarders, (name, dep)
            if name in forwarders:
                assert dep in forwarders[name], (name, dep)
            elif name in contracts:
                assert dep in contracts, (name, dep)
            elif name.startswith("runtime"):
                assert dep.startswith("runtime") or dep in contracts, (name, dep)
            elif name.startswith("core.interventions"):
                assert dep.startswith("core.interventions") or dep in contracts, (name, dep)
            elif name.startswith("core"):
                assert dep.startswith("core") or (name in {"core.run", "core.plan"} and dep.startswith("runtime.")), (name, dep)
            else:
                assert dep.startswith(("cli", "core")), (name, dep)
            graph[name].add(dep)
    # A function-local import can defer a cycle, but cannot make it safe.
    TopologicalSorter(graph).prepare()


@pytest.mark.parametrize("entry", ["core", "worker", "offline"])
def test_entry_points_load_only_their_own_dependencies(tmp_path: Path, entry: str):
    from scripts.benchmark.agent_tasks.runtime import worker

    backend = Path(__file__).resolve().parents[1]
    code = """
import runpy
import sys
sys.path.insert(0, sys.argv[1])
package = "scripts.benchmark.agent_tasks."
if sys.argv[2] == "core":
    from scripts.benchmark.agent_tasks import core
    # Exercise lazy imports as well as the static imports checked by the graph.
    for name in core.__all__:
        getattr(core, name)
    assert core.load_experiment(core.resolve_experiment("smoke")).trials == 1
    assert all(name.startswith(package + "core") for name in sys.modules if name.startswith(package))
elif sys.argv[2] == "offline":
    from scripts.benchmark.agent_tasks.core import grade, report
    from scripts.benchmark.agent_tasks.core.comparison import policy_for
    from scripts.benchmark.agent_tasks.core.spec import Comparison, InterventionKind
    from typing import get_args
    for kind in get_args(InterventionKind):
        rule = Comparison(version=1, kind=kind, differences=["x"], order=[("a", "control", 1), ("a", "treatment", 1)])
        assert policy_for(rule).policy_version == 1
    assert package + "core.interventions.base" not in sys.modules
    assert not any(name.startswith(package + "core.interventions.") and name.endswith(".intervention") for name in sys.modules)
    assert not any(name.startswith((package + "core.plan", package + "runtime")) for name in sys.modules)
else:
    sys.argv = sys.argv[2:]
    try:
        runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("worker did not handle --help")
    for module in ("plan", "run", "grade", "report", "summary", "interventions"):
        assert package + "core." + module not in sys.modules
assert not any(name.startswith((package + "cli", "app.gateway")) for name in sys.modules)
"""
    command = worker.module_command("--help")
    args = [entry] if entry != "worker" else command[command.index("-m") + 1 :]
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(backend), *args], capture_output=True, cwd=tmp_path, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    if entry != "worker":
        assert result.stdout == ""
    else:
        assert "trial" in result.stdout and "assemble" in result.stdout


def test_every_top_level_benchmark_entry_is_runner_code_or_declared_data(tmp_path: Path):
    from scripts.benchmark.agent_tasks.core.materials import harness

    assert not {*harness.CODE_ROOTS} & {*harness.DATA_ROOTS}
    unclassified = []
    for path in harness.ROOT.iterdir():
        if path.name in harness.IGNORED or path.is_file() and not path.is_symlink():
            continue  # a top-level *.py file is code, any other file is documentation
        if not path.is_dir() or path.is_symlink() or path.name not in {*harness.CODE_ROOTS, *harness.DATA_ROOTS}:
            unclassified.append(path.name)
    assert not unclassified, f"declare each as a code root or a data root in core/materials/harness.py: {unclassified}"
    covered = {name.split("/")[0] for name in harness.runner_files()}
    assert covered == {*harness.CODE_ROOTS, *(path.name for path in harness.ROOT.glob("*.py"))}

    # On a synthetic tree: every code file counts, whatever its suffix; bytecode,
    # data roots and top-level documentation do not; an undeclared directory counts as code.
    for name in ("core/a.py", "core/data/table.json", "core/.hidden", "core/__pycache__/a.cpython-312.pyc", "docs/x.md", "tasks/t/task.yaml", "README.md", "top.py", "lib/b.py", "__pycache__/top.pyc"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(name.encode())
    assert sorted(harness.runner_files(tmp_path)) == ["core/.hidden", "core/a.py", "core/data/table.json", "lib/b.py", "top.py"]


def test_original_worker_probe_and_model_addresses_reach_the_new_implementations():
    from scripts.benchmark.agent_tasks import bundle, checks, scripted_model, trial
    from scripts.benchmark.agent_tasks.core import bundle as contracts
    from scripts.benchmark.agent_tasks.core import checks as graders
    from scripts.benchmark.agent_tasks.core.config import is_scripted
    from scripts.benchmark.agent_tasks.runtime import scripted_model as model
    from scripts.benchmark.agent_tasks.runtime import trial as worker

    assert trial.main is worker.main
    assert bundle.ProbeContext is contracts.ProbeContext
    assert (checks.read_output, checks.parse_strict_json) == (graders.read_output, graders.parse_strict_json)
    assert scripted_model.ScriptedChatModel is model.ScriptedChatModel
    for module in (scripted_model, model):
        assert is_scripted({"use": f"{module.__name__}:ScriptedChatModel"})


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
        ExperimentSpec.model_validate(EXPERIMENT | {"tasks": ["deliver-csv-summary", "compaction-none", "deliver-csv-summary"]})
    with pytest.raises(ValueError, match="more than once: deliver-csv-summary"):
        load_tasks(["deliver-csv-summary", "deliver-csv-summary"])
    task = load_tasks(["deliver-csv-summary"])[0]
    with pytest.raises(ValueError, match="more than once: deliver-csv-summary"):
        require_unique_tasks([task, task.model_copy()])


def test_environment_selector_cannot_inject_execution_settings(tmp_path: Path):
    from scripts.benchmark.agent_tasks.core import plan
    from scripts.benchmark.agent_tasks.core.config import trial_config
    from scripts.benchmark.agent_tasks.core.environment import load_profile

    local = ExperimentSpec.model_validate(EXPERIMENT)
    assert "environment" not in local.model_dump() and load_profile(local.environment).provider == "local"
    for invalid in ({"profile": "../bad"}, {"profile": "a" * 64}, {"profile": "data-analysis-v1", "image": "other"}, {"profile": "custom", "provider": "local"}):
        with pytest.raises(ValidationError):
            ExperimentSpec.model_validate(EXPERIMENT | {"environment": invalid})
    task = load_tasks(["deliver-csv-summary"])[0]
    unknown = ExperimentSpec.model_validate(EXPERIMENT | {"environment": {"profile": "custom"}})
    with pytest.raises(plan.PlanRefused, match="environment profile custom"):
        plan.check_experiment(unknown, [task])
    docker = ExperimentSpec.model_validate(EXPERIMENT | {"environment": {"profile": "data-analysis-v1"}})
    with pytest.raises(plan.PlanRefused, match="sandbox: docker"):
        plan.check_experiment(docker, [task])
    task.sandbox = "docker"
    with pytest.raises(plan.PlanRefused, match="docker"):
        plan.check_experiment(local, [task])
    with pytest.raises(ValueError, match="frozen environment"):
        trial_config(docker, task, docker.arms["control"], tmp_path)
    # With the frozen environment supplied, the only reason left to refuse is the patch itself.
    frozen = load_profile(docker.environment).model_copy(update={"image_id": "sha256:" + "a" * 64, "proxy_image_id": "sha256:" + "b" * 64})
    prefix = "dfbench" + "0" * 32
    assert trial_config(docker, task, docker.arms["control"], tmp_path, environment=frozen, container_prefix=prefix)["sandbox"]["image"] == frozen.image_id
    for patch in ({"sandbox": {"image": "other"}}, {"tools": []}, {"tool_groups": []}, {"skills": {"container_path": "/other"}}):
        task.config = patch
        with pytest.raises(plan.PlanRefused, match="runner-owned"):
            plan.check_experiment(docker, [task])
        with pytest.raises(ValueError, match="runner-owned"):
            trial_config(docker, task, docker.arms["control"], tmp_path, environment=frozen, container_prefix=prefix)


def _write_profile(root: Path, base: str, **changes) -> Path:
    from scripts.benchmark.agent_tasks.core.spec import ROOT

    profile = yaml.safe_load((ROOT / "environments" / base / "profile.yaml").read_text(encoding="utf-8")) | changes
    path = root / profile["profile"] / "profile.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(profile), encoding="utf-8", newline="\n")
    return path


@pytest.mark.parametrize(
    "base,changes",
    [
        ("local-files-v1", {"capabilities": ["files", "shell"]}),
        ("local-files-v1", {"cpus": 1}),
        ("local-files-v1", {"network": "isolated"}),
        ("data-analysis-v1", {"capabilities": ["files"], "versions": {}}),
        ("data-analysis-v1", {"capabilities": ["shell"], "versions": {}}),
        ("data-analysis-v1", {"capabilities": ["files", "shell", "unknown"], "versions": {}}),
        ("data-analysis-v1", {"capabilities": ["files", "shell", "python.duckdb"], "versions": {}}),
        ("data-analysis-v1", {"network": "none"}),
        ("data-analysis-v1", {"memory": None}),
        ("data-analysis-v1", {"image": None}),
        ("local-files-v1", {"contract": 1}),
        ("data-analysis-v1", {"contract": 3}),
        ("data-analysis-v1", {"versions": {"python.sqlite3": "3.0"}}),
        ("data-analysis-v1", {"versions": {"files": "1"}}),
        ("data-analysis-v1", {"versions": {"python": 3}}),
        ("local-files-v1", {"versions": {"files": "1"}}),
    ],
)
def test_registry_requires_current_contract_and_provider_capabilities(tmp_path, monkeypatch, base, changes):
    from scripts.benchmark.agent_tasks.core import environment
    from scripts.benchmark.agent_tasks.core.spec import EnvironmentSpec, PlanRefused

    monkeypatch.setattr(environment, "PROFILES_DIR", tmp_path)
    _write_profile(tmp_path, base, **changes)
    with pytest.raises(PlanRefused, match="runner is too old" if changes.get("contract") == 3 else "invalid environment profile"):
        environment.load_profile(EnvironmentSpec(profile=base))


def test_registry_checks_directory_names_and_rejects_links(tmp_path, monkeypatch):
    from scripts.benchmark.agent_tasks.core import environment
    from scripts.benchmark.agent_tasks.core.spec import EnvironmentSpec, PlanRefused

    monkeypatch.setattr(environment, "PROFILES_DIR", tmp_path)
    selection = EnvironmentSpec(profile="other-local")
    path = _write_profile(tmp_path, "local-files-v1", profile=selection.profile)
    assert environment.load_profile(selection).sandbox == "local"
    original = _write_profile(tmp_path, "local-files-v1")
    original.write_text("profile: local-files-v1\nprovider: local\nnetwork: none\ncapabilities: [files]\n", encoding="utf-8", newline="\n")
    with pytest.raises(PlanRefused):
        environment.load_profile(None)
    moved = path.parent.rename(tmp_path / "moved")
    with pytest.raises(PlanRefused):
        environment.load_profile(EnvironmentSpec(profile="moved"))
    symlink_or_skip(path.parent, moved, target_is_directory=True)
    with pytest.raises(PlanRefused):
        environment.load_profile(selection)
    original = _write_profile(tmp_path, "local-files-v1")
    symlink_or_skip(original, original.rename(tmp_path / "linked.yaml"))
    with pytest.raises(PlanRefused):
        environment.load_profile(None)


def test_plan_checks_task_capabilities_before_preflight(tmp_path, monkeypatch):
    from scripts.benchmark.agent_tasks.core import environment, plan
    from scripts.benchmark.agent_tasks.runtime import environments

    task = load_tasks(["deliver-csv-summary"])[0].model_copy(update={"sandbox": "docker", "requires": ["python.duckdb", "python.openpyxl"]})
    spec = ExperimentSpec.model_validate(EXPERIMENT | {"tasks": [task.id], "environment": {"profile": "data-analysis-v1"}})
    plan.check_experiment(spec, [task])
    monkeypatch.setattr(environment, "PROFILES_DIR", tmp_path)
    monkeypatch.setattr(environments, "preflight", lambda _: pytest.fail("unexpected preflight"))
    _write_profile(tmp_path, "data-analysis-v1", profile="sqlite", capabilities=["files", "shell", "python", "python.sqlite3"], versions={})
    sqlite = ExperimentSpec.model_validate(spec.model_dump() | {"environment": {"profile": "sqlite"}})
    with pytest.raises(plan.PlanRefused, match=r"deliver-csv-summary.*python\.duckdb"):
        plan.plan_experiment(sqlite, [task])

    _write_profile(tmp_path, "data-analysis-v1", profile="no-excel", capabilities=["files", "shell", "python", "python.duckdb"], versions={})
    no_excel = ExperimentSpec.model_validate(spec.model_dump() | {"environment": {"profile": "no-excel"}})
    with pytest.raises(plan.PlanRefused, match=r"deliver-csv-summary.*python\.openpyxl"):
        plan.plan_experiment(no_excel, [task])

    # The staged task remains readable even if a requirement is unknown to today's runner.
    other = TaskSpec.model_validate(task.model_dump() | {"id": "other", "requires": ["shell.curl", "python.unknown"], "root": task.root})
    staged = stage_task(other, tmp_path / "staged")
    with pytest.raises(plan.PlanRefused, match=r"deliver-csv-summary.*python\.duckdb.*other.*unknown capabilities: shell\.curl.*other.*missing capabilities: python\.unknown"):
        plan.plan_experiment(sqlite, [task, staged])


def test_small_profile_only_changes_the_shared_limits():
    from scripts.benchmark.agent_tasks.core.environment import load_profile
    from scripts.benchmark.agent_tasks.core.spec import EnvironmentSpec

    full, small = (load_profile(EnvironmentSpec(profile=name)) for name in ("data-analysis-v1", "data-analysis-small-v1"))
    assert small == full.model_copy(update={"profile": "data-analysis-small-v1", "cpus": 1, "memory": "2g"})


def test_every_committed_profile_loads_and_docker_profiles_share_one_proxy():
    from scripts.benchmark.agent_tasks.core.environment import PROFILES_DIR, load_profile
    from scripts.benchmark.agent_tasks.core.spec import EnvironmentSpec

    # The directory is the registry: a profile that does not load would only fail when an experiment selects it.
    profiles = [load_profile(EnvironmentSpec(profile=path.name)) for path in sorted(PROFILES_DIR.iterdir()) if path.is_dir()]
    assert {"local-files-v1", "data-analysis-v1", "data-analysis-small-v1"} <= {profile.profile for profile in profiles}
    # The proxy image is part of the network boundary, so every Docker profile pins the same one.
    assert len({profile.proxy_image for profile in profiles if profile.provider == "aio-docker"}) == 1


def test_docker_plan_binds_images_across_arms_and_rejects_drift(tmp_path: Path, monkeypatch):
    from unittest.mock import Mock

    from deerflow.config import app_config
    from scripts.benchmark.agent_tasks.core import environment, plan
    from scripts.benchmark.agent_tasks.core.config import trial_config
    from scripts.benchmark.agent_tasks.runtime import assembly, environments

    registry = tmp_path / "registry"
    monkeypatch.setattr(environment, "PROFILES_DIR", registry)
    path = _write_profile(registry, "data-analysis-v1", profile="analysis-medium", cpus=3, memory="6g")
    root = tmp_path / "analysis"
    root.mkdir()
    (root / "task.yaml").write_text("type: skill_use\nsandbox: docker\nturns: [analyze]\nchecks: [{id: file, kind: file_exists, path: outputs/answer.sql}]\n", encoding="utf-8", newline="\n")
    task = load_task(root)
    spec = ExperimentSpec.model_validate(EXPERIMENT | {"tasks": [task.id], "environment": {"profile": "analysis-medium"}})
    ids = {"image_id": "sha256:" + "a" * 64, "proxy_image_id": "sha256:" + "b" * 64}
    monkeypatch.setattr(environments, "preflight", lambda profile: profile.model_copy(update=ids))
    prefixes = set()

    def assemble(directory, config, context, *, environment, container_prefix, **kwargs):
        assert config["sandbox"]["container_prefix"] == container_prefix
        assert config["sandbox"]["image"] == ids["image_id"]
        assert config["sandbox"]["network"] == {"mode": "isolated", "proxy_image": ids["proxy_image_id"]}
        assert config["tools"][-1] == {"name": "bash", "group": "bash", "use": "deerflow.sandbox.tools:bash_tool"}
        prefixes.add(container_prefix)
        loaded = app_config.AppConfig.model_validate(config)
        monkeypatch.setattr(app_config, "get_app_config", lambda: loaded)
        assembly.check_pins(environment, container_prefix)
        loaded.sandbox.network.mode = "open"
        with pytest.raises(RuntimeError, match="sandbox"):
            assembly.check_pins(environment, container_prefix)
        return {"fingerprint": directory.name, "descriptor": {}, "resolved": directory.name}

    monkeypatch.setattr(assembly, "assemble_in_subprocess", assemble)
    out = tmp_path / "out"
    load = Mock(wraps=environment.load_profile)
    monkeypatch.setattr(plan, "load_profile", load)
    record = plan.plan_experiment(spec, [task], out=out)
    load.assert_called_once_with(spec.environment)
    assert len(prefixes) == 2 and record == read_experiment(out)
    assert (record.environment.contract, record.environment.cpus, record.environment.memory) == (2, 3, "6g")
    assert record.environment.image_id == ids["image_id"] and record.environment.proxy_image_id == ids["proxy_image_id"]
    caps = record.environment.capabilities
    assert caps == sorted(set(caps))
    _write_profile(registry, "data-analysis-v1", profile="analysis-medium", cpus=3, memory="6g", capabilities=[*reversed(caps), "shell"])
    for key in ("tools", "tool_groups", "skills"):
        patched = task.model_copy(update={"config": {key: []}})
        with pytest.raises(plan.PlanRefused, match="runner-owned"):
            plan.check_experiment(spec, [patched])
        with pytest.raises(ValueError, match="runner-owned"):
            trial_config(spec, patched, spec.arms["control"], tmp_path, environment=record.environment, container_prefix=next(iter(prefixes)))
    data = record.model_dump(mode="json")
    with pytest.raises(ValidationError, match="runner is too old"):
        ExperimentRecord.model_validate(data | {"environment": data["environment"] | {"contract": 3}})
    for invalid in (None, data["environment"] | {"image_id": None}, data["environment"] | {"network": "open"}, data["environment"] | {"provider": "local"}):
        with pytest.raises(ValidationError):
            ExperimentRecord.model_validate(data | {"environment": invalid})
    record.batch = "pilot"
    load.reset_mock()
    plan.check_frozen_plan(out, record, spec, [task], live=True)
    load.assert_called_once_with(spec.environment)
    # Replay carries both frozen IDs down to the adapter, before any probe is run.
    checked = Mock(side_effect=lambda profile: profile.model_copy(update=ids))
    monkeypatch.setattr(environments, "preflight", checked)
    ids["proxy_image_id"] = "sha256:" + "c" * 64
    with pytest.raises(plan.PlanRefused, match="environment drift") as refused:
        plan.check_frozen_plan(out, record, spec, [task], live=True)
    assert refused.value.drift == "environment"
    checked.assert_called_once_with(record.environment)
    ids["proxy_image_id"] = record.environment.proxy_image_id
    # A changed or missing profile file is an environment drift, before any other check or preflight.
    monkeypatch.setattr(environments, "preflight", lambda _: pytest.fail("unexpected preflight"))
    _write_profile(registry, "data-analysis-v1", profile="analysis-medium", cpus=4, memory="6g")
    with pytest.raises(plan.PlanRefused, match="environment drift") as refused:
        plan.check_frozen_plan(out, record, spec, [task], live=True)
    assert refused.value.drift == "environment"
    path.unlink()
    with pytest.raises(plan.PlanRefused, match="invalid environment profile") as refused:
        plan.check_frozen_plan(out, record, spec, [task], live=True)
    assert refused.value.drift == "environment"
    frozen = read_experiment(out).environment
    assert frozen == record.environment
    config = trial_config(spec, task, spec.arms["control"], tmp_path, environment=frozen, container_prefix=next(iter(prefixes)))
    assert config["sandbox"]["network"]["proxy_image"] == frozen.proxy_image_id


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
    assert all(task.seed_strays() == [] for task in load_tasks())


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


def test_task_requires_affects_only_nonempty_input_digests():
    empty = load_tasks(["deliver-csv-summary"])[0]
    task = empty.model_copy(update={"requires": ["python.duckdb"]})
    assert "requires" not in empty.model_dump(mode="json")
    assert task_input_digest(empty) == "a37ade3a21a66297904a034257b5c4a39a12976a51913751e9900f1dbecb9183"
    assert task_input_digest(task) != task_input_digest(empty)
    assert task_grader_digest(task) == task_grader_digest(empty)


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


def _copy_of_task(tmp_path: Path, task_id: str = "deliver-csv-summary") -> Path:
    source = load_tasks([task_id])[0].root
    assert source is not None
    root = tmp_path / "tasks" / task_id
    shutil.copytree(source, root, ignore=shutil.ignore_patterns("__pycache__"))
    return root


def _files(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def test_the_step_limit_is_part_of_the_budget_and_of_the_agent_input(tmp_path: Path):
    # What the web UI sends. A run without a value gets the Gateway's default,
    # which stopped a real model after six calls.
    assert Budget().max_steps == 1000
    for refused in (0, 1001):
        with pytest.raises(ValidationError):
            Budget(max_steps=refused)

    root = _copy_of_task(tmp_path)
    before = load_task(root)
    _edit(root / "task.yaml", "budget: {max_steps: 200}\n")
    after = load_task(root)

    assert after.budget.max_steps == 200
    assert task_input_digest(after) != task_input_digest(before) and task_grader_digest(after) == task_grader_digest(before)


def test_a_staged_task_is_the_planned_task_and_nothing_else(tmp_path: Path):
    root = _copy_of_task(tmp_path)
    secret = tmp_path / "outside.json"
    secret.write_text('{"kept": "elsewhere"}', encoding="utf-8")
    symlink_or_skip(root / "hidden" / "linked.json", secret)
    task = load_task(root)
    # A caller may change a loaded task; the copy must be the task it passed in.
    task.turns = ["a turn that task.yaml does not hold"]
    digests = task_input_digest(task), task_grader_digest(task)

    staged = stage_task(task, tmp_path / "staged")

    assert staged.root == tmp_path / "staged" / task.id and staged.turns == task.turns
    assert (task_input_digest(staged), task_grader_digest(staged)) == digests
    # Exactly what the two digests cover: the validation fixtures stay behind.
    assert _files(staged.root) == ["hidden/expected.json", "hidden/linked.json", "probe.py", "seed/uploads/sales.csv", "task.yaml"]
    assert not (staged.root / "hidden" / "linked.json").is_symlink()

    # A change to the source after staging does not reach the copy.
    _edit(root / "hidden" / "expected.json", "\n")
    _edit(root / "seed" / "uploads" / "sales.csv", "9999,north,1,paid\n")
    assert (task_input_digest(load_task(staged.root)), task_grader_digest(load_task(staged.root))) == digests

    with pytest.raises(ValueError, match="staged once and never written over"):
        stage_task(task, tmp_path / "staged")


def test_a_task_that_changes_while_it_is_staged_leaves_no_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = _copy_of_task(tmp_path)
    task = load_task(root)
    copyfile = shutil.copyfile

    def copy_then_change(source, target):
        copyfile(source, target)
        if Path(source).name == "sales.csv":
            _edit(Path(target), "9999,north,1,paid\n")

    monkeypatch.setattr(shutil, "copyfile", copy_then_change)

    with pytest.raises(ValueError, match="changed while it was being staged"):
        stage_task(task, tmp_path / "staged")
    assert not (tmp_path / "staged" / task.id).exists()


def test_the_staged_copy_is_checked_against_the_plan_before_it_is_used(tmp_path: Path):
    task = load_task(_copy_of_task(tmp_path))
    out = tmp_path / "out"
    plan = synthetic.write_plan(out, [task])
    copy = staged_tasks_dir(out) / task.id

    loaded = load_staged_task(out, task.id, plan)
    assert loaded.root == copy and plan.tasks[task.id] == TaskDigests(input=task_input_digest(task), grader=task_grader_digest(task))

    with pytest.raises(ValueError, match="is not in the plan"):
        load_staged_task(out, "another-task", plan)
    _edit(copy / "hidden" / "expected.json", "\n")
    with pytest.raises(ValueError, match=r"changed after planning \(grader digest\)"):
        load_staged_task(out, task.id, plan)
    _edit(copy / "seed" / "uploads" / "sales.csv", "9999,north,1,paid\n")
    with pytest.raises(ValueError, match=r"changed after planning \(input and grader digest\)"):
        load_staged_task(out, task.id, plan)
    (copy / "task.yaml").write_text("turns: [", encoding="utf-8")
    with pytest.raises(ValueError, match="cannot be read"):
        load_staged_task(out, task.id, plan)
    shutil.rmtree(copy)
    with pytest.raises(ValueError, match="is missing"):
        load_staged_task(out, task.id, plan)


@pytest.mark.skipif(os.name == "nt", reason="a file name cannot hold a colon there")
def test_a_seed_file_the_gateway_would_not_store_is_reported(tmp_path: Path):
    root = _copy_of_task(tmp_path)
    (root / "seed" / "uploads" / "bad:name.csv").write_text("a,b\n", encoding="utf-8")

    problems = seed_name_problems(load_task(root))

    # The upload endpoint skips such a file and still answers with success, so
    # the digest would count a file the agent never got.
    assert len(problems) == 1 and problems[0].startswith("seed/uploads/bad:name.csv: the Gateway refuses this file name")
    assert all(seed_name_problems(task) == [] for task in load_tasks())


def _sealed_pair(tmp_path: Path, name: str = "out") -> tuple[Path, ExperimentRecord, Path, Path]:
    task = load_tasks(["deliver-csv-summary"])[0]
    out = tmp_path / name
    plan = synthetic.write_plan(out, [task])
    events = synthetic.delivery_events("summarize", ["outputs/summary.json"])
    control, treatment = (synthetic.write_trial(out, task_id=task.id, arm=arm, events=events, files={"outputs/summary.json": "{}"}) for arm in ("control", "treatment"))
    return out, plan, control, treatment


def test_execution_summary_uses_the_plan_in_the_evidence_directory(tmp_path: Path):
    out, _, control, treatment = _sealed_pair(tmp_path, "first")
    other, _, _, _ = _sealed_pair(tmp_path, "second")
    records = [TrialBundle(directory).record for directory in (control, treatment)]

    assert core.summarize_run(out, records).fingerprints == {"matched": 2, "mismatched": 0, "unavailable": 0}
    changed = records[1].model_copy(update={"assembly_fingerprint": records[0].assembly_fingerprint})
    assert core.summarize_run(out, [records[0], changed]).fingerprints == {"matched": 1, "mismatched": 1, "unavailable": 0}
    with pytest.raises(ValueError, match="different execution"):
        core.summarize_run(other, records)
    with pytest.raises(ValueError, match="No experiment plan"):
        core.summarize_run(tmp_path, records)


def test_a_synthetic_trial_of_a_planned_run_carries_the_execution_id_and_a_seal(tmp_path: Path):
    out, plan, control, treatment = _sealed_pair(tmp_path)

    assert len(plan.execution_id) == 32 and read_experiment(out) == plan
    assert {TrialBundle(directory).record.execution_id for directory in (control, treatment)} == {plan.execution_id}
    assert plan.fingerprints["control"]["deliver-csv-summary"] == TrialBundle(control).record.assembly_fingerprint != TrialBundle(treatment).record.assembly_fingerprint
    assert verify_seal(out, control, plan) is None and verify_seal(out, treatment, plan) is None
    seal = read_json(control / SEAL_FILE)
    assert (seal["execution_id"], seal["task_id"], seal["arm"], seal["rep"]) == (plan.execution_id, "deliver-csv-summary", "control", 1)
    assert sorted(seal["files"]) == ["events.jsonl", "gateway.log", "runs.json", "trial.json", "user-data.manifest.json"]

    # Evidence built by hand has no plan: no execution id, no seal, and nothing to verify.
    bare = synthetic.write_trial(tmp_path / "bare", task_id="t")
    assert TrialBundle(bare).record.execution_id is None and not (bare / SEAL_FILE).exists() and seal_digest(bare) is None
    assert verify_seal(tmp_path / "bare", bare, None) is None
    with pytest.raises(ValueError, match="has no plan"):
        seal_trial(tmp_path / "bare", bare)
    with pytest.raises(ValueError, match="is not a trial directory"):
        seal_trial(out, control / USER_DATA_DIR)


def _replace_with(source: Path):
    def change(out: Path, control: Path, treatment: Path) -> None:
        shutil.rmtree(control)
        shutil.copytree(source if source.is_absolute() else out / source, control)

    return change


def _other_execution(out: Path, control: Path, treatment: Path) -> None:
    # A second run of the same experiment: same name, same task, same arm, same repetition.
    _, _, foreign, _ = _sealed_pair(out.parent, "second")
    shutil.rmtree(control)
    shutil.copytree(foreign, control)


def _edit_plan(out: Path, control: Path, treatment: Path) -> None:
    write_json(out / EXPERIMENT_FILE, read_json(out / EXPERIMENT_FILE) | {"trials": 2})


def _link_user_data(out: Path, control: Path, treatment: Path) -> None:
    outside = out.parent / "outside"
    shutil.move(control / USER_DATA_DIR, outside)
    symlink_or_skip(control / USER_DATA_DIR, outside, target_is_directory=True)


def _link_a_file(out: Path, control: Path, treatment: Path) -> None:
    (control / RUNS_FILE).unlink()
    symlink_or_skip(control / RUNS_FILE, treatment / RUNS_FILE)


def _link_inside_user_data(out: Path, control: Path, treatment: Path) -> None:
    symlink_or_skip(control / USER_DATA_DIR / "outputs" / "more.json", out / EXPERIMENT_FILE)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda out, control, treatment: _edit(control / EVENTS_FILE, "{}\n"), "events.jsonl was changed after the trial was sealed"),
        (lambda out, control, treatment: _edit(control / TRIAL_FILE, "\n"), "trial.json was changed after the trial was sealed"),
        (lambda out, control, treatment: (control / RUNS_FILE).unlink(), "runs.json was sealed and is missing"),
        (lambda out, control, treatment: (control / STATE_FILE).write_text("{}", encoding="utf-8"), "state.json was added after the trial was sealed"),
        (lambda out, control, treatment: (control / SEAL_FILE).unlink(), "seal.json is missing"),
        (lambda out, control, treatment: (control / SEAL_FILE).write_text("[]", encoding="utf-8"), "seal.json cannot be read"),
        # The other arm's evidence, and the same trial of another run of this experiment.
        (lambda out, control, treatment: _replace_with(treatment)(out, control, treatment), "sealed as deliver-csv-summary/treatment/1, and lies in deliver-csv-summary/control/1"),
        (_other_execution, "sealed by execution"),
        (_edit_plan, "experiment.json was changed after the trial was sealed"),
        (_link_user_data, "user-data holds a symbolic link"),
        (_link_inside_user_data, "user-data holds a symbolic link (user-data/outputs/more.json)"),
        (_link_a_file, "a symbolic link stands in for runs.json"),
    ],
)
def test_a_seal_does_not_hold_for_evidence_that_was_changed_or_moved(tmp_path: Path, change, reason: str):
    out, plan, control, treatment = _sealed_pair(tmp_path)

    change(out, control, treatment)

    found = verify_seal(out, control, read_experiment(out))
    assert found is not None and reason in found
    # The other trial was not touched; only a change to the plan reaches it.
    assert (verify_seal(out, treatment, read_experiment(out)) is None) == (change is not _edit_plan)


def test_sealing_again_makes_a_seal_that_an_earlier_grade_does_not_name(tmp_path: Path):
    out, plan, control, _ = _sealed_pair(tmp_path)
    before = seal_digest(control)
    assert before == hashlib.sha256((control / SEAL_FILE).read_bytes()).hexdigest()

    _edit(control / EVENTS_FILE, "{}\n")
    seal_trial(out, control)

    # ``run`` seals once, at the end. Whatever seals again covers the files as
    # they are now, and a grade made of the earlier evidence carries the earlier digest.
    assert verify_seal(out, control, plan) is None and seal_digest(control) != before


def test_a_sealed_trial_that_lost_its_record_is_still_listed(tmp_path: Path):
    out, plan, control, treatment = _sealed_pair(tmp_path)

    (control / TRIAL_FILE).unlink()

    # It ran, so it must not read as a trial that never started; its seal says what is wrong with it.
    assert [bundle.directory for bundle in iter_trials(out)] == [control, treatment]
    assert verify_seal(out, control, plan) == "trial.json was sealed and is missing"
    assert stray_trial_directories(out) == []


def test_a_sealed_trial_cannot_be_checked_once_its_plan_is_gone(tmp_path: Path):
    out, plan, control, _ = _sealed_pair(tmp_path)

    (out / EXPERIMENT_FILE).unlink()

    assert read_experiment(out) is None
    assert "names a plan and out/experiment.json is missing" in (verify_seal(out, control, None) or "")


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
    assert [event["event_type"] for event in failed] == ["run.start", "llm.human.input", "llm.error", "run.delivery", "run.end", "run.terminal"]
    assert failed[-2]["metadata"]["status"] == "error"
    assert failed[2]["metadata"]["error_type"] == "RateLimitError" and failed[-1]["content"] == {"status": "error"}

    cancelled = synthetic.cancelled_events("p")
    assert [event["event_type"] for event in cancelled] == ["run.start", "llm.human.input", "run.error", "run.error", "run.delivery", "run.end", "run.terminal"]
    assert cancelled[-2]["metadata"]["status"] == "interrupted"
    assert cancelled[2]["metadata"] == {"error_type": "CancelledError"} and cancelled[-1]["content"] == {"status": "interrupted"}

    # A tool approval that nobody answers, as a real trial with ``hitl_approval`` on left it.
    paused = synthetic.approval_pause_events("p")
    assert [event["event_type"] for event in paused] == ["run.start", "llm.human.input", "llm.ai.response", "run.error", "run.delivery", "run.terminal"]
    assert paused[3]["metadata"] == {"error_type": "GraphInterrupt"} and "'kind': 'hitl_approval'" in paused[3]["content"]
    assert paused[-2]["content"]["presented"] == 0 and paused[-1]["content"] == {"status": "waiting_for_input"}
    assert synthetic.run_record(paused, status="waiting_for_input")["status"] == "waiting_for_input"
    state = synthetic.approval_pause_state("p")
    assert state["next"] == ["tools"] and state["tasks"][0]["interrupts"][0]["value"]["kind"] == "hitl_approval"
    assert state["tasks"][0]["interrupts"][0]["value"]["actions"][0]["tool_call_id"] == paused[2]["content"]["tool_calls"][0]["id"]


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
    # Metrics that nothing filled in are no measurement: a row without them must not read as a complete cost of zero.
    assert graded.metrics.total_tokens == 0 and graded.metrics.usage_complete is False
    assert (graded.execution_id, graded.seal_sha256) == (None, None)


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
        name="demo",
        execution_id="0" * 32,
        declared_lever="tool_search.enabled",
        spec=EXPERIMENT,
        spec_sha256="0" * 64,
        tasks={"t": TaskDigests(input="a", grader="b")},
        trials=1,
        model={"name": "scripted"},
        started_at="2026-01-01T00:00:00Z",
    )
    write_json(tmp_path / EXPERIMENT_FILE, record)
    assert read_experiment(tmp_path) == record

    # A plan of the version before this one has no execution id, so nothing
    # would tie its trials to it. Neither spelling of that is read.
    for older in ({"schema_version": 1}, {"execution_id": None}):
        write_json(tmp_path / EXPERIMENT_FILE, record.model_dump(mode="json") | older)
        with pytest.raises(ValueError, match="not an experiment record this version can read"):
            read_experiment(tmp_path)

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
    assert "1 unscored" in captured.out and "blocked" in captured.out and "not a trial directory" not in captured.out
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


@pytest.mark.parametrize(
    "text",
    [
        "turns: [",
        "turns:\n- - tool_calls: [{args: {}}]\n",
        "turns:\n- - tool_calls: [{name: '', args: {}}]\n",
        "turns:\n- - tool_calls: [{name: write_file, args: [1]}]\n",
        "turns:\n- - tool_calls: []\n",
        "turns:\n- - tool_calls: write_file\n",
        "turns:\n- - text: {a: 1}\n",
    ],
)
def test_a_script_that_cannot_be_played_is_refused_when_it_is_loaded(tmp_path: Path, text: str):
    # Each of these used to load. The first raised a YAML error; the others
    # failed inside the run, at the step, and the trial was graded as a failure of the agent.
    script = tmp_path / "script.yaml"
    script.write_text(text, encoding="utf-8")

    with pytest.raises(ScriptFault, match="script.yaml"):
        load_script(script)
    with pytest.raises(ScriptFault, match="cannot be read"):
        load_script(tmp_path / "missing.yaml")


def test_every_committed_script_loads():
    from scripts.benchmark.agent_tasks.core.spec import EXPERIMENTS_DIR, SCRIPTS_DIR

    experiments = sorted(EXPERIMENTS_DIR.glob("*.yaml"))
    assert [path.stem for path in experiments] == ["compaction-observation", "smoke", "system-prompt-stability"]
    task_ids = {task.id for task in load_tasks()}
    assert {task.id for path in experiments for task in load_experiment(path).load_tasks()} == task_ids
    scripts = sorted(SCRIPTS_DIR.glob("*.yaml"))
    assert {path.stem for path in scripts} == task_ids
    assert all(load_script(path) for path in scripts)


def test_run_exits_nonzero_when_no_trial_got_past_the_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    # A caller that reads only the exit code must not take a run in which nothing ran for a result.
    outcomes = iter([["harness_error", "harness_error"], ["harness_error", "completed"], []])

    def run(spec, tasks, *, out, live, progress):
        return [TrialBundle(synthetic.write_trial(out, task_id=tasks[0].id, rep=index, status=status)).record for index, status in enumerate(next(outcomes), 1)]

    monkeypatch.setattr(core, "run_experiment", run)

    assert cli.main(["run", "smoke", "--out", str(tmp_path / "all")]) == 1
    assert "every trial failed in the harness" in capsys.readouterr().err
    assert cli.main(["run", "smoke", "--out", str(tmp_path / "some"), "--json"]) == 0
    result = capsys.readouterr()
    summary = json.loads(result.out)
    assert result.err == "" and summary["overall"]["completed"] == summary["overall"]["harness_error"] == 1
    assert cli.main(["run", "smoke", "--out", str(tmp_path / "none")]) == 0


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
    # Grading reads the tasks the plan staged, unless the caller names fixed ones.
    assert parser.parse_args(["grade", "x"]).tasks is None
    assert parser.parse_args(["grade", "x", "--tasks", "fixed"]).tasks == Path("fixed").resolve()
    assert parser.parse_args(["grade", "x", "--json"]).json
    assert parser.parse_args(["grade", "x", "--verbose"]).verbose
    with pytest.raises(SystemExit) as usage:
        parser.parse_args(["grade", "x", "--json", "--verbose"])
    assert usage.value.code == 2


def test_agent_task_guides_are_paired_and_reachable():
    backend = Path(__file__).resolve().parents[1]
    root = backend / "scripts/benchmark/agent_tasks"
    docs = root / "docs"
    english = {path.name for path in (docs / "en").glob("*.md")}
    chinese = {path.name for path in (docs / "cn").glob("*.md")}
    assert {"arch.md", "quick-start.md"} <= english == chinese

    def links(path: Path) -> set[Path]:
        targets = set()
        for href in re.findall(r"\]\(([^()\s]+)\)", path.read_text(encoding="utf-8")):
            if href.startswith(("#", "https://", "http://", "mailto:")):
                continue
            target = (path.parent / href.split("#", 1)[0]).resolve()
            assert target.is_relative_to(backend.parent) and target.exists(), (path, href)
            targets.add(target)
        return targets

    def examples(path: Path) -> list[tuple[str, str]]:
        return re.findall(r"^```(sh|bash|python|json|yaml)\n(.*?)^```$", path.read_text(encoding="utf-8"), re.M | re.S)

    index = root / "README.md"
    topics = links(index)
    assert index in links(backend / "docs/AGENT_TASKS.md")
    for name in sorted(english):
        en, cn = docs / "en" / name, docs / "cn" / name
        assert {en, cn} <= topics, name
        assert {index, cn} <= links(en), en
        assert {index, en} <= links(cn), cn
        assert examples(en) == examples(cn), name

    for guide in root.rglob("AGENTS.md"):
        links(guide)


def test_help_names_each_json_document_and_every_example_parses(capsys: pytest.CaptureFixture[str]):
    import shlex

    from scripts.benchmark.agent_tasks.cli.parser import GRADE_EPILOG, REPORT_EPILOG

    parser = build_parser()
    for command in ("plan", "run", "grade", "report", "pipeline"):
        with pytest.raises(SystemExit):
            parser.parse_args([command, "--help"])
        text = " ".join(capsys.readouterr().out.split())
        # Each mode keeps its own machine document, and the help says which one a flag prints.
        assert "--json" in text and ("archive events" in text or '"events": [...]' in text), command
    values = {"DIR": "out", "RUN": "root/runs/" + "a" * 32, "ROOT": "root", "G": "b" * 32, "T": "fixed"}
    examples = [line.split("  ")[1] for line in (GRADE_EPILOG + REPORT_EPILOG).splitlines() if line.startswith(("  grade ", "  report "))]
    assert len(examples) == 15
    for example in examples:
        parser.parse_args([values.get(word, word) for word in shlex.split(example)])
    # Exercise the published commands with the real parser, without executing any of them.
    backend = Path(__file__).resolve().parents[1]
    root = backend / "scripts/benchmark/agent_tasks"
    commands = set()
    for doc in (backend / "docs/AGENT_TASKS.md", root / "README.md", *sorted((root / "docs").glob("*/*.md"))):
        for line in doc.read_text(encoding="utf-8").splitlines():
            if not line.startswith("PYTHONPATH=") or " python -m " not in line:
                continue
            module, *args = shlex.split(line.split(" python -m ", 1)[1].split(" > ", 1)[0])
            if module in {"scripts.benchmark.agent_tasks", "support.agent_tasks_offline"}:
                if "--help" in args:
                    with pytest.raises(SystemExit) as help_exit:
                        parser.parse_args(args)
                    assert help_exit.value.code == 0, line
                    continue
                parsed = parser.parse_args(args)
                commands.add(parsed.command)
                if parsed.command == "pipeline":
                    assert parsed.batch and parsed.archive, line
    assert {"validate-tasks", "plan", "run", "grade", "report", "pipeline"} <= commands
    # Several machine or display modes at once are refused, as before.
    for argv in (["report", "x", "--json", "--markdown"], ["report", "x", "--verbose", "--markdown"]):
        with pytest.raises(SystemExit):
            parser.parse_args(argv)
    capsys.readouterr()


def test_ordinary_diagnostics_keep_field_paths_and_types_but_no_value(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    from scripts.benchmark.agent_tasks.core.diagnostics import CLEANUP_UNCONFIRMED, MISSING_CAPABILITY, PREFLIGHT_FAILED, PROBE_CLEANUP_UNCONFIRMED, controlled_reason, safe_message
    from scripts.benchmark.agent_tasks.core.spec import PlanRefused

    secret, named = "sk-made-up-0123456789abcdef", "api_key_0123456789abcdef"
    data = yaml.safe_load(core.resolve_experiment("smoke").read_text(encoding="utf-8"))
    data["trials"] = secret
    data[named] = secret
    data["arms"]["treatment"]["config"] = secret
    leaky = tmp_path / "leaky.yaml"
    leaky.write_text(yaml.safe_dump(data), encoding="utf-8")
    broken = tmp_path / "broken.yaml"
    broken.write_text(f"name: x\ntrials: [{secret}\n", encoding="utf-8")
    for argv in (["plan", str(leaky)], ["run", str(leaky), "--out", str(tmp_path / "out")], ["plan", str(broken)]):
        assert cli.main(argv) == 2
        terminal = capsys.readouterr()
        assert secret not in terminal.out + terminal.err and named not in terminal.out + terminal.err
        assert "Traceback" not in terminal.err
    assert not (tmp_path / "out").exists()
    with pytest.raises(ValidationError) as caught:
        core.load_experiment(leaky)
    assert safe_message(caught.value) == "invalid input (ValidationError): trials int_parsing; arms.*.config dict_type; * extra_forbidden"
    # A wrapping error keeps the safe form of the validation error it was raised from.
    try:
        raise ValueError(f"{caught.value}; the run stops here") from caught.value
    except ValueError as wrapped:
        assert safe_message(wrapped).startswith("invalid input (ValidationError): trials int_parsing")
    # A harness message that names its file and line without quoting the error is kept.
    try:
        raise ValueError("grades.jsonl line 2 is not a valid grade row") from caught.value
    except ValueError as named:
        assert safe_message(named) == "grades.jsonl line 2 is not a valid grade row"
    with pytest.raises(ValueError) as unreadable:
        core.load_experiment(broken)
    assert safe_message(unreadable.value) == f"{broken} is not valid YAML (ParserError) at line 3"
    # Harness failures that a reader must recognize get a fixed reason, never the rest of their message.
    cases = {
        "environment cleanup unconfirmed, stopping before the next trial": CLEANUP_UNCONFIRMED,
        "Docker cleanup incomplete": CLEANUP_UNCONFIRMED,
        "cannot confirm Docker probe cleanup for deerflow.bench_probe=x": PROBE_CLEANUP_UNCONFIRMED,
        "unsupported tasks; t requires missing capabilities: secret-cap": MISSING_CAPABILITY,
        "Docker preflight failed for capability python": PREFLIGHT_FAILED,
        "identical settings": None,
    }
    for message, reason in cases.items():
        assert controlled_reason(PlanRefused(message)) == reason


@pytest.mark.parametrize("first", [None, "Reading grades"])
def test_progress_opens_with_the_stage_of_its_command(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], first: str | None):
    from scripts.benchmark.agent_tasks.cli.presentation.progress import Progress

    # A pipe gets one plain line per stage. The first one is there before any work starts.
    with Progress(enabled=True) if first is None else Progress(enabled=True, first=first):
        assert capsys.readouterr().err == f"{first or 'Loading experiment and tasks'}\n"
    assert capsys.readouterr() == ("", "")
    with Progress(enabled=False, first="Reading grades"):
        pass
    assert capsys.readouterr() == ("", "")


def test_each_controlled_reason_is_tied_to_the_message_its_raise_site_composes():
    """``controlled_reason`` matches the start of harness messages, so a reworded raise would lose its reason silently."""
    from scripts.benchmark.agent_tasks.core.diagnostics import CLEANUP_UNCONFIRMED, PREFLIGHT_FAILED, PROBE_CLEANUP_UNCONFIRMED, controlled_reason
    from scripts.benchmark.agent_tasks.core.spec import ROOT

    def raised(relative: str) -> list[str]:
        """The literal start of every message that the module raises."""
        starts = []
        for node in ast.walk(ast.parse((ROOT / relative).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and node.exc.args:
                first = node.exc.args[0]
                while isinstance(first, ast.BinOp):
                    first = first.left
                if isinstance(first, ast.JoinedStr) and first.values and isinstance(first.values[0], ast.Constant):
                    first = first.values[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    starts.append(first.value)
        return starts

    reasons = [controlled_reason(ValueError(start)) for start in raised("runtime/environments/aio_docker.py")]
    # Of the Docker environment: the cleanup of a trial, the cleanup of the preflight probe and three preflight failures.
    assert (reasons.count(CLEANUP_UNCONFIRMED), reasons.count(PROBE_CLEANUP_UNCONFIRMED), reasons.count(PREFLIGHT_FAILED)) == (1, 1, 3)
    assert [controlled_reason(ValueError(start)) for start in raised("runtime/process.py")].count(CLEANUP_UNCONFIRMED) == 1
    assert any(start == "unsupported tasks; " for start in raised("core/plan.py"))


def test_a_probe_cleanup_that_cannot_be_confirmed_points_to_the_probe_and_not_to_a_trial(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    from types import SimpleNamespace

    from scripts.benchmark.agent_tasks.cli.commands import failure
    from scripts.benchmark.agent_tasks.core.diagnostics import PROBE_CLEANUP_UNCONFIRMED, controlled_reason
    from scripts.benchmark.agent_tasks.core.spec import PlanRefused
    from scripts.benchmark.agent_tasks.runtime.environments import aio_docker

    def docker(endpoint: str, *args: str) -> str:
        if args[0] == "run":
            raise subprocess.TimeoutExpired("docker", 30)
        # The lookup of the probe container fails too, so nothing confirms that it is gone.
        raise subprocess.CalledProcessError(1, "docker")

    monkeypatch.setattr(aio_docker, "_docker", docker)
    monkeypatch.setattr(aio_docker, "probe_command", lambda profile: ["true"])
    with pytest.raises(PlanRefused) as refused:
        aio_docker._run_probe("unix:///nowhere", SimpleNamespace(cpus=1, memory="1g", image_id="sha256:" + "0" * 64))
    assert controlled_reason(refused.value) == PROBE_CLEANUP_UNCONFIRMED
    failure("error: ", refused.value)
    shown = capsys.readouterr().err
    # A plan's preflight has no trial yet: the hint names the probe, never a trial's receipt or log.
    assert "No trial ran" in shown and "deerflow.bench_probe" in shown
    assert "environment.json" not in shown and "gateway.log" not in shown


def test_a_number_is_shown_only_as_the_index_of_a_declared_sequence(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """An author can write a number as a key. Only an index below a declared list is a position."""
    from scripts.benchmark.agent_tasks.core.diagnostics import safe_message

    def definition(name: str, change) -> Path:
        data = yaml.safe_load(core.resolve_experiment("smoke").read_text(encoding="utf-8"))
        change(data)
        path = tmp_path / f"{name}.yaml"
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return path

    cases = {
        "top": (lambda data: data.__setitem__(987654321, 99), "* invalid_key"),
        "mapping": (lambda data: data["model"].__setitem__(424242, "x"), "model.*.* string_type"),
        "model": (lambda data: data.__setitem__("evidence", {31337: 1}), "evidence.* invalid_key"),
        "index": (lambda data: data.__setitem__("evidence", {"required": ["a", 7]}), "evidence.required.1 string_type"),
    }
    for name, (change, expected) in cases.items():
        with pytest.raises(ValidationError) as caught:
            core.load_experiment(definition(name, change))
        assert safe_message(caught.value) == f"invalid input (ValidationError): {expected}"
    # Both layouts, and every file that the archive writes for the refused pipeline.
    numbered = definition("numbered", cases["top"][0])
    root = tmp_path / "archive"
    for argv in (["plan", str(numbered)], ["pipeline", str(numbered), "--archive", str(root), "--batch", "smoke"]):
        assert cli.main(argv) == 2
        terminal = capsys.readouterr()
        assert "987654321" not in terminal.out + terminal.err and "invalid_key" in terminal.err
    written = [path for path in root.rglob("*") if path.is_file()]
    assert written and all("987654321" not in path.read_text(encoding="utf-8") for path in written)
    # The items of a declared list can be mappings: a number below an index is a key again.
    from scripts.benchmark.agent_tasks.core.checks import ProbeContext

    with pytest.raises(ValidationError) as nested:
        ProbeContext.model_validate({"events": [{823746: "marker"}]})
    assert "823746" not in safe_message(nested.value) and "events.0.*" in safe_message(nested.value)
    # A wrapper that lists the raw paths of a validation error keeps its words and loses the keys.
    record = tmp_path / "record"
    synthetic.write_plan(record, core.load_tasks(["deliver-csv-summary"]))
    plan = json.loads((record / "experiment.json").read_text(encoding="utf-8"))
    plan["turn_plans"] = {"ReviewPrivateTurn": [0, 1]}
    plan["materials"] = {"ReviewPrivateArm": [0]}
    (record / "experiment.json").write_text(json.dumps(plan), encoding="utf-8")
    (record / "grades.jsonl").write_text("", encoding="utf-8")
    for command in ("grade", "report"):
        assert cli.main([command, str(record)]) != 0
        shown = capsys.readouterr().err
        assert "is not an experiment record this version can read" in shown and "turn_plans.*.*: model_type" in shown and "materials.*.*: model_type" in shown
        assert "ReviewPrivate" not in shown
    # A key can spell a word of the message, a part of the file name, an error type or nothing at all.
    # Only the list of paths changes: the file and the words around it stay as the harness wrote them.
    good = plan | {"turn_plans": {}, "materials": {}}
    for key in ("experiment", "record", "a", "json", "extra_forbidden", "", "tasks"):
        (record / "experiment.json").write_text(json.dumps(good | ({"tasks": {"experiment": 0}} if key == "tasks" else {key: "dummy"})), encoding="utf-8")
        with pytest.raises(ValueError) as unreadable:
            read_experiment(record)
        raw, shown = str(unreadable.value), safe_message(unreadable.value)
        before, _, rest = raw.partition(" (")
        assert shown.startswith(before + " (") and shown.endswith(rest.rpartition(")")[2]) and str(record / "experiment.json") in shown, (key, shown)
        assert shown.endswith("Plan and run the experiment again.")
        assert ("tasks.*: " if key == "tasks" else "*: extra_forbidden") in shown, (key, shown)
    # A message that lists no path passes unchanged, whatever the keys of the error behind it spell.
    with pytest.raises(ValidationError) as cause:
        ProbeContext.model_validate({"local": 1, "a": 2, "": 3, "environment": 4})
    for words in ("invalid environment profile local-files-v1", "grades.jsonl line 2 is not a valid grade row"):
        try:
            raise ValueError(words) from cause.value
        except ValueError as wrapper:
            assert safe_message(wrapper) == words
    # A position inside a declared list of tuples is a position. Below a list of mappings a number is a key.
    wrong = good | {"comparison": {"version": 2, "kind": "config", "differences": ["a.b"], "order": [["task", "control", 0], ["task", "treatment", "not-an-ordinal"]]}}
    (record / "experiment.json").write_text(json.dumps(wrong), encoding="utf-8")
    assert cli.main(["grade", str(record)]) != 0
    assert "comparison.order.1.2: int_parsing" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["plan", "smoke"], "Plan interrupted."),
        (["run", "smoke", "--out", "x"], "interrupted; the trials that did not run have no record"),
        (["grade", "x"], "Grade interrupted."),
        (["report", "x"], "Report interrupted."),
        (["validate-tasks"], "Validate-tasks interrupted."),
    ],
)
def test_an_interrupt_that_no_command_reported_names_the_command(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str], message: str):
    from scripts.benchmark.agent_tasks.cli import commands

    def interrupted(args):
        raise KeyboardInterrupt

    monkeypatch.setattr(commands, argv[0].replace("-", "_"), interrupted)

    assert cli.main(argv) == 130
    assert capsys.readouterr() == ("", message + "\n")


def test_a_summary_table_keeps_labels_left_and_figures_right():
    from scripts.benchmark.agent_tasks.cli.presentation.formatting import table

    rendered = table(["Arm", "Passed", "Failed"], [["control", "10", "2"], ["treatment", "9", "13"], ["a\nb", "1", "0"]])

    assert rendered.splitlines() == [
        "  Arm        Passed  Failed",
        "  control        10       2",
        "  treatment       9      13",
        # A label from a config or a path stays on its line.
        "  a?b             1       0",
    ]
    # A column of words reads from the left, like the labels.
    assert table(["Task", "Rep", "reason"], [["a", "10", "blocked"], ["bcd", "2", "no trial"]], text=(2,)).splitlines() == [
        "  Task  Rep  reason",
        "  a      10  blocked",
        "  bcd     2  no trial",
    ]


def test_both_layouts_take_paths_and_next_commands_from_one_rule(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    from scripts.benchmark.agent_tasks.cli.presentation.locations import Locations, short
    from scripts.benchmark.agent_tasks.core.archive import VERSION

    design, grade, report = "a" * 32, "b" * 32, "c" * 32
    out = tmp_path / "it's an output"
    ordinary = Locations.detect(out)
    assert ordinary == Locations(out=out) and not ordinary.archived and ordinary.index is None
    assert ordinary.design == ordinary.run == ordinary.grade == ordinary.report == out
    assert (ordinary.plan_file, ordinary.grades_file, ordinary.report_markdown) == (out / "experiment.json", out / "grades.jsonl", out / "report.md")
    # A path is quoted for a shell, and the experiment keeps the order that the old summary printed.
    assert ordinary.run_command("smoke", live=True) == "run smoke --live --out NEW_DIR"
    assert ordinary.grade_command() == """grade '""" + str(out).replace("'", """'"'"'""") + "'"
    assert ordinary.report_command().startswith("report '")
    assert Locations().grade_command() is None and Locations().plan_file is None

    root = tmp_path / "archive"
    run = root / "runs" / design
    # Only an archive whose index names the design holds the run. A directory that merely looks like one is an ordinary output.
    assert Locations.detect(run) == Locations(out=run)
    run.mkdir(parents=True)
    for stray in ("{}", "not json", json.dumps({"version": VERSION, "entries": [{"stage": "plan", "id": "d" * 32}]})):
        (root / "index.json").write_text(stray, encoding="utf-8")
        assert Locations.detect(run) == Locations(out=run)
        # The ordinary commands follow the same rule: they answer for an ordinary directory and name no archive.
        for command in ("grade", "report"):
            assert cli.main([command, str(run)]) == 2
            assert "--archive" not in capsys.readouterr().err
    for entry in ({"stage": "plan", "id": design}, {"stage": "run", "id": "e" * 32, "run": design}):
        (root / "index.json").write_text(json.dumps({"version": VERSION, "entries": [entry]}), encoding="utf-8")
        assert Locations.detect(run) == Locations(root=root, design_id=design)
    assert Locations.detect(root / "runs" / "not-an-id") == Locations(out=root / "runs" / "not-an-id")
    where = Locations(root=root, design_id=design, grade_id=grade, report_id=report)
    assert (where.design, where.run, where.index) == (root / "designs" / design, run, root / "index.md")
    assert (where.grades_file, where.report_json) == (root / "grades" / grade / "grades.jsonl", root / "reports" / report / "report.json")
    assert where.run_command("smoke") == f"run smoke --from-plan {root}/designs/{design}"
    assert where.grade_command() == f"grade {run} --archive {root}"
    assert where.report_command() == f"report {run} --archive {root} --grade-id {grade}"
    # A step that the layout cannot name yet has no command; an invalid ID is never pasted into one.
    unfinished = Locations(root=root, design_id=design, grade_id="../x")
    assert unfinished.report_command() is None and unfinished.grade is None and unfinished.report is None
    assert Locations(root=root).run_command("smoke") is None and Locations(root=root).grade_command() is None
    assert (short(design), short("../x"), short(None)) == ("aaaaaaaa", "?", "?")


def test_summary_keeps_private_settings_and_dynamic_keys_out_of_the_terminal():
    from scripts.benchmark.agent_tasks.cli.presentation.experiment import setting
    from scripts.benchmark.agent_tasks.cli.presentation.formatting import next_command

    for patch in ({"PRIVATE-HEADER": "PRIVATE-VALUE"}, "PRIVATE-VALUE"):
        arms = {"control": {}, "treatment": {"context": {"options": patch}}}
        spec = ExperimentSpec.model_validate(EXPERIMENT | {"declared_lever": "options", "arms": arms})
        text = setting(spec)
        assert "context.options" in text and "PRIVATE" not in text and "control=inherited" in text
    # A command with a substituted control character would point somewhere else.
    assert "agent_tasks" not in next_command("grade 'out\nsecond line'")


def test_comparison_v1_round_trips_without_inventing_a_policy(tmp_path: Path):
    # This payload is independent of today's plan writer, including field order.
    data = {
        "schema_version": 2,
        "name": "demo",
        "execution_id": "0" * 32,
        "declared_lever": "tool_search.enabled",
        "spec": EXPERIMENT,
        "spec_sha256": "0" * 64,
        "tasks": {"t": {"input": "a", "grader": "b"}},
        "scripts": {},
        "fingerprints": {"control": {"t": "left"}, "treatment": {"t": "right"}},
        "trials": 1,
        "model": {"name": "scripted"},
        "git_head": None,
        "git_diff_sha256": None,
        "descriptor_diff": ["effective_policies.deferred_tools"],
        "started_at": "2026-01-01T00:00:00Z",
        "comparison": {"version": 1, "kind": "config", "differences": ["tool_search.enabled"], "order": [["t", "control", 1], ["t", "treatment", 1]]},
    }
    original = (json.dumps(data, indent=2) + "\n").encode()
    path = tmp_path / EXPERIMENT_FILE
    path.write_bytes(original)
    record = read_experiment(tmp_path)
    assert record.model_dump(mode="json") == data
    assert record.comparison.policy is None
    write_json(tmp_path / "copy.json", record)
    assert (tmp_path / "copy.json").read_bytes() == path.read_bytes() == original
    # Some diagnostic records were readable even though the report rejected the pair.
    from scripts.benchmark.agent_tasks.core.comparison import pair_reason

    same = ExperimentRecord.model_validate(data | {"fingerprints": {arm: {"t": "same"} for arm in ("control", "treatment")}})
    assert pair_reason(same.comparison, "same", "same") == "identical_assembly"
    for bad in ({"version": True}, {"policy": None}, {"policy": {}}, {"version": 2}, {"version": 99}):
        with pytest.raises(ValueError):
            ExperimentRecord.model_validate(data | {"comparison": data["comparison"] | bad})


def test_frozen_v2_plan_and_seal_are_read_without_rewriting(tmp_path: Path):
    """Synthetic bytes frozen at 3ee9d0e09, independent of today's serializers."""
    directory = tmp_path / "trials/deliver-csv-summary/control/1"
    directory.mkdir(parents=True)
    files = {
        "experiment.json": """{
  "schema_version": 2,
  "name": "synthetic",
  "execution_id": "c07b459ae7804d559b77ff95464bbaac",
  "declared_lever": "tool_search.enabled",
  "spec": {
    "name": "synthetic",
    "declared_lever": "tool_search.enabled",
    "trials": 1,
    "tasks": [
      "deliver-csv-summary"
    ]
  },
  "spec_sha256": "d3cc603a03829afbbfc1d393d6bf2d19e9fedaea34e34b03005ed651e4b87aac",
  "tasks": {
    "deliver-csv-summary": {
      "input": "a37ade3a21a66297904a034257b5c4a39a12976a51913751e9900f1dbecb9183",
      "grader": "6cb3e7ea0dfc3ea63425126de7bc2ea7924b5a616400082b743107db632f19ac"
    }
  },
  "scripts": {},
  "fingerprints": {
    "control": {
      "deliver-csv-summary": "0fcd568a5cb9bdb4677b69354b11ee415af8f784519cff3da49a26f84eaee7f2"
    },
    "treatment": {
      "deliver-csv-summary": "60c411b2baec2ab58d4494dd7a1efcec94ed33e8737a24a920ab58a59284208d"
    }
  },
  "trials": 1,
  "model": {
    "name": "synthetic-model"
  },
  "git_head": null,
  "git_diff_sha256": null,
  "descriptor_diff": [
    "tool_search.enabled"
  ],
  "started_at": "2026-01-01T00:00:00+00:00"
}
""",
        "trials/deliver-csv-summary/control/1/events.jsonl": "",
        "trials/deliver-csv-summary/control/1/gateway.log": "",
        "trials/deliver-csv-summary/control/1/runs.json": "[]\n",
        "trials/deliver-csv-summary/control/1/seal.json": """{
  "schema_version": 2,
  "execution_id": "c07b459ae7804d559b77ff95464bbaac",
  "experiment_sha256": "289c3a72ce88089edfe1508919f4e2b0faf140c3c15b347293ba10ce4067ac51",
  "task_id": "deliver-csv-summary",
  "arm": "control",
  "rep": 1,
  "files": {
    "trial.json": "68a157735b2f5c415c2198eb0e0b5d0940f2c5287026a020d268b3d1c3e34df3",
    "runs.json": "37517e5f3dc66819f61f5a7bb8ace1921282415f10551d2defa5c3eb0985b570",
    "events.jsonl": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "user-data.manifest.json": "6ac91cab38eae269a4e6457275b3b956f615a7df03de4b1ce88f44b8110efc30",
    "gateway.log": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
  }
}
""",
        "trials/deliver-csv-summary/control/1/trial.json": """{
  "schema_version": 2,
  "experiment": "synthetic",
  "execution_id": "c07b459ae7804d559b77ff95464bbaac",
  "task_id": "deliver-csv-summary",
  "arm": "control",
  "rep": 1,
  "order": 0,
  "status": "completed",
  "error": null,
  "exit_code": 0,
  "thread_id": null,
  "run_ids": [],
  "interaction": "interactive",
  "model_name": "synthetic-model",
  "assembly_fingerprint": "0fcd568a5cb9bdb4677b69354b11ee415af8f784519cff3da49a26f84eaee7f2",
  "budget": {
    "wall_seconds": 600,
    "max_tokens": null,
    "max_steps": 1000
  },
  "redacted_files": [],
  "started_at": "2026-01-01T00:00:00+00:00",
  "finished_at": "2026-01-01T00:00:00+00:00",
  "wall_seconds": 12.5
}
""",
        "trials/deliver-csv-summary/control/1/user-data.manifest.json": '{\n  "files": []\n}\n',
    }
    for name, content in files.items():
        (tmp_path / name).write_bytes(content.encode())
    plan = read_experiment(tmp_path)
    assert plan is not None and plan.execution_id == "c07b459ae7804d559b77ff95464bbaac"
    assert verify_seal(tmp_path, directory, plan) is None
    assert next(iter_trials(tmp_path)).record.execution_id == plan.execution_id
    assert all((tmp_path / name).read_bytes() == content.encode() for name, content in files.items())


def test_evidence_requests_change_grader_only_and_survive_staging(tmp_path: Path):
    task = load_tasks(["deliver-csv-summary"])[0]
    before = task.model_dump(mode="json")
    assert "evidence" not in before and "requires" not in before["checks"][0]
    before["checks"][0]["requires"] = ["run_events.v1"]
    before["evidence"] = {"optional": ["model_requests.v1"]}
    requested = TaskSpec.model_validate(before)
    requested.root = task.root
    assert task_input_digest(requested) == task_input_digest(task)
    assert task_grader_digest(requested) != task_grader_digest(task)
    staged = stage_task(requested, tmp_path)
    assert staged.checks[0].requires == ["run_events.v1"]
    assert "requires" not in staged.checks[0].params
    assert staged.evidence.optional == ["model_requests.v1"]
    with pytest.raises(ValidationError):
        ExperimentSpec.model_validate(EXPERIMENT | {"evidence": {"use": "unapproved.module:install"}})


def test_request_stability_is_a_task_label_with_the_existing_evidence_contract():
    check = {"id": "stable", "kind": "python", "fn": "probe:stable", "requires": ["model_requests.v1", "conversation_state.v1"]}
    data = {"id": "stable", "type": "request_stability", "turns": ["Use the tool."], "checks": [check]}
    task = TaskSpec.model_validate(data)
    assert task.type == "request_stability"
    assert task.checks[0].requires == check["requires"]
    with pytest.raises(ValidationError):
        TaskSpec.model_validate(data | {"type": "unknown_stability"})


def _old_format_evidence():
    from scripts.benchmark.agent_tasks.core.evidence import CallIdentity, EvidenceRequirement, LoadedObserver, ManifestEntry, ObservationManifest, ObservationRecord, ProviderDescriptor, TrialIdentity, native_providers, resolve_evidence

    observer = ProviderDescriptor(name="fixture:model-requests", version="1", kind="observer", provides=("model_requests.v1",), digest="ab" * 32, placement="model_physical", params={"markers": {"m": "## M"}}, approved=True)
    plan = resolve_evidence([EvidenceRequirement(evidence="model_requests.v1", requested_by="task/check"), EvidenceRequirement(evidence="run_events.v1", requested_by="designer", required=False)], [*native_providers(), observer])
    trial = TrialIdentity(execution_id="0" * 32, task_id="task", arm="control", rep=1)
    facts = {"messages": [], "system_sha256": None, "system_blocks": 0, "tools_sha256": "cd" * 32, "tool_names": [], "markers": {}, "tokens": None}
    record = ObservationRecord(evidence="model_requests.v1", provider=observer.name, seq=1, trial=trial, call=CallIdentity(run_id="run-1", turn=1, caller="lead", logical_call=1, attempt=1, placement="model_physical"), facts=facts)
    entry = ManifestEntry(evidence="model_requests.v1", provider=observer.name, status="complete", records=1, file="model_requests.v1.jsonl", sha256="ef" * 32, bytes=10)
    manifest = ObservationManifest(trial=trial, evidence_plan_sha256=plan.digest, observers=(LoadedObserver(identity=observer.identity(), assemblies=1),), entries=(entry,), run_ids=("run-1",))
    return observer, plan, record, manifest


def test_evidence_that_existed_before_events_keeps_every_digest():
    """The literals were computed at 8a337ba78, before a record could identify a host event."""
    from scripts.benchmark.agent_tasks.core.evidence import canonical_sha256

    observer, plan, record, manifest = _old_format_evidence()
    assert canonical_sha256(observer.identity()) == "6380706c31884b853abd51a4926c4b8a5143e0a902326a1d1f59aacf795004ce"
    assert plan.digest == "a4dd400df9e450e2b8bbc801eb715beda51221050e845e5d0cdd9f87d3de24f8"
    line = json.dumps(record.model_dump(mode="json"), ensure_ascii=False)
    assert hashlib.sha256(line.encode()).hexdigest() == "25ac7e607955292151b347be3f371c714322c014d35fbab483c8ea3e04d9b531"
    assert canonical_sha256(manifest.model_dump(mode="json")) == "06062b04b3263093dd0cb238b2fef657096edb55b90f93d632d74066c39ff5e2"
    assert {"registration", "event", "expected", "basis"}.isdisjoint({*observer.identity(), *record.model_dump(mode="json"), *manifest.entries[0].model_dump(mode="json")})


def _compaction_record(seq: int = 1, *, run_id: str = "run-2", output: str = "Fixed synthetic summary", sources: tuple[str, ...] = ("first", "second"), **identity):
    from scripts.benchmark.agent_tasks.core.evidence import EventIdentity, ObservationRecord, TrialIdentity, canonical_sha256

    event = EventIdentity(**{"run_id": run_id, "turn": 2, "thread_id": "thread-1", "host_task_id": run_id, "caller": "lead"} | identity)
    facts = {
        "transform_kind": "summarization",
        "transform_version": "2",
        "source_content_hashes": [canonical_sha256(text) for text in sources],
        "output_content_hash": canonical_sha256(output),
        "compacted_message_count": len(sources),
        "kept_message_count": 2,
    }
    return ObservationRecord(evidence="context_compaction.v1", provider="fixture:context-compaction", seq=seq, trial=TrialIdentity(execution_id="0" * 32, task_id="task", arm="control", rep=1), event=event, facts=facts)


def test_a_record_identifies_a_model_call_or_a_host_event_by_its_evidence():
    from deerflow_extension_api import canonical_hash

    from scripts.benchmark.agent_tasks.core.evidence import CallIdentity, ObservationRecord, ProviderDescriptor, canonical_sha256, identity_kind

    _, _, request, _ = _old_format_evidence()
    event = _compaction_record()
    assert (identity_kind("model_requests.v1"), identity_kind("context_budget.v1"), identity_kind("context_compaction.v1")) == ("call", "call", "event")
    assert "call" not in event.model_dump(mode="json") and "event" not in request.model_dump(mode="json")
    call = CallIdentity(run_id="run-2", turn=2, caller="lead", logical_call=1, attempt=1, placement="model_physical")
    plain = event.model_dump(mode="json")
    for change in ({"call": call.model_dump(mode="json")}, {"event": None}, {"evidence": "model_requests.v1"}):
        with pytest.raises(ValidationError):
            ObservationRecord.model_validate(plain | change)
    with pytest.raises(ValidationError):
        ObservationRecord.model_validate(request.model_dump(mode="json") | {"event": plain["event"]})
    # The facts are checked as strictly as the identity: a hash is 64 hex digits and every compacted message has one.
    for facts in ({"output_content_hash": "summary"}, {"compacted_message_count": 3}, {"source_content_hashes": []}, {"summary_text": "raw"}):
        with pytest.raises(ValidationError):
            ObservationRecord.model_validate(plain | {"facts": plain["facts"] | facts})
    # The benchmark's digest of a content is the host's, for text and for multimodal blocks.
    for content in ("Fixed synthetic summary", "", [{"type": "text", "text": "a"}, {"b": 1, "a": 2}]):
        assert canonical_sha256(content) == canonical_hash(content)
    # An observer is mounted in the chain or registered for events, never both and never neither.
    common = {"name": "fixture:context-compaction", "version": "1", "kind": "observer", "provides": ("context_compaction.v1",), "digest": "ab" * 32}
    assert ProviderDescriptor(**common, registration="context_compaction_observer").identity()["registration"] == "context_compaction_observer"
    for mount in ({}, {"placement": "model_physical", "registration": "context_compaction_observer"}):
        with pytest.raises(ValidationError):
            ProviderDescriptor(**common, **mount)
    with pytest.raises(ValidationError):
        ProviderDescriptor(name="native:x", version="1", kind="native", provides=("run_events.v1",), registration="context_compaction_observer")


def _summary_result(run_id: str = "run-2", count: int = 2) -> dict:
    return {"run_id": run_id, "thread_id": "thread-1", "event_type": "middleware:summarize", "content": {"action": "summary_result", "changes": {"summarized_message_count": count, "noop": False}}}


def _message(run_id: str, kind: str, text, caller: str = "lead_agent") -> dict:
    return {"run_id": run_id, "thread_id": "thread-1", "event_type": kind, "content": {"type": kind.split(".")[1], "content": text}, "metadata": {"caller": caller}}


def test_compaction_records_are_complete_only_when_the_journal_and_the_state_agree():
    from scripts.benchmark.agent_tasks.core.evidence import SUMMARY_RESULT, SUMMARY_TEXT, canonical_sha256, compaction_sources, event_ownership_problems, reconcile_compactions

    # The journal holds the two messages the compaction removed, then the pass, then the run's own request.
    noise = [_message("run-1", "llm.human.input", "first"), _message("run-1", "llm.ai.response", "second"), {"run_id": "run-2", "event_type": "middleware:summarize", "content": {"action": "other"}}]
    summarized = {"values": {"summary_text": "Fixed synthetic summary", "messages": []}}
    kept = {"values": {"summary_text": "Fixed synthetic summary", "messages": [{"type": "human", "content": "third"}, {"type": "ai", "content": "fourth"}]}}
    later = [_message("run-2", "llm.human.input", "third"), _message("run-2", "llm.ai.response", "fourth"), _message("run-3", "llm.human.input", "fifth")]
    one = compaction_sources([*noise, _summary_result(), *later], summarized)
    assert [item.run_id for item in one.passes] == ["run-2"] and one.passes[0].summarized_message_count == 2 and not one.unreadable
    # A pass may name the messages written before it and its own run's request, which the journal writes later.
    assert len(one.message_hashes) == 5 and one.passes[0].candidates == tuple(canonical_sha256(text) for text in ("first", "second", "third"))

    agreed = reconcile_compactions([_compaction_record()], one)
    assert agreed.complete and agreed.expected == 1 and agreed.basis == (SUMMARY_RESULT, SUMMARY_TEXT)
    # Zero is confirmed by a journal without a pass and a state without a summary, never by silence alone.
    zero = reconcile_compactions([], compaction_sources(noise, {"values": {"messages": []}}))
    assert zero.complete and zero.expected == 0

    unconfirmed = {
        "a lost event": reconcile_compactions([], one),
        "a record the journal does not report": reconcile_compactions([_compaction_record()], compaction_sources(noise, {"values": {"messages": []}})),
        "the same count with another output": reconcile_compactions([_compaction_record(output="Another summary")], one),
        "the same count from another run": reconcile_compactions([_compaction_record(run_id="run-1")], one),
        "another number of compacted messages": reconcile_compactions([_compaction_record(sources=("first",))], one),
        "the same count with other sources": reconcile_compactions([_compaction_record(sources=("first", "forged"))], one),
        "the same sources in another order": reconcile_compactions([_compaction_record(sources=("second", "first"))], one),
        "a source that a later run wrote": reconcile_compactions([_compaction_record(sources=("first", "fifth"))], one),
        "a reply that its own run wrote after the pass": reconcile_compactions([_compaction_record(sources=("first", "fourth"))], one),
        "a message that the state still holds": reconcile_compactions([_compaction_record(sources=("second", "third"))], compaction_sources([*noise, _summary_result(), *later], kept)),
        "one message named twice": reconcile_compactions([_compaction_record(sources=("first", "first"))], one),
        "a source that only the summarizer wrote": reconcile_compactions(
            [_compaction_record(sources=("first", "note"))], compaction_sources([*noise, _message("run-2", "llm.ai.response", "note", "middleware:summarize"), _summary_result()], summarized)
        ),
        "a pass that the state did not commit": reconcile_compactions([_compaction_record()], compaction_sources([*noise, _summary_result()], {"values": {"messages": []}})),
        "a summary without a pass": reconcile_compactions([], compaction_sources(noise, summarized)),
    }
    for case, result in unconfirmed.items():
        assert not result.complete and result.unconfirmed and result.expected is not None, case
    # Without the state or the events there is no count at all.
    # The run's own request reaches the journal after the pass and can still be a source of it.
    assert reconcile_compactions([_compaction_record(sources=("second", "third"))], one).complete
    # A message can repeat: one copy is removed and the journal holds another for the copy the state keeps.
    repeated = compaction_sources([*noise, _message("run-1", "llm.ai.response", "first"), _summary_result(), *later], {"values": {"summary_text": "Fixed synthetic summary", "messages": [{"type": "ai", "content": "first"}]}})
    assert reconcile_compactions([_compaction_record()], repeated).complete
    assert not reconcile_compactions([_compaction_record(sources=("first", "first"))], repeated).complete
    # A multimodal content is hashed as the host hashes it.
    blocks = [{"type": "text", "text": "a"}, {"b": 1, "a": 2}]
    assert reconcile_compactions([_compaction_record(sources=(blocks, "second"))], compaction_sources([_message("run-1", "llm.human.input", blocks), *noise[1:], _summary_result()], summarized)).complete
    for sources in (compaction_sources([*noise, _summary_result()], None), compaction_sources(None, summarized), compaction_sources(noise, {"values": {}})):
        missing = reconcile_compactions([_compaction_record()], sources)
        assert missing.expected is None and not missing.complete and not missing.basis and missing.unconfirmed

    runs = ("run-1", "run-2")
    assert event_ownership_problems([_compaction_record()], run_ids=runs, thread_id="thread-1") == []
    foreign = {
        "another trial's run": _compaction_record(run_id="run-9"),
        "another thread": _compaction_record(thread_id="thread-9"),
        "a host task that is not the lead run": _compaction_record(host_task_id="task-9"),
        "the wrong turn": _compaction_record(turn=1),
        "no turn": _compaction_record(turn=None),
    }
    for case, record in foreign.items():
        assert event_ownership_problems([record], run_ids=runs, thread_id="thread-1"), case
    assert event_ownership_problems([_compaction_record(turn=None)], run_ids=runs, thread_id="thread-1", turns_required=False) == []
    assert event_ownership_problems([_compaction_record(1), _compaction_record(2, run_id="run-1", turn=1)], run_ids=runs, thread_id="thread-1")


def test_the_compaction_example_is_pinned_to_the_installed_templates_and_to_its_own_turns():
    from deerflow_extension_api import canonical_hash
    from langchain.agents.middleware.summarization import DEFAULT_SUMMARY_PROMPT

    from deerflow.agents.middlewares.summarization_middleware import _DEERFLOW_SUMMARY_PROMPT
    from scripts.benchmark.agent_tasks.core import plan
    from scripts.benchmark.agent_tasks.core.spec import SCRIPTS_DIR, resolve_experiment

    spec = load_experiment(resolve_experiment("compaction-observation"))
    prompts = {name: arm.config["summarization"]["summary_prompt"] for name, arm in spec.arms.items()}
    marker = "## ACTIVE USER REQUIREMENTS"
    # The control arm carries the template that PR 8114 replaced, and null selects the built-in one.
    # A dependency or a template change moves a hash here before it moves a result.
    assert prompts == {"control": DEFAULT_SUMMARY_PROMPT, "treatment": None}
    assert canonical_hash(DEFAULT_SUMMARY_PROMPT) == "a955a7946d02c32929ffb4ae66b113c1d913e3f6562ea205928b7e9f23d9d078"
    assert canonical_hash(_DEERFLOW_SUMMARY_PROMPT) == "6fb18a6e8af392904aafc3125fe162b6c2d6bcdd3b87761c352e0044e2c7228d"
    # The receipt counts the marker before the conversation, so each template must put the conversation behind one delimiter.
    for template, count in ((DEFAULT_SUMMARY_PROMPT, 0), (_DEERFLOW_SUMMARY_PROMPT, 1)):
        instructions, delimiter, _ = template.partition("\n<messages>\n")
        assert delimiter and instructions.count(marker) == template.count(marker) == count

    single, none = load_tasks(["compaction-single", "compaction-none"])
    turns = single.turn_texts
    assert turns == none.turn_texts and len(turns) == 3
    assert {task.type for task in (single, none)} == {"compaction_observation"}
    scripts = [yaml.safe_load((SCRIPTS_DIR / f"{task.id}.yaml").read_text(encoding="utf-8")) for task in (single, none)]
    assert scripts[0] == scripts[1]
    script = scripts[0]
    answers = [turn[0]["text"] for turn in script["turns"]]
    # The first turn quotes the marker as data. The receipt must not count it, or the control arm would report a template it never had.
    assert script["summary"]["markers"] == {"active_user_requirements": marker} and marker in turns[0]
    expected = json.loads((single.hidden_dir / "expected.json").read_text(encoding="utf-8"))
    assert expected == {
        "turn": 3,
        "sources": [canonical_hash(text) for text in (turns[0], answers[0], turns[1], answers[1])],
        "kept": 2,
        "summary": canonical_hash(script["summary"]["text"]),
        "current": canonical_hash(turns[2]),
        "turns": [canonical_hash(text) for text in turns],
    }
    assert json.loads((none.hidden_dir / "expected.json").read_text(encoding="utf-8")) == {"turns": expected["turns"]}
    # Both tasks differ in the threshold only, and no check or script names an arm.
    summarization = [task.config["summarization"] for task in (single, none)]
    assert [item["trigger"]["value"] for item in summarization] == [5, 100]
    assert summarization[0] | {"trigger": None} == summarization[1] | {"trigger": None}
    for task in (single, none):
        assert all(set(check.requires) == {"context_compaction.v1", "conversation_state.v1", "run_events.v1"} for check in task.checks)
        for name in ("task.yaml", "probe.py"):
            assert not {"control", "treatment"} & set(re.findall(r"[a-z]+", (task.root / name).read_text(encoding="utf-8").lower())), (task.id, name)

    # The ordinary runner approves no observer, so it refuses the experiment before it plans a trial.
    from scripts.benchmark.agent_tasks.core.evidence import EvidenceResolutionError

    with pytest.raises(EvidenceResolutionError, match=r"context_compaction\.v1: no_provider"):
        plan.plan_experiment(spec, [single, none])


@pytest.mark.parametrize("markers", [{}, {"active_user_requirements": True}, {"active_user_requirements": -1}])
def test_summary_receipt_requires_a_measured_marker_count(tmp_path: Path, markers: dict):
    from scripts.benchmark.agent_tasks.core.checks import validate_task

    root = _copy_of_task(tmp_path, "compaction-single")
    path = root / "reference" / "evidence.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    event = next(e for e in data["run_events.v1"] if "scripted_summary" in e["content"].get("response_metadata", {}))
    event["content"]["response_metadata"]["scripted_summary"]["markers"] = markers
    path.write_text(json.dumps(data), encoding="utf-8")
    assert any("summary-request" in problem and "marker" in problem for problem in validate_task(load_task(root)))


def test_evidence_patch_changes_one_example_only_and_never_enters_a_trial(tmp_path: Path):
    from scripts.benchmark.agent_tasks.core.checks import _events_for_tree, validate_task

    root = _copy_of_task(tmp_path, "compaction-single")
    task = load_task(root)
    before = (task_input_digest(task), task_grader_digest(task))
    reference = (root / "reference/evidence.json").read_bytes()
    case = root / "negative/other-kept-count"
    (case / "evidence.json").unlink(missing_ok=True)
    patch = case / "evidence.patch.json"
    patch.write_bytes(b'[{"op":"replace","path":"/context_compaction.v1/0/facts/kept_message_count","value":1}]')
    assert validate_task(task) == []
    assert (root / "reference/evidence.json").read_bytes() == reference
    event = {"op": "replace", "path": "/run_events.v1/0/run_id", "value": "edited"}
    patch.write_text(json.dumps([event]), encoding="utf-8", newline="\n")
    assert _events_for_tree(task, case)[0][0]["run_id"] == "edited"
    assert _events_for_tree(task, task.reference_dir)[0][0]["run_id"] != "edited"
    assert any("other-kept-count" in problem for problem in validate_task(task))
    assert before == (task_input_digest(task), task_grader_digest(task))
    staged = stage_task(task, tmp_path / "staged")
    assert not list(staged.root.rglob("evidence*.json"))

    for broken in ({}, [], [None], [{"op": "remove", "path": "/missing"}], [{"op": "add", "path": 3}], [{"op": "move", "from": 5, "path": "/a"}]):
        patch.write_text(json.dumps(broken), encoding="utf-8", newline="\n")
        assert any("other-kept-count" in problem and "evidence.patch.json" in problem for problem in validate_task(task))
    patch.write_text(json.dumps([event]), encoding="utf-8", newline="\n")
    (case / "evidence.json").write_bytes(reference)
    assert any("other-kept-count" in problem and "evidence.patch.json" in problem for problem in validate_task(task))


def test_an_example_supplies_its_run_journal_in_evidence_json(tmp_path: Path):
    from scripts.benchmark.agent_tasks.core.checks import _events_for_tree, validate_task

    root = _copy_of_task(tmp_path, "compaction-single")
    task = load_task(root)
    assert validate_task(task) == []
    events, runs = _events_for_tree(task, root / "reference")
    assert [run["run_id"] for run in runs] == ["run-1", "run-2", "run-3"] and len(events) > len(runs)

    path = root / "reference" / "evidence.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    # Without its journal the example falls back to a clean delivery, which holds no summarizer call.
    path.write_text(json.dumps({key: value for key, value in data.items() if key != "run_events.v1"}), encoding="utf-8")
    assert any(problem.startswith("reference: check 'summary-request' failed") for problem in validate_task(load_task(root)))
    for broken in ([], [{"event_type": "run.start"}], {"run_id": "run-1"}):
        path.write_text(json.dumps(data | {"run_events.v1": broken}), encoding="utf-8")
        assert any(problem.startswith("reference: invalid run events in evidence.json") for problem in validate_task(load_task(root))), broken
    # A negative example's own override still wins over the tree's journal.
    case = root / "negative" / "summary-from-elsewhere"
    override = [{"run_id": "run-9", "thread_id": "t", "event_type": "run.start", "category": "trace", "content": {}, "metadata": {}, "seq": 1}]
    assert _events_for_tree(task, case, events=override)[0] == override


def test_a_compaction_trial_that_missed_its_scenario_is_an_evaluation_error(tmp_path: Path):
    """The arms differ in the template only, so the number of compactions is a precondition and never a result."""
    from scripts.benchmark.agent_tasks.core.checks import _events_for_tree, _FixtureReader, run_check

    copies = iter(range(10))

    def results(task_id: str, change) -> list:
        root = _copy_of_task(tmp_path / str(next(copies)), task_id)
        path = root / "reference" / "evidence.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps(change(data)), encoding="utf-8")
        task = load_task(root)
        events, runs = _events_for_tree(task, root / "reference")
        found = []
        for check in task.checks:
            reader = _FixtureReader(root / "reference", task.id, check)
            found.append(run_check(check, task=task, user_data=root / "reference", events=events, runs=runs, evidence=reader, state=reader.state))
        return found

    record = json.loads((load_tasks(["compaction-single"])[0].root / "reference" / "evidence.json").read_text(encoding="utf-8"))["context_compaction.v1"][0]
    missed = {
        "compaction-single": lambda data: data | {"context_compaction.v1": []},
        "compaction-none": lambda data: data | {"context_compaction.v1": [record | {"trial": record["trial"] | {"task_id": "compaction-none"}}]},
    }
    for task_id, change in missed.items():
        found = results(task_id, change)
        assert found and all(result.passed is False and result.error and "the scenario was not reached" in result.error for result in found), task_id
    # Two compactions miss the one-compaction task as well.
    twice = results("compaction-single", lambda data: data | {"context_compaction.v1": [record, record | {"seq": 2}]})
    assert all(result.error and "had 2 compactions" in result.error for result in twice)
