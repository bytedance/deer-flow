"""Task and experiment definitions.

A task is the exam question: the prompt, the seed files, the checks and the
scenario it needs. It does not know which variants will be compared.

An experiment compares two sets of configuration or context overrides, or
two implementations of the same pinned Harness or public skill. A trial is one
``(task, arm, repetition)``.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from .repository import ROOT as ROOT
from .repository import checkout_revision

SCRIPTS_DIR = ROOT / "scripted"
TASKS_DIR = ROOT / "tasks"
EXPERIMENTS_DIR = ROOT / "experiments"

TaskType = Literal[
    "artifact_delivery",
    "request_budget",
    "request_stability",
    "skill_use",
    "constraint_after_compaction",
    "compaction_observation",
    "tool_error_recovery",
    "denied_tool_call",
    "subagent_delegation",
    "background_no_clarification",
]

# A check kind names one grading function in ``checks.py``. ``python`` calls a
# function in the task's own ``probe.py``.
CheckKind = Literal["delivered", "file_exists", "json_file", "event", "python"]

_TASK_ID = re.compile(r"[a-z0-9][a-z0-9-]*")


def is_task_id(value: Any) -> bool:
    """Whether ``value`` can name a task. A task is named by its directory under
    ``tasks/``; a path never names one, so evidence cannot point a reader at
    files outside that directory.
    """
    return isinstance(value, str) and _TASK_ID.fullmatch(value) is not None


class PlanRefused(ValueError):
    """The experiment cannot run as written. The message says why.

    ``drift`` names, from a closed set, what a frozen plan no longer matches
    (``plan.check_frozen_plan``). The archive keeps that name and never the
    message, which can quote an input.
    """

    def __init__(self, message: str, *, drift: str | None = None):
        super().__init__(message)
        self.drift = drift


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ``recursion_limit`` as the web UI sends it, and ``max_recursion_limit`` as a
# Gateway has it by default.
MAX_STEPS = 1000


class Budget(_Model):
    """Limits applied to one trial. Both arms always get the same budget."""

    wall_seconds: float = Field(default=600, gt=0)
    max_tokens: int | None = Field(default=None, gt=0)
    # The graph's step limit, sent with every run as ``recursion_limit``. A step
    # is one node of the agent graph and not one model call: a model call with
    # its middleware takes more than ten. The default is what the web UI sends,
    # and the upper bound is the most a Gateway accepts by default. Without a
    # value in the request a run gets the Gateway's own default, which stops a
    # real model after a few calls.
    max_steps: int = Field(default=MAX_STEPS, gt=0, le=MAX_STEPS)


class EvidenceRequests(_Model):
    required: list[str] = Field(default_factory=list)
    optional: list[str] = Field(default_factory=list)


ReportField = Annotated[str, Field(max_length=128, pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")]


class CheckSpec(BaseModel):
    """One check. The kind owns parameters beyond identity, evidence and precondition.

    - ``delivered``: ``path`` must be listed by a ``run.delivery`` event.
    - ``file_exists``: ``path`` must exist in the collected user data.
    - ``json_file``: ``path`` must exist and parse as JSON.
    - ``event``: at least ``min_count`` (default 1) events of ``type``.
    - ``python``: ``fn`` is ``probe:<function>`` in the task's ``probe.py``.

    A ``path`` is relative to the thread's user data, for example
    ``outputs/summary.json`` for ``/mnt/user-data/outputs/summary.json``.
    """

    model_config = ConfigDict(extra="allow")

    id: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    kind: CheckKind
    requires: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    # Explicitly reviewed scalar observations, addressed within the check's fields.
    report_fields: list[ReportField] = Field(default_factory=list, exclude_if=lambda v: not v)
    # A missed precondition means this trial cannot answer the question.
    precondition: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)

    @property
    def params(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


def _safe_parts(name: str) -> list[str]:
    parts = name.split("/")
    if any(not part or part.startswith(".") or part != part.strip() for part in parts) or any(c in name for c in ("\\", ":", "\x00")):
        raise ValueError(f"expected a plain relative path, got {name!r}")
    return parts


def _material_name(name: str) -> str:
    if len(_safe_parts(name)) != 1:
        raise ValueError("turn uploads name files directly under materials/")
    return name


def _snapshot_name(name: str) -> str:
    parts = _safe_parts(name)
    if len(parts) < 2 or parts[0] not in {"uploads", "workspace", "outputs"}:
        raise ValueError("snapshot must be a file under uploads/, workspace/ or outputs/")
    return name


MaterialName = Annotated[str, AfterValidator(_material_name)]
SnapshotName = Annotated[str, AfterValidator(_snapshot_name)]


class Turn(_Model):
    text: str
    uploads: list[MaterialName] = Field(default_factory=list)
    snapshots: list[SnapshotName] = Field(default_factory=list)

    @field_validator("uploads", "snapshots")
    @classmethod
    def _unique(cls, names: list[str]) -> list[str]:
        if len(set(map(str.casefold, names))) != len(names):
            raise ValueError("duplicate turn path")
        return names


class TaskSpec(_Model):
    id: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9-]*$")
    type: TaskType
    tier: Literal["capability", "regression"] = "capability"
    description: str = ""
    # The scenario's interaction mode. ``autonomous`` runs without a person to
    # answer a clarification request.
    interaction: Literal["interactive", "autonomous"] = "interactive"
    # The selected environment must satisfy this task's sandbox requirement.
    sandbox: Literal["local", "docker"] = "local"
    requires: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    # One user message per turn. A later turn starts after the earlier run ends.
    turns: list[str | Turn] = Field(min_length=1)
    # Run-context keys and a config patch that belong to the scenario. They are
    # applied to both arms, before the arm's own patch.
    context: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
    budget: Budget = Field(default_factory=Budget)
    evidence: EvidenceRequests | None = Field(default=None, exclude_if=lambda v: v is None)
    checks: list[CheckSpec] = Field(min_length=1)
    # Set by ``load_task``; not part of ``task.yaml``.
    root: Path | None = Field(default=None, exclude=True)

    @field_validator("turns")
    @classmethod
    def _turns_have_text(cls, turns: list[str | Turn]) -> list[str | Turn]:
        if any(not (turn if isinstance(turn, str) else turn.text).strip() for turn in turns):
            raise ValueError("every turn needs text")
        return turns

    @model_validator(mode="after")
    def _check_ids_are_unique(self) -> TaskSpec:
        ids = [check.id for check in self.checks]
        if len(ids) != len(set(ids)):
            raise ValueError("check ids must be unique within a task")
        return self

    def _dir(self, name: str) -> Path:
        if self.root is None:
            raise ValueError("task was not loaded from a directory")
        return self.root / name

    @property
    def turn_texts(self) -> list[str]:
        return [turn if isinstance(turn, str) else turn.text for turn in self.turns]

    def material_uploads(self) -> list[Path]:
        names = [name for turn in self.turns if isinstance(turn, Turn) for name in turn.uploads]
        if not names:
            return []
        root = self._dir("materials")
        taken = {path.name.casefold() for path in self.seed_uploads()}
        paths = []
        for name in names:
            path = root / name
            if name.casefold() in taken:
                raise ValueError(f"duplicate upload across seeds or turns: {name}")
            if root.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
                raise ValueError(f"materials/{name} must be a regular file without links")
            taken.add(name.casefold())
            paths.append(path)
        return paths

    def seed_uploads(self) -> list[Path]:
        """Files the trial uploads to the thread before the first turn.

        They are the regular files directly under ``seed/uploads``, in name
        order. A dot file, a symbolic link and anything in a sub-directory are
        not uploaded. ``task_input_digest`` hashes exactly this list, so what is
        hashed is what the agent is given.
        """
        directory = self._dir("seed") / "uploads"
        if directory.parent.is_symlink() or directory.is_symlink():
            raise ValueError("seed/uploads must not follow a symbolic link")
        if not directory.is_dir():
            return []
        paths = sorted(path for path in directory.iterdir() if path.is_file() and not path.is_symlink() and not path.name.startswith("."))
        if any(path.stat().st_nlink != 1 for path in paths):
            raise ValueError("seed/uploads must not expose hard-linked files")
        return paths

    def seed_strays(self) -> list[Path]:
        """Entries under ``seed/`` that no trial uploads, apart from dot files.

        Whoever put one there expected the agent to see it, so
        ``validate-tasks`` reports them.
        """
        seed = self._dir("seed")
        if not seed.is_dir():
            return []
        uploads = set(self.seed_uploads())
        strays = []
        for path in sorted(seed.rglob("*")):
            if any(part.startswith(".") or part == "__pycache__" for part in path.relative_to(seed).parts):
                continue
            if path.is_dir() and not path.is_symlink():
                continue
            if path not in uploads:
                strays.append(path)
        return strays

    @property
    def hidden_dir(self) -> Path:
        """Expected values for probes. No trial gives this directory to the agent."""
        return self._dir("hidden")

    @property
    def probe_path(self) -> Path:
        return self._dir("probe.py")

    @property
    def reference_dir(self) -> Path:
        """A user-data tree that every file-based check must accept."""
        return self._dir("reference")

    @property
    def positive_dir(self) -> Path:
        """More user-data trees that every check must accept, one per sub-directory.

        They hold answers that are right and differ from ``reference/`` in
        form, such as a file with a byte order mark, so a check that is
        stricter than the prompt fails validation.
        """
        return self._dir("positive")

    @property
    def negative_dir(self) -> Path:
        """One user-data tree per sub-directory, each with an ``expect.json``.

        ``expect.json`` holds ``{"fails": ["<check id>", ...]}``: the checks that
        must reject the tree. Every other check must still accept it.

        Validation assumes a clean run that presented every file under
        ``outputs/``. Two optional keys change that: ``delivered`` lists the
        user-data paths that were presented (``[]`` for a file that was written
        and never presented), and ``events`` replaces the event stream.
        """
        return self._dir("negative")


def trial_order(tasks: list[str], trials: int) -> list[tuple[str, str, int]]:
    return [(task, arm, rep) for rep in range(1, trials + 1) for task in tasks for arm in (("control", "treatment") if rep % 2 else ("treatment", "control"))]


class GitRevision(_Model):
    revision: str = Field(pattern=r"^[a-f0-9]{40}$")


HarnessRevision = GitRevision


class Subject(_Model):
    harness: HarnessRevision


class Patch(_Model):
    patch: str | None

    @field_validator("patch")
    @classmethod
    def relative_material(cls, value: str | None) -> str | None:
        if value is not None and (not re.fullmatch(r"[A-Za-z0-9_./-]+", value) or any(part in ("", ".", "..") for part in value.split("/"))):
            raise ValueError("expected a relative patch path")
        return value


# The explicit YAML declaration. Execution policies live in core.interventions.
class SourcePatchSpec(_Model):
    type: Literal["source_patch"]
    control: Patch
    treatment: Patch

    def labels(self) -> tuple[str, str, str]:
        return "Harness patch", self.control.patch or "baseline", self.treatment.patch or "baseline"


SkillName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]


class SkillContentSpec(_Model):
    type: Literal["skill_content"]
    skill: SkillName
    target: Literal["SKILL.md"] = "SKILL.md"
    control: GitRevision
    treatment: GitRevision

    def labels(self) -> tuple[str, str, str]:
        return f"{self.skill}/{self.target}", self.control.revision[:12], self.treatment.revision[:12]


class SkillControl(_Model):
    """One public Skill pinned into every arm as a fixed experiment control."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: SkillName
    revision: str = Field(pattern=r"^[a-f0-9]{40}$")


