"""Drive one Gateway over HTTP, from login and seed uploads through the last turn."""

from __future__ import annotations

import hashlib
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from ..core.bundle import TrialError, TrialPhase, TrialStatus, write_json
from ..core.spec import MAX_STEPS
from ..core.turns import SNAPSHOTS, TURN_FILE, TurnPlan, TurnReceipt, inventory
from . import collector
from .worker import PROGRESS_FILE, inject_fault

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

# The clock of the trial loop; tests replace both with a controlled clock.
# Durations are monotonic. The parent hands its ``time.monotonic()`` reading to
# the trial process, which compares it with its own: CPython's monotonic clock
# is system-wide on Linux, macOS and Windows, so the two readings share an
# origin. Wall-clock time is used for the timestamps only.
_monotonic = time.monotonic
_sleep = time.sleep


class TrialProgress:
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
        inject_fault(phase)

    def save(self) -> None:
        write_json(self.path, {"phase": self.phase, "thread_id": self.thread_id, "run_ids": self.run_ids})


class GatewayHTTPError(RuntimeError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


class Gateway:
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

    def upload(self, thread_id: str, files: dict[str, bytes]) -> Any:
        """Upload ``{name: content}`` in one request and return the Gateway's answer."""
        payload = [("files", (name, content, "application/octet-stream")) for name, content in files.items()]
        return self.call("POST", f"/api/threads/{thread_id}/uploads", files=payload)

    def start_run(self, thread_id: str, text: str, context: dict[str, Any], recursion_limit: int) -> str:
        """Start a run the way the web UI does, with the step limit in the run config."""
        body = {
            "assistant_id": "lead_agent",
            "input": {"messages": [{"role": "user", "content": text}]},
            "context": context,
            "config": {"recursion_limit": recursion_limit},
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


def wait_terminal(gateway: Gateway, thread_id: str, run_id: str, deadline: float) -> dict[str, Any] | None:
    """The run record once it leaves pending/running, or ``None`` at the deadline."""
    while True:
        record = gateway.run(thread_id, run_id)
        if record["status"] not in ACTIVE_RUN_STATUSES:
            return record
        now = _monotonic()
        if now >= deadline:
            return None
        _sleep(min(POLL_SECONDS, deadline - now))


def _wait_terminal_event(gateway: Gateway, thread_id: str, run_id: str, timeout: float) -> bool:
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


def _cancel_at_deadline(gateway: Gateway, thread_id: str, run_id: str) -> dict[str, Any] | None:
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


def _start_turn(gateway: Gateway, progress: TrialProgress, text: str, context: dict[str, Any], *, later: bool, deadline: float, recursion_limit: int = MAX_STEPS) -> str | None:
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
            return gateway.start_run(progress.thread_id, text, context, recursion_limit)
        except GatewayHTTPError as exc:
            if not later or exc.status_code != 409 or _monotonic() >= finalizing:
                raise
            print(f"agent-tasks: the previous run is still finalizing; retrying the next turn ({exc})", file=sys.stderr, flush=True)
            _sleep(max(0.0, min(POLL_SECONDS, deadline - _monotonic(), finalizing - _monotonic())))


def run_turns(gateway: Gateway, progress: TrialProgress, inputs: dict[str, Any], deadline: float, wall_seconds: float) -> tuple[TrialStatus, TrialError | None]:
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
    plan = [TurnPlan.model_validate(step) for step in inputs.get("turn_plan", [])]
    receipts = []
    if plan:
        if len(plan) != len(inputs["turns"]):
            raise ValueError("turn plan length differs from messages")
        from deerflow.config.paths import get_paths

        source = get_paths().sandbox_user_data_dir(progress.thread_id, user_id=gateway.user_id)
    for index, text in enumerate(inputs["turns"]):
        if _monotonic() >= deadline:
            return "timeout", TrialError(phase="run", type="WallBudgetExceeded", message=f"the wall budget of {wall_seconds}s ran out before turn {index + 1} started")
        if plan:
            progress.enter("seed")
            visible = _deliver_turn(gateway, progress.thread_id, source, Path(inputs["materials"]), plan, index)
            progress.enter("run")
        run_id = _start_turn(gateway, progress, text, inputs["context"], later=index > 0, deadline=deadline, recursion_limit=inputs["recursion_limit"])
        if run_id is None:
            return "timeout", TrialError(phase="run", type="WallBudgetExceeded", message=f"the wall budget of {wall_seconds}s ran out while turn {index + 1} waited for the previous run to finish finalizing")
        if collecting := collector.active():
            collecting.note_run(run_id)
        progress.run_ids.append(run_id)
        progress.save()
        record = wait_terminal(gateway, progress.thread_id, run_id, deadline)
        cancelled = False
        if record is None:
            record = _cancel_at_deadline(gateway, progress.thread_id, run_id)
            cancelled = record is None
        if not _wait_terminal_event(gateway, progress.thread_id, run_id, EVIDENCE_WAIT_SECONDS):
            return "harness_error", TrialError(phase="collect", type="IncompleteEvidence", message=f"run {run_id} (turn {index + 1}) has no run.terminal event after {EVIDENCE_WAIT_SECONDS}s; its token totals and delivery may be incomplete")
        if plan:
            progress.enter("collect")
            receipt = TurnReceipt(number=index + 1, run_id=run_id, uploads=plan[index].uploads, visible=visible, snapshots={}, missing=[])
            _capture_turn(source, progress.path.parent, plan[index], receipt)
            receipts.append(receipt.model_dump(mode="json"))
            write_json(progress.path.parent / TURN_FILE, receipts)
            progress.enter("run")
        if cancelled:
            return "timeout", TrialError(phase="run", type="WallBudgetExceeded", message=f"turn {index + 1} was still running after {wall_seconds}s; the run was cancelled")
        assert record is not None
        if record["status"] != "success" or record.get("stop_reason") is not None:
            break
    return "completed", None


class SeedNotStored(RuntimeError):
    """The Gateway did not store a seed file as it was sent."""


def seed_upload_problems(response: Any, sent: dict[str, bytes], uploads_dir: Path) -> list[str]:
    """Why the thread's uploads are not the seed files that were sent, or ``[]`` when they are.

    Every file must be in the answer under its own name, nothing may be in
    ``skipped_files``, and the stored file must have the SHA-256 of what was
    sent. A file the Gateway derives from an upload (a Markdown conversion)
    may lie beside it and is not checked.
    """
    if not isinstance(response, dict):
        return ["the upload answer is not a mapping"]
    problems = []
    skipped = response.get("skipped_files")
    if skipped:
        problems.append(f"the Gateway skipped {skipped!r}")
    files = response.get("files")
    named = {item.get("filename") for item in files if isinstance(item, dict)} if isinstance(files, list) else set()
    missing = sorted(set(sent) - named)
    if missing:
        problems.append(f"the answer does not list {missing!r} under their own names")
    if response.get("success") is not True:
        problems.append("the answer does not report success")
    for name, content in sent.items():
        stored = uploads_dir / name
        if stored.is_symlink() or not stored.is_file():
            problems.append(f"{name} is not stored in the thread's uploads")
        elif hashlib.sha256(stored.read_bytes()).hexdigest() != hashlib.sha256(content).hexdigest():
            problems.append(f"{name} is stored with other bytes than were sent")
    return problems


def upload_seeds(gateway: Gateway, thread_id: str, paths: list[Path]) -> None:
    """Upload the seed files and check what the Gateway stored. Raises ``SeedNotStored``."""
    if not paths:
        return
    # Read once: the bytes sent are the bytes compared.
    sent = {path.name: path.read_bytes() for path in paths}
    _upload_checked(gateway, thread_id, sent)


def _upload_checked(gateway: Gateway, thread_id: str, sent: dict[str, bytes]) -> None:
    from deerflow.uploads.manager import get_uploads_dir

    response = gateway.upload(thread_id, sent)
    problems = seed_upload_problems(response, sent, get_uploads_dir(thread_id, user_id=gateway.user_id))
    if problems:
        raise SeedNotStored("the seed files did not reach the thread as planned: " + "; ".join(problems))


def _deliver_turn(gateway: Gateway, thread_id: str, source: Path, materials: Path, plan: list[TurnPlan], index: int) -> dict[str, str]:
    """Publish only this turn's bytes and inspect actual visibility before starting it."""
    step = plan[index]
    if source.is_symlink() or materials.is_symlink():
        raise SeedNotStored(f"turn {index + 1}: linked material or user data directory")
    uploads = source / "uploads"
    existing = inventory(uploads)
    pending = {name.casefold() for later in plan[index:] for name in later.uploads}
    if pending.intersection(name.casefold() for name in existing):
        raise SeedNotStored(f"turn {index + 1}: material visible before upload")
    sent = {}
    for name, digest in step.uploads.items():
        path = materials / name
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise SeedNotStored(f"turn {index + 1}: missing or linked material {name}")
        sent[name] = path.read_bytes()
        if hashlib.sha256(sent[name]).hexdigest() != digest:
            raise SeedNotStored(f"turn {index + 1}: material changed: {name}")
    if sent:
        try:
            _upload_checked(gateway, thread_id, sent)
        except (SeedNotStored, GatewayHTTPError) as error:
            raise SeedNotStored(f"turn {index + 1} upload failed: {error}") from error
    visible = inventory(uploads)
    names = {name.casefold() for name in visible}
    if any(name.casefold() in names for later in plan[index + 1 :] for name in later.uploads):
        raise SeedNotStored(f"turn {index + 1}: exposed future material")
    return visible


def _capture_turn(source: Path, directory: Path, step: TurnPlan, receipt: TurnReceipt) -> None:
    """Only confirmed terminal events reach here. Missing drafts are observations."""
    if source.is_symlink():
        raise ValueError("linked user data directory")
    target = directory / SNAPSHOTS / str(receipt.number)
    if target.parent.is_symlink():
        raise ValueError("linked snapshot directory")
    target.mkdir(parents=True, exist_ok=False)
    for name in step.snapshots:
        path = source
        for part in name.split("/"):
            path = path / part
            if path.is_symlink():
                raise ValueError(f"turn {receipt.number}: snapshot follows a link: {name}")
        if not path.exists():
            receipt.missing.append(name)
            continue
        if not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError(f"turn {receipt.number}: snapshot needs an unlinked regular file: {name}")
        content = path.read_bytes()
        copy = target / name
        copy.parent.mkdir(parents=True, exist_ok=True)
        with copy.open("xb") as stream:
            stream.write(content)
        receipt.snapshots[name] = hashlib.sha256(content).hexdigest()
