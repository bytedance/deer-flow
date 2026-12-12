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
- a task or arm patch sets a runner-owned setting (``config.RUNNER_OWNED``) or
  a top-level key that ``config.yaml`` does not have;
- the arms' patches differ outside the declared lever, or not at it;
- the two arms assemble to the same descriptor, so nothing shows that the
  lever took effect.

Descriptors are redacted (``config.redact``) before they are written or
fingerprinted, so neither a file nor a published fingerprint is derived from
a credential.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .bundle import ARM_FILE, EXPERIMENT_FILE, ArmRecord, ExperimentRecord, TaskDigests, arm_dir, write_json
from .config import BACKEND_DIR, check_redactable, env_references, leaf_paths, merged_models, model_identity, owned_reason, redact_tree, redaction_values, referenced_values, trial_config, trial_context
from .spec import ExperimentSpec, TaskSpec, require_unique_tasks, task_grader_digest, task_input_digest

# Descriptor fields that are reported but are not part of the fingerprint.
BY_TASK_FILE = "by_task.json"
# Words in a key name that mark a credential. A string under such a key, or
# anywhere below it, must be a ``$NAME`` reference.
_SECRET_WORDS = frozenset({"key", "token", "secret", "password", "passwd", "authorization", "auth", "cookie", "credential", "bearer", "jwt"})
# A key that ends in one of these words describes a credential and does not hold
# one: ``api_key_env`` names a variable, ``token_url`` an endpoint and
# ``token_counting`` a strategy. Without this list such settings could not be
# patched by an experiment. ``header`` is not one of them: ``X-Auth-Header``
# holds what it names.
_DESCRIBING_LAST_WORDS = frozenset({"env", "name", "names", "url", "uri", "endpoint", "method", "type", "mode", "strategy", "counting", "count", "usage", "limit", "budget", "path", "file", "dir", "prefix", "ttl", "id", "enabled"})
# A mapping under a key that ends in one of these holds HTTP headers. Any
# header can carry a credential, so every string in it must be a reference.
_HEADER_WORDS = frozenset({"header", "headers"})
_KEY_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+")
# ``$`` and a valid variable name: the only form that refers to a value.
_REFERENCE = re.compile(r"^\$[A-Za-z_][A-Za-z0-9_]*$")
# ``scheme://user@host`` or ``scheme://user:password@host``: a credential inside a URL, under any key.
_URL_USERINFO = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/?#@\s]+@")
# ``Bearer <token>``, under any key.
_BEARER = re.compile(r"^\s*bearer\s+\S", re.IGNORECASE)
_HOW = "set a variable to the value and write $NAME in its place; a value that is no secret can be given the same way"

_UNFINGERPRINTED = frozenset({"build", "requested_model"})
# List fields whose entries are compared by name.
_NAMED_LISTS = ("tools", "middlewares")
_ORDERED_LISTS = ("middlewares",)


class PlanRefused(ValueError):
    """The experiment cannot run as written. The message says why."""


def _words(key: Any) -> list[str]:
    return [word.lower() for word in _KEY_WORD.findall(str(key))]


def _secret_key(key: Any) -> bool:
    """Whether a key name says its value is a credential.

    The name is split into words (``X-Auth-Token``, ``apiKey`` and ``api_keys``
    all split), so ``author`` and ``keywords`` do not match ``auth`` and ``key``.
    """
    words = _words(key)
    if not words or words[-1] in _DESCRIBING_LAST_WORDS:
        return False
    return any(word in _SECRET_WORDS or word.removesuffix("s") in _SECRET_WORDS for word in words)


def _header_key(key: Any) -> bool:
    words = _words(key)
    return bool(words) and words[-1] in _HEADER_WORDS


def literal_secrets(value: Any, path: str = "", *, secret: bool = False) -> list[str]:
    """Paths (with the reason) of values that hold a credential instead of referring to one.

    Refused: a string at or anywhere below a secret-like key, or anywhere in a
    mapping of headers, that is not a ``$NAME`` reference; a URL with user
    info; a ``Bearer <token>`` value. A reference is ``$`` and a valid variable
    name, so ``$`` and ``$1`` are literal values. DeerFlow's config loader
    resolves a ``$NAME`` only when it is the whole value, so ``Bearer $TOKEN``
    and ``https://user:$PASS@host`` reach the provider as written; the variable
    must hold the whole value. Numbers and booleans pass: ``max_tokens`` shares
    the key words. The value itself never appears in the result.

    A false positive costs nothing but a variable: any value can be given by
    reference.
    """
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            below = secret or _secret_key(key) or (_header_key(key) and isinstance(item, Mapping))
            found += literal_secrets(item, f"{path}.{key}" if path else str(key), secret=below)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found += literal_secrets(item, f"{path}[{index}]", secret=secret)
    elif isinstance(value, str) and value:
        if _BEARER.match(value):
            found.append(f"{path} (a bearer token; put the whole header value in a variable)")
        elif _URL_USERINFO.match(value):
            found.append(f"{path} (a URL with user info; put the whole URL in a variable)")
        elif secret and not _REFERENCE.match(value):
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
        raise PlanRefused(f"credentials must be environment references such as $OPENAI_API_KEY, not literal values: {', '.join(found)}; {_HOW}")


