"""The evidence written by ``run`` and the grades written by ``grade``.

``run`` and ``grade`` share nothing but the files below, so a finished output
directory can be graded again without a model call.

    <out>/
      experiment.json                    ExperimentRecord
      staged/tasks/<task>/               the task as planned (``spec.stage_task``)
      staged/scripts/<task>.yaml         the scripted model's script, when one is used
      arms/<arm>/arm.json                ArmRecord
      trials/<task>/<arm>/<rep>/
        trial.json                       TrialRecord
        runs.json                        Gateway run records, one per turn
        events.jsonl                     raw run events, ascending ``seq``
        state.json                       final thread state (optional)
        user-data/{uploads,workspace,outputs}/
        user-data.manifest.json          path, size and SHA-256 per file
        gateway.log                      stdout and stderr of the trial process
        seal.json                        EvidenceSeal, written last
      grades.jsonl                       GradeRecord, one line per trial
      report.json, report.md

``runs.json``, ``events.jsonl`` and ``state.json`` hold what the Gateway returned
and are not reshaped: a run record is the body of
``GET /api/threads/{thread_id}/runs/{run_id}``, an event is one element of
``GET .../runs/{run_id}/events``. Readers ignore fields they do not know.
A trial may keep other files in its directory; graders read only the ones above.

Every file is written whole and then renamed into place, so a reader never
sees half of one. A file in the output directory is data: a reader checks
what it says against the plan and the directory it lies in before acting on it.

An output directory belongs to one execution, and three things tie its files
to it. ``plan`` gives the execution an id, which every trial record, seal and
grade repeats. ``plan`` stages the tasks and scripts once, and ``run`` and
``grade`` read the staged copies after checking them against the digests in the
plan. ``run`` seals each trial's evidence when the trial is over, and ``grade``
reads a trial only when its seal still holds (``verify_seal``).

This guards against accidents: a directory copied from another run, a file
edited or lost, a task changed while a run is under way. It is not a signature.
Whoever rewrites the evidence, its seal and the plan together is not detected.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .evidence import MANIFEST_PATH, OBSERVATIONS_DIR, EvidencePlan, EvidenceReader, TrialIdentity, verify_manifest
from .spec import Budget, Comparison, ExperimentSpec, TaskSpec, load_task, task_grader_digest, task_input_digest, trial_order
from .subject import SUBJECT_FILE, Identity, Receipt, validate_receipt
from .turns import TURN_FILE, TurnPlan, verify_turns

SCHEMA_VERSION = 2

EXPERIMENT_FILE = "experiment.json"
ARM_FILE = "arm.json"
TRIAL_FILE = "trial.json"
RUNS_FILE = "runs.json"
EVENTS_FILE = "events.jsonl"
STATE_FILE = "state.json"
USER_DATA_DIR = "user-data"
USER_DATA_MANIFEST_FILE = "user-data.manifest.json"
GATEWAY_LOG_FILE = "gateway.log"
SEAL_FILE = "seal.json"
STAGED_DIR = "staged"
GRADES_FILE = "grades.jsonl"
REPORT_JSON_FILE = "report.json"
REPORT_MD_FILE = "report.md"

# The files of a trial directory that a grader reads, and so the files a seal
# covers. ``user-data/`` is covered through its manifest.
SCRIPT_PROGRESS_FILE = "script-progress.jsonl"
SEALED_FILES = (TURN_FILE, MANIFEST_PATH, SCRIPT_PROGRESS_FILE, SUBJECT_FILE, TRIAL_FILE, RUNS_FILE, EVENTS_FILE, STATE_FILE, USER_DATA_MANIFEST_FILE, GATEWAY_LOG_FILE)

# The agent sees the thread's user data below this prefix.
VIRTUAL_USER_DATA = "/mnt/user-data"

TrialStatus = Literal["completed", "timeout", "harness_error"]
TrialPhase = Literal["setup", "seed", "run", "collect"]
Triage = Literal["behavior", "budget", "blocked", "eval_error"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = SCHEMA_VERSION

    @field_validator("schema_version")
    @classmethod
    def _is_this_version(cls, value: int) -> int:
        # A record of another version can lack what this one relies on, such as
        # the execution id, and would be read as if nothing were missing.
        if value != SCHEMA_VERSION:
            raise ValueError(f"record has schema version {value}; this version reads {SCHEMA_VERSION}")
        return value


class TrialError(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Where the trial harness stopped: before the Gateway was up, while
    # uploading seed files, while a run was in flight, or while collecting.
    phase: TrialPhase
    type: str
    message: str


class TrialRecord(_Record):
    """What the harness did for one trial. It says nothing about task success.

    ``completed``: every turn's run reached a terminal state and the evidence
    was collected. The run itself may have ended in an error.
    ``timeout``: the wall budget ran out. The record and any evidence collected
    so far are still written.
    ``harness_error``: the harness failed, so the agent had no fair attempt.
    """

    experiment: str
    # ``ExperimentRecord.execution_id`` of the run that made this trial. ``None``
    # only in evidence that was built by hand and has no plan.
    execution_id: str | None = None
    task_id: str
    arm: str
    rep: int = Field(ge=1)
    # Position in the experiment's execution order. Arms alternate in time, so
    # that provider drift does not line up with one arm.
    order: int = Field(ge=0)
    status: TrialStatus
    error: TrialError | None = None
    # The code the trial process exited with on its own. ``None`` when no
    # process was started, and when ``run`` killed it at the wall budget or on
    # an interrupt. A record the process wrote stands when the code is not
    # zero; the grade flags it.
    exit_code: int | None = None
    thread_id: str | None = None
    run_ids: list[str] = Field(default_factory=list)
    interaction: Literal["interactive", "autonomous"]
    # The model this trial's config selects, as the config writes it: a name
    # given as ``$NAME`` is recorded as that reference, never as its value.
    model_name: str
    # The fingerprint of the lead agent as this trial's run assembled it. ``run``
    # compares it with what ``plan`` assembled for the same arm and task, and
    # the two arms of a pair must differ in it.
    assembly_fingerprint: str | None = None
    budget: Budget
    # Evidence files in which ``run`` replaced a referenced value by its
    # ``$NAME``, as paths relative to the trial directory. A file under
    # ``user-data/`` in this list is no longer what the agent wrote.
    redacted_files: list[str] = Field(default_factory=list)
    started_at: str
    finished_at: str
    wall_seconds: float = Field(ge=0)


class ArmRecord(_Record):
    """The lead agent one arm assembles, taken from a run that is stopped
    before its first model call. It is the assembly for the experiment's first
    task. A task whose own config patch changes the assembly has its own
    fingerprint in ``ExperimentRecord.fingerprints``.
    """

    arm: str
    config_patch: dict[str, Any]
    context: dict[str, Any]
    # The descriptor with every referenced value replaced by its ``$NAME``, and
    # its fingerprint (``trial.assembly_fingerprint``): the Gateway's own
    # fingerprint function applied to the redacted descriptor, so a published
    # fingerprint is never the hash of a secret.
    fingerprint: str
    descriptor: dict[str, Any]


class TaskDigests(BaseModel):
    """The two digests ``plan`` records for one task. See ``spec.py``."""

    model_config = ConfigDict(extra="forbid")

    # ``task_input_digest``: what the agent was given.
    input: str
    # ``task_grader_digest``: the checks that were in place when the run was planned.
    grader: str


class ExperimentRecord(_Record):
    name: str
    # One value per ``plan``. Two runs of one experiment file have the same
    # name and different ids, so a trial directory copied from the other run
    # does not pass for one of this run.
    execution_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    declared_lever: str
    spec: dict[str, Any]
    spec_sha256: str
    # Every planned task. With ``trials`` it is the list of pairs a complete
    # run holds, so a reader can tell which pairs never ran.
    tasks: dict[str, TaskDigests]
    turn_plans: dict[str, list[TurnPlan]] = Field(default_factory=dict, exclude_if=lambda v: not v)
    # SHA-256 of each staged script, by task id. Empty when no trial uses the
    # scripted model.
    scripts: dict[str, str] = Field(default_factory=dict)
    # ``assembly_fingerprint`` of every planned trial: arm, then task id.
    fingerprints: dict[str, dict[str, str]] = Field(default_factory=dict)
    trials: int
    # Non-secret identity of the model block: ``name``, ``use``, ``model``.
    model: dict[str, Any]
    git_head: str | None = None
    git_diff_sha256: str | None = None
    # Descriptor paths that differ between the arms, for example
    # ``tools`` or ``middlewares.ToolSearchMiddleware``.
    descriptor_diff: list[str] = Field(default_factory=list)
    started_at: str

    batch: Literal["smoke", "pilot", "formal"] | None = Field(default=None, exclude_if=lambda value: value is None)
    evidence_plan: EvidencePlan | None = Field(default=None, exclude_if=lambda v: v is None)
    subjects: dict[str, Identity] = Field(default_factory=dict, exclude_if=lambda v: not v)
    previews: dict[str, dict[str, Receipt]] = Field(default_factory=dict, exclude_if=lambda v: not v)
    comparison: Comparison | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def complete_design(self) -> ExperimentRecord:
        if self.comparison and self.comparison.kind == "source_patch":
            if set(self.subjects) != {"control", "treatment"}:
                raise ValueError("missing source subjects")
            left, right = self.subjects["control"], self.subjects["treatment"]
            if (left.revision, left.baseline, left.host, left.dependencies) != (right.revision, right.baseline, right.host, right.dependencies):
                raise ValueError("different source baselines or hosts")
            if left.tree == right.tree or left.targets.keys() != right.targets.keys() or sorted(left.targets) != self.comparison.differences or any(left.targets[k] == right.targets[k] for k in left.targets):
                raise ValueError("invalid source difference list")
            definition = ExperimentSpec.model_validate(self.spec)
            if not definition.subject or not definition.intervention or definition.subject.harness.revision != left.revision:
                raise ValueError("source baseline mismatch")
            for arm, subject in self.subjects.items():
                if (getattr(definition.intervention, arm).patch is None) != (subject.patch is None) or (subject.patch is None) != (subject.tree == subject.baseline):
                    raise ValueError("inconsistent source patch identity")
                for task in self.tasks:
                    preview = self.previews.get(arm, {}).get(task)
                    if preview is None:
                        raise ValueError("missing source preview")
                    validate_receipt(preview, arm, subject)
                    if preview.settings_sha256 != self.previews["control"][task].settings_sha256:
                        raise ValueError("source comparisons require the same merged settings")
        elif self.subjects or self.previews or self.spec.get("intervention"):
            raise ValueError("source materials without source rule")
        if self.comparison is not None:
            if self.comparison.order != trial_order(list(self.tasks), self.trials):
                raise ValueError("the paired order does not match the tasks and repetitions")
            for arm in ("control", "treatment"):
                if any(not self.fingerprints.get(arm, {}).get(task) for task in self.tasks):
                    raise ValueError("missing planned assembly fingerprint")
        return self


class EvidenceSeal(_Record):
    """What a trial's evidence was when the trial ended. ``seal_trial`` writes it.

    The seal names the execution and the place of the trial in it, so evidence
    moved from another run or another trial does not verify. ``files`` holds the
    SHA-256 of each of ``SEALED_FILES`` that was there; a file added, lost or
    changed afterwards does not verify either.
    """

    execution_id: str
    # SHA-256 of ``experiment.json`` as it was when the trial was sealed.
    experiment_sha256: str
    task_id: str
    arm: str
    rep: int = Field(ge=1)
    files: dict[str, str]


class CheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: str
    passed: bool
    # Named observations, so two trials can be compared field by field.
    fields: dict[str, Any] = Field(default_factory=dict)
    detail: str = ""
    # Set when the check itself failed. That is a grader fault, not a task
    # failure, and makes the trial an ``eval_error``.
    error: str | None = None


class TrialMetrics(BaseModel):
    """Cost and trajectory facts. They are reported and never decide a pass.

    The token totals are what the Gateway charged to the trial's runs, for
    every caller whose usage it records: the lead agent, its subagents and
    middleware. The run records hold them. Only the lead agent's own calls are
    also ``llm.ai.response`` events, so the events alone miss the rest. The
    three ``*_tokens`` fields at the end split ``total_tokens`` by caller.

    ``llm_calls`` is the call count of the run records. DeerFlow counts the
    lead agent's calls there; usage it takes over from a subagent adds tokens
    and no call. So ``llm_calls`` is a floor once ``subagent_tokens`` or
    ``middleware_tokens`` is above zero. ``lead_turns`` counts the lead
    agent's responses.

    ``usage_complete`` is false when the evidence shows that the totals are a
    floor and not a measurement: a run has no record, its record carries no
    usage, or it reports less than the lead agent's own responses in the events
    add up to. A cost comparison leaves such a trial out; a zero from a missing
    count is not a cost of zero. It is also false in a record that nothing
    filled in.

    True means that no gap was found, and not that there is none. A subagent or
    middleware call whose provider returned no usage adds nothing to the totals.
    The Gateway counts such calls, and the run record it serves over HTTP does
    not carry the count, so a grader cannot see them. With ``subagent_tokens``
    or ``middleware_tokens`` above zero the totals can be low without a sign.

    ``cache_read_tokens`` and ``llm_latency_ms`` exist only on the lead agent's
    response events. ``lead_input_tokens`` is the input of those same responses,
    so a cache hit ratio divides by it and not by ``input_tokens``.
    """

    model_config = ConfigDict(extra="forbid")

    llm_calls: int = 0
    lead_turns: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    tool_error_types: dict[str, int] = Field(default_factory=dict)
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    lead_input_tokens: int = 0
    llm_latency_ms: int = 0
    wall_seconds: float = 0
    # The reason that decided the trial's class. A multi-turn trial has one
    # run per turn, and a limit or an interruption in an earlier turn counts.
    stop_reason: str | None = None
    lead_agent_tokens: int = 0
    subagent_tokens: int = 0
    middleware_tokens: int = 0
    usage_complete: bool = False


class GradeRecord(_Record):
    """The grade of one trial.

    ``behavior``: the agent had a fair attempt; ``passed`` is the verdict.
    ``budget``: a wall, token or loop limit ended the trial. It is graded like
    ``behavior`` and counts in the pass rate, because a variant that makes the
    agent run into a limit has made it worse.
    ``blocked``: the provider or the harness prevented a fair attempt.
    ``eval_error``: a check failed to run.
    The last two have ``passed`` set to ``None``, stay out of the pass rate and
    block the pair they belong to.
    """

    experiment: str
    # The execution id of the plan this trial was graded under, and the SHA-256
    # of the trial's ``seal.json`` as it was then. ``report`` counts a row only
    # when both still name what is in the output directory. ``None`` for
    # evidence without a plan.
    execution_id: str | None = None
    seal_sha256: str | None = None
    task_id: str
    arm: str
    rep: int = Field(ge=1)
    triage: Triage
    triage_reason: str = ""
    passed: bool | None
    checks: list[CheckResult] = Field(default_factory=list)
    metrics: TrialMetrics = Field(default_factory=TrialMetrics)
    # Short failure labels such as ``no_delivery`` or ``loop_capped``.
    flags: list[str] = Field(default_factory=list)
    # ``task_grader_digest`` of the checks that produced this grade. ``None``
    # when the task could not be loaded.
    grader_digest: str | None = None


class ProbeContext(BaseModel):
    """What a ``python`` check receives. ``probe.py`` functions take one of these
    and return a ``CheckResult``-shaped dict without ``id`` and ``kind``:
    ``{"passed": bool, "fields": {...}, "detail": "..."}``.
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    user_data: Path
    hidden: Path
    evidence: EvidenceReader | None = None
    state: dict[str, Any] | None = None
    events: list[dict[str, Any]]
    runs: list[dict[str, Any]]
    params: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class TrialKey:
    task_id: str
    arm: str
    rep: int


