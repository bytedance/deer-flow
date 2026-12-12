"""The baseline ``config.yaml`` of a trial, the patch merge, and the trial home.

The experiment measures the product, so the baseline leaves every ``AppConfig``
default in place except the pins below. Each pin has a reason; add one only
when a default would make two trials incomparable or reach outside the trial.

Merge order: baseline, then ``task.config``, then ``arm.config``. Dicts merge
deeply and every other value, lists included, is replaced. Run context:
``task.context``, then ``arm.context``. A patch never reaches a runner-owned
setting (``RUNNER_OWNED``): ``plan`` refuses it, and ``trial_config`` checks
the merged result as well.

A ``$NAME`` value is resolved by DeerFlow's config loader inside the trial
process. Every file the runner leaves in the output directory holds the
reference and never the value: ``redact_text`` and ``redact_tree`` replace a
resolved value by its ``$NAME``.
"""

from __future__ import annotations

import copy
import json
import os
import re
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

# Pins that do not depend on the trial home. Every section pinned here is also
# runner-owned (``RUNNER_OWNED``), so no patch can undo a pin.
PINS: dict[str, Any] = {
    "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
    "tool_groups": [{"name": "file:read"}, {"name": "file:write"}],
    "tools": FILE_TOOLS,
    # The evidence comes from the persisted store, and the run rows carry the
    # token totals only while usage tracking is on. Both are pinned explicitly,
    # so a changed default cannot empty the cost columns.
    "run_events": {"backend": "db", "track_token_usage": True},
    # Memory and title generation start background model calls whose timing
    # differs between trials. DeerMem also builds its own chat model from
    # ``memory.backend_config.model``, outside ``models:``, so the offline gate
    # cannot see it. ``token_counting: char`` keeps the Gateway's start-up
    # warm-up from downloading a tiktoken encoding: the memory manager is warmed
    # even with memory off.
    "memory": {"enabled": False, "injection_enabled": False, "backend_config": {"token_counting": "char"}},
    "title": {"enabled": False},
    # Extensions import code with Gateway privileges.
    "plugins": [],
    # Each of these reaches a model or an agent outside ``models:``: a TypeSafe
    # or OpenAI Decisions guardrail provider, the shared TypeSafe connection,
    # ACP agents (separate processes with their own models) and the voice
    # transcription endpoint.
    "guardrails": {"enabled": False},
    "acp_agents": {},
    "voice_input": None,
}

