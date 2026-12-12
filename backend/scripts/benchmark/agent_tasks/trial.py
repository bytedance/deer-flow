"""Run every trial of an experiment through a real Gateway, one process per trial.

The parent (``run_experiment``) plans first, writes each trial's home and input
file, starts the trial process and waits for it. The trial process
(``python -m scripts.benchmark.agent_tasks.trial trial <dir>``) boots the
Gateway app in-process under Starlette's ``TestClient``, drives it over HTTP
the way a user's client does, and writes the evidence bundle. The Gateway and
the harness keep process-wide state, so a process never runs a second trial
and never assembles a second arm.

A trial that times out or whose process dies still gets a ``trial.json``: the
trial process writes it when it can, the parent when it cannot. The parent
accepts the trial process's record only when it names the trial the parent
started. Every file the trial leaves is redacted (``config.redact_tree``)
before the parent returns.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .bundle import (
    EVENTS_FILE,
    RUNS_FILE,
    STATE_FILE,
    TRIAL_FILE,
    USER_DATA_DIR,
    USER_DATA_MANIFEST_FILE,
    TrialError,
    TrialPhase,
    TrialRecord,
    TrialStatus,
    arm_dir,
    read_json,
    trial_dir,
    user_data_manifest,
    write_json,
    write_jsonl,
)
from .config import BACKEND_DIR, env_references, is_scripted, isolated_env, merged_models, prepare_home, redact, redact_text, redact_tree, referenced_values, trial_budget, trial_config, trial_context, trial_model_name
from .scripted_model import SCRIPT_ENV
from .spec import ROOT, Budget, ExperimentSpec, TaskSpec, require_unique_tasks, task_input_digest

SCRIPTS_DIR = ROOT / "scripted"

# Files a trial keeps besides the bundle: its input, its progress, its runtime
# home, and the assembly the Gateway really built.
INPUT_FILE = "trial-input.json"
PROGRESS_FILE = "progress.json"
ASSEMBLY_FILE = "assembly.json"
HOME_DIR = "home"
# The task scripts of a run, copied into the output directory when it starts.
RUN_SCRIPTS_DIR = "scripts"
_PHASES: frozenset[str] = frozenset({"setup", "seed", "run", "collect"})

# Set to ``<phase>:raise``, ``<phase>:exit`` or ``<phase>:hang`` to make the
# trial process fail at the start of that phase. Tests use it; the process logs
# every injection before it acts.
FAULT_ENV = "AGENT_TASKS_FAULT"
# Set to ``1`` to count the wall budget from the start of the run phase instead
# of from the parent's start. Tests use it, so that a slow interpreter or
# Gateway start cannot spend a short budget before the run begins; the process
# logs that it is set.
BUDGET_FROM_RUN_ENV = "AGENT_TASKS_BUDGET_FROM_RUN"

# The parent kills a trial process this long after its wall budget, which
# leaves the process time to cancel its run and collect the evidence.
KILL_GRACE_SECONDS = 60.0
POLL_SECONDS = 0.2
# How long a finished run may take to confirm its terminal event.
EVIDENCE_WAIT_SECONDS = 30.0
EVENTS_PAGE = 2000
ACTIVE_RUN_STATUSES = frozenset({"pending", "running"})
# How long a later turn may wait for the previous run to finish finalizing.
# The worker confirms ``run.terminal`` before it seals the evidence and clears
# the run's finalizing flag, and the Gateway answers 409 to a new run on the
# thread until then.
FINALIZING_WAIT_SECONDS = 30.0
USER_DATA_PARTS = ("uploads", "workspace", "outputs")


# The clock of the trial loop; tests replace both with a controlled clock.
# Durations are monotonic. The parent hands its ``time.monotonic()`` reading to
# the trial process, which compares it with its own: CPython's monotonic clock
# is system-wide on Linux, macOS and Windows, so the two readings share an
# origin. Wall-clock time is used for the timestamps only.
_monotonic = time.monotonic
_sleep = time.sleep


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _module_command(*args: str) -> list[str]:
    return [sys.executable, "-m", "scripts.benchmark.agent_tasks.trial", *args]


# --------------------------------------------------------------------------
# Parent side
# --------------------------------------------------------------------------


def script_path(task: TaskSpec, scripts_dir: Path) -> Path:
    return scripts_dir / f"{task.id}.yaml"


def schedule(spec: ExperimentSpec, tasks: list[TaskSpec]) -> list[tuple[TaskSpec, str, int]]:
    """``(task, arm, rep)`` in execution order.

    Per repetition and task both arms run back to back, and the arm that goes
    first alternates between repetitions, so provider drift over time does not
    line up with one arm.
    """
    order: list[tuple[TaskSpec, str, int]] = []
    for rep in range(1, spec.trials + 1):
        arms = ["control", "treatment"] if rep % 2 else ["treatment", "control"]
        for task in tasks:
            order.extend((task, arm, rep) for arm in arms)
    return order


def run_experiment(
    spec: ExperimentSpec,
    tasks: list[TaskSpec],
    *,
    out: Path,
    live: bool = False,
    scripts_dir: Path | None = None,
    kill_grace_seconds: float = KILL_GRACE_SECONDS,
) -> list[TrialRecord]:
    """Plan, then run every trial one at a time. Returns the trial records in order.

    Before each trial the task's input digest is computed again: a task whose
    files or ``task.yaml`` changed during the run would give the two arms
    different inputs, so the run stops with an error that names it. The
    scripts are copied into the output directory when the run starts, and every
    trial plays its copy.
    """
    from .plan import BY_TASK_FILE, check_experiment, check_patches, claim_output, plan_claimed, require_new_output

    out = Path(out).absolute()
    scripts_dir = Path(scripts_dir or SCRIPTS_DIR).absolute()
    require_new_output(out)
    require_unique_tasks(tasks)
    check_patches(spec, tasks)
    # Every model a trial can call, after the task and arm patches, not only spec.model.
    models = merged_models(spec, tasks)
    providers = sorted({f"{model.get('name')!r} ({model.get('use')}) in {task_id}/{arm}" for task_id, arm, _, model in models if not is_scripted(model)})
    if providers and not live:
        raise ValueError(f"these models call a provider; pass live=True (--live) to allow that: {', '.join(providers)}")
    scripted = any(is_scripted(model) for _, _, _, model in models)
    if scripted:
        missing = [task.id for task in tasks if not script_path(task, scripts_dir).is_file()]
        if missing:
            raise ValueError(f"the scripted model has no script for: {', '.join(missing)} (looked in {scripts_dir})")
    check_experiment(spec, tasks)
    claim_output(out)
    scripts: dict[str, Path] = {}
    if scripted:
        (out / RUN_SCRIPTS_DIR).mkdir()
        for task in tasks:
            scripts[task.id] = shutil.copyfile(script_path(task, scripts_dir), script_path(task, out / RUN_SCRIPTS_DIR))
    experiment = plan_claimed(spec, tasks, out=out)
    # Each trial is checked against the assembly of its own task.
    fingerprints = {arm: read_json(arm_dir(out, arm) / BY_TASK_FILE) for arm in spec.arms}
    from .plan import trial_references

    names = sorted(trial_references(spec, tasks))

    records = []
    for order, (task, arm, rep) in enumerate(schedule(spec, tasks)):
        if task_input_digest(task) != experiment.tasks[task.id].input:
            raise ValueError(f"task {task.id} changed during the run: its input digest is no longer the planned one, so the arms would not get the same input; the run stops here")
        print(f"[{order + 1}] {task.id} {arm} rep {rep}", file=sys.stderr, flush=True)
        records.append(
            run_trial(
                spec,
                task,
                arm,
                rep,
                order=order,
                out=out,
                planned_fingerprint=fingerprints[arm][task.id],
                script=scripts.get(task.id),
                kill_grace_seconds=kill_grace_seconds,
                redact_names=names,
            )
        )
    _refuse_identical_pairs(records)
    return records


def _refuse_identical_pairs(records: list[TrialRecord]) -> None:
    """Fail the run when both arms of a pair ran the same agent.

    Plan refuses identical arms, and a trial whose agent differs from the plan
    is a harness error, so this only fires if both guards were bypassed. It is
    checked anyway: comparing an agent with itself must never pass silently.
    """
    by_pair: dict[tuple[str, int], dict[str, str | None]] = {}
    for record in records:
        by_pair.setdefault((record.task_id, record.rep), {})[record.arm] = record.assembly_fingerprint
    identical = [f"{task_id} rep {rep}" for (task_id, rep), arms in by_pair.items() if arms.get("control") is not None and arms.get("control") == arms.get("treatment")]
    if identical:
        raise ValueError(f"both arms ran the same agent in: {', '.join(identical)}; the comparison is void")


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
) -> TrialRecord:
    """Run one trial process and return its record, writing one if the process could not.

    ``out`` and ``script`` are made absolute here: the trial process runs in
    its own home, where a relative path names another place. A trial directory
    that already holds files is refused, so a trial never writes over another.
    ``redact_names`` adds variables to the ones this trial's config references;
    their values are replaced by ``$NAME`` in every file the trial leaves.
    """
    out = Path(out).absolute()
    script = Path(script).absolute() if script is not None else None
    directory = trial_dir(out, task.id, arm, rep)
    if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        raise ValueError(f"{directory} already holds files; a trial never writes over another trial")
    directory.mkdir(parents=True, exist_ok=True)
    home = directory / HOME_DIR
    config = trial_config(spec, task, spec.arms[arm], home)
    paths = prepare_home(home, config)
    references = env_references(config)
    names = sorted(references | set(redact_names or ()))
    values = referenced_values(names)
    context = trial_context(task, spec.arms[arm])
    model_name = trial_model_name(config, context) or spec.model["name"]
    budget = trial_budget(spec, task)
    started_at = _now()
    started = time.monotonic()
    write_json(
        directory / INPUT_FILE,
        {
            "experiment": spec.name,
            "task_id": task.id,
            "arm": arm,
            "rep": rep,
            "order": order,
            "interaction": task.interaction,
            "model_name": model_name,
            "budget": budget.model_dump(mode="json"),
            "context": context,
            "turns": task.turns,
            "seed_uploads": [str(path) for path in task.seed_uploads()],
            "planned_fingerprint": planned_fingerprint,
            "redact_names": names,
            "started_at": started_at,
            "started_monotonic": started,
        },
    )
    env = isolated_env(paths, references=references, extra={**({SCRIPT_ENV: str(script)} if script else {}), **(extra_env or {})})
    killed = False
    interrupted: KeyboardInterrupt | None = None
    returncode: int | None = None
    not_started: OSError | None = None
    log_path = directory / "gateway.log"
    with log_path.open("wb") as log:
        try:
            process = subprocess.Popen(_module_command("trial", str(directory)), cwd=home, env=env, stdout=log, stderr=subprocess.STDOUT, **_new_process_group())
        except OSError as exc:
            not_started = exc
        else:
            try:
                try:
                    returncode = process.wait(timeout=budget.wall_seconds + kill_grace_seconds)
                except subprocess.TimeoutExpired:
                    killed = True
            except KeyboardInterrupt as exc:
                interrupted = exc
            finally:
                # Every exit path ends the whole group, so no Gateway, MCP server
                # or other grandchild outlives its trial.
                _end_process_group(process)
                if returncode is None:
                    returncode = process.wait()

    identity = {"experiment": spec.name, "task_id": task.id, "arm": arm, "rep": rep}
    record_path = directory / TRIAL_FILE
    notes: list[str] = []
    if not_started is None and not killed and interrupted is None:
        accepted, note = _child_record(record_path, identity)
        if accepted is not None:
            if returncode != 0:
                # The evidence was collected before the record was written, so the record stands.
                _append_log(log_path, f"agent-tasks: the trial process exited with code {returncode} after writing {TRIAL_FILE}; the record stands")
            return _finish(directory, values, accepted)
        if note:
            notes.append(note)
    progress, progress_note = _read_progress(directory / PROGRESS_FILE)
    if progress_note:
        notes.append(progress_note)
    phase: TrialPhase = progress["phase"] or "setup"
    if not_started is not None:
        status: TrialStatus = "harness_error"
        error = TrialError(phase="setup", type="TrialNotStarted", message=f"the trial process could not be started: {type(not_started).__name__}: {not_started}")
    elif interrupted is not None:
        status = "harness_error"
        error = TrialError(phase=progress["phase"] or "run", type="Interrupted", message="the experiment was interrupted while this trial ran; its process group was ended")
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
        thread_id=progress["thread_id"],
        run_ids=progress["run_ids"],
        interaction=task.interaction,
        model_name=model_name,
        assembly_fingerprint=None,
        budget=budget,
        started_at=started_at,
        finished_at=_now(),
        wall_seconds=round(max(0.0, time.monotonic() - started), 3),
    )
    write_json(record_path, record)
    record = _finish(directory, values, record)
    if interrupted is not None:
        raise interrupted
    return record


def _child_record(path: Path, identity: dict[str, Any]) -> tuple[TrialRecord | None, str | None]:
    """The trial process's record, when it is readable and names the trial the parent started."""
    if not path.is_file():
        return None, None
    try:
        record = TrialRecord.model_validate(read_json(path))
    except (OSError, ValueError) as exc:
        return None, f"its {TRIAL_FILE} could not be read: {type(exc).__name__}"
    found = {key: getattr(record, key) for key in identity}
    if found != identity:
        return None, f"its {TRIAL_FILE} names another trial: {found}"
    return record, None