def trial_dir(out: Path, task_id: str, arm: str, rep: int) -> Path:
    return out / "trials" / task_id / arm / str(rep)


def arm_dir(out: Path, arm: str) -> Path:
    return out / "arms" / arm


def staged_tasks_dir(out: Path) -> Path:
    """Where ``plan`` stages the tasks: one directory per task id, as under ``tasks/``."""
    return out / STAGED_DIR / "tasks"


def staged_scripts_dir(out: Path) -> Path:
    """Where ``plan`` stages the scripts of the scripted model."""
    return out / STAGED_DIR / "scripts"


def new_execution_id() -> str:
    return uuid.uuid4().hex


def user_data_path(virtual_or_relative: str) -> str:
    """Map ``/mnt/user-data/outputs/a.json`` to ``outputs/a.json``.

    A relative path is normalized, so ``./outputs//a.json`` gives the same
    result. Two kinds of path name nothing in the user data and are returned in
    a form no file there can have: an absolute path outside ``/mnt/user-data``
    stays absolute, and a path that climbs out keeps its leading ``..``. The
    user-data root itself gives ``""``.
    """
    text = virtual_or_relative.strip()
    if text == VIRTUAL_USER_DATA or text.startswith(VIRTUAL_USER_DATA + "/"):
        text = text[len(VIRTUAL_USER_DATA) :].lstrip("/")
    if not text:
        return ""
    normalized = posixpath.normpath(text)
    return "" if normalized == "." else normalized


