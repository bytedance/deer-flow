"""Assemble both arms offline, compare them, and refuse a comparison that compares nothing.

Each arm is assembled in its own process, from the same config, run context
and first message a trial of that arm uses. The process boots the Gateway
in-process and starts one run, because the run worker adds tools and
middlewares that a bare factory call does not see; the run is stopped where
the factory finishes the descriptor, so no model is called and nothing touches
the network. ``plan`` refuses when:

- a task needs a scenario this batch does not support (``interaction:
  autonomous`` needs the internal-caller token; ``sandbox: docker`` needs a
  shell this host does not have);
- the arms' patches differ outside the declared lever, or not at it;
- the two arms assemble to the same fingerprint.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .bundle import ARM_FILE, EXPERIMENT_FILE, ArmRecord, ExperimentRecord, TaskDigests, arm_dir, write_json
from .config import BACKEND_DIR, merged_models, model_identity, trial_config, trial_context
from .spec import ExperimentSpec, TaskSpec, task_grader_digest, task_input_digest

# Descriptor fields that are reported but are not part of the fingerprint.
BY_TASK_FILE = "by_task.json"
# Words in a key name that mark a credential. A string under such a key, or in
# a list under it, must be a ``$NAME`` reference.
_SECRET_WORDS = frozenset({"key", "token", "secret", "password", "passwd", "authorization", "auth", "cookie", "credential", "bearer", "jwt"})
# A key that ends in one of these words describes a credential and does not hold
# one: ``api_key_env`` names a variable, ``token_url`` an endpoint and
# ``token_counting`` a strategy. Without this list such settings could not be
# patched by an experiment.
_DESCRIBING_LAST_WORDS = frozenset({"env", "name", "names", "url", "uri", "endpoint", "method", "type", "mode", "strategy", "counting", "count", "usage", "limit", "budget", "path", "file", "dir", "header", "prefix", "ttl", "id", "enabled"})
_KEY_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+")
# ``scheme://user:password@host``: a credential inside a URL, under any key.
_URL_USERINFO = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/?#@\s]*:[^/?#@\s]*@")
# ``Bearer <token>``, under any key.
_BEARER = re.compile(r"^\s*bearer\s+\S", re.IGNORECASE)

_UNFINGERPRINTED = frozenset({"build", "requested_model"})
# List fields whose entries are compared by name.
_NAMED_LISTS = ("tools", "middlewares")
_ORDERED_LISTS = ("middlewares",)


class PlanRefused(ValueError):
    """The experiment cannot run as written. The message says why."""


def _secret_key(key: Any) -> bool:
    """Whether a key name says its value is a credential.

    The name is split into words (``X-Auth-Token``, ``apiKey`` and ``api_keys``
    all split), so ``author`` and ``keywords`` do not match ``auth`` and ``key``.
    """
    words = [word.lower() for word in _KEY_WORD.findall(str(key))]
    if not words or words[-1] in _DESCRIBING_LAST_WORDS:
        return False
    return any(word in _SECRET_WORDS or word.removesuffix("s") in _SECRET_WORDS for word in words)


def literal_secrets(value: Any, path: str = "", *, secret: bool = False) -> list[str]:
    """Paths (with the reason) of values that hold a credential instead of referring to one.

    Refused: a string under a secret-like key, or in a list under one, that is
    not a ``$NAME`` reference; a URL with user info; a ``Bearer <token>`` value.
    DeerFlow's config loader resolves a ``$NAME`` only when it is the whole
    value, so ``Bearer $TOKEN`` and ``https://user:$PASS@host`` reach the
    provider as written; the variable must hold the whole value. Numbers and
    booleans pass: ``max_tokens`` shares the key words. The value itself never
    appears in the result.
    """
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            found += literal_secrets(item, f"{path}.{key}" if path else str(key), secret=_secret_key(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found += literal_secrets(item, f"{path}[{index}]", secret=secret)
    elif isinstance(value, str) and value:
        if _BEARER.match(value):
            found.append(f"{path} (a bearer token; put the whole header value in a variable)")
        elif _URL_USERINFO.match(value):
            found.append(f"{path} (a URL with user info; put the whole URL in a variable)")
        elif secret and not value.startswith("$"):
            found.append(path)
    return found


def check_credentials(spec: ExperimentSpec, tasks: list[TaskSpec]) -> None:
    """Refuse literal credentials.

    ``experiment.json``, ``arm.json``, ``trial-input.json`` and every trial's
    ``config.yaml`` are written to disk, so the model block, the merged models,
    and the config and run context of every arm and task are checked.
    """
    found = [f"model.{path}" for path in literal_secrets(spec.model)]
    # The models each trial really gets, after the task and arm patches.
    found += [f"tasks.{task_id}.arms.{arm}.models[{index}].{path}" for task_id, arm, index, model in merged_models(spec, tasks) for path in literal_secrets(model)]
    for section in ("config", "context"):
        found += [f"arms.{arm}.{section}.{path}" for arm, arm_spec in spec.arms.items() for path in literal_secrets(getattr(arm_spec, section))]
        found += [f"tasks.{task.id}.{section}.{path}" for task in tasks for path in literal_secrets(getattr(task, section))]
    found = list(dict.fromkeys(found))
    if found:
        raise PlanRefused(f"credentials must be environment references such as $OPENAI_API_KEY, not literal values: {', '.join(found)}")


def require_new_output(out: Path) -> None:
    """Refuse an output directory that exists and is not empty, before anything is written."""
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise PlanRefused(f"{out} exists and is not empty; the output directory must be new or empty, so one experiment's files never mix with another's")


def check_supported(tasks: list[TaskSpec]) -> None:
    autonomous = [task.id for task in tasks if task.interaction == "autonomous"]
    docker = [task.id for task in tasks if task.sandbox == "docker"]
    problems = []
    if autonomous:
        problems.append(f"interaction 'autonomous' needs the internal-caller token, which this runner does not hold: {', '.join(autonomous)}")
    if docker:
        problems.append(f"sandbox 'docker' needs a shell sandbox, which this runner does not provide: {', '.join(docker)}")
    if problems:
        raise PlanRefused("unsupported tasks; " + "; ".join(problems))


def _leaf_paths(value: Any, prefix: str = "") -> dict[str, Any]:
    """Dotted paths of the leaves of a patch. Lists and empty dicts below the top are leaves."""
    if isinstance(value, Mapping):
        if not value:
            # An empty top-level patch sets nothing; an empty dict below it replaces a value.
            return {prefix: value} if prefix else {}
        leaves: dict[str, Any] = {}
        for key, item in value.items():
            leaves.update(_leaf_paths(item, f"{prefix}.{key}" if prefix else str(key)))
        return leaves
    return {prefix: value}


def patch_difference(spec: ExperimentSpec) -> list[str]:
    """Config and context paths at which the two arms' patches differ.

    Config paths are bare (``tool_search.enabled``) and context paths carry a
    ``context.`` prefix (``context.subagent_enabled``).
    """
    control, treatment = spec.arms["control"], spec.arms["treatment"]
    differing = []
    for section in ("config", "context"):
        left = _leaf_paths(getattr(control, section))
        right = _leaf_paths(getattr(treatment, section))
        differing += [f"{section}.{path}" if section == "context" else path for path in sorted(set(left) | set(right)) if not _same(left.get(path, _MISSING), right.get(path, _MISSING))]
    return differing


_MISSING = object()


def _same(left: Any, right: Any) -> bool:
    """Equal in type and value: ``0`` and ``False``, or ``1`` and ``1.0``, are different settings."""
    if left is _MISSING or right is _MISSING:
        return left is right
    return json.dumps(left, sort_keys=True, default=repr) == json.dumps(right, sort_keys=True, default=repr)


def check_lever(spec: ExperimentSpec) -> None:
    """The arms must differ at the declared lever and nowhere else.

    A lever names a config path (``tool_search.enabled``) or a run context key
    (``subagent_enabled`` or ``context.subagent_enabled``). A path counts as the
    lever only when it is the lever or lies below it: a patch that replaces a
    parent (a whole list, or a mapping set to ``None``) changes the lever's
    siblings too, so it is a stray difference. The lever must change in one
    place, config or context, not in both.
    """
    lever = spec.declared_lever
    key = lever.removeprefix("context.")
    if not key or lever == "context" or key.startswith(".") or key.endswith("."):
        raise PlanRefused(f"the declared lever {lever!r} does not name one config path or context key")
    context_only = lever.startswith("context.")

    def under_lever(path: str) -> bool:
        if path.startswith("context."):
            bare = path.removeprefix("context.")
        elif context_only:
            return False
        else:
            bare = path
        return bare == key or bare.startswith(key + ".")

    differing = patch_difference(spec)
    stray = [path for path in differing if not under_lever(path)]
    if stray:
        raise PlanRefused(f"the arms differ outside the declared lever {lever!r}: {', '.join(stray)}")
    if not differing:
        raise PlanRefused(f"the arms' patches do not differ at the declared lever {lever!r}")
    sections = {"context" if path.startswith("context.") else "config" for path in differing}
    if len(sections) > 1:
        raise PlanRefused(f"the declared lever {lever!r} differs in both config and run context: {', '.join(differing)}; change it in one place")


def descriptor_diff(left: Mapping[str, Any], right: Mapping[str, Any]) -> list[str]:
    """Fingerprinted descriptor paths whose values differ, such as ``tools.tool_search``."""
    paths: list[str] = []
    for key in sorted(set(left) | set(right)):
        if key in _UNFINGERPRINTED:
            continue
        a, b = left.get(key), right.get(key)
        if a == b:
            continue
        if key in _NAMED_LISTS and isinstance(a, list) and isinstance(b, list):
            named_a = {item.get("name"): item for item in a}
            named_b = {item.get("name"): item for item in b}
            changed = [f"{key}.{name}" for name in sorted(set(named_a) | set(named_b), key=str) if named_a.get(name) != named_b.get(name)]
            if key in _ORDERED_LISTS and not changed:
                changed = [f"{key}.order"]
            paths += changed
        elif isinstance(a, Mapping) and isinstance(b, Mapping):
            paths += [f"{key}.{sub}" for sub in sorted(set(a) | set(b)) if a.get(sub) != b.get(sub)]
        elif isinstance(a, list) and isinstance(b, list):
            # deferred_tool_names, enabled_skills: name the entries on one side only.
            paths += [f"{key}.{item}" for item in sorted({_label(x) for x in a} ^ {_label(x) for x in b})] or [key]
        else:
            paths.append(key)
    return paths


def _label(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def _git(root: Path, *args: str) -> bytes | None:
    try:
        result = subprocess.run(["git", *args], cwd=root, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def git_provenance(root: Path = BACKEND_DIR) -> tuple[str | None, str | None]:
    """``HEAD`` and a hash of every local change below ``root``.

    The hash covers ``git diff HEAD`` and the path and content hash of each
    untracked, non-ignored file, so a tree with new uncommitted modules never
    hashes like a clean one.
    """
    head = _git(root, "rev-parse", "HEAD")
    diff = _git(root, "diff", "HEAD")
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", ".")
    if diff is None or untracked is None:
        return (head.decode().strip() if head else None, None)
    digest = hashlib.sha256(diff)
    for name in sorted(item for item in untracked.decode("utf-8", "surrogateescape").split("\0") if item):
        path = root / name
        content = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "-"
        digest.update(f"\0untracked\0{name}\0{content}".encode("utf-8", "surrogateescape"))
    return (head.decode().strip() if head else None, digest.hexdigest())


def plan_experiment(spec: ExperimentSpec, tasks: list[TaskSpec], *, out: Path | None = None) -> ExperimentRecord:
    """Assemble each arm for each task in its own process and compare the arms.

    Writes ``experiment.json`` and one ``arms/<arm>/arm.json`` when ``out`` is
    given. The arm record holds the assembly of the first task. A task's own
    patch can make an arm assemble differently, so ``arms/<arm>/by_task.json``
    lists the fingerprint of every task, and each trial is checked against the
    fingerprint of its own task.
    """
    started_at = datetime.now(UTC).isoformat()
    if out is not None:
        require_new_output(out)
    if not tasks:
        raise PlanRefused("the experiment selects no tasks")
    check_credentials(spec, tasks)
    check_supported(tasks)
    check_lever(spec)

    from .trial import assemble_in_subprocess

    assemblies: dict[str, dict[str, dict[str, Any]]] = {arm: {} for arm in ("control", "treatment")}
    with tempfile.TemporaryDirectory(prefix="agent-tasks-plan-") as scratch:
        for task in tasks:
            for arm in assemblies:
                work = Path(scratch) / task.id / arm
                home = work / "home"
                assemblies[arm][task.id] = assemble_in_subprocess(work, trial_config(spec, task, spec.arms[arm], home), trial_context(task, spec.arms[arm]), text=task.turns[0])

    diff: list[str] = []
    identical = []
    for task in tasks:
        control, treatment = assemblies["control"][task.id], assemblies["treatment"][task.id]
        if control["fingerprint"] == treatment["fingerprint"]:
            identical.append(task.id)
        diff += [path for path in descriptor_diff(control["descriptor"], treatment["descriptor"]) if path not in diff]
    if identical:
        fingerprint = assemblies["control"][identical[0]]["fingerprint"][:12]
        raise PlanRefused(f"both arms assemble to the same agent (fingerprint {fingerprint}) for: {', '.join(identical)}; the declared lever {spec.declared_lever!r} changes nothing this experiment can measure")

    head, diff_sha = git_provenance()
    spec_dump = spec.model_dump(mode="json")
    record = ExperimentRecord(
        name=spec.name,
        declared_lever=spec.declared_lever,
        spec=spec_dump,
        spec_sha256=_sha256_json(spec_dump),
        tasks={task.id: TaskDigests(input=task_input_digest(task), grader=task_grader_digest(task)) for task in tasks},
        trials=spec.trials,
        model=model_identity(spec.model),
        git_head=head,
        git_diff_sha256=diff_sha,
        descriptor_diff=diff,
        started_at=started_at,
    )
    if out is not None:
        write_json(out / EXPERIMENT_FILE, record)
        first = tasks[0].id
        for arm, by_task in assemblies.items():
            arm_spec = spec.arms[arm]
            write_json(
                arm_dir(out, arm) / ARM_FILE,
                ArmRecord(arm=arm, config_patch=arm_spec.config, context=arm_spec.context, fingerprint=by_task[first]["fingerprint"], descriptor=by_task[first]["descriptor"]),
            )
            write_json(arm_dir(out, arm) / BY_TASK_FILE, {task_id: item["fingerprint"] for task_id, item in by_task.items()})
    return record