def _read_progress(path: Path) -> tuple[dict[str, Any], str | None]:
    """What the trial process reached, read defensively: a torn or foreign file reads as nothing."""
    empty: dict[str, Any] = {"phase": None, "thread_id": None, "run_ids": []}
    try:
        data = read_json(path)
    except FileNotFoundError:
        return empty, None
    except (OSError, ValueError) as exc:
        return empty, f"{PROGRESS_FILE} could not be read: {type(exc).__name__}"
    if not isinstance(data, dict):
        return empty, f"{PROGRESS_FILE} does not hold a mapping"
    phase = data.get("phase")
    thread_id = data.get("thread_id")
    run_ids = data.get("run_ids")
    return {
        "phase": phase if phase in _PHASES else None,
        "thread_id": thread_id if isinstance(thread_id, str) else None,
        "run_ids": [item for item in run_ids if isinstance(item, str)] if isinstance(run_ids, list) else [],
    }, None


def _append_log(path: Path, line: str) -> None:
    with path.open("a", encoding="utf-8") as log:
        log.write(line + "\n")


def _finish(directory: Path, values: dict[str, str], record: TrialRecord) -> TrialRecord:
    """Redact every file of the trial and return its record as it now stands on disk.

    When a file of the user data changed, the manifest is written again, so it
    describes the files that are there.
    """
    touched = redact_tree(directory, values)
    user_data = directory / USER_DATA_DIR
    if any(user_data in path.parents for path in touched) and user_data.is_dir():
        write_json(directory / USER_DATA_MANIFEST_FILE, user_data_manifest(user_data))
    for path in touched:
        if not path.exists():
            _append_log(directory / "gateway.log", f"agent-tasks: removed {path.relative_to(directory)}: a binary file that held a referenced value")
    if not touched:
        return record
    return TrialRecord.model_validate(read_json(directory / TRIAL_FILE))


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