def _dumps(value: Any, *, indent: int | None = None) -> str:
    data = value.model_dump(mode="python") if isinstance(value, BaseModel) else value
    text = json.dumps(data, ensure_ascii=False, indent=indent, default=str)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate has no UTF-8 form. A model can put one into a file
        # as ``\ud800``, and a probe can copy it into a grade.
        text = json.dumps(data, ensure_ascii=True, indent=indent, default=str)
    return text


def write_text_atomic(path: Path, text: str) -> None:
    """Write ``text`` beside ``path`` and rename it into place.

    A process that is killed while it writes leaves the previous file, or none,
    and never the first half of the new one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f".{path.name}.{os.getpid()}.partial")
    try:
        partial.write_text(text, encoding="utf-8", newline="\n")
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def write_json(path: Path, value: Any) -> None:
    write_text_atomic(path, _dumps(value, indent=2) + "\n")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_jsonl(path: Path, rows: Iterable[Any]) -> None:
    write_text_atomic(path, "".join(_dumps(row) + "\n" for row in rows))


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def user_data_manifest(user_data: Path) -> dict[str, Any]:
    """Path, size and SHA-256 of every file below ``user_data``."""
    files = []
    if user_data.is_dir():
        for path in sorted(item for item in user_data.rglob("*") if item.is_file()):
            content = path.read_bytes()
            files.append({"path": path.relative_to(user_data).as_posix(), "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()})
    return {"files": files}


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_staged_task(out: Path, task_id: str, experiment: ExperimentRecord) -> TaskSpec:
    """The staged copy of a planned task, checked against the plan.

    Raises ``ValueError`` when the task is not in the plan, when its copy is
    missing or cannot be loaded, or when the copy does not have the two digests
    the plan recorded.
    """
    planned = experiment.tasks.get(task_id)
    if planned is None:
        raise ValueError(f"task {task_id!r} is not in the plan")
    directory = staged_tasks_dir(out) / task_id
    if directory.is_symlink() or not (directory / "task.yaml").is_file():
        raise ValueError(f"the plan's copy of task {task_id} is missing ({directory})")
    try:
        task = load_task(directory)
        found = TaskDigests(input=task_input_digest(task), grader=task_grader_digest(task))
    except (OSError, ValueError) as error:
        raise ValueError(f"the plan's copy of task {task_id} cannot be read: {type(error).__name__}: {error}") from error
    if found != planned:
        changed = " and ".join(name for name in ("input", "grader") if getattr(found, name) != getattr(planned, name))
        raise ValueError(f"the plan's copy of task {task_id} was changed after planning ({changed} digest)")
    return task


def _plan_digest(out: Path) -> str | None:
    path = out / EXPERIMENT_FILE
    return file_sha256(path) if path.is_file() and not path.is_symlink() else None


def _links_below(directory: Path) -> list[str]:
    """Symbolic links at or below ``directory``, without following any."""
    if directory.is_symlink():
        return [directory.name]
    found = []
    for root, folders, files in os.walk(directory, followlinks=False):
        found += [(Path(root) / name).relative_to(directory.parent).as_posix() for name in [*folders, *files] if (Path(root) / name).is_symlink()]
    return sorted(found)


def seal_trial(out: Path, directory: Path) -> EvidenceSeal:
    """Write ``seal.json`` for the trial in ``directory``. Call it last.

    ``run`` calls it once per trial, whatever the trial's status, after
    everything else that writes into the directory, redaction included. The
    place of the trial is read from the directory's path and the execution from
    the plan in ``out``, so the seal says where the evidence was made and not
    what a record in it claims.
    """
    out, directory = Path(out), Path(directory)
    experiment = read_experiment(out)
    plan_digest = _plan_digest(out)
    if experiment is None or plan_digest is None:
        raise ValueError(f"{out} has no plan; a trial is sealed against the plan of its run")
    task_id, arm, rep = directory.parent.parent.name, directory.parent.name, repetition_of(directory.name)
    if rep is None or directory != trial_dir(out, task_id, arm, rep):
        raise ValueError(f"{directory} is not a trial directory of {out}")
    if (directory / OBSERVATIONS_DIR).is_symlink():
        raise ValueError("linked observation directory")
    seal = EvidenceSeal(
        execution_id=experiment.execution_id,
        experiment_sha256=plan_digest,
        task_id=task_id,
        arm=arm,
        rep=rep,
        files={name: file_sha256(directory / name) for name in SEALED_FILES if (directory / name).is_file() and not (directory / name).is_symlink()},
    )
    write_json(directory / SEAL_FILE, seal)
    return seal


def verify_seal(out: Path, directory: Path, experiment: ExperimentRecord | None) -> str | None:
    """Why the evidence in ``directory`` is not what ``run`` sealed, or ``None`` when it is.

    ``grade`` calls it before it reads anything else of a trial, and does not
    grade a trial that gets a reason. With a plan every trial needs a seal of
    that plan. Without a plan (``experiment`` is ``None``) only evidence that
    was never sealed passes: a seal names a plan, and a sealed trial whose plan
    is gone can no longer be checked.
    """
    out, directory = Path(out), Path(directory)
    path = directory / SEAL_FILE
    if experiment is None:
        return f"{SEAL_FILE} names a plan and {out.name}/{EXPERIMENT_FILE} is missing" if path.exists() or path.is_symlink() else None
    if directory.is_symlink():
        return "the trial directory is a symbolic link"
    if path.is_symlink() or not path.is_file():
        return f"{SEAL_FILE} is missing"
    try:
        seal = EvidenceSeal.model_validate(read_json(path))
    except (OSError, ValueError, RecursionError) as error:
        return f"{SEAL_FILE} cannot be read: {type(error).__name__}"
    if seal.execution_id != experiment.execution_id:
        return f"sealed by execution {seal.execution_id[:12]}, and the plan is execution {experiment.execution_id[:12]}"
    if seal.experiment_sha256 != _plan_digest(out):
        return f"{EXPERIMENT_FILE} was changed after the trial was sealed"
    here = (directory.parent.parent.name, directory.parent.name, repetition_of(directory.name))
    if (seal.task_id, seal.arm, seal.rep) != here:
        return f"sealed as {seal.task_id}/{seal.arm}/{seal.rep}, and lies in {here[0]}/{here[1]}/{directory.name}"
    if (directory / OBSERVATIONS_DIR).is_symlink():
        return "observations/ is a symbolic link"
    present = {name for name in SEALED_FILES if (directory / name).exists() or (directory / name).is_symlink()}
    linked = sorted(name for name in present if (directory / name).is_symlink())
    if linked:
        return f"a symbolic link stands in for {', '.join(linked)}"
    for name in SEALED_FILES:
        if name in seal.files and name not in present:
            return f"{name} was sealed and is missing"
        if name in present and name not in seal.files:
            return f"{name} was added after the trial was sealed"
        if name in present and (not (directory / name).is_file() or file_sha256(directory / name) != seal.files[name]):
            return f"{name} was changed after the trial was sealed"
    turn_plan = experiment.turn_plans.get(here[0], [])
    try:
        trial_record = TrialRecord.model_validate(read_json(directory / TRIAL_FILE)) if turn_plan else None
        verify_turns(directory, turn_plan, trial_record.run_ids if trial_record else [], completed=bool(trial_record and trial_record.status == "completed"))
    except (OSError, ValueError, RecursionError) as error:
        return f"turn evidence failed verification: {error}"
    if experiment.evidence_plan is not None or (directory / OBSERVATIONS_DIR).exists():
        trial = TrialIdentity(execution_id=experiment.execution_id, task_id=here[0], arm=here[1], rep=here[2])
        plan = experiment.evidence_plan or EvidencePlan()
        run_ids = None
        if plan.observed():
            try:
                record = TrialRecord.model_validate(read_json(directory / TRIAL_FILE))
            except (ValueError, OSError, RecursionError):
                return f"{TRIAL_FILE} cannot identify the observed runs"
            if record.status == "completed":
                run_ids = tuple(record.run_ids)
        reason = verify_manifest(directory, trial, plan, run_ids=run_ids)
        if reason:
            return f"observations/ failed verification: {reason}"
    links = _links_below(directory / USER_DATA_DIR)
    if links:
        return f"{USER_DATA_DIR} holds a symbolic link ({', '.join(links[:3])}); a grader reads only files inside the trial directory"
    return None


def seal_digest(directory: Path) -> str | None:
    """SHA-256 of the trial's ``seal.json``, or ``None`` when it has none.

    ``grade`` records it in the grade. ``report`` computes it again: a row whose
    value is not the seal that is there now grades evidence that has gone.
    """
    path = Path(directory) / SEAL_FILE
    return file_sha256(path) if path.is_file() and not path.is_symlink() else None


class TrialBundle:
    """Read access to one trial directory."""

    def __init__(self, directory: Path):
        self.directory = directory

    @property
    def record(self) -> TrialRecord:
        return TrialRecord.model_validate(read_json(self.directory / TRIAL_FILE))

    @property
    def key(self) -> TrialKey:
        record = self.record
        return TrialKey(record.task_id, record.arm, record.rep)

    @property
    def runs(self) -> list[dict[str, Any]]:
        path = self.directory / RUNS_FILE
        return read_json(path) if path.is_file() else []

    @property
    def events(self) -> list[dict[str, Any]]:
        path = self.directory / EVENTS_FILE
        return read_jsonl(path) if path.is_file() else []

    @property
    def state(self) -> dict[str, Any] | None:
        path = self.directory / STATE_FILE
        return read_json(path) if path.is_file() else None

    @property
    def user_data(self) -> Path:
        return self.directory / USER_DATA_DIR

    @property
    def manifest(self) -> dict[str, Any] | None:
        """``user_data_manifest`` as the trial wrote it when it collected the files."""
        path = self.directory / USER_DATA_MANIFEST_FILE
        return read_json(path) if path.is_file() else None

    @property
    def gateway_log(self) -> Path:
        return self.directory / GATEWAY_LOG_FILE


def repetition_of(name: str) -> int | None:
    """The repetition a trial directory is named for, or ``None`` for any other name.

    The runner names the directory with the plain decimal number, so ``01``,
    ``+1`` and ``1.bak`` name no trial.
    """
    return int(name) if name.isascii() and name.isdigit() and not name.startswith("0") else None


def _record_directories(out: Path) -> list[Path]:
    root = out / "trials"
    if not root.is_dir():
        return []
    return sorted({path.parent for path in root.glob("*/*/*/*") if path.name in (TRIAL_FILE, SEAL_FILE)})


def iter_trials(out: Path) -> Iterator[TrialBundle]:
    """Every trial directory that has a ``trial.json`` or a ``seal.json``, ordered by task, arm, repetition.

    A sealed directory that lost its record is still a trial that ran: it is
    listed, its seal no longer holds, and it must not read as a trial that
    never started. A directory that is not named for a repetition is not a
    trial directory, whatever it holds: a copy someone left beside a trial must
    not be graded as a second trial, and must not stop the grading of the
    others. ``stray_trial_directories`` lists those.
    """
    trials, _ = discover_trials(out)
    yield from trials


def discover_trials(out: Path) -> tuple[list[TrialBundle], list[Path]]:
    """Partition one listing so the progress total and ignored paths describe the same run."""
    found = [(directory, repetition_of(directory.name)) for directory in _record_directories(out)]
    trials = [(directory.parent.parent.name, directory.parent.name, rep, directory) for directory, rep in found if rep is not None]
    return [TrialBundle(directory) for _, _, _, directory in sorted(trials)], [directory for directory, rep in found if rep is None]


def stray_trial_directories(out: Path) -> list[Path]:
    """Directories below ``trials/`` that hold a record or a seal and are not named for a repetition."""
    _, strays = discover_trials(out)
    return strays


def read_grades(out: Path) -> list[GradeRecord]:
    path = out / GRADES_FILE
    grades = []
    with path.open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                grades.append(GradeRecord.model_validate(json.loads(line)))
            except ValueError as error:
                # A row can hold the error text of a trial, so the message names the line and not its content.
                raise ValueError(f"{path} line {number} is not a grade this version can read ({_unreadable(error)}). Run grade again.") from error
    return grades


def read_experiment(out: Path) -> ExperimentRecord | None:
    """The plan of the run in ``out``, or ``None`` for evidence that has none.

    Evidence without a plan can still be graded and reported; nothing then says
    which pairs were planned or which task files the run used, and the reader
    says so. A plan that is there and cannot be read is an error: reading on
    without it would drop those checks without a word.
    """
    path = out / EXPERIMENT_FILE
    if not path.is_file():
        return None
    try:
        return ExperimentRecord.model_validate(read_json(path))
    except (ValueError, OSError) as error:
        raise ValueError(f"{path} is not an experiment record this version can read ({_unreadable(error)}). Plan and run the experiment again.") from error


def _unreadable(error: Exception) -> str:
    """Where a record is wrong, never what was there.

    A validation error quotes the rejected input, and a file that is not the
    plan can hold anything, a credential included. A command prints this text.
    """
    if isinstance(error, ValidationError):
        found = [f"{'.'.join(str(part) for part in item['loc']) or 'record'}: {item['type']}" for item in error.errors(include_url=False, include_context=False, include_input=False)]
        return ", ".join(found[:5]) + (f" and {len(found) - 5} more" if len(found) > 5 else "")
    if isinstance(error, json.JSONDecodeError):
        return "not JSON"
    return type(error).__name__