class Controls(_Model):
    """Experiment-level controls shared by both arms."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    skills: list[SkillControl] = Field(default_factory=list)

    @field_validator("skills")
    @classmethod
    def unique_skills(cls, value: list[SkillControl]) -> list[SkillControl]:
        names = [item.name for item in value]
        if len(names) != len(set(names)):
            repeated = sorted({name for name in names if names.count(name) > 1})
            raise ValueError(f"controls.skills contains duplicate names: {', '.join(repeated)}")
        return sorted(value, key=lambda item: item.name)


InterventionKind = Literal["config", "source_patch", "skill_content"]


class ComparisonPolicy(_Model):
    """Serializable rules only. Readers match all fields against a trusted local version."""

    model_config = ConfigDict(frozen=True)
    policy_version: int = Field(strict=True, ge=1)
    distinct_assembly: bool = Field(strict=True)
    descriptor_paths: tuple[str, ...] | None

    def check_diff(self, paths: list[str]) -> None:
        if self.descriptor_paths is not None and tuple(paths) != self.descriptor_paths:
            raise PlanRefused(f"expected descriptor differences {list(self.descriptor_paths)}, got {paths}")


class Comparison(_Model):
    model_config = ConfigDict(frozen=True)
    version: int = Field(strict=True, ge=1, le=2)
    kind: InterventionKind
    differences: list[str] = Field(min_length=1)
    order: list[tuple[str, str, int]] = Field(min_length=2)
    policy: ComparisonPolicy | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def policy_matches_format(self) -> Comparison:
        if self.version == 1 and "policy" in self.model_fields_set:
            raise ValueError("comparison v1 has no policy field")
        if self.version == 2 and self.policy is None:
            raise ValueError("comparison v2 requires a policy")
        return self


class ArmSpec(_Model):
    # Merged into the baseline config after the task's own patch.
    config: dict[str, Any] = Field(default_factory=dict)
    # Run-context keys, merged after the task's own context.
    context: dict[str, Any] = Field(default_factory=dict)


class EnvironmentSpec(_Model):
    """Select a runner-owned profile shared by both arms."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")