# --------------------------------------------------------------------------
# Trial process
# --------------------------------------------------------------------------


class _Progress:
    """What the trial process has reached, readable by the parent if the process dies."""

    def __init__(self, directory: Path):
        self.path = directory / PROGRESS_FILE
        self.phase: TrialPhase = "setup"
        self.thread_id: str | None = None
        self.run_ids: list[str] = []
        self.save()

    def enter(self, phase: TrialPhase) -> None:
        self.phase = phase
        self.save()
        _inject_fault(phase)

    def save(self) -> None:
        write_json(self.path, {"phase": self.phase, "thread_id": self.thread_id, "run_ids": self.run_ids})


def _inject_fault(phase: str) -> None:
    fault = os.environ.get(FAULT_ENV, "")
    target, _, action = fault.partition(":")
    if target != phase:
        return
    print(f"agent-tasks: injected fault {fault}", file=sys.stderr, flush=True)
    if action == "exit":
        os._exit(70)
    if action == "hang":
        threading.Event().wait()
    raise RuntimeError(f"injected fault {fault}")


LEAD_TEMPLATE = "deerflow-lead-agent-v1"


class _Captured:
    """The descriptors built in this process, lead agent and subagents apart."""

    def __init__(self) -> None:
        self.lead: list[Any] = []
        self.subagents: list[Any] = []


