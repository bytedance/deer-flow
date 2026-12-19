"""Assemble both arms offline, compare them, and refuse a comparison that compares nothing.

Each arm is assembled in its own process, from the same config, run context
and first message a trial of that arm uses. The process boots the Gateway
in-process and starts one run, because the run worker adds tools and
middlewares that a bare factory call does not see; the run is stopped where
the factory finishes the descriptor, so no model is called and nothing touches
the network. ``plan`` refuses when:

- a task needs a scenario this batch does not support (``interaction:
  autonomous`` needs the internal-caller token; ``sandbox: docker`` needs an
  explicit Docker environment);
- a task or arm patch sets a runner-owned setting (``config.RUNNER_OWNED``),
  names a class outside ``config.ALLOWED_USE``, or sets a top-level key that
  is not a field of ``AppConfig``;
- a seed file would not be stored under its own name, a script of the
  scripted model cannot be played, or the value of a referenced variable
  occurs in a staged file;
- the arms' patches differ outside the declared lever, or not at it;
- a configuration comparison assembles the same agent twice, or a source
  comparison prepares identical Harness implementations.

``plan`` gives the execution an id and stages every task (``spec.stage_task``)
and every script once. With ``--out`` the copies go to ``staged/`` in the
output directory, and ``run`` plays them; without it they go to a scratch
directory that ends with the plan.

Descriptors are redacted (``config.redact``) before they are written or
fingerprinted, so neither a file nor a published fingerprint is derived from
a credential. Whether the arms differ is decided on the resolved descriptors:
each assembly process returns a digest of its unredacted descriptor, salted
with a value that ``plan`` holds in memory and passes in the environment. The
digests are compared in memory and written nowhere.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from itertools import product
from pathlib import Path
from typing import Any, Literal

from . import config
from .bundle import ARM_FILE, EXPERIMENT_FILE, STAGED_DIR, ArmRecord, ExperimentRecord, TaskDigests, arm_dir, file_sha256, new_execution_id, staged_scripts_dir, staged_tasks_dir, write_json
from .comparison import PlanRefused, pair_reason, policy_for
from .config import (
    BACKEND_DIR,
    check_redactable,
    env_references,
    environment_owned,
    foreign_uses,
    is_scripted,
    merged_models,
    merged_settings,
    model_identity,
    owned_reason,
    redact_tree,
    redaction_values,
    referenced_values,
    trial_budget,
    trial_config,
    trial_context,
    values_in_files,
)
from .environment import FrozenEnvironment, known_capability, load_profile
from .evidence import EvidencePlan, EvidenceRequirement, native_providers, resolve_evidence
from .interventions.base import check_lever, resolve_intervention
from .interventions.config.rules import changed_paths as changed_paths
from .interventions.config.rules import format_path, leaf_paths
from .interventions.config.rules import patch_difference as patch_difference
from .materials import FrozenMaterials, harness
from .materials.git import tree
from .progress import ProgressCallback, emit
from .spec import ExperimentSpec, TaskSpec, require_unique_tasks, script_path, seed_name_problems, stage_task, task_grader_digest, task_input_digest
from .turns import schedule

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


def _counts_or_describes(key: Any, value: Any) -> bool:
    """Whether a number or boolean under ``key`` is a setting and not a credential.

    A key whose last word describes a credential (``auth.enabled``,
    ``token_limit``) holds no credential, and a key that ends in the plural
    ``tokens`` holds a count (``max_tokens``).
    """
    words = _words(key)
    if not words:
        return False
    if words[-1] in _DESCRIBING_LAST_WORDS:
        return True
    return words[-1] == "tokens" and isinstance(value, int | float) and not isinstance(value, bool)


def literal_secrets(value: Any, path: str = "", *, secret: bool = False, headers: bool = False, key: Any = None) -> list[str]:
    """Paths (with the reason) of values that hold a credential instead of referring to one.

    Refused: a value at or anywhere below a secret-like key that is not a
    ``$NAME`` reference, numbers and booleans included, except a number or
    boolean that ``_counts_or_describes`` reads as a setting; every literal
    value anywhere in a mapping of headers, numbers included; a URL with user
    info; a ``Bearer <token>`` value. The meaning of the key decides and not
    the type of the value: ``api_key: 12345678`` is a credential. A reference
    is ``$`` and a valid variable name, so ``$`` and ``$1`` are literal values.
    DeerFlow's config loader resolves a ``$NAME`` only when it is the whole
    value, so ``Bearer $TOKEN`` and ``https://user:$PASS@host`` reach the
    provider as written; the variable must hold the whole value. The value
    itself never appears in the result.

    A false positive costs nothing but a variable: any value can be given by
    reference.
    """
    found: list[str] = []
    if isinstance(value, Mapping):
        for item_key, item in value.items():
            in_headers = headers or (_header_key(item_key) and isinstance(item, Mapping))
            below = secret or in_headers or _secret_key(item_key)
            found += literal_secrets(item, f"{path}.{item_key}" if path else str(item_key), secret=below, headers=in_headers, key=item_key)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found += literal_secrets(item, f"{path}[{index}]", secret=secret, headers=headers, key=key)
    elif isinstance(value, str) and value:
        if _BEARER.match(value):
            found.append(f"{path} (a bearer token; put the whole header value in a variable)")
        elif _URL_USERINFO.match(value):
            found.append(f"{path} (a URL with user info; put the whole URL in a variable)")
        elif secret and not _REFERENCE.match(value):
            found.append(path)
    elif isinstance(value, bool | int | float):
        if headers or (secret and not _counts_or_describes(key, value)):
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


def _config_fields() -> frozenset[str]:
    from deerflow.config.app_config import AppConfig

    return frozenset(AppConfig.model_fields)


def check_patches(spec: ExperimentSpec, tasks: list[TaskSpec], environment: FrozenEnvironment | None = None) -> None:
    """Refuse a task or arm patch that sets a runner-owned setting, names a class it may not, or sets a key ``AppConfig`` does not have.

    ``AppConfig`` keeps an unknown top-level key as an extra value without
    checking it. The Gateway reads a few such keys (``uploads``, ``channels``),
    and a misspelled section or a dotted key such as
    ``"run_events.track_token_usage"`` sets nothing and still looks like a
    difference between the arms. Nothing tells the two apart, so every key
    outside ``AppConfig``'s fields is refused.
    """
    if environment is None:
        environment = load_profile(spec.environment)
    fields = _config_fields()
    patches = [(f"arms.{arm}.config", arm_spec.config) for arm, arm_spec in spec.arms.items()] + [(f"tasks.{task.id}.config", task.config) for task in tasks]
    owned: list[str] = []
    unknown: list[str] = []
    classes: list[str] = []
    for where, patch in patches:
        owned.extend(f"{where}.{key} (runner-owned by the Docker environment)" for key in environment_owned(environment) if key in patch)
        for path in leaf_paths(patch):
            hit = owned_reason(path)
            if hit is not None:
                owned.append(f"{format_path(path, where)} (runner-owned {format_path(hit[0])}: {hit[1]})")
        unknown += [format_path((key,), where) for key in patch if key not in fields]
        classes += [f"{where}.{path}" for path in foreign_uses(patch)]
    problems = []
    if owned:
        problems.append("patches may not set settings the runner owns, because the comparison and its evidence depend on them: " + "; ".join(owned))
    if classes:
        problems.append(
            "patches may name only the classes in config.ALLOWED_USE outside models:, because the Gateway imports a class with its own privileges "
            "and a tool class can act on the host, reach the network or call a model outside models: " + ", ".join(classes)
        )
    if unknown:
        problems.append(
            "these keys are not fields of AppConfig; AppConfig keeps such a key unchecked, the Gateway reads a few of them, and plan cannot tell one it reads "
            "from a misspelling or a dotted key that sets nothing (write a nested setting as nested keys): " + ", ".join(unknown)
        )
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
    require_new_output(out)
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
        reason = "is not empty" if out.is_dir() else "is not a directory"
        raise PlanRefused(f"{out} {reason}. The output directory must be new or empty. Choose another path with --out.")


def check_supported(tasks: list[TaskSpec], environment: FrozenEnvironment | None = None) -> None:
    autonomous = [task.id for task in tasks if task.interaction == "autonomous"]
    if environment is None:
        environment = load_profile(None)
    required = environment.sandbox
    incompatible = [f"{task.sandbox} ({task.id})" for task in tasks if task.sandbox != required]
    problems = []
    if autonomous:
        problems.append(f"interaction 'autonomous' needs the internal-caller token, which this runner does not hold: {', '.join(autonomous)}")
    if incompatible:
        problems.append(f"the selected environment requires sandbox: {required}, incompatible tasks: {', '.join(incompatible)}")
    for task in tasks:
        missing = set(task.requires).difference(environment.capabilities)
        unknown = {name for name in missing if not known_capability(name)}
        if unknown:
            problems.append(f"{task.id} requires unknown capabilities: {', '.join(sorted(unknown))}")
        if unavailable := missing - unknown:
            problems.append(f"{task.id} requires missing capabilities: {', '.join(sorted(unavailable))}")
    if problems:
        raise PlanRefused("unsupported tasks; " + "; ".join(problems))


def check_seed_names(tasks: list[TaskSpec]) -> None:
    """Refuse a seed file the Gateway would not store under its own name (``spec.seed_name_problems``).

    The upload endpoint skips such a file and still answers with success, so
    the input digest would cover a file the agent never gets.
    """
    problems = [f"{task.id}: {problem}" for task in tasks for problem in seed_name_problems(task)]
    if problems:
        raise PlanRefused("the agent would not get these seed files as they are named, and the input digest covers them: " + "; ".join(problems))


def scripted_tasks(spec: ExperimentSpec, tasks: list[TaskSpec]) -> list[TaskSpec]:
    """The tasks one of whose trials can call the scripted model, after the task and arm patches."""
    ids = {task_id for task_id, _, _, model in merged_models(spec, tasks) if is_scripted(model)}
    return [task for task in tasks if task.id in ids]


def _validate_script(path: Path) -> None:
    # Load LangChain only for scripted plans, after the observer has started.
    from ..runtime.scripted_model import ScriptFault, load_script

    try:
        load_script(path)
    except ScriptFault as fault:
        raise PlanRefused(str(fault)) from fault


def check_scripts(spec: ExperimentSpec, tasks: list[TaskSpec], scripts_dir: Path) -> None:
    """Refuse a scripted task without a script, or with one that cannot be played (``load_script``).

    This reads the scripts where they are; ``plan_claimed`` loads the staged
    copies again, because those are what the trials play.
    """
    needed = scripted_tasks(spec, tasks)
    if needed and (scripts_dir.is_symlink() or any(script_path(task, scripts_dir).is_symlink() for task in needed)):
        raise PlanRefused("linked scripted input")
    missing = [task.id for task in needed if not script_path(task, scripts_dir).is_file()]
    if missing:
        raise PlanRefused(f"the scripted model has no script for: {', '.join(missing)} (looked in {scripts_dir})")
    for task in needed:
        _validate_script(script_path(task, scripts_dir))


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
    references = set().union(*(env_references(merged_settings(spec, task, spec.arms[arm], Path("home"))) for task in tasks for arm in spec.arms))
    reserved = {"AGENT_TASKS_CONTAINER_PREFIX", "AGENT_TASKS_ENV_DIR", "AGENT_TASKS_PREVIEW"}
    if references & reserved or any(name.startswith(("DOCKER_", "DEER_FLOW_SANDBOX_")) for name in references):
        raise PlanRefused("experiment references a runner environment variable")
    return references


def check_experiment(spec: ExperimentSpec, tasks: list[TaskSpec], *, require_scripted: bool = False, selected: FrozenEnvironment | None = None) -> FrozenEnvironment:
    """Check all process-free constraints and return the selected profile for preflight.

    ``selected`` is the profile a caller has already loaded, so the registry is read once.
    """
    if not tasks:
        raise PlanRefused("the experiment selects no tasks")
    require_unique_tasks(tasks)
    if selected is None:
        selected = load_profile(spec.environment)
    check_patches(spec, tasks, selected)
    if require_scripted:
        # Check every model after applying the task and arm overrides.
        models = merged_models(spec, tasks)
        providers = sorted({f"{model.get('name')!r} ({model.get('use')}) in {task_id}/{arm}" for task_id, arm, _, model in models if not is_scripted(model)})
        if providers:
            raise ValueError(f"these models call a provider; pass live=True (--live) to allow that: {', '.join(providers)}")
    check_credentials(spec, tasks)
    check_supported(tasks, selected)
    check_seed_names(tasks)
    check_lever(spec)
    values = referenced_values(trial_references(spec, tasks))
    check_redactable(values)
    return selected


def plan_experiment(spec: ExperimentSpec, tasks: list[TaskSpec], *, out: Path | None = None, scripts_dir: Path | None = None, progress: ProgressCallback | None = None) -> ExperimentRecord:
    """Stage the inputs, assemble each arm for each task in its own process, and compare the arms.

    Writes ``experiment.json``, ``staged/`` and one ``arms/<arm>/arm.json``
    when ``out`` is given, after claiming ``out`` (``claim_output``). The arm
    record holds the assembly of the first task. A task's own patch can make
    an arm assemble differently, so ``ExperimentRecord.fingerprints`` holds the
    fingerprint of every planned trial, and each trial is checked against the
    fingerprint of its own task. ``scripts_dir`` defaults to ``scripted/``.
    """
    return prepare_plan(spec, tasks, out=out, scripts_dir=scripts_dir, purpose="preview", progress=progress)


def prepare_plan(
    spec: ExperimentSpec,
    tasks: list[TaskSpec],
    *,
    out: Path | None,
    scripts_dir: Path | None,
    purpose: Literal["preview", "offline", "live"],
    progress: ProgressCallback | None,
) -> ExperimentRecord:
    """Validate and claim the output exactly once before starting any Gateway."""
    emit(progress, "checking", name=spec.name)
    scripts_dir = Path(scripts_dir or spec.scripts_dir).absolute()
    if out is not None:
        out = Path(out).absolute()
        require_new_output(out)
    selected = check_experiment(spec, tasks, require_scripted=purpose == "offline")
    check_scripts(spec, tasks, scripts_dir)
    if out is not None:
        claim_output(out)
    if purpose != "preview":
        emit(progress, "planning")
    return plan_claimed(spec, tasks, selected=selected, out=out, scripts_dir=scripts_dir, progress=progress)


def stage_inputs(spec: ExperimentSpec, tasks: list[TaskSpec], root: Path, scripts_dir: Path) -> tuple[list[TaskSpec], dict[str, str]]:
    """Stage every task and every script below ``root``; return the staged tasks and the scripts' SHA-256 by task id.

    Each staged script is loaded, because it is what a trial plays. A value
    that redaction replaces may not occur in a staged file: redaction never
    rewrites ``staged/``, so the trial would either play the value or keep it
    in the output directory.
    """
    staged = [stage_task(task, staged_tasks_dir(root)) for task in tasks]
    scripts: dict[str, str] = {}
    for task in scripted_tasks(spec, staged):
        target = script_path(task, staged_scripts_dir(root))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(script_path(task, scripts_dir), target)
        _validate_script(target)
        scripts[task.id] = file_sha256(target)
    return staged, scripts


def _check_staged_values(root: Path, values: Mapping[str, str]) -> None:
    """Scan all inputs, including Git material, before preview or saving the plan."""
    found = values_in_files(root / STAGED_DIR, values, relative_to=root)
    if found:
        raise PlanRefused(
            f"the values of referenced variables occur in staged files: {', '.join(found)}; the runner replaces such a value by its $NAME in every file a trial "
            "leaves and never rewrites staged/, so a trial would play a file that is not the planned one or keep the value in the output directory. "
            "Change the file, or give the variable a value that does not occur in it"
        )


def plan_evidence(spec: ExperimentSpec, tasks: list[TaskSpec]) -> EvidencePlan:
    requirements = []
    for task in tasks:
        for check in task.checks:
            for evidence in check.requires:
                requirements.append(EvidenceRequirement(evidence=evidence, requested_by=f"{task.id}/{check.id}"))
    for requests in (spec.evidence, *(task.evidence for task in tasks)):
        if requests:
            for required, ids in ((True, requests.required), (False, requests.optional)):
                requirements.extend(EvidenceRequirement(evidence=item, required=required, requested_by="designer") for item in ids)
    if not requirements:
        return EvidencePlan()
    plan = resolve_evidence(requirements, [*native_providers(), *(binding.descriptor for binding in config.APPROVED_OBSERVERS)])
    config.observer_bindings(plan)
    return plan


def freeze_environment(spec: ExperimentSpec, *, selected: FrozenEnvironment | None = None) -> FrozenEnvironment:
    """Resolve once for all arms. Only the physical image IDs may come from preflight."""
    from ..runtime.environments import preflight

    if selected is None:
        selected = load_profile(spec.environment)
    environment = preflight(selected)
    environment.require_resolved()
    if selected.model_copy(update={"image_id": environment.image_id, "proxy_image_id": environment.proxy_image_id}) != environment:
        raise PlanRefused("environment preflight changed the selected profile")
    return environment


def plan_claimed(spec: ExperimentSpec, tasks: list[TaskSpec], *, selected: FrozenEnvironment, out: Path | None, scripts_dir: Path | None = None, progress: ProgressCallback | None = None) -> ExperimentRecord:
    """``plan_experiment`` for a caller that has run ``check_experiment`` and ``check_scripts`` and holds ``out``."""
    evidence = plan_evidence(spec, tasks)
    started_at = datetime.now(UTC).isoformat()
    from ..runtime import assembly, environments

    environment = freeze_environment(spec, selected=selected)

    scripts_dir = Path(scripts_dir or spec.scripts_dir).absolute()
    references = trial_references(spec, tasks)
    values = redaction_values(references)
    # Held in memory only: the resolved digests cannot be tied to a value without it.
    salt = secrets.token_hex(32)
    assemblies: dict[str, dict[str, dict[str, Any]]] = {arm: {} for arm in ("control", "treatment")}
    with tempfile.TemporaryDirectory(prefix="agent-tasks-plan-") as scratch:
        root = out if out is not None else Path(scratch) / "plan"
        emit(progress, "staging")
        try:
            staged, scripts = stage_inputs(spec, tasks, root, scripts_dir)
            intervention = resolve_intervention(spec)
            prepared = intervention.apply(root)
            comparison = intervention.describe(prepared, [task.id for task in staged])
            _check_staged_values(root, values)
        except BaseException:
            # A refused copy can hold the value it was refused for.
            shutil.rmtree(root / STAGED_DIR, ignore_errors=True)
            raise
        # Read while the copies exist: without ``out`` they go with the scratch directory.
        digests = {task.id: TaskDigests(input=task_input_digest(task), grader=task_grader_digest(task)) for task in staged}
        total = len(staged) * len(assemblies)
        for index, (task, arm) in enumerate(product(staged, assemblies), start=1):
            emit(progress, "assembling", current=index, total=total, arm=arm, task_id=task.id)
            work = Path(scratch) / "assembly" / task.id / arm
            home = work / "home"
            settings = prepared[arm].settings
            prefix = environments.new_prefix() if environment.provider == "aio-docker" else None
            settings_config = trial_config(spec, task, settings, home, environment=environment, container_prefix=prefix)
            assemblies[arm][task.id] = assembly.assemble_in_subprocess(
                work,
                config.observer_config(settings_config, evidence),
                trial_context(task, settings),
                environment=environment,
                container_prefix=prefix,
                text=task.turn_texts[0],
                redact_names=sorted(references),
                recursion_limit=trial_budget(spec, task).max_steps,
                salt=salt,
                **({"evidence": evidence} if evidence.observers else {}),
                prepared=prepared[arm],
            )
        bindings = FrozenMaterials.capture(prepared, assemblies)

    emit(progress, "comparing")
    diff: list[str] = []
    identical = []
    aliased = []
    for task in staged:
        control, treatment = assemblies["control"][task.id], assemblies["treatment"][task.id]
        reason = pair_reason(comparison, control["fingerprint"], treatment["fingerprint"], resolved=(control["resolved"], treatment["resolved"]))
        if reason == "identical_assembly":
            identical.append(task.id)
        elif reason == "aliased_assembly":
            aliased.append(task.id)
        paths = descriptor_diff(control["descriptor"], treatment["descriptor"])
        try:
            policy_for(comparison).check_diff(paths)
        except ValueError as error:
            raise PlanRefused(f"{task.id}: {error}") from error
        diff += [path for path in paths if path not in diff]
    if identical:
        fingerprint = assemblies["control"][identical[0]]["fingerprint"][:12]
        raise PlanRefused(
            f"both arms assemble to the same descriptor (fingerprint {fingerprint}) for: {', '.join(identical)}; this version cannot check that the declared lever {spec.declared_lever!r} took effect, so it does not run the comparison"
        )
    if aliased:
        raise PlanRefused(
            f"the arms' descriptors differ only before the references in them are resolved, and both arms assemble the same agent for: {', '.join(aliased)}; two variable names for one value are no lever, so the comparison does not run"
        )

    head, diff_sha = git_provenance()
    spec_dump = spec.model_dump(mode="json")
    record = ExperimentRecord(
        name=spec.name,
        execution_id=new_execution_id(),
        declared_lever=spec.declared_lever,
        spec=spec_dump,
        spec_sha256=_sha256_json(spec_dump),
        tasks=digests,
        turn_plans={task.id: steps for task in staged if (steps := schedule(task))},
        comparison=comparison,
        subjects=bindings.subjects,
        materials=bindings.materials,
        evidence_plan=evidence if evidence.entries else None,
        environment=environment,
        previews=bindings.previews,
        scripts=scripts,
        fingerprints={arm: {task_id: item["fingerprint"] for task_id, item in by_task.items()} for arm, by_task in assemblies.items()},
        trials=spec.trials,
        model=model_identity(spec.model),
        git_head=head,
        git_diff_sha256=diff_sha,
        descriptor_diff=diff,
        started_at=started_at,
    )
    if out is not None:
        emit(progress, "saving")
        write_json(out / EXPERIMENT_FILE, record)
        first = staged[0].id
        for arm, by_task in assemblies.items():
            arm_spec = prepared[arm].settings
            write_json(
                arm_dir(out, arm) / ARM_FILE,
                ArmRecord(arm=arm, config_patch=arm_spec.config, context=arm_spec.context, fingerprint=by_task[first]["fingerprint"], descriptor=by_task[first]["descriptor"]),
            )
        # The descriptors were redacted where they were built; this covers what
        # else was written. ``staged/`` holds no value (``_check_staged_values``) and is
        # never rewritten.
        redact_tree(out, values, skip=[out / STAGED_DIR])
    return record


def execution_code() -> dict[str, Any]:
    """Content and dependency pins for a separately confirmed execution.

    ``host`` holds one digest per part (``harness.HOST_PARTS``) so that a
    refusal can name the part that drifted.
    """
    return {
        "host": harness.host_parts(),
        "harness": _sha256_json(tree(BACKEND_DIR / "packages/harness/deerflow")),
        "dependencies": harness.dependencies(),
    }


# What ``check_frozen_plan`` reports as drifted. The archive stores these names.
FROZEN_DRIFTS = ("definition or selection", "environment", "script", "observer", "turn schedule", "task or evaluator", "source")


@contextmanager
def _drift(name: str) -> Iterator[None]:
    """Tag a refusal of one check with what drifted; the message stays for a direct caller."""
    try:
        yield
    except PlanRefused as error:
        if error.drift is None:
            error.drift = name
        raise
    except ValueError as error:
        raise PlanRefused(str(error), drift=name) from error


def check_frozen_plan(out: Path, record: ExperimentRecord, spec: ExperimentSpec, tasks: list[TaskSpec], *, live: bool) -> None:
    """Refuse drift before claiming the run or starting a single worker.

    Every refusal is a ``PlanRefused`` whose ``drift`` is one of
    ``FROZEN_DRIFTS``, except the plain ``ValueError`` of ``check_experiment``
    that asks for ``live=True``.
    """
    if not record.batch or not record.comparison or spec.model_dump(mode="json") != record.spec or list(record.tasks) != [t.id for t in tasks]:
        raise PlanRefused("definition or selection drift", drift="definition or selection")
    # Read the selected profile once, before the checks that depend on it. A
    # profile file that no longer loads or no longer matches the record is an
    # environment drift, whichever later check it would also fail.
    with _drift("environment"):
        selected = load_profile(spec.environment)
        if record.environment is not None and record.environment.model_copy(update={"image_id": None, "proxy_image_id": None}) != selected:
            raise PlanRefused("environment drift")
    # Compare each task with the record before any check that reads it: an
    # edited task is a task drift, whichever later check it would also fail,
    # and it never starts a preflight.
    for task in tasks:
        with _drift("turn schedule"):
            if record.turn_plans.get(task.id, []) != schedule(task):
                raise PlanRefused("turn schedule drift")
        with _drift("task or evaluator"):
            if record.tasks[task.id] != TaskDigests(input=task_input_digest(task), grader=task_grader_digest(task)):
                raise PlanRefused("task or evaluator drift")
    try:
        check_experiment(spec, tasks, require_scripted=not live, selected=selected)
    except ValueError as error:
        if not isinstance(error, PlanRefused) and "pass live=True" in str(error):
            raise
        with _drift("definition or selection"):
            raise
    if record.environment is not None or spec.environment is not None:
        with _drift("environment"):
            # Pass the frozen IDs to the adapter so it can reject a retagged image
            # before starting a probe. Static profile equality was checked above.
            if freeze_environment(spec, selected=record.environment or selected) != record.environment:
                raise PlanRefused("environment drift")
    with _drift("script"):
        check_scripts(spec, tasks, spec.scripts_dir)
        for task in tasks:
            if task.id in record.scripts and file_sha256(script_path(task, spec.scripts_dir)) != record.scripts[task.id]:
                raise PlanRefused("script drift")
    with _drift("observer"):
        if plan_evidence(spec, tasks) != (record.evidence_plan or EvidencePlan()):
            raise PlanRefused("observer drift")
    with _drift("source"):
        resolve_intervention(spec).verify(record, out)