class ExperimentSpec(_Model):
    name: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9-]*$")
    description: str = ""
    # A config path, context key or the kind of material being compared.
    declared_lever: str = Field(min_length=1)
    environment: EnvironmentSpec | None = Field(default=None, exclude_if=lambda v: v is None)
    evidence: EvidenceRequests | None = Field(default=None, exclude_if=lambda v: v is None)
    controls: Controls = Field(default_factory=Controls, exclude_if=lambda v: not v.skills)
    subject: Subject | None = Field(default=None, exclude_if=lambda v: v is None)
    intervention: Annotated[SourcePatchSpec | SkillContentSpec, Field(discriminator="type")] | None = Field(default=None, exclude_if=lambda v: v is None)
    _materials: Path | None = PrivateAttr(default=None)
    _directory: Path | None = PrivateAttr(default=None)

    @property
    def scripts_dir(self) -> Path:
        return self._directory / "scripted" if self._directory else SCRIPTS_DIR

    def load_tasks(self) -> list[TaskSpec]:
        """Select only this experiment's inputs. A directory never inherits installed tasks."""
        if self._directory is None:
            return load_tasks(self.tasks)
        root = self._directory / "tasks"
        if root.is_symlink() or not root.is_dir():
            raise ValueError("an experiment directory needs a local tasks/ directory")
        ids = _task_ids(self.tasks, root)
        if not ids:
            raise ValueError("no tasks in the experiment directory")
        for task_id in ids:
            folder = root / task_id
            if folder.is_symlink() or any(p.is_symlink() or not (p.is_file() or p.is_dir()) for p in folder.rglob("*")):
                raise ValueError(f"linked or special file in local task {task_id}")
        return load_tasks(ids, tasks_dir=root)

    @model_validator(mode="before")
    @classmethod
    def intervention_defaults(cls, data: Any) -> Any:
        if isinstance(data, dict) and (change := data.get("intervention")) is not None:
            kind = change.get("type") if isinstance(change, dict) else getattr(change, "type", None)
            return {"declared_lever": kind, "arms": {"control": {}, "treatment": {}}, **data}
        return data

    # One entry of ``models:`` in ``config.yaml``. Credentials are environment
    # references such as ``$OPENAI_API_KEY``, never literal values.
    model: dict[str, Any]
    trials: int = Field(default=3, ge=1)
    # Task ids, or ``["*"]`` for every task.
    tasks: list[str] = Field(min_length=1)
    arms: dict[str, ArmSpec]
    # Replaces each task's budget for both arms.
    budget: Budget | None = None

    @property
    def intervention_kind(self) -> InterventionKind:
        return self.intervention.type if self.intervention is not None else "config"

    def validate_intervention_settings(self) -> None:
        if (self.subject is not None) != isinstance(self.intervention, SourcePatchSpec):
            raise ValueError("only a source intervention requires a pinned subject")
        if self.intervention is not None:
            if self.declared_lever != self.intervention_kind or any(arm.config or arm.context for arm in self.arms.values()):
                raise ValueError("material comparisons require identical settings and empty arms")
            if isinstance(self.intervention, SkillContentSpec) and self.controls.skills:
                raise ValueError("controls.skills cannot be combined with skill_content")
            if isinstance(self.intervention, SkillContentSpec) and self.intervention.control == self.intervention.treatment:
                raise ValueError("skill revisions must differ")

    @model_validator(mode="after")
    def _exactly_control_and_treatment(self) -> ExperimentSpec:
        self.validate_intervention_settings()
        if set(self.arms) != {"control", "treatment"}:
            raise ValueError("an experiment has exactly the arms 'control' and 'treatment'")
        if "name" not in self.model:
            raise ValueError("model needs a 'name'")
        if self.tasks != ["*"]:
            _refuse_non_ids(self.tasks)
        _refuse_repeated(self.tasks)
        return self