def format_path(path: tuple[str, ...], prefix: str = "") -> str:
    """``a.b`` for a nested path; a key that holds a dot is shown as ``["a.b"]``."""
    shown = prefix
    for key in path:
        shown += f'["{key}"]' if "." in key else (f".{key}" if shown else key)
    return shown


def _config_fields() -> frozenset[str]:
    from deerflow.config.app_config import AppConfig

    return frozenset(AppConfig.model_fields)


def check_patches(spec: ExperimentSpec, tasks: list[TaskSpec]) -> None:
    """Refuse a task or arm patch that sets a runner-owned setting or a key ``config.yaml`` does not have.

    ``AppConfig`` keeps an unknown top-level key without complaint, so a
    misspelled section, or a dotted key such as ``"run_events.track_token_usage"``,
    would set nothing and still look like a difference between the arms.
    """
    fields = _config_fields()
    patches = [(f"arms.{arm}.config", arm_spec.config) for arm, arm_spec in spec.arms.items()] + [(f"tasks.{task.id}.config", task.config) for task in tasks]
    owned: list[str] = []
    unknown: list[str] = []
    for where, patch in patches:
        for path in leaf_paths(patch):
            hit = owned_reason(path)
            if hit is not None:
                owned.append(f"{format_path(path, where)} (runner-owned {format_path(hit[0])}: {hit[1]})")
        unknown += [format_path((key,), where) for key in patch if key not in fields]
    problems = []
    if owned:
        problems.append("patches may not set settings the runner owns, because the comparison and its evidence depend on them: " + "; ".join(owned))
    if unknown:
        problems.append("these keys are not settings of config.yaml, so they would change nothing (write a nested setting as nested keys): " + ", ".join(unknown))
    if problems:
        raise PlanRefused("; ".join(problems))


OWNER_FILE = ".agent-tasks-owner"


def claim_output(out: Path) -> Path:
    """Take ``out`` for one experiment: it must be new or empty, and it is claimed at once.

    The claim is a file created exclusively, so of two runs that check the same
    directory at the same moment only one can create it; the other finds the
    directory taken. The file stays for the life of the output directory.
    """
    out = Path(out).absolute()
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise PlanRefused(f"{out} exists and is not empty; the output directory must be new or empty, so one experiment's files never mix with another's")
    out.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(out / OWNER_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise PlanRefused(f"{out} was claimed by another run at the same moment; the output directory must be new or empty") from None
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"pid": os.getpid(), "claim": uuid.uuid4().hex, "at": datetime.now(UTC).isoformat()}) + "\n")
    others = sorted(path.name for path in out.iterdir() if path.name != OWNER_FILE)
    if others:
        raise PlanRefused(f"{out} was written by another process while it was claimed ({', '.join(others)}); the output directory must be new or empty")
    return out


def require_new_output(out: Path) -> None:
    """Refuse an output directory that exists and is not empty, without writing anything."""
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


def _patch_differences(spec: ExperimentSpec) -> list[tuple[str, tuple[str, ...]]]:
    """``(section, path)`` at which the two arms' patches differ, paths as tuples of keys."""
    control, treatment = spec.arms["control"], spec.arms["treatment"]
    differing = []
    for section in ("config", "context"):
        left = leaf_paths(getattr(control, section))
        right = leaf_paths(getattr(treatment, section))
        differing += [(section, path) for path in sorted(set(left) | set(right)) if not _same(left.get(path, _MISSING), right.get(path, _MISSING))]
    return differing


def _shown(section: str, path: tuple[str, ...]) -> str:
    return format_path(("context", *path) if section == "context" else path)


def patch_difference(spec: ExperimentSpec) -> list[str]:
    """Config and context paths at which the two arms' patches differ.

    Config paths are bare (``tool_search.enabled``) and context paths carry a
    ``context.`` prefix (``context.subagent_enabled``). A key that holds a dot
    is one key and is shown as ``["a.b"]``.
    """
    return [_shown(section, path) for section, path in _patch_differences(spec)]


_MISSING = object()


def _same(left: Any, right: Any) -> bool:
    """Equal in type and value: ``0`` and ``False``, or ``1`` and ``1.0``, are different settings."""
    if left is _MISSING or right is _MISSING:
        return left is right
    return json.dumps(left, sort_keys=True, default=repr) == json.dumps(right, sort_keys=True, default=repr)


