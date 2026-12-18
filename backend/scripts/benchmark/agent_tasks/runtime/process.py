"""Start a single trial process and seal its evidence.

Every trial runs under the plan in the output directory. It plays the staged
copies of the task and script and its record repeats the plan's execution id.

A trial that times out or whose process dies still gets a ``trial.json``: the
trial process writes it when it can, the parent when it cannot. The parent
accepts the trial process's record only when it names the trial and the
execution the parent started, and treats every file the process left as data
of unknown shape. Every file the trial leaves is redacted
(``config.redact_tree``), and then the parent seals the directory
(``bundle.seal_trial``). The seal is the last write into it, whatever the
trial's status.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import threading
import time
from pathlib import Path
from time import monotonic
from typing import Any

from ..core.bundle import (
    GATEWAY_LOG_FILE,
    SCRIPT_PROGRESS_FILE,
    SEAL_FILE,
    SEALED_FILES,
    TRIAL_FILE,
    USER_DATA_DIR,
    USER_DATA_MANIFEST_FILE,
    TrialError,
    TrialPhase,
    TrialRecord,
    TrialStatus,
    read_experiment,
    read_json,
    seal_trial,
    trial_dir,
    user_data_manifest,
    write_json,
)
from ..core.config import KILL_GRACE_SECONDS, env_references, isolated_env, observer_config, observer_environment, prepare_home, redact, redact_text, redact_tree, redaction_values, trial_budget, trial_config, trial_context, trial_model_name
from ..core.evidence import MANIFEST_PATH, OBSERVATIONS_DIR, EvidencePlan, TrialIdentity, restamp_manifest, verify_manifest
from ..core.materials.harness import SUBJECT_FILE, Receipt, validate_receipt
from ..core.progress import Phase, ProgressCallback, emit
from ..core.spec import ExperimentSpec, TaskSpec
from ..core.turns import schedule, verify_turns
from . import collector, worker
from .environments.attempt import Attempt
from .scripted_model import SCRIPT_ENV
from .worker import HOME_DIR, INPUT_FILE, PROGRESS_FILE, now_utc

_PHASES: frozenset[str] = frozenset({"setup", "seed", "run", "collect"})


class _TrialInterrupts:
    """Remember Ctrl-C from launch through sealing, including interrupts raised by observers."""

    def __init__(self, progress: ProgressCallback | None):
        self.progress = progress
        self.pending = False
        self.installed = False

    def _remember(self, signum, frame):
        self.pending = True

    def __enter__(self):
        # Defer only the KeyboardInterrupt Python would raise by default.
        if threading.current_thread() is threading.main_thread() and signal.getsignal(signal.SIGINT) is signal.default_int_handler:
            signal.signal(signal.SIGINT, self._remember)
            self.installed = True
        return self

    def __exit__(self, exc_type, exc, traceback):
        if self.installed:
            signal.signal(signal.SIGINT, signal.default_int_handler)
        if exc_type is None and self.pending:
            raise KeyboardInterrupt

    def notify(self, phase: Phase, **fields: Any) -> None:
        try:
            emit(self.progress, phase, **fields)
        except KeyboardInterrupt:
            self.pending = True

    def wait(self, process: subprocess.Popen, timeout: float) -> int | None:
        """Return the exit code, or None if interrupted with a live worker."""
        # Use a real deadline independent of the record's clock. A slice
        # expiring is not a timeout of the trial, and never resets its budget.
        deadline = monotonic() + timeout
        while not self.pending:
            remaining = max(0.0, deadline - monotonic())
            try:
                return process.wait(timeout=min(0.05, remaining))
            except subprocess.TimeoutExpired:
                if monotonic() >= deadline:
                    raise
            except KeyboardInterrupt:
                self.pending = True
        # A worker that already finished keeps its result.
        return process.poll()


def run_trial(
    spec: ExperimentSpec,
    task: TaskSpec,
    arm: str,
    rep: int,
    *,
    order: int,
    out: Path,
    planned_fingerprint: str | None,
    script: Path | None,
    kill_grace_seconds: float = KILL_GRACE_SECONDS,
    extra_env: dict[str, str] | None = None,
    redact_names: list[str] | None = None,
    progress: ProgressCallback | None = None,
) -> TrialRecord:
    """Run one trial process and return its record, writing one if the process could not.

    ``out`` must hold the plan the trial runs under (``experiment.json``): the
    record repeats its execution id and the seal names it. ``task`` and
    ``script`` are the copies to play; ``run_experiment`` passes the staged
    ones. ``out`` and ``script`` are made absolute here: the trial process runs
    in its own home, where a relative path names another place. A trial
    directory that already holds files is refused, so a trial never writes
    over another. ``redact_names`` adds variables to the ones this trial's
    config references; their values are replaced by ``$NAME`` in every file
    the trial leaves.
    """
    out = Path(out).absolute()
    script = Path(script).absolute() if script is not None else None
    experiment = read_experiment(out)
    if experiment is None:
        raise ValueError(f"{out} holds no plan ({out.name}/experiment.json); a trial runs under the plan of its execution")
    steps = schedule(task)
    if steps != experiment.turn_plans.get(task.id, []):
        raise ValueError("turn materials differ from the planned schedule")
    directory = trial_dir(out, task.id, arm, rep)
    if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        raise ValueError(f"{directory} already holds files; a trial never writes over another trial")
    directory.mkdir(parents=True, exist_ok=True)
    home = directory / HOME_DIR
    evidence = experiment.evidence_plan or EvidencePlan()
    prepared = experiment.prepared_arms(out, spec)[arm]
    identity = {"experiment": spec.name, "execution_id": experiment.execution_id, "task_id": task.id, "arm": arm, "rep": rep}
    attempt = Attempt(directory, experiment.environment, identity) if experiment.environment else None
    prefix = attempt.prefix if attempt else None
    config = observer_config(trial_config(spec, task, prepared.settings, home, environment=experiment.environment, container_prefix=prefix), evidence)
    paths = prepare_home(home, config)
    source = prepared.install(home)
    references = env_references(config)
    names = sorted(references | set(redact_names or ()))
    values = redaction_values(names)
    context = trial_context(task, prepared.settings)
    model_name = trial_model_name(config, context) or spec.model["name"]
    budget = trial_budget(spec, task)
    started_at = now_utc()
    started = time.monotonic()
    write_json(
        directory / INPUT_FILE,
        {
            **({"source": str(source[0]), "identity": source[1].model_dump(mode="json")} if source else {}),
            **({"evidence_plan": evidence.model_dump(mode="json")} if evidence.observers else {}),
            "experiment": spec.name,
            "execution_id": experiment.execution_id,
            "task_id": task.id,
            "arm": arm,
            "rep": rep,
            "order": order,
            "interaction": task.interaction,
            "model_name": model_name,
            "budget": budget.model_dump(mode="json"),
            "recursion_limit": budget.max_steps,
            "context": context,
            "turns": task.turn_texts,
            **({"turn_plan": [step.model_dump(mode="json") for step in steps], "materials": str((task.root / "materials").absolute())} if steps else {}),
            **({"environment": experiment.environment.model_dump(mode="json"), "container_prefix": prefix} if experiment.environment else {}),
            "seed_uploads": [str(path) for path in task.seed_uploads()],
            "planned_fingerprint": planned_fingerprint,
            "redact_names": names,
            "started_at": started_at,
            "started_monotonic": started,
        },
    )
    env = isolated_env(paths, references=references, extra={**({SCRIPT_ENV: str(script)} if script else {}), **(extra_env or {})})
    if attempt:
        env.update(attempt.env)
    if source:
        worker.launch_subject(env, *source)
    observer_environment(env, evidence)
    if script:
        env["AGENT_TASKS_SCRIPT_LEDGER"] = str(directory / SCRIPT_PROGRESS_FILE)
    killed = False
    interrupted = False
    returncode: int | None = None
    not_started: OSError | None = None
    log_path = directory / GATEWAY_LOG_FILE
    # Install before Popen so an interrupt cannot strand a child before
    # the parent gets its handle, or between the wait and group cleanup.
    with _TrialInterrupts(progress) as interrupts:
        with log_path.open("wb") as log:
            try:
                process = subprocess.Popen(worker.module_command("trial", str(directory)), cwd=home, env=env, stdout=log, stderr=subprocess.STDOUT, **_new_process_group())
            except OSError as exc:
                not_started = exc
            else:
                try:
                    returncode = interrupts.wait(process, budget.wall_seconds + kill_grace_seconds)
                    interrupted = returncode is None
                except subprocess.TimeoutExpired:
                    killed = True
                finally:
                    _end_process_group(process)
                    if returncode is None:
                        returncode = process.wait()
            finished = time.monotonic()
            finished_at = now_utc()

        # Observers can stop polling before the parent redacts and seals the files.
        interrupts.notify("finalizing")
        # The code the process exited with on its own; ``None`` when it never ran or the parent killed it.
        exit_code = returncode if not_started is None and not killed and not interrupted else None
        notes = _clear_foreign_files(directory)
        environment_error = attempt.finish() if attempt else None
        record: TrialRecord | None = None
        if exit_code is not None:
            accepted, note = _child_record(directory / TRIAL_FILE, identity)
            if accepted is not None:
                record = accepted
                if exit_code != 0:
                    # The evidence was collected before the record was written, so the record stands.
                    _append_log(log_path, f"agent-tasks: the trial process exited with code {exit_code} after writing {TRIAL_FILE}; the record stands")
            elif note:
                notes.append(note)
        if record is None:
            snapshot, progress_note = _read_progress(directory / PROGRESS_FILE)
            if progress_note:
                notes.append(progress_note)
            phase: TrialPhase = snapshot["phase"] or "setup"
            if not_started is not None:
                status: TrialStatus = "harness_error"
                error = TrialError(phase="setup", type="TrialNotStarted", message=f"the trial process could not be started: {type(not_started).__name__}: {not_started}")
            elif interrupted:
                status = "harness_error"
                error = TrialError(phase=snapshot["phase"] or "run", type="Interrupted", message="the experiment was interrupted while this trial ran; its process group was ended")
            elif killed:
                status = "timeout"
                error = TrialError(phase=phase, type="TrialKilled", message=f"the trial process outlived its wall budget of {budget.wall_seconds}s by {kill_grace_seconds}s and was killed")
            else:
                status = "harness_error"
                error = TrialError(phase=phase, type="TrialProcessExited", message=f"the trial process exited with code {returncode} without writing an acceptable {TRIAL_FILE}; see gateway.log")
            if notes:
                error = error.model_copy(update={"message": f"{error.message} ({'; '.join(notes)})"})
            record = TrialRecord(
                experiment=spec.name,
                task_id=task.id,
                arm=arm,
                rep=rep,
                order=order,
                status=status,
                error=error,
                thread_id=snapshot["thread_id"],
                run_ids=snapshot["run_ids"],
                interaction=task.interaction,
                model_name=model_name,
                assembly_fingerprint=None,
                budget=budget,
                started_at=started_at,
                finished_at=finished_at,
                wall_seconds=round(max(0.0, finished - started), 3),
            )
        elif notes:
            _append_log(log_path, f"agent-tasks: {'; '.join(notes)}")
        record = record.model_copy(update={"execution_id": experiment.execution_id, "exit_code": exit_code})
        if environment_error:
            message = f"{environment_error} (see environment.json and gateway.log)"
            if record.error:
                message += f" after {record.error.type}: {record.error.message}"
            record = record.model_copy(update={"status": "harness_error", "error": TrialError(phase="collect", type=environment_error, message=message)})
        record = _finish(out, directory, values, record)
        interrupts.notify("trial_finished", record=record)
        # A second failure (e.g. redaction) may have replaced the visible error.
        # A pending cleanup must still stop scheduling after preserving this trial.
        if environment_error == "EnvironmentCleanupPending":
            raise ValueError("environment cleanup unconfirmed, stopping before the next trial")
    return record


def _clear_foreign_files(directory: Path) -> list[str]:
    """Remove what stands where the parent writes or a seal reads, when it is not a regular file.

    A symbolic link or a directory named like ``trial.json`` or ``gateway.log``
    would make the parent write elsewhere or fail before the trial has a
    record. Returns a note per removal for the record or the log.
    """
    notes = []
    for name in (*SEALED_FILES, SEAL_FILE, PROGRESS_FILE):
        path = directory / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            kind = "a symbolic link" if path.is_symlink() else "not a regular file"
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
            notes.append(f"removed {name}: {kind}")
    return notes


def _child_record(path: Path, identity: dict[str, Any]) -> tuple[TrialRecord | None, str | None]:
    """The trial process's record, when it is readable and names the trial and execution the parent started."""
    if not path.is_file():
        return None, None
    try:
        record = TrialRecord.model_validate(read_json(path))
    except (OSError, ValueError, RecursionError) as exc:
        return None, f"its {TRIAL_FILE} could not be read: {type(exc).__name__}"
    found = {key: getattr(record, key) for key in identity}
    if found != identity:
        return None, f"its {TRIAL_FILE} names another trial: {found}"
    return record, None