def _refuse_repeated(task_ids: list[str]) -> None:
    """A task listed twice would write both copies into one trial directory."""
    repeated = sorted({task_id for task_id in task_ids if task_ids.count(task_id) > 1})
    if repeated:
        raise ValueError(f"tasks listed more than once: {', '.join(repeated)}")


def _refuse_non_ids(task_ids: list[Any]) -> None:
    """``./a`` and ``a`` load the same directory, so only the id may name it."""
    not_ids = [str(task_id) for task_id in task_ids if not is_task_id(task_id)]
    if not_ids:
        raise ValueError(f"not a task id (a task is named by its directory under tasks/, never by a path): {', '.join(not_ids)}")


def require_unique_tasks(tasks: list[TaskSpec]) -> None:
    """Refuse a task list in which two entries have one id.

    ``plan`` and ``run`` key every file they write by the task id. A caller
    that builds its own list must not hand them two tasks that would share a
    trial directory, where the second would replace the first.
    """
    _refuse_repeated([task.id for task in tasks])


# The fields of ``task.yaml`` that decide what the agent is given.
_INPUT_FIELDS = frozenset({"id", "interaction", "sandbox", "requires", "turns", "context", "config", "budget"})


def _digest(task: TaskSpec, fields: dict[str, Any], paths: Iterable[Path]) -> str:
    """SHA-256 over ``fields`` and over the path and content of each file in ``paths``."""
    if task.root is None:
        raise ValueError("task was not loaded from a directory")
    digest = hashlib.sha256()
    digest.update(json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
    for path in paths:
        digest.update(path.relative_to(task.root).as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).hexdigest().encode("ascii") + b"\n")
    return digest.hexdigest()