def _is_lead(descriptor: Any) -> bool:
    policies = getattr(descriptor, "effective_policies", None) or {}
    return policies.get("prompt_template_id", LEAD_TEMPLATE) == LEAD_TEMPLATE


def _capture_descriptors(*, stop: bool = False) -> _Captured:
    """Record every descriptor built in this process.

    The run metadata carries only a keyed digest of the descriptor, and the key
    is random per process, so the process reads the descriptor where it is
    built. The subagent executor builds descriptors with the same function and
    its own prompt template; those are kept apart, because the arm is the lead
    agent. A trial only observes: the result is returned unchanged. With
    ``stop`` the lead assembly raises after the descriptor is recorded.
    """
    from deerflow.agents import assembly_descriptor

    captured = _Captured()
    build = assembly_descriptor.build_assembly_descriptor

    def recording_build(*args: Any, **kwargs: Any) -> Any:
        descriptor = build(*args, **kwargs)
        if not _is_lead(descriptor):
            captured.subagents.append(descriptor)
            return descriptor
        captured.lead.append(descriptor)
        if stop:
            raise AssemblyCaptured("plan stops the run at the end of assembly")
        return descriptor

    assembly_descriptor.build_assembly_descriptor = recording_build
    return captured


class GatewayHTTPError(RuntimeError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


class _Gateway:
    """The HTTP calls of one trial, made as a registered user."""

    def __init__(self, client: Any):
        self.client = client
        self.headers: dict[str, str] = {}
        self.user_id: str | None = None

    def call(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self.client.request(method, path, headers=self.headers, **kwargs)
        if response.status_code >= 400:
            raise GatewayHTTPError(response.status_code, f"Gateway HTTP {response.status_code}: {method} {path}: {response.text[:500]}")
        return response.json() if response.content else None

    def login(self) -> None:
        user = self.call("POST", "/api/v1/auth/register", json={"email": f"agent-tasks-{uuid.uuid4().hex[:8]}@example.com", "password": "agent-tasks-password-123"})
        self.user_id = str(user["id"])
        csrf = self.client.cookies.get("csrf_token")
        if not csrf:
            raise RuntimeError("register did not set a csrf_token cookie")
        self.headers = {"X-CSRF-Token": csrf}

    def create_thread(self) -> str:
        thread_id = str(uuid.uuid4())
        self.call("POST", "/api/threads", json={"thread_id": thread_id, "metadata": {}})
        return thread_id

    def upload(self, thread_id: str, files: list[Path]) -> None:
        if not files:
            return
        payload = [("files", (path.name, path.read_bytes(), "application/octet-stream")) for path in files]
        self.call("POST", f"/api/threads/{thread_id}/uploads", files=payload)

    def start_run(self, thread_id: str, text: str, context: dict[str, Any]) -> str:
        body = {
            "assistant_id": "lead_agent",
            "input": {"messages": [{"role": "user", "content": text}]},
            "context": context,
            "on_disconnect": "continue",
        }
        return self.call("POST", f"/api/threads/{thread_id}/runs", json=body)["run_id"]

    def run(self, thread_id: str, run_id: str) -> dict[str, Any]:
        return self.call("GET", f"/api/threads/{thread_id}/runs/{run_id}")

    def cancel(self, thread_id: str, run_id: str) -> None:
        self.call("POST", f"/api/threads/{thread_id}/runs/{run_id}/cancel", params={"wait": "true"})

    def events(self, thread_id: str, run_id: str) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        after: int | None = None
        while True:
            params: dict[str, Any] = {"limit": EVENTS_PAGE}
            if after is not None:
                params["after_seq"] = after
            page = self.call("GET", f"/api/threads/{thread_id}/runs/{run_id}/events", params=params)
            collected.extend(page)
            if len(page) < EVENTS_PAGE:
                return collected
            after = page[-1]["seq"]

    def state(self, thread_id: str) -> Any:
        return self.call("GET", f"/api/threads/{thread_id}/state")

    def has_terminal_event(self, thread_id: str, run_id: str) -> bool:
        return bool(self.call("GET", f"/api/threads/{thread_id}/runs/{run_id}/events", params={"event_types": "run.terminal"}))


def _wait_terminal(gateway: _Gateway, thread_id: str, run_id: str, deadline: float) -> dict[str, Any] | None:
    """The run record once it leaves pending/running, or ``None`` at the deadline."""
    while True:
        record = gateway.run(thread_id, run_id)
        if record["status"] not in ACTIVE_RUN_STATUSES:
            return record
        now = _monotonic()
        if now >= deadline:
            return None
        _sleep(min(POLL_SECONDS, deadline - now))


def _wait_terminal_event(gateway: _Gateway, thread_id: str, run_id: str, timeout: float) -> bool:
    """Wait for the run's ``run.terminal`` event.

    The status turns terminal before the worker writes the token totals to the
    run row and before it confirms ``run.delivery`` and ``run.terminal``, so a
    collector that reads on the status alone sees a partial run.
    """
    deadline = _monotonic() + timeout
    while True:
        if gateway.has_terminal_event(thread_id, run_id):
            return True
        if _monotonic() >= deadline:
            return False
        _sleep(POLL_SECONDS)


def _copy_user_data(source: Path, target: Path) -> None:
    """Copy the thread's user data without following symbolic links.

    A link is never copied, and the trial log names each one: following it
    could copy a host file into the evidence. A link whose target lies inside
    the user data is skipped too, because the grader reads the files the agent
    wrote, and a link is not one.
    """
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)

    def skip_links(directory: str, names: list[str]) -> set[str]:
        links = {name for name in names if os.path.islink(os.path.join(directory, name))}
        for name in sorted(links):
            print(f"agent-tasks: skipped symbolic link {os.path.join(directory, name)}", file=sys.stderr, flush=True)
        return links

    for part in USER_DATA_PARTS:
        if (source / part).is_symlink():
            skip_links(str(source), [part])
            (target / part).mkdir()
        elif (source / part).is_dir():
            shutil.copytree(source / part, target / part, ignore=skip_links)
        else:
            (target / part).mkdir()


def _cancel_at_deadline(gateway: _Gateway, thread_id: str, run_id: str) -> dict[str, Any] | None:
    """Cancel a run that outlived the wall budget.

    Returns ``None`` when the run was cancelled. A run can finish between the
    last poll and the cancel; the Gateway then answers 409, and the run's own
    final record is returned, because the agent did finish.
    """
    try:
        gateway.cancel(thread_id, run_id)
        return None
    except GatewayHTTPError as exc:
        if exc.status_code != 409:
            raise
        record = gateway.run(thread_id, run_id)
        if record["status"] in ACTIVE_RUN_STATUSES:
            raise
        return record


def _start_turn(gateway: _Gateway, progress: _Progress, text: str, context: dict[str, Any], *, later: bool, deadline: float) -> str | None:
    """Start one turn's run, or return ``None`` when the trial's deadline passes first.

    A later turn can find the previous run still finalizing: the worker
    confirms ``run.terminal`` before it seals the evidence and clears the
    flag, and the Gateway answers 409 until then. Such a 409 is retried for
    ``FINALIZING_WAIT_SECONDS`` and never past ``deadline``, the trial's one
    wall deadline: no run starts after it and no wait runs past it. The first
    turn has no previous run, so its 409 is an error.
    """
    finalizing = _monotonic() + FINALIZING_WAIT_SECONDS
    while True:
        now = _monotonic()
        if now >= deadline:
            return None
        try:
            return gateway.start_run(progress.thread_id, text, context)
        except GatewayHTTPError as exc:
            if not later or exc.status_code != 409 or _monotonic() >= finalizing:
                raise
            print(f"agent-tasks: the previous run is still finalizing; retrying the next turn ({exc})", file=sys.stderr, flush=True)
            _sleep(max(0.0, min(POLL_SECONDS, deadline - _monotonic(), finalizing - _monotonic())))


def _run_turns(gateway: _Gateway, progress: _Progress, inputs: dict[str, Any], deadline: float, wall_seconds: float) -> tuple[TrialStatus, TrialError | None]:
    """Run the task's turns one after another until one does not end normally.

    A turn ends normally when its run is ``success`` with no ``stop_reason``.
    The Gateway commits ``success`` with a stop reason for a guard stop and
    for an interrupted model stream; a later turn would bury that run, so the
    loop stops and the grader reads it from the run records.

    Every started run must confirm ``run.terminal``: until then its token
    totals and ``run.delivery`` may be missing, so the trial is a harness error
    rather than evidence about the agent. That wait is the evidence grace and
    is the one wait that may outlast ``deadline``; it starts no work.
    """
    for index, text in enumerate(inputs["turns"]):
        if _monotonic() >= deadline:
            return "timeout", TrialError(phase="run", type="WallBudgetExceeded", message=f"the wall budget of {wall_seconds}s ran out before turn {index + 1} started")
        run_id = _start_turn(gateway, progress, text, inputs["context"], later=index > 0, deadline=deadline)
        if run_id is None:
            return "timeout", TrialError(phase="run", type="WallBudgetExceeded", message=f"the wall budget of {wall_seconds}s ran out while turn {index + 1} waited for the previous run to finish finalizing")
        progress.run_ids.append(run_id)
        progress.save()
        record = _wait_terminal(gateway, progress.thread_id, run_id, deadline)
        cancelled = False
        if record is None:
            record = _cancel_at_deadline(gateway, progress.thread_id, run_id)
            cancelled = record is None
        if not _wait_terminal_event(gateway, progress.thread_id, run_id, EVIDENCE_WAIT_SECONDS):
            return "harness_error", TrialError(phase="collect", type="IncompleteEvidence", message=f"run {run_id} (turn {index + 1}) has no run.terminal event after {EVIDENCE_WAIT_SECONDS}s; its token totals and delivery may be incomplete")
        if cancelled:
            return "timeout", TrialError(phase="run", type="WallBudgetExceeded", message=f"turn {index + 1} was still running after {wall_seconds}s; the run was cancelled")
        assert record is not None
        if record["status"] != "success" or record.get("stop_reason") is not None:
            break
    return "completed", None


def _assembly_verdict(status: TrialStatus, error: TrialError | None, planned: str | None, lead_fingerprints: list[str], ran: bool) -> tuple[TrialStatus, TrialError | None]:
    """Turn a trial whose lead agent is not the planned one into a harness error.

    This overrides a timeout too: a budget stop of the wrong agent says nothing
    about the arm either.
    """
    if planned is None or not ran or status == "harness_error" or lead_fingerprints == [planned]:
        return status, error
    return "harness_error", TrialError(phase="run", type="AssemblyMismatch", message=f"plan assembled {planned[:12]} for this arm, the Gateway assembled {[item[:12] for item in lead_fingerprints]}; see {ASSEMBLY_FILE}")


def _trial_main(directory: Path) -> int:
    inputs = read_json(directory / INPUT_FILE)
    budget = Budget.model_validate(inputs["budget"])
    started = float(inputs["started_monotonic"])
    deadline = _monotonic() + max(0.0, budget.wall_seconds - max(0.0, time.monotonic() - started))
    values = referenced_values(inputs.get("redact_names") or [])
    progress = _Progress(directory)
    status: TrialStatus = "completed"
    error: TrialError | None = None
    captured = _Captured()

    def fail(exc: BaseException) -> None:
        """Record a harness failure.

        The first harness error stands. A failure after a timeout replaces the
        timeout, because a budget verdict needs the evidence the failure may
        have cost; the message keeps the timeout.
        """
        nonlocal status, error
        traceback.print_exc()
        if status == "harness_error":
            return
        message = str(exc)[:2000]
        if status == "timeout" and error is not None:
            message = f"{message} (after the wall budget was exceeded: {error.message})"
        status = "harness_error"
        error = TrialError(phase=progress.phase, type=type(exc).__name__, message=message)

    try:
        _inject_fault("setup")
        captured = _capture_descriptors()
        from starlette.testclient import TestClient

        from app.gateway.app import create_app

        with TestClient(create_app()) as client:
            gateway = _Gateway(client)
            try:
                check_pins()
                gateway.login()
                progress.thread_id = gateway.create_thread()
                progress.enter("seed")
                gateway.upload(progress.thread_id, [Path(path) for path in inputs["seed_uploads"]])
                progress.enter("run")
                if os.environ.get(BUDGET_FROM_RUN_ENV) == "1":
                    print(f"agent-tasks: {BUDGET_FROM_RUN_ENV} is set; the wall budget starts now", file=sys.stderr, flush=True)
                    deadline = _monotonic() + budget.wall_seconds
                status, error = _run_turns(gateway, progress, inputs, deadline, budget.wall_seconds)
            except Exception as exc:
                fail(exc)
            try:
                progress.enter("collect")
                if progress.thread_id is not None:
                    _collect(gateway, directory, progress)
            except Exception as exc:
                fail(exc)
    except Exception as exc:
        fail(exc)

    planned = inputs.get("planned_fingerprint")
    lead = [redact(descriptor_dict(descriptor), values) for descriptor in captured.lead]
    _write_assembly(directory, lead, [redact(descriptor_dict(descriptor), values) for descriptor in captured.subagents], planned)
    lead_fingerprints = sorted({assembly_fingerprint(descriptor) for descriptor in lead})
    status, error = _assembly_verdict(status, error, planned, lead_fingerprints, bool(progress.run_ids))
    record = TrialRecord(
        experiment=inputs["experiment"],
        task_id=inputs["task_id"],
        arm=inputs["arm"],
        rep=inputs["rep"],
        order=inputs["order"],
        status=status,
        error=error,
        thread_id=progress.thread_id,
        run_ids=progress.run_ids,
        interaction=inputs["interaction"],
        model_name=inputs["model_name"],
        assembly_fingerprint=lead_fingerprints[0] if len(lead_fingerprints) == 1 else None,
        budget=budget,
        started_at=inputs["started_at"],
        finished_at=_now(),
        wall_seconds=round(max(0.0, time.monotonic() - started), 3),
    )
    write_json(directory / TRIAL_FILE, record)
    return 0


def _collect(gateway: _Gateway, directory: Path, progress: _Progress) -> None:
    """Write the evidence, the files first: they are what the grader needs most.

    ``state.json`` is optional in the bundle, so a failing state read is logged
    and does not fail the trial.
    """
    from deerflow.config.paths import get_paths

    thread_id = progress.thread_id
    assert thread_id is not None
    source = get_paths().sandbox_user_data_dir(thread_id, user_id=gateway.user_id)
    _copy_user_data(source, directory / USER_DATA_DIR)
    write_json(directory / USER_DATA_MANIFEST_FILE, user_data_manifest(directory / USER_DATA_DIR))
    runs = [gateway.run(thread_id, run_id) for run_id in progress.run_ids]
    write_json(directory / RUNS_FILE, runs)
    events = [event for run_id in progress.run_ids for event in gateway.events(thread_id, run_id)]
    write_jsonl(directory / EVENTS_FILE, events)
    try:
        state = gateway.state(thread_id)
    except Exception as exc:
        print(f"agent-tasks: thread state not collected: {exc}", file=sys.stderr, flush=True)
    else:
        write_json(directory / STATE_FILE, state)


def descriptor_dict(descriptor: Any) -> dict[str, Any]:
    import dataclasses

    return json.loads(json.dumps(dataclasses.asdict(descriptor), default=str))


def assembly_fingerprint(descriptor: dict[str, Any]) -> str:
    """The fingerprint of a redacted descriptor, the same function in ``plan`` and in a trial.

    It is ``AgentAssemblyDescriptor.fingerprint`` of the descriptor rebuilt
    from ``descriptor`` (``descriptor_dict`` after ``config.redact``), so it
    covers the same fields as the Gateway's own fingerprint and is never a
    hash of a credential.
    """
    from deerflow_extension_api.assembly import AgentAssemblyDescriptor, MiddlewareDescriptor, ToolDescriptor

    fields = dict(descriptor)
    fields["tools"] = tuple(ToolDescriptor(**tool) for tool in fields["tools"])
    fields["middlewares"] = tuple(MiddlewareDescriptor(**middleware) for middleware in fields["middlewares"])
    fields["deferred_tool_names"] = tuple(fields["deferred_tool_names"])
    fields["enabled_skills"] = tuple(fields["enabled_skills"])
    return AgentAssemblyDescriptor(**fields).fingerprint


# The pins whose effect a trial checks on the configuration the Gateway loaded:
# a pin that never reached the Gateway (an environment override, a renamed
# field) would otherwise pass unseen.
_LOADED_PINS: dict[str, Any] = {
    "memory.enabled": False,
    "memory.injection_enabled": False,
    "title.enabled": False,
    "run_events.backend": "db",
    "run_events.track_token_usage": True,
    "guardrails.enabled": False,
}


def check_pins() -> None:
    """Raise when the configuration the Gateway loaded differs from a pin in ``_LOADED_PINS``."""
    from deerflow.config.app_config import get_app_config

    config: Any = get_app_config()
    wrong = []
    for dotted, expected in _LOADED_PINS.items():
        value = config
        for key in dotted.split("."):
            value = getattr(value, key)
        if value != expected:
            wrong.append(f"{dotted}={value!r} (pinned {expected!r})")
    if wrong:
        raise RuntimeError(f"the Gateway did not load the runner's pins: {', '.join(wrong)}")


def _write_assembly(directory: Path, lead: list[dict[str, Any]], subagents: list[dict[str, Any]], planned: str | None) -> None:
    """The lead-agent descriptors the Gateway built, checked against the plan, and any subagent descriptors. All redacted."""
    fingerprints = [assembly_fingerprint(descriptor) for descriptor in lead]
    write_json(
        directory / ASSEMBLY_FILE,
        {
            "planned_fingerprint": planned,
            "fingerprints": fingerprints,
            "matches_plan": bool(lead) and all(fingerprint == planned for fingerprint in fingerprints),
            "descriptors": lead,
            "subagent_fingerprints": [assembly_fingerprint(descriptor) for descriptor in subagents],
            "subagent_descriptors": subagents,
        },
    )


# --------------------------------------------------------------------------
# Assembly process (used by ``plan``)
# --------------------------------------------------------------------------


class AssemblyCaptured(Exception):
    """Ends a plan run at the end of agent assembly, before any model call."""


def _assemble_main(directory: Path) -> int:
    """Assemble the lead agent through the run worker and stop before the model.

    A bare factory call misses what the worker installs into the run context
    (run input control, agent runs), so ``plan`` starts a real run with the
    trial's context, records the descriptor where the factory builds it, and
    raises there. The run ends in an error and the model is never called.
    """
    inputs = read_json(directory / INPUT_FILE)
    values = referenced_values(inputs.get("redact_names") or [])
    captured = _capture_descriptors(stop=True)
    descriptors = captured.lead
    from starlette.testclient import TestClient

    from app.gateway.app import create_app

    with TestClient(create_app()) as client:
        gateway = _Gateway(client)
        gateway.login()
        thread_id = gateway.create_thread()
        run_id = gateway.start_run(thread_id, inputs["text"], inputs["context"])
        record = _wait_terminal(gateway, thread_id, run_id, _monotonic() + inputs["timeout"])
    if record is None:
        raise RuntimeError("the plan run did not stop at assembly in time")
    if len(descriptors) != 1:
        raise RuntimeError(f"expected one lead-agent assembly, saw {len(descriptors)}; run status {record['status']}")
    if record.get("llm_call_count"):
        raise RuntimeError(f"the plan run reached the model ({record['llm_call_count']} calls)")
    descriptor = redact(descriptor_dict(descriptors[0]), values)
    write_json(directory / ASSEMBLY_FILE, {"fingerprint": assembly_fingerprint(descriptor), "descriptor": descriptor})
    return 0


def assemble_in_subprocess(directory: Path, config: dict[str, Any], context: dict[str, Any], *, text: str, timeout: float = 300, redact_names: list[str] | None = None) -> dict[str, Any]:
    """Assemble one arm in a fresh process whose home is ``directory/home``.

    The descriptor comes back redacted and fingerprinted by ``assembly_fingerprint``.
    """
    directory = Path(directory).absolute()
    directory.mkdir(parents=True, exist_ok=True)
    paths = prepare_home(directory / HOME_DIR, config)
    names = sorted(env_references(config) | set(redact_names or ()))
    write_json(directory / INPUT_FILE, {"context": context, "text": text, "timeout": timeout, "redact_names": names})
    try:
        result = subprocess.run(
            _module_command("assemble", str(directory)),
            cwd=paths["home"],
            env=isolated_env(paths, references=env_references(config)),
            capture_output=True,
            text=True,
            timeout=timeout + 60,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"assembling the agent did not finish within {timeout + 60}s") from exc
    if result.returncode != 0 or not (directory / ASSEMBLY_FILE).is_file():
        tail = "\n".join((result.stdout + result.stderr).strip().splitlines()[-30:])
        raise RuntimeError(redact_text(f"assembling the agent failed with exit code {result.returncode}:\n{tail}", referenced_values(names)))
    return read_json(directory / ASSEMBLY_FILE)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One trial or one offline assembly; started by run_experiment and plan_experiment.")
    parser.add_argument("mode", choices=["trial", "assemble"])
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    if Path.cwd() == BACKEND_DIR:
        raise SystemExit("run from the trial home, not from backend/")
    return _trial_main(args.directory) if args.mode == "trial" else _assemble_main(args.directory)


if __name__ == "__main__":
    raise SystemExit(main())