# The settings the runner owns, with the reason. ``plan`` refuses a task or arm
# patch that sets anything at or below one of these paths, or that replaces a
# section holding one. ``check_owned`` compares the merged config with the
# baseline at each path, so a pin that a patch reached is a harness fault and
# never a measurement. These are not levers in this version.
RUNNER_OWNED: dict[tuple[str, ...], str] = {
    ("database",): "the trial's own SQLite store in its home; a patched store is shared between trials",
    ("checkpointer",): "thread state is collected from it; a patched one can be shared between trials",
    ("stream_bridge",): "the run stream the trial reads; a patched one can be shared between trials",
    ("blob_storage",): "storage that a patch could share between trials",
    ("agent_storage",): "storage that a patch could share between trials",
    ("dedupe_storage",): "storage that a patch could share between trials",
    ("run_events",): "the evidence: events and token totals come from the persisted run store",
    ("run_ownership",): "the run lifecycle the trial drives over HTTP",
    ("deployment",): "the run lifecycle the trial drives over HTTP",
    ("auth",): "the trial registers and logs in a user",
    ("sandbox",): "the isolation of the trial's files",
    ("skills", "path"): "an empty skills tree in the trial home, so no host skill reaches the prompt",
    ("memory",): "a background model built outside models:, and a tokenizer download at start-up",
    ("title",): "a background model call whose timing differs between trials",
    ("plugins",): "extensions import code with Gateway privileges",
    ("extensions",): "MCP servers start processes the runner does not control",
    ("typesafe",): "a remote model service outside models:",
    ("guardrails",): "a provider that can call a remote model outside models:",
    ("acp_agents",): "external agents with their own models",
    ("voice_input",): "a transcription model outside models:",
    ("scheduler",): "background agent runs outside the trial's turns",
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
    baseline = baseline_config(spec.model, home)
    merged = deep_merge(deep_merge(baseline, task.config), arm.config)
    check_owned(merged, baseline)
    return merged


Path_ = tuple[str, ...]
_ABSENT = object()


def leaf_paths(value: Any, prefix: Path_ = ()) -> dict[Path_, Any]:
    """The leaves of a patch, keyed by their path as a tuple of keys.

    A key is never split: ``{"a.b": 1}`` is the one-key path ``("a.b",)`` and
    ``{"a": {"b": 1}}`` is ``("a", "b")``, so the two never stand for each
    other. Lists, scalars and empty mappings below the top are leaves.
    """
    if isinstance(value, Mapping):
        if not value:
            return {prefix: value} if prefix else {}
        leaves: dict[Path_, Any] = {}
        for key, item in value.items():
            leaves.update(leaf_paths(item, (*prefix, str(key))))
        return leaves
    return {prefix: value}


def owned_reason(path: Path_) -> tuple[Path_, str] | None:
    """The runner-owned setting a patch path reaches, if any.

    A path reaches an owned setting when it lies at or below it, or when it
    replaces a section that holds it (``skills: null`` replaces ``skills.path``).
    """
    for owned, reason in RUNNER_OWNED.items():
        if path[: len(owned)] == owned or owned[: len(path)] == path:
            return owned, reason
    return None


def _at(config: Any, path: Path_) -> Any:
    for key in path:
        if not isinstance(config, Mapping) or key not in config:
            return _ABSENT
        config = config[key]
    return config


def check_owned(merged: Mapping[str, Any], baseline: Mapping[str, Any]) -> None:
    """Refuse a merged config that differs from the baseline at a runner-owned setting."""
    changed = [".".join(path) for path in RUNNER_OWNED if _at(merged, path) != _at(baseline, path)]
    if changed:
        raise ValueError(f"a patch changed runner-owned settings: {', '.join(changed)}; see RUNNER_OWNED in config.py")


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
    """Names of the ``$NAME`` values in a config.

    The same rule as ``AppConfig.resolve_env_variables``: a string that starts
    with ``$`` is replaced by the variable named by the rest of it.
    """
    if isinstance(value, str):
        return {value[1:]} if value.startswith("$") and len(value) > 1 else set()
    if isinstance(value, Mapping):
        return set().union(*(env_references(item) for item in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(env_references(item) for item in value)) if value else set()
    return set()


# The shortest value ``redact_text`` replaces. A shorter value (``1``, ``true``,
# ``gpt-5``) also occurs by chance in logs, ids and the agent's own text, where
# replacing it would corrupt the evidence. Such a value is refused instead
# (``check_redactable``): a value that short is no credential, so it can be
# written into the config as it is.
MIN_REDACTED_LENGTH = 8


def referenced_values(names: Iterable[str], environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """``{name: value}`` for each referenced variable that is set and not empty."""
    environ = os.environ if environ is None else environ
    return {name: environ[name] for name in sorted(set(names)) if environ.get(name)}


_PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
_PROXY_USER_INFO = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://(?P<user_info>[^/?#@\s]+)@")


def inherited_secrets(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The credentials of an inherited proxy variable, each under the name that replaces it.

    A trial inherits the proxy variables, and a connection error prints the
    proxy's URL. For ``HTTPS_PROXY=http://user:pw@host`` the whole value, the
    user info and the password get a name each, because a log can show any of
    the three. No config references them, so ``check_redactable`` does not
    apply: a part shorter than ``MIN_REDACTED_LENGTH`` is replaced only where
    it stands inside a longer part.
    """
    environ = os.environ if environ is None else environ
    found: dict[str, str] = {}
    for name in _PROXY_ENV:
        value = environ.get(name, "")
        match = _PROXY_USER_INFO.match(value)
        if match is None:
            continue
        user_info = match.group("user_info")
        found[name] = value
        found[f"{name}_USER_INFO"] = user_info
        if ":" in user_info:
            found[f"{name}_PASSWORD"] = user_info.split(":", 1)[1]
    return found


def redaction_values(names: Iterable[str], environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Every value the runner replaces in the files it writes: the referenced variables and ``inherited_secrets``."""
    return inherited_secrets(environ) | referenced_values(names, environ)


def check_redactable(values: Mapping[str, str]) -> None:
    """Refuse a referenced variable whose value is too short to redact safely."""
    short = sorted(name for name, value in values.items() if len(value) < MIN_REDACTED_LENGTH)
    if short:
        raise ValueError(
            f"the values of {', '.join('$' + name for name in short)} are shorter than {MIN_REDACTED_LENGTH} characters; "
            "the runner replaces every referenced value by its $NAME in the files it writes, and a value that short would also replace "
            "unrelated text. Write a value that is not a secret into the config as it is, or use a longer one"
        )


def _forms(value: str) -> list[str]:
    """``value`` as it appears in plain text and inside a JSON string."""
    return list(dict.fromkeys([value, json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]]))


def redact_text(text: str, values: Mapping[str, str]) -> str:
    """Replace every resolved value in ``text`` by its ``$NAME``, the longest value first."""
    for name, value in sorted(values.items(), key=lambda item: -len(item[1])):
        if len(value) < MIN_REDACTED_LENGTH:
            continue
        for form in _forms(value):
            text = text.replace(form, f"${name}")
    return text


def redact(value: Any, values: Mapping[str, str]) -> Any:
    """``value`` with ``redact_text`` applied to every string in it, keys included."""
    if isinstance(value, str):
        return redact_text(value, values)
    if isinstance(value, Mapping):
        return {redact(key, values): redact(item, values) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [redact(item, values) for item in value]
    return value


def redact_tree(root: Path, values: Mapping[str, str]) -> list[Path]:
    """Redact every file below ``root`` in place. Returns the files it changed or removed.

    A text file is rewritten with ``redact_text``. A file that is not UTF-8
    text and holds a value (the trial's SQLite store) cannot be rewritten
    without breaking it, so it is removed. Links are not followed.
    """
    from .bundle import write_text_atomic

    needles = [form.encode("utf-8") for value in values.values() if len(value) >= MIN_REDACTED_LENGTH for form in _forms(value)]
    touched: list[Path] = []
    if not needles or not root.exists():
        return touched
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        if not any(needle in data for needle in needles):
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            path.unlink()
        else:
            write_text_atomic(path, redact_text(text, values))
        touched.append(path)
    return touched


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
        "tmp": home / "tmp",
    }
    for directory in (home / "skills" / "public", home / "skills" / "custom", home / "db", paths["deermem"], paths["deer_flow_home"], paths["tmp"]):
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
    ``~/.deermem``) cannot reach the developer's files, and so does the
    temporary directory: a cache a library keeps there (tiktoken's
    ``data-gym-cache``) starts empty in every trial and is never shared.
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
            "TMPDIR": str(paths["tmp"]),
            "TMP": str(paths["tmp"]),
            "TEMP": str(paths["tmp"]),
            "PYTHONPATH": str(BACKEND_DIR),
            "PYTHONUNBUFFERED": "1",
        }
    )
    env.update(extra or {})
    return env