def _tree_files(base: Path) -> list[Path]:
    """``base`` itself, or the files below it in path order.

    Dot files and ``__pycache__`` are skipped: an editor or the interpreter
    writes them, and no probe reads them.
    """
    if base.is_file():
        return [base]
    return sorted(item for item in base.rglob("*") if item.is_file() and not any(part == "__pycache__" or part.startswith(".") for part in item.relative_to(base).parts))


def task_input_digest(task: TaskSpec) -> str:
    """SHA-256 over what the agent is given.

    It covers the turns, the scenario's context, config patch, budget,
    interaction mode, sandbox and required capabilities, and per-turn materials plus the files of ``seed_uploads``: the same
    list the trial uploads, so a file is hashed exactly when the agent gets it.
    ``plan`` records the digest in ``experiment.json`` and stages the task
    (``stage_task``). ``run`` and ``grade`` check the staged copy against the
    digest before they use it: a copy that no longer has it is not the task the
    experiment planned.
    """
    return _digest(task, task.model_dump(mode="json", include=set(_INPUT_FIELDS)), [*task.seed_uploads(), *task.material_uploads()])


def task_grader_digest(task: TaskSpec) -> str:
    """SHA-256 over what grades the result.

    It covers the checks in ``task.yaml``, ``probe.py`` and every file under
    ``hidden/``. ``grade`` reads them from the staged copy, which must have the
    planned digest. A finished run may be graded again after a check is fixed:
    ``grade --tasks <dir>`` names the fixed tasks, records the digest it graded
    with, and ``report`` says that it is not the planned one.

    ``reference/``, ``positive/`` and ``negative/`` are in neither digest. They test the
    checks and take no part in grading a trial.
    """
    return _digest(task, task.model_dump(mode="json", include={"checks", "evidence"}), [*_tree_files(task.probe_path), *_tree_files(task.hidden_dir)])