def trial_progress(directory: Path) -> tuple[str | None, int]:
    """Return only the last observed phase and number of started turns, never IDs."""
    snapshot, note = _read_progress(directory / PROGRESS_FILE, polling=True)
    return (None, 0) if note else (snapshot["phase"], len(snapshot["run_ids"]))


def _poll_progress_file(path: Path) -> Any:
    """Bound reads while a child could still replace the file with a link or FIFO."""
    if not stat.S_ISREG(path.lstat().st_mode):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        return json.loads(stream.read(1024 * 1024).decode("utf-8"))


def _read_progress(path: Path, *, polling: bool = False) -> tuple[dict[str, Any], str | None]:
    """What the trial process reached, read defensively: a torn, foreign or ill-typed file reads as nothing."""
    empty: dict[str, Any] = {"phase": None, "thread_id": None, "run_ids": []}
    try:
        data = _poll_progress_file(path) if polling else read_json(path)
    except FileNotFoundError:
        return empty, None
    except (OSError, ValueError, RecursionError) as exc:
        return empty, f"{PROGRESS_FILE} could not be read: {type(exc).__name__}"
    if not isinstance(data, dict):
        return empty, f"{PROGRESS_FILE} does not hold a mapping"
    phase = data.get("phase")
    thread_id = data.get("thread_id")
    run_ids = data.get("run_ids")
    found = {
        "phase": phase if isinstance(phase, str) and phase in _PHASES else None,
        "thread_id": thread_id if isinstance(thread_id, str) else None,
        "run_ids": [item for item in run_ids if isinstance(item, str)] if isinstance(run_ids, list) else [],
    }
    wrong = [key for key, value in (("phase", phase), ("thread_id", thread_id)) if value is not None and found[key] is None]
    if run_ids is not None and (not isinstance(run_ids, list) or len(found["run_ids"]) != len(run_ids)):
        wrong.append("run_ids")
    return found, (f"{PROGRESS_FILE} has fields of the wrong shape: {', '.join(wrong)}" if wrong else None)


