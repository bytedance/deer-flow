"""The baseline ``config.yaml`` of a trial, the patch merge, and the trial home.

The experiment measures the product, so the baseline leaves every ``AppConfig``
default in place except the pins below. Each pin has a reason; add one only
when a default would make two trials incomparable or reach outside the trial.

Merge order: baseline, then ``task.config``, then ``arm.config``. Dicts merge
deeply and every other value, lists included, is replaced. Run context:
``task.context``, then ``arm.context``.
"""

from __future__ import annotations

import copy
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from .spec import ArmSpec, Budget, ExperimentSpec, TaskSpec

BACKEND_DIR = Path(__file__).resolve().parents[3]

# The ``use`` path of the offline model double. Any other model block calls a
# provider and needs ``live=True``.
SCRIPTED_MODEL_USE = "scripts.benchmark.agent_tasks.scripted_model:ScriptedChatModel"

# The file tools of ``config.example.yaml``. The machine running this batch has
# no Docker, so there is no shell tool.
FILE_TOOLS: list[dict[str, Any]] = [
    {"name": "ls", "group": "file:read", "use": "deerflow.sandbox.tools:ls_tool"},
    {"name": "read_file", "group": "file:read", "use": "deerflow.sandbox.tools:read_file_tool"},
    {"name": "glob", "group": "file:read", "use": "deerflow.sandbox.tools:glob_tool", "max_results": 200},
    {"name": "grep", "group": "file:read", "use": "deerflow.sandbox.tools:grep_tool", "max_results": 100},
    {"name": "write_file", "group": "file:write", "use": "deerflow.sandbox.tools:write_file_tool"},
    {"name": "str_replace", "group": "file:write", "use": "deerflow.sandbox.tools:str_replace_tool"},
]

# Pins that do not depend on the trial home.
PINS: dict[str, Any] = {
    "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
    "tool_groups": [{"name": "file:read"}, {"name": "file:write"}],
    "tools": FILE_TOOLS,
    # The default is ``memory``; the evidence must come from the persisted store.
    "run_events": {"backend": "db"},
    # Both start background model calls whose timing differs between trials.
    "memory": {"enabled": False, "injection_enabled": False},
    "title": {"enabled": False},
}

# Environment variables a trial process sets for itself. Every other variable
# with one of these prefixes is removed, so the developer's shell cannot point
# a trial at their own config, home or memory.
_ISOLATED_PREFIXES = ("DEER_FLOW_", "DEERFLOW_", "DEERMEM_")


def deep_merge(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``base`` with ``patch`` applied: dicts merge, everything else is replaced."""
    merged = copy.deepcopy(dict(base))
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def baseline_config(model: Mapping[str, Any], home: Path) -> dict[str, Any]:
    """The pinned config of one trial whose runtime home is ``home``."""
    return deep_merge(
        PINS,
        {
            "models": [dict(model)],
            "database": {"backend": "sqlite", "sqlite_dir": str(home / "db")},
            # An empty tree, so no host skill reaches the prompt.
            "skills": {"path": str(home / "skills")},
        },
    )


def trial_config(spec: ExperimentSpec, task: TaskSpec, arm: ArmSpec, home: Path) -> dict[str, Any]:
    return deep_merge(deep_merge(baseline_config(spec.model, home), task.config), arm.config)


def trial_context(task: TaskSpec, arm: ArmSpec) -> dict[str, Any]:
    return deep_merge(task.context, arm.context)


def trial_budget(spec: ExperimentSpec, task: TaskSpec) -> Budget:
    """The experiment's budget, or the task's.

    ``run`` enforces only ``wall_seconds``. ``max_tokens`` is recorded and not
    enforced during the run in this batch: the grader marks an over-budget
    trial as ``budget`` afterwards. A live cap comes with the spend cap.
    """
    return spec.budget or task.budget


def is_scripted(model: Mapping[str, Any]) -> bool:
    return model.get("use") == SCRIPTED_MODEL_USE


def model_identity(model: Mapping[str, Any]) -> dict[str, Any]:
    """The non-secret fields of a model block."""
    return {key: model[key] for key in ("name", "use", "model") if key in model}


def prepare_home(home: Path, config: Mapping[str, Any]) -> dict[str, Path]:
    """Write a trial home: config, empty extensions config, empty skills tree, empty env file."""
    paths = {
        "home": home,
        "config": home / "config.yaml",
        "extensions": home / "extensions_config.json",
        "env_file": home / ".env",
        "deermem": home / "deermem",
        "deer_flow_home": home / ".deer-flow",
    }
    for directory in (home / "skills" / "public", home / "skills" / "custom", home / "db", paths["deermem"], paths["deer_flow_home"]):
        directory.mkdir(parents=True, exist_ok=True)
    paths["config"].write_text(yaml.safe_dump(dict(config), sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")
    paths["extensions"].write_text(json.dumps({"mcpServers": {}, "skills": {}}), encoding="utf-8", newline="\n")
    paths["env_file"].write_text("", encoding="utf-8")
    return paths


def isolated_env(paths: Mapping[str, Path], *, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of a trial process whose home was written by ``prepare_home``.

    ``HOME`` points into the trial too, so a library default below ``~`` (such
    as ``~/.deermem``) cannot reach the developer's files.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith(_ISOLATED_PREFIXES)}
    home = paths["home"]
    env.update(
        {
            "HOME": str(home),
            "DEER_FLOW_HOME": str(paths["deer_flow_home"]),
            "DEER_FLOW_PROJECT_ROOT": str(home),
            "DEER_FLOW_CONFIG_PATH": str(paths["config"]),
            "DEER_FLOW_EXTENSIONS_CONFIG_PATH": str(paths["extensions"]),
            "DEER_FLOW_ENV_FILE": str(paths["env_file"]),
            "DEERMEM_DATA_DIR": str(paths["deermem"]),
            "PYTHONPATH": os.pathsep.join([str(BACKEND_DIR), *([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])]),
            "PYTHONUNBUFFERED": "1",
        }
    )
    env.update(extra or {})
    return env
