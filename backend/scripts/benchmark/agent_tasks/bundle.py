"""The evidence written by ``run`` and the grades written by ``grade``.

``run`` and ``grade`` share nothing but the files below, so a finished output
directory can be graded again without a model call.

    <out>/
      experiment.json                    ExperimentRecord
      arms/<arm>/arm.json                ArmRecord
      trials/<task>/<arm>/<rep>/
        trial.json                       TrialRecord
        runs.json                        Gateway run records, one per turn
        events.jsonl                     raw run events, ascending ``seq``
        state.json                       final thread state (optional)
        user-data/{uploads,workspace,outputs}/
        user-data.manifest.json          path, size and SHA-256 per file
        gateway.log                      stdout and stderr of the trial process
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
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .spec import Budget

SCHEMA_VERSION = 1

EXPERIMENT_FILE = "experiment.json"
ARM_FILE = "arm.json"
TRIAL_FILE = "trial.json"
RUNS_FILE = "runs.json"
EVENTS_FILE = "events.jsonl"
STATE_FILE = "state.json"
USER_DATA_DIR = "user-data"
USER_DATA_MANIFEST_FILE = "user-data.manifest.json"
GATEWAY_LOG_FILE = "gateway.log"
GRADES_FILE = "grades.jsonl"
REPORT_JSON_FILE = "report.json"
REPORT_MD_FILE = "report.md"

# The agent sees the thread's user data below this prefix.
VIRTUAL_USER_DATA = "/mnt/user-data"

TrialStatus = Literal["completed", "timeout", "harness_error"]
TrialPhase = Literal["setup", "seed", "run", "collect"]
Triage = Literal["behavior", "budget", "blocked", "eval_error"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = SCHEMA_VERSION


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
    task_id: str
    arm: str
    rep: int = Field(ge=1)
    # Position in the experiment's execution order. Arms alternate in time, so
    # that provider drift does not line up with one arm.
    order: int = Field(ge=0)
    status: TrialStatus
    error: TrialError | None = None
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
    started_at: str
    finished_at: str
    wall_seconds: float = Field(ge=0)


class ArmRecord(_Record):
    """The lead agent one arm assembles, taken from a run that is stopped
    before its first model call. It is the assembly for the experiment's first
    task; a task whose own config patch changes the assembly is listed per task
    in ``by_task.json`` beside this record.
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
    declared_lever: str
    spec: dict[str, Any]
    spec_sha256: str
    # Every planned task. With ``trials`` it is the list of pairs a complete
    # run holds, so a reader can tell which pairs never ran.
    tasks: dict[str, TaskDigests]
    trials: int
    # Non-secret identity of the model block: ``name``, ``use``, ``model``.
    model: dict[str, Any]
    git_head: str | None = None
    git_diff_sha256: str | None = None
    # Descriptor paths that differ between the arms, for example
    # ``tools`` or ``middlewares.ToolSearchMiddleware``.
    descriptor_diff: list[str] = Field(default_factory=list)
    started_at: str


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

    ``usage_complete`` is false when the totals are a floor and not a
    measurement: a run has no record, its record carries no usage, or it
    reports less than the lead agent's own responses in the events add up to.
    A cost comparison leaves such a trial out; a zero from a missing count is
    not a cost of zero.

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
    usage_complete: bool = True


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
    return [path.parent for path in root.glob(f"*/*/*/{TRIAL_FILE}")] if root.is_dir() else []


def iter_trials(out: Path) -> Iterator[TrialBundle]:
    """Every trial directory that has a ``trial.json``, ordered by task, arm, repetition.

    A directory that is not named for a repetition is not a trial directory,
    whatever it holds: a copy someone left beside a trial must not be graded as
    a second trial, and must not stop the grading of the others.
    ``stray_trial_directories`` lists those.
    """
    found = [(directory, repetition_of(directory.name)) for directory in _record_directories(out)]
    trials = [(directory.parent.parent.name, directory.parent.name, rep, directory) for directory, rep in found if rep is not None]
    for _, _, _, directory in sorted(trials):
        yield TrialBundle(directory)


def stray_trial_directories(out: Path) -> list[Path]:
    """Directories below ``trials/`` that hold a ``trial.json`` and are not named for a repetition."""
    return sorted(directory for directory in _record_directories(out) if repetition_of(directory.name) is None)


def read_grades(out: Path) -> list[GradeRecord]:
    return [GradeRecord.model_validate(row) for row in read_jsonl(out / GRADES_FILE)]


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
        raise ValueError(f"{path} is not an experiment record this version can read; plan and run the experiment again: {error}") from error