def seed_name_problems(task: TaskSpec) -> list[str]:
    """The seed files a Gateway would not store under their own name.

    The upload endpoint skips a file whose name it refuses and still answers
    with success when another file of the request was stored, so such a file
    would be hashed into the input digest and never reach the agent. The rule
    is the Gateway's own function, so the two cannot drift apart.
    """
    from deerflow.uploads.manager import normalize_filename

    problems = []
    try:
        uploads = [*task.seed_uploads(), *task.material_uploads()]
    except ValueError as error:
        return [str(error)]
    for path in uploads:
        relative = path.relative_to(task.root)
        try:
            stored = normalize_filename(path.name)
        except ValueError as error:
            problems.append(f"{relative}: the Gateway refuses this file name ({error})")
            continue
        if stored != path.name:
            problems.append(f"{relative}: the Gateway would store this file as {stored!r}")
    return problems


def stage_task(task: TaskSpec, tasks_root: Path) -> TaskSpec:
    """Write a copy of ``task`` to ``<tasks_root>/<task.id>`` and return the copy, loaded.

    The copy holds what the two digests cover and nothing else: ``task.yaml``,
    the seed and per-turn uploads, ``probe.py`` and ``hidden/``. ``task.yaml`` is
    written from ``task`` as it is in memory, so a caller that changed a loaded
    task gets the task it passed in. A symbolic link among the files is copied
    as the file it points to.

    ``plan`` stages every task once into the output directory. From then on
    ``run`` uploads the seed files of the copy and ``grade`` reads the checks,
    the probe and the hidden answers of the copy, so a change to ``tasks/``
    after planning reaches neither arm and neither grade.

    Raises ``ValueError`` when the copy already exists, or when its digests are
    not the ones ``task`` had before copying: the task then changed while it was
    being copied, and no copy is left behind.
    """
    if task.root is None:
        raise ValueError("task was not loaded from a directory")
    target = Path(tasks_root) / task.id
    if target.exists() or target.is_symlink():
        raise ValueError(f"{target} already exists; a task is staged once and never written over")
    expected = (task_input_digest(task), task_grader_digest(task))
    try:
        target.mkdir(parents=True)
        (target / "task.yaml").write_text(yaml.safe_dump(task.model_dump(mode="json"), sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")
        for source in [*task.seed_uploads(), *task.material_uploads(), *_tree_files(task.probe_path), *_tree_files(task.hidden_dir)]:
            copy = target / source.relative_to(task.root)
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, copy)
        staged = load_task(target)
        found = (task_input_digest(staged), task_grader_digest(staged))
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    if found != expected:
        shutil.rmtree(target, ignore_errors=True)
        raise ValueError(f"task {task.id} changed while it was being staged: the copy does not have the digests the task had; plan the experiment again")
    return staged


def script_path(task: TaskSpec, scripts_dir: Path) -> Path:
    return scripts_dir / f"{task.id}.yaml"


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        # A ``ValueError`` like every other fault of a task or experiment file, so a caller reports it and does not crash.
        raise ValueError(f"{path} is not valid YAML: {error}") from error
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold a mapping")
    return data


def load_task(directory: Path) -> TaskSpec:
    """Load ``<directory>/task.yaml``. The directory name is the task id."""
    data = _read_yaml(directory / "task.yaml")
    data.setdefault("id", directory.name)
    if data["id"] != directory.name:
        raise ValueError(f"task id {data['id']!r} does not match its directory {directory.name!r}")
    task = TaskSpec.model_validate(data)
    task.root = directory
    return task


def _task_ids(ids: list[str] | None, tasks_dir: Path) -> list[str]:
    if ids is None or ids == ["*"]:
        ids = sorted(path.parent.name for path in tasks_dir.glob("*/task.yaml"))
    _refuse_non_ids(ids)
    _refuse_repeated(ids)
    return ids


def load_tasks(ids: list[str] | None = None, *, tasks_dir: Path = TASKS_DIR) -> list[TaskSpec]:
    """Load the named tasks in the given order, or every task sorted by id."""
    ids = _task_ids(ids, tasks_dir)
    missing = [task_id for task_id in ids if not (tasks_dir / task_id / "task.yaml").is_file()]
    if missing:
        raise ValueError(f"unknown tasks: {', '.join(missing)}")
    return [load_task(tasks_dir / task_id) for task_id in ids]


def experiment_file(path: Path) -> Path:
    """Locate the definition before parsing it, including for a frozen-plan drift check."""
    if not path.is_dir():
        return path
    manifest = path / "experiment.yaml"
    if path.is_symlink() or manifest.is_symlink() or not manifest.is_file():
        raise ValueError("an experiment directory needs a regular experiment.yaml")
    return manifest


def load_experiment(path: Path) -> ExperimentSpec:
    """A directory opts into local tasks and scripts. A standalone YAML uses the installed ones."""
    definition = experiment_file(path)
    data = _read_yaml(definition)
    data.setdefault("name", definition.stem)
    # HEAD is a convenience for local Harness YAML only. Resolve it before
    # validation so every API, frozen spec and replay still uses a commit ID.
    subject = data.get("subject")
    harness = subject.get("harness") if isinstance(subject, dict) else None
    if isinstance(harness, dict) and harness.get("revision") == "HEAD":
        data["subject"] = {**subject, "harness": {**harness, "revision": checkout_revision()}}
    spec = ExperimentSpec.model_validate(data)
    if path != definition:
        spec._directory = definition.absolute().parent
    if spec.intervention is not None:
        spec._materials = definition.absolute().parent
    return spec


def resolve_experiment(name_or_path: str, *, experiments_dir: Path = EXPERIMENTS_DIR) -> Path:
    """Preserve a directory argument so it cannot silently select installed inputs."""
    path = Path(name_or_path)
    if path.is_file():
        return path
    named = experiments_dir / f"{name_or_path}.yaml"
    if is_task_id(name_or_path) and named.is_file():
        return named
    if path.is_dir():
        return path
    raise ValueError(f"no experiment file at {name_or_path} or {named}")