def _append_log(path: Path, line: str) -> None:
    """Append a line to the trial log without following a link that stands in its place."""
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(descriptor, "a", encoding="utf-8") as log:
        log.write(line + "\n")


def _finish(out: Path, directory: Path, values: dict[str, str], record: TrialRecord) -> TrialRecord:
    """Redact every file of the trial, write its record, seal it, and return the record.

    When a file of the user data changed, the manifest is written again, so it
    describes the files that are there. Every file whose content redaction
    changed or removed is listed in ``redacted_files``. The record is written
    after redaction and redacted in memory, and the seal comes last: nothing
    writes into the directory after it.
    """
    experiment = read_experiment(out)
    if experiment and experiment.subjects and record.status != "harness_error":
        try:
            validate_receipt(Receipt.model_validate(read_json(directory / SUBJECT_FILE)), record.arm, experiment.subjects[record.arm], experiment.previews[record.arm][record.task_id])
        except (ValueError, OSError, KeyError):
            record = record.model_copy(update={"status": "harness_error", "error": TrialError(phase="collect", type="SubjectMismatch", message="missing or incorrect source receipt")})
    touched = redact_tree(directory, values)
    if experiment and experiment.evidence_plan and experiment.evidence_plan.observers:
        plan = experiment.evidence_plan
        identity = TrialIdentity(execution_id=experiment.execution_id, task_id=record.task_id, arm=record.arm, rep=record.rep)
        observations = directory / OBSERVATIONS_DIR
        # An interrupted event callback can have appended a record before the
        # worker filled in its turn. Verify it against the parent's progress.
        observed_runs = tuple(record.run_ids) if any(entry.evidence == collector.COMPACTION for entry in plan.observed()) else None
        try:
            if observations.is_symlink() or any(item.is_symlink() or not item.is_file() for item in observations.glob("*")):
                raise ValueError("unexpected observation member")
            if not (directory / MANIFEST_PATH).is_file():
                collector.salvage_manifest(directory, identity, plan, run_ids=observed_runs)
            if any(observations in path.parents for path in touched):
                changed = restamp_manifest(directory)
                touched.extend(directory / name for name in changed if directory / name not in touched)
            reason = verify_manifest(directory, identity, plan, run_ids=observed_runs, thread_id=record.thread_id)
            if reason:
                raise ValueError(reason)
        except (OSError, ValueError):
            record = record.model_copy(update={"status": "harness_error", "error": TrialError(phase="collect", type="ObservationMismatch", message="invalid observation manifest")})
    if experiment and record.status != "harness_error":
        try:
            verify_turns(directory, experiment.turn_plans.get(record.task_id, []), record.run_ids, completed=record.status == "completed")
        except (OSError, ValueError, RecursionError):
            record = record.model_copy(update={"status": "harness_error", "error": TrialError(phase="collect", type="TurnEvidenceMismatch", message="missing or invalid turn evidence after redaction")})
    user_data = directory / USER_DATA_DIR
    if any(user_data in path.parents for path in touched) and user_data.is_dir() and not user_data.is_symlink():
        write_json(directory / USER_DATA_MANIFEST_FILE, user_data_manifest(user_data))
    for path in touched:
        if not path.exists():
            _append_log(directory / GATEWAY_LOG_FILE, redact_text(f"agent-tasks: removed {path.relative_to(directory).as_posix()}: a binary file that held a referenced value", values))
    redacted = sorted(path.relative_to(directory).as_posix() for path in touched)
    try:
        record = TrialRecord.model_validate(redact(record.model_dump(mode="json"), values))
    except ValueError as exc:
        # Redaction broke a field of the record; what it said cannot be kept.
        error = TrialError(phase="collect", type="RecordUnredactable", message=f"the record could not be redacted: {type(exc).__name__}")
        safe = {"status": "harness_error", "error": error, "thread_id": None, "run_ids": [], "model_name": redact_text(record.model_name, values), "assembly_fingerprint": None}
        record = record.model_copy(update=safe)
    record = record.model_copy(update={"redacted_files": redacted})
    write_json(directory / TRIAL_FILE, record)
    seal_trial(out, directory)
    return record


def _new_process_group() -> dict[str, Any]:
    """Start the trial in its own process group on POSIX, so the group can be ended as one."""
    return {"start_new_session": True} if os.name == "posix" else {}


def _end_process_group(process: subprocess.Popen) -> None:
    """Kill the trial process and, on POSIX, every process left in its group.

    Windows has no process groups to signal here, so only the trial process
    is killed there.
    """
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if process.poll() is None:
        process.kill()
