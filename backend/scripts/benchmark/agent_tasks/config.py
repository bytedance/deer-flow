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
from collections.abc import Iterable, Mapping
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

# The host variables a trial process inherits. Everything else is dropped, so a
# variable DeerFlow starts reading later (tracing, deployment, auth, dotenv
# switches) cannot reach a trial unless it is added here. The process also gets
# every ``$NAME`` its merged config references (``env_references``) and the
# variables ``isolated_env`` sets itself.
INHERITED_ENV: frozenset[str] = frozenset(
    {
        # Executables, and what Python needs to start.
        "PATH",
        "VIRTUAL_ENV",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        # Locale.
        "LANG",
        "LANGUAGE",
        "LC_ALL",
        "LC_CTYPE",
        "LC_COLLATE",
        "LC_MESSAGES",
        "LC_NUMERIC",
        "LC_TIME",
        # Temporary files.
        "TMPDIR",
        "TMP",
        "TEMP",
        # Proxies and CA bundles, for live provider calls behind a proxy.
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        # uv, when a trial command goes through it.
        "UV_CACHE_DIR",
        "UV_PYTHON",
        "UV_PROJECT_ENVIRONMENT",
    }
)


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


def merged_models(spec: ExperimentSpec, tasks: list[TaskSpec]) -> list[tuple[str, str, int, dict[str, Any]]]:
    """``(task_id, arm, index, model)`` for every model block of every trial config.

    A task or arm patch may replace ``models``, so ``spec.model`` alone does not
    say which models a trial can call.
    """
    found = []
    for task in tasks:
        for arm, arm_spec in spec.arms.items():
            for index, model in enumerate(trial_config(spec, task, arm_spec, Path("home")).get("models") or []):
                found.append((task.id, arm, index, dict(model) if isinstance(model, Mapping) else {"use": model}))
    return found


def env_references(value: Any) -> set[str]:
    """Names of the ``$NAME`` values in a config, which ``AppConfig`` reads from the environment."""
    if isinstance(value, str):
        return {value[1:]} if value.startswith("$") and len(value) > 1 else set()
    if isinstance(value, Mapping):
        return set().union(*(env_references(item) for item in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(env_references(item) for item in value)) if value else set()
    return set()


def trial_model_name(config: Mapping[str, Any], context: Mapping[str, Any]) -> str | None:
    """The name of the model the lead agent of this trial uses.

    The same rule as the lead agent's: a ``model_name`` (or ``model``) in the
    run context when the config has that model, else the first model.
    """
    names = [str(model.get("name")) for model in config.get("models") or [] if isinstance(model, Mapping)]
    requested = context.get("model_name") or context.get("model")
    if requested in names:
        return str(requested)
    return names[0] if names else None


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


def isolated_env(paths: Mapping[str, Path], *, references: Iterable[str] = (), extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of a trial process whose home was written by ``prepare_home``.

    Built from ``INHERITED_ENV`` and the ``references`` of the trial config
    (``env_references``), never by stripping the host environment. ``HOME``
    points into the trial too, so a library default below ``~`` (such as
    ``~/.deermem``) cannot reach the developer's files.
    """
    allowed = INHERITED_ENV | set(references)
    env = {key: value for key, value in os.environ.items() if key in allowed}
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
            "PYTHONPATH": str(BACKEND_DIR),
            "PYTHONUNBUFFERED": "1",
        }
    )
    env.update(extra or {})
    return env