def check_lever(spec: ExperimentSpec) -> None:
    """The arms must differ at the declared lever and nowhere else.

    A lever names a config path (``tool_search.enabled``) or a run context key
    (``subagent_enabled`` or ``context.subagent_enabled``); its dots separate
    keys. Patch paths are compared as tuples of keys, so a patch key that
    holds a dot never stands for a nested setting. A path counts as the lever
    only when it is the lever or lies below it: a patch that replaces a parent
    (a whole list, or a mapping set to ``None``) changes the lever's siblings
    too, so it is a stray difference. The lever must change in one place,
    config or context, not in both.
    """
    lever = spec.declared_lever
    key = lever.removeprefix("context.")
    lever_path = tuple(key.split("."))
    if not key or lever == "context" or any(not part for part in lever_path):
        raise PlanRefused(f"the declared lever {lever!r} does not name one config path or context key")
    context_only = lever.startswith("context.")

    def under_lever(section: str, path: tuple[str, ...]) -> bool:
        if section == "config" and context_only:
            return False
        return path[: len(lever_path)] == lever_path

    differing = _patch_differences(spec)
    stray = [_shown(section, path) for section, path in differing if not under_lever(section, path)]
    if stray:
        raise PlanRefused(f"the arms differ outside the declared lever {lever!r}: {', '.join(stray)}")
    if not differing:
        raise PlanRefused(f"the arms' patches do not differ at the declared lever {lever!r}")
    sections = {section for section, _ in differing}
    if len(sections) > 1:
        raise PlanRefused(f"the declared lever {lever!r} differs in both config and run context: {', '.join(_shown(section, path) for section, path in differing)}; change it in one place")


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


def trial_references(spec: ExperimentSpec, tasks: list[TaskSpec]) -> set[str]:
    """Every ``$NAME`` a trial config of this experiment refers to."""
    return set().union(*(env_references(trial_config(spec, task, spec.arms[arm], Path("home"))) for task in tasks for arm in spec.arms))


def check_experiment(spec: ExperimentSpec, tasks: list[TaskSpec]) -> dict[str, str]:
    """Every refusal that needs no process. Returns the referenced values a run must redact."""
    if not tasks:
        raise PlanRefused("the experiment selects no tasks")
    require_unique_tasks(tasks)
    check_patches(spec, tasks)
    check_credentials(spec, tasks)
    check_supported(tasks)
    check_lever(spec)
    values = referenced_values(trial_references(spec, tasks))
    check_redactable(values)
    return values


def plan_experiment(spec: ExperimentSpec, tasks: list[TaskSpec], *, out: Path | None = None) -> ExperimentRecord:
    """Assemble each arm for each task in its own process and compare the arms.

    Writes ``experiment.json`` and one ``arms/<arm>/arm.json`` when ``out`` is
    given, after claiming ``out`` (``claim_output``). The arm record holds the
    assembly of the first task. A task's own patch can make an arm assemble
    differently, so ``arms/<arm>/by_task.json`` lists the fingerprint of every
    task, and each trial is checked against the fingerprint of its own task.
    """
    if out is not None:
        out = Path(out).absolute()
        require_new_output(out)
    check_experiment(spec, tasks)
    if out is not None:
        claim_output(out)
    return plan_claimed(spec, tasks, out=out)


def plan_claimed(spec: ExperimentSpec, tasks: list[TaskSpec], *, out: Path | None) -> ExperimentRecord:
    """``plan_experiment`` for a caller that has run ``check_experiment`` and holds ``out``."""
    started_at = datetime.now(UTC).isoformat()
    from .trial import assemble_in_subprocess

    references = trial_references(spec, tasks)
    assemblies: dict[str, dict[str, dict[str, Any]]] = {arm: {} for arm in ("control", "treatment")}
    with tempfile.TemporaryDirectory(prefix="agent-tasks-plan-") as scratch:
        for task in tasks:
            for arm in assemblies:
                work = Path(scratch) / task.id / arm
                home = work / "home"
                assemblies[arm][task.id] = assemble_in_subprocess(work, trial_config(spec, task, spec.arms[arm], home), trial_context(task, spec.arms[arm]), text=task.turns[0], redact_names=sorted(references))

    diff: list[str] = []
    identical = []
    for task in tasks:
        control, treatment = assemblies["control"][task.id], assemblies["treatment"][task.id]
        if control["fingerprint"] == treatment["fingerprint"]:
            identical.append(task.id)
        diff += [path for path in descriptor_diff(control["descriptor"], treatment["descriptor"]) if path not in diff]
    if identical:
        fingerprint = assemblies["control"][identical[0]]["fingerprint"][:12]
        raise PlanRefused(
            f"both arms assemble to the same descriptor (fingerprint {fingerprint}) for: {', '.join(identical)}; this version cannot check that the declared lever {spec.declared_lever!r} took effect, so it does not run the comparison"
        )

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
        # The descriptors were redacted where they were built; this covers what else was written.
        redact_tree(out, redaction_values(references))
    return record
