"""Durable admission, cancellation and result ownership for managed workers."""

import json
from collections import defaultdict
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import case, func, or_, select, text
from sqlalchemy.orm import aliased, defer, load_only

from deerflow.persistence.clock import db_now
from deerflow.persistence.coordination.model import WAITING_FOR_CLARIFICATION, CoordinationInputRow, CoordinationTaskRow, TaskStatus
from deerflow.persistence.coordination.model import CoordinationArtifactRow as Artifact
from deerflow.persistence.coordination.model import CoordinationAssignmentRow as Assignment
from deerflow.persistence.coordination.model import CoordinationExecutionRow as Execution
from deerflow.persistence.coordination.model import CoordinationGrantRow as Grant
from deerflow.persistence.coordination.sql import CoordinationTaskRepository, TaskConflict, TaskNotFound, _ensure_parent_thread_not_deleting, _snapshot, _touch
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.thread_meta.base import PROJECT_FILTER_UNSET
from deerflow.utils.time import coerce_iso

THREAD_PREFIX = "coord-worker-"
RUN_KEY_PREFIX = "coord-execution:"
RUN_GRANT_METADATA = "_coordination_grant_id"
WORKER_CHECKPOINT_RUN = "_coordination_checkpoint_run"
WAKEUP_KEY_PREFIX = "coord-wakeup:"
WAKEUP_PARENT_RUN_METADATA = "_coordination_parent_run_id"
_RESUME_PENDING = "Worker interrupt resume is awaiting admission"
WAITING_EXECUTIONS = ("waiting_for_input", WAITING_FOR_CLARIFICATION)
TERMINAL_EXECUTIONS = frozenset({"success", "error", "stopped", "delivery_failed", "admission_failed", "superseded", "timeout", "interrupted"})
WORKER_SHUTDOWN = "coordination_gateway_shutdown"
INPUT_SOURCES = {"input": "task_api", "resume": "task_api", "chat": "worker_chat", "run-input": "run_input"}
MAX_PREREQUISITE_BYTES = 8192


class ArtifactHandoff(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    source_task_id: str = Field(min_length=1)
    source_execution_id: str = Field(min_length=1)
    artifact_id: str = Field(min_length=1)
    source_path: str = Field(min_length=1)
    size: int = Field(ge=0, le=MAX_PREREQUISITE_BYTES)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    last_read_execution_id: str | None = Field(default=None, min_length=1)


class ArtifactHandoffError(TaskConflict):
    """The requested snapshot is missing or no longer matches the plan."""


def _handoff_decision(execution: Execution | None) -> dict | None:
    if execution is None or "artifact_handoff" not in (execution.decision or {}):
        return None
    try:
        binding = ArtifactHandoff.model_validate(execution.decision["artifact_handoff"])
    except ValidationError:
        return None
    return {"artifact_handoff": binding.model_dump()}


def is_interrupt_resume(execution) -> bool:
    """Return True for interrupt-resume executions (as opposed to chat replies)."""
    if isinstance(execution, dict):
        resume_key = execution.get("resume_key")
        frozen_input = execution.get("frozen_input")
    else:
        resume_key = execution.resume_key
        frozen_input = execution.frozen_input
    return resume_key is not None and isinstance(frozen_input, dict) and "command" in frozen_input


def _can_abort_resume(task, latest):
    return task.status == TaskStatus.RUNNING and latest.epoch == task.execution_epoch and latest.status == "admitting" and latest.run_id is None and is_interrupt_resume(latest)


async def bind_admitted_worker(session, thread_id, owner_id, key, run_id, *, grant_id=None):
    """Called inside native SQL run admission, under the same tree lock as cancellation."""
    from deerflow.runtime.runs.manager import ConflictError

    worker = await session.scalar(select(Assignment).where(Assignment.thread_id == thread_id))
    if worker is None:
        return  # A pre-existing user-chosen thread ID may share the prefix.
    task_id = worker.task_id
    root_id = await session.scalar(select(CoordinationTaskRow.root_id).filter_by(id=task_id))
    await session.execute(select(CoordinationTaskRow.id).filter_by(id=root_id).with_for_update())
    task = await session.get(CoordinationTaskRow, task_id)
    execution = await session.get(Execution, key[len(RUN_KEY_PREFIX) :]) if key and key.startswith(RUN_KEY_PREFIX) else None
    if (
        worker.epoch != task.execution_epoch
        or task.owner_id != owner_id
        or task.status != TaskStatus.RUNNING
        or execution is None
        or execution.task_id != task_id
        or execution.epoch != task.execution_epoch
        or execution.status != "admitting"
    ):
        raise ConflictError("Managed worker admission no longer matches the task")
    try:
        await _ensure_parent_thread_not_deleting(session, task.parent_thread_id)
    except TaskConflict as exc:
        raise ConflictError(str(exc)) from exc
    grant = await session.get(Grant, await _grant_task_id(session, task))
    # Old tasks and older Gateways have no grant. Once a grant is installed,
    # only its current generation may admit the next Run under the tree lock.
    if grant is not None:
        if not await _grant_matches(session, owner_id, grant, grant_id):
            raise ConflictError("Task run authorization is no longer current")
    execution.run_id = run_id
    execution.status = "running"
    if not task.coordinator and execution.resume_key is None and "messages" in execution.frozen_input:
        # Only a positive marker proves non-delivery. Older executions lack it.
        execution.decision = {**(execution.decision or {}), "pending_start": True}


def _consume_pending_start(execution: Execution, *, replaced: bool = False) -> bool:
    """Retire only the start marker, preserving the pinned file and its read receipt."""
    if not isinstance(execution.decision, dict) or execution.decision.get("pending_start") is not True:
        return False
    decision = execution.decision.copy()
    del decision["pending_start"]
    if replaced:
        decision["replaced_before_start"] = True
    execution.decision = decision or None
    return True


async def consume_worker_start(session, run_id):
    """Consume the retry marker in the native pending-to-running transaction."""
    execution = await session.scalar(select(Execution).filter_by(run_id=run_id).options(load_only(Execution.decision)).with_for_update())
    if execution is not None:
        _consume_pending_start(execution)


def wakeup_run_key(task_id, event_key, attempt):
    key = f"{WAKEUP_KEY_PREFIX}{task_id}:{event_key}"
    return f"{key}:{attempt}" if attempt else key


def _wakeup_key_parts(key):
    if key is not None and key.startswith(WAKEUP_KEY_PREFIX) and key.count(":") in (3, 4):
        _, task_id, execution_id, kind, *_ = key.split(":")
        return task_id, execution_id, kind
    return None


async def latest_wakeup_parent_run(session, thread_id, owner):
    query = select(RunRow.run_id, RunRow.status).filter_by(thread_id=thread_id, user_id=owner, operation_kind="run")
    return (await session.execute(query.order_by(RunRow.created_at.desc(), RunRow.run_id.desc()).limit(1))).one_or_none()


async def _has_newer_non_wakeup_parent_run(session, thread_id, owner, previous: RunRow) -> bool:
    query = (
        select(RunRow.run_id)
        .filter_by(thread_id=thread_id, user_id=owner, operation_kind="run")
        .where(
            or_(RunRow.origin_kind.is_(None), RunRow.origin_kind != "coordination_wakeup"),
            or_(RunRow.created_at > previous.created_at, (RunRow.created_at == previous.created_at) & (RunRow.run_id > previous.run_id)),
        )
        .limit(1)
    )
    return await session.scalar(query) is not None


async def _worker_wakeup_conflict(session, task, execution_id, kind) -> str | None:
    """An unadmitted interrupt reply hides its pause until admission or rollback."""
    latest = await session.scalar(CoordinationWorkerRepository._latest(task.id))
    if latest is None or latest.epoch != task.execution_epoch:
        return "Worker execution changed"
    if _is_current_wakeup(task, latest, execution_id, kind):
        return None
    if kind == "waiting_for_input" and _can_abort_resume(task, latest) and latest.frozen_input.get("resumed_execution_id", execution_id) == execution_id:
        paused = await session.get(Execution, execution_id)
        if paused is not None and paused.task_id == task.id and paused.epoch == latest.epoch and paused.turn + 1 == latest.turn:
            return _RESUME_PENDING
    return "Background task update is no longer current"


async def _wakeup_conflict(session, task, thread_id, execution_id, kind) -> str | None:
    """Admission and startup must observe the same worker and parent under lock."""
    from deerflow.persistence.thread_meta.model import ThreadMetaRow

    if task is None or task.parent_thread_id != thread_id or not _wakeup_pending(task, f"{execution_id}:{kind}"):
        return "Background task update is no longer pending"
    if conflict := await _worker_wakeup_conflict(session, task, execution_id, kind):
        return conflict
    thread = await session.scalar(select(ThreadMetaRow).filter_by(thread_id=thread_id, user_id=task.owner_id).with_for_update())
    if thread is None or thread.incarnation != task.wakeup_state.get("thread_incarnation"):
        return "Parent conversation changed"
    return None


async def bind_admitted_wakeup(session, thread_id, owner, key, run_id):
    """Link the event to the new run in the same admission transaction."""
    from deerflow.runtime.runs.manager import ConflictError

    parts = _wakeup_key_parts(key)
    if parts is None:
        raise ConflictError("Missing background task update")
    task_id, execution_id, kind = parts
    task = await session.scalar(select(CoordinationTaskRow).filter_by(id=task_id, owner_id=owner).with_for_update())
    event_key = f"{execution_id}:{kind}"
    if conflict := await _wakeup_conflict(session, task, thread_id, execution_id, kind):
        raise ConflictError(conflict)
    entry = _wakeup_entry(task, event_key)
    attempt = _next_wakeup_attempt(entry)
    if key != wakeup_run_key(task_id, event_key, attempt):
        raise ConflictError("Background task update attempt changed")
    if (previous_id := entry.get("run_id")) is not None:
        previous = await session.get(RunRow, previous_id)
        if not _can_retry_unstarted_wakeup(previous, entry) or await _has_newer_non_wakeup_parent_run(session, thread_id, owner, previous):
            raise ConflictError("Background task update already has a run")
    _set_wakeup_entry(task, event_key, {"epoch": task.execution_epoch, "run_id": run_id, "attempt": attempt})


def _set_wakeup_entry(task, event_key, entry):
    state = task.wakeup_state
    task.wakeup_state = {**state, "events": {**state["events"], event_key: entry}, "pending": True}


async def consume_wakeup_for_start(session, thread_id, owner, key, run_id) -> bool:
    """Retire only this run's event, even when its worker has advanced."""
    parts = _wakeup_key_parts(key)
    if parts is None:
        return False
    task_id, execution_id, kind = parts
    task = await session.scalar(select(CoordinationTaskRow).filter_by(id=task_id, owner_id=owner).with_for_update())
    event_key = f"{execution_id}:{kind}"
    entry = _wakeup_entry(task, event_key) if task is not None else None
    if entry is None or entry.get("run_id") != run_id:
        return False
    conflict = await _wakeup_conflict(session, task, thread_id, execution_id, kind)
    if conflict == _RESUME_PENDING:
        # Interrupt this run without delivering. Keep its ID to fence retries against newer parent runs.
        _set_wakeup_entry(task, event_key, {**entry, "deferred_by_resume": True})
        return False
    _remove_wakeup(task, event_key)
    return conflict is None


def _wakeup_entry(task, event_key):
    entry = (task.wakeup_state or {}).get("events", {}).get(event_key)
    return {"epoch": entry} if isinstance(entry, int) else entry


def _next_wakeup_attempt(entry):
    return entry.get("attempt", -1) + 1


def _can_retry_unstarted_wakeup(run: RunRow | None, entry) -> bool:
    # A linked event survived the run's terminal transition because start_run
    # did not consume it. A durable user cancellation takes precedence.
    if run is None or run.cancel_action is not None:
        return False
    return run.status == "error" or (run.status == "interrupted" and (run.stop_reason == WORKER_SHUTDOWN or entry.get("deferred_by_resume") is True))


def _wakeup_pending(task, event_key):
    entry = _wakeup_entry(task, event_key)
    return entry is not None and entry.get("epoch") == task.execution_epoch and task.status not in (TaskStatus.CANCELLING, TaskStatus.CANCELLED)


def _is_current_pause(task, execution, execution_id):
    return execution.id == execution_id and _waiting(execution) and (not _inbox_clarification(execution) or execution.covered_seq == task.latest_input_seq)


def _is_current_wakeup(task, latest, execution_id, kind):
    if latest is None or latest.id != execution_id:
        return False
    if kind == "waiting_for_input":
        return _is_current_pause(task, latest, execution_id)
    if kind == "completed":
        return task.status == TaskStatus.SUCCEEDED
    return kind == "failed" and task.status == TaskStatus.FAILED


def _remove_wakeup(task, event_key):
    state = task.wakeup_state
    events = {key: entry for key, entry in state["events"].items() if key != event_key}
    task.wakeup_state = {**state, "events": events, "pending": bool(events)}


async def _grant_task_id(session, task):
    if task.parent_id is not None:
        root = await session.get(CoordinationTaskRow, task.root_id)
        if root is None or root.owner_id != task.owner_id:
            raise TaskNotFound(task.id)
        if root.coordinator:
            return root.id
    return task.id


async def _grant_matches(session, owner, grant, grant_id):
    if grant is None or grant.id != grant_id:
        return False
    if grant.expires_at <= await _database_now(session):
        return False
    return await grant_owner_matches(session, owner, grant.authority) and await channel_binding_matches(session, owner, grant.channel, lock=True)


async def _database_now(session):
    """Epoch seconds from the database, the clock every Gateway instance shares.

    Grants are written by whichever Gateway dispatches the task and read by any
    instance during recovery, so host clock drift must not decide expiry.
    """
    return (await session.execute(select(db_now(session.get_bind().dialect.name)))).scalar_one()


async def grant_owner_matches(session, owner, authority):
    if authority.get("source") == "auth_disabled":
        return True  # The host checks the live deployment setting before admission.
    if authority.get("source") != "session" or type(authority.get("token_version")) is not int:
        return False
    from deerflow.persistence.user.model import UserRow

    user = await session.scalar(select(UserRow).where(UserRow.id == owner).with_for_update())
    return user is not None and not user.disabled and not user.needs_setup and user.token_version == authority["token_version"]


async def channel_binding_matches(session, owner, channel, *, lock=False):
    if channel is None:
        return True
    from deerflow.persistence.channel_connections.model import ChannelConnectionRow

    query = select(ChannelConnectionRow).filter_by(id=channel["id"], owner_user_id=owner, status="connected")
    row = await session.scalar(query.with_for_update() if lock else query)
    return row is not None and coerce_iso(row.updated_at) == channel["updated_at"]


def _plan_ids(execution):
    return (execution.decision or {}).get("task_ids") if execution is not None else None


def _pause_kind(execution):
    if execution.status == WAITING_FOR_CLARIFICATION:
        return "clarification"
    return (execution.decision or {}).get("pause_kind")


def _waiting(execution):
    return execution is not None and execution.status in WAITING_EXECUTIONS


def _inbox_clarification(execution):
    # Only the old decision-based pause consumes an inbox entry as its reply.
    return execution.status == "waiting_for_input" and _pause_kind(execution) == "clarification"


def _derive_result_summary(task, execution, children_by_id, child_executions_by_id):
    if execution is None or execution.status != "success":
        return None
    if not task.coordinator:
        return execution.result_text
    plan = [children_by_id[child_id] for child_id in (_plan_ids(execution) or {}).values() if child_id in children_by_id]
    prerequisites = {dependency for child in plan for dependency in child.depends_on}
    results = []
    for child in plan:
        result = child_executions_by_id.get(child.id)
        if child.id not in prerequisites and result is not None and result.status == "success" and result.result_text:
            results.append(result.result_text)
    return "\n\n".join(results)[:4000] or None


def _execution_view(execution, task):
    if execution is None:
        return None
    return {
        "id": execution.id,
        "task_id": execution.task_id,
        "epoch": execution.epoch,
        "turn": execution.turn,
        "covered_seq": execution.covered_seq,
        "status": execution.status,
        "run_id": execution.run_id,
        "result_text": execution.result_text,
        "error": execution.result_text if execution.status not in ("admitting", "running", *WAITING_EXECUTIONS, "superseded", "success") else None,
        "pause_kind": _pause_kind(execution) if not task.coordinator else None,
    }


class CoordinationWorkerRepository(CoordinationTaskRepository):
    async def grant(self, owner, task_id):
        async with self._sessions() as session:
            task = await self._lookup(session, owner, task_id)
            row = await session.get(Grant, await _grant_task_id(session, task))
            if row is None or row.expires_at <= await _database_now(session) or not await channel_binding_matches(session, owner, row.channel):
                return None
            return row.to_dict()

    async def now(self):
        """Current database time in epoch seconds, for callers that mint deadlines."""
        async with self._sessions() as session:
            return await _database_now(session)

    async def list_grants(self, owner, task_ids):
        if not task_ids:
            return {}
        from deerflow.persistence.channel_connections.model import ChannelConnectionRow

        async with self._sessions() as session:
            root = aliased(CoordinationTaskRow)
            grant_task_id = case((root.coordinator.is_(True), root.id), else_=CoordinationTaskRow.id)
            query = (
                select(CoordinationTaskRow.id, Grant)
                .join(root, (root.id == CoordinationTaskRow.root_id) & (root.owner_id == owner))
                .join(Grant, Grant.task_id == grant_task_id)
                .where(CoordinationTaskRow.id.in_(task_ids), CoordinationTaskRow.owner_id == owner, Grant.expires_at > db_now(session.get_bind().dialect.name))
            )
            rows = (await session.execute(query)).all()
            channel_ids = {grant.channel["id"] for _, grant in rows if grant.channel is not None}
            bindings = {}
            if channel_ids:
                channels = select(ChannelConnectionRow.id, ChannelConnectionRow.updated_at).where(ChannelConnectionRow.id.in_(channel_ids), ChannelConnectionRow.owner_user_id == owner, ChannelConnectionRow.status == "connected")
                bindings = {channel_id: coerce_iso(updated_at) for channel_id, updated_at in await session.execute(channels)}
            return {task_id: grant.authority for task_id, grant in rows if grant.channel is None or bindings.get(grant.channel["id"]) == grant.channel["updated_at"]}

    async def set_grant(self, owner, task_id, grant):
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            if await _grant_task_id(session, task) != task_id:
                raise TaskConflict("Change authorization on the Coordinator root task")
            if task.status not in (TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.CANCELLING):
                raise TaskConflict("Task is closed")
            current = await session.get(Grant, task_id)
            if grant is None:
                if current is not None:
                    current.expires_at = 0
            elif current is None:
                session.add(Grant(task_id=task_id, **grant))
            else:
                current.id = grant["id"]
                current.authority = grant["authority"]
                current.channel = grant["channel"]
                current.expires_at = grant["expires_at"]

    async def recovery_page(self, after, *, limit=100):
        async with self._sessions() as session:
            root = aliased(CoordinationTaskRow)
            grant_task_id = case((root.coordinator.is_(True), root.id), else_=CoordinationTaskRow.id)
            query = (
                select(CoordinationTaskRow.id, CoordinationTaskRow.owner_id, CoordinationTaskRow.status, CoordinationTaskRow.execution_epoch)
                .join(root, (root.id == CoordinationTaskRow.root_id) & (root.owner_id == CoordinationTaskRow.owner_id))
                .join(Grant, Grant.task_id == grant_task_id)
                .where(
                    CoordinationTaskRow.id > after,
                    or_(
                        CoordinationTaskRow.status.in_((TaskStatus.RUNNING, TaskStatus.CANCELLING)),
                        root.coordinator.is_(True) & (root.status == TaskStatus.RUNNING) & (CoordinationTaskRow.parent_id == root.id) & (CoordinationTaskRow.status == TaskStatus.QUEUED),
                    ),
                    Grant.expires_at > db_now(session.get_bind().dialect.name),
                )
                .order_by(CoordinationTaskRow.id)
                .limit(limit)
            )
            return (await session.execute(query)).all()

    @staticmethod
    def _record_wakeup(task, execution, kind):
        if task.parent_thread_id and task.wakeup_state:
            state = task.wakeup_state
            key = f"{execution.id}:{kind}"
            events = dict(state.get("events", {}))
            events.setdefault(key, execution.epoch)
            task.wakeup_state = {**state, "events": events, "pending": True}

    async def wakeup_page(self, after, *, limit=100):
        async with self._sessions() as session:
            query = (
                select(CoordinationTaskRow.id, CoordinationTaskRow.owner_id, CoordinationTaskRow.wakeup_state)
                .where(CoordinationTaskRow.id > after, CoordinationTaskRow.wakeup_state["pending"].as_boolean().is_(True))
                .order_by(CoordinationTaskRow.id)
                .limit(limit)
            )
            return (await session.execute(query)).all()

    async def wakeup_event(self, owner, task_id, event_key):
        execution_id, kind = event_key.split(":")
        async with self._sessions() as session:
            task = await self._lookup(session, owner, task_id)
            if not _wakeup_pending(task, event_key):
                return None
            execution = await session.scalar(self._latest(task_id))
            if execution is None or execution.epoch != task.execution_epoch or not _is_current_wakeup(task, execution, execution_id, kind):
                return None
            assignment = await session.get(Assignment, (task_id, execution.epoch))
            if assignment is None:
                return None
            artifacts = self._artifact_query().where(Execution.id == execution_id).order_by(Artifact.path, Artifact.id).limit(8)
            return {
                "task_id": task_id,
                "worker_thread_id": assignment.thread_id,
                "title": task.title,
                "event": kind,
                **({"execution_id": execution_id} if kind == "waiting_for_input" else {}),
                "result_summary": (execution.result_text or "")[:2400] if kind == "completed" else "",
                **({"error": (execution.result_text or "")[:1200]} if kind == "failed" else {}),
                "artifacts": [self._artifact_ref(row) for row in await session.execute(artifacts)],
            }

    async def reconcile_wakeup(self, owner, task_id, event_key):
        """Return the next admission attempt, or defer or retire the event."""
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            entry = _wakeup_entry(task, event_key)
            if entry is None:
                return None
            if _wakeup_pending(task, event_key):
                run_id = entry.get("run_id")
                run = await session.get(RunRow, run_id) if run_id is not None else None
                if run is not None and run.status in ("pending", "running"):
                    return None
                if run_id is None or _can_retry_unstarted_wakeup(run, entry):
                    parent = await latest_wakeup_parent_run(session, task.parent_thread_id, owner)
                    if parent is not None and parent.status in ("pending", "running"):
                        return None
                    if run_id is None or not await _has_newer_non_wakeup_parent_run(session, task.parent_thread_id, owner, run):
                        conflict = await _worker_wakeup_conflict(session, task, *event_key.split(":"))
                        if conflict == _RESUME_PENDING:
                            return None
                        if conflict is None:
                            return _next_wakeup_attempt(entry)
            _remove_wakeup(task, event_key)
            return None

    async def suppress_wakeup(self, owner, task_id, event_key, attempt):
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            entry = _wakeup_entry(task, event_key)
            if entry is not None and _next_wakeup_attempt(entry) == attempt:
                if await _worker_wakeup_conflict(session, task, *event_key.split(":")) == _RESUME_PENDING:
                    return
                _remove_wakeup(task, event_key)

    async def task_for_thread(self, thread_id):
        async with self._sessions() as session:
            return await session.scalar(select(Assignment.task_id).filter_by(thread_id=thread_id))

    @staticmethod
    def _latest(task_id):
        return select(Execution).filter_by(task_id=task_id).order_by(Execution.turn.desc()).limit(1)

    @staticmethod
    def _latest_assignment(task_id):
        return select(Assignment).filter_by(task_id=task_id).order_by(Assignment.epoch.desc()).limit(1)

    @staticmethod
    async def _latest_rows(session, model, task_ids, order, *, options=()):
        if not task_ids:
            return {}
        ranked = select(model.task_id, order, func.row_number().over(partition_by=model.task_id, order_by=order.desc()).label("position")).where(model.task_id.in_(task_ids)).subquery()
        query = select(model).join(ranked, (model.task_id == ranked.c.task_id) & (order == ranked.c[order.key])).where(ranked.c.position == 1).options(*options)
        return {row.task_id: row for row in await session.scalars(query)}

    @staticmethod
    def _artifact_query():
        return select(Execution.task_id, Artifact.id, Artifact.path, Artifact.sha256, Artifact.size, Execution.run_id, Execution.turn).join(Execution, Execution.id == Artifact.execution_id)

    @staticmethod
    def _artifact_ref(row):
        return {
            "id": row.id,
            "source_path": row.path,
            "sha256": row.sha256,
            "size": row.size,
            "run_id": row.run_id,
            "turn": row.turn,
            "url": f"/api/coordination/tasks/{row.task_id}/artifacts/{row.id}",
        }

    @classmethod
    async def _artifact_refs(cls, session, task_id, *, limit=None, offset=0):
        query = cls._artifact_query().where(Execution.task_id == task_id).order_by(Execution.turn, Artifact.path, Artifact.id)
        return [cls._artifact_ref(row) for row in await session.execute(query.limit(limit).offset(offset))]

    async def _hydrate(self, session, owner, tasks, *, detail=False):
        if not tasks:
            return []
        roots = {task.id for task in tasks if task.coordinator}
        children_by_parent = defaultdict(dict)
        if roots:
            query = select(CoordinationTaskRow).where(CoordinationTaskRow.owner_id == owner, CoordinationTaskRow.parent_id.in_(roots)).order_by(CoordinationTaskRow.created_at, CoordinationTaskRow.id)
            for child in await session.scalars(query):
                children_by_parent[child.parent_id][child.id] = child
        task_ids = {task.id for task in tasks}
        all_ids = task_ids | {child_id for children in children_by_parent.values() for child_id in children}
        assignments = await self._latest_rows(session, Assignment, all_ids if detail else task_ids, Assignment.epoch)
        executions = await self._latest_rows(
            session,
            Execution,
            all_ids,
            Execution.turn,
            options=(load_only(Execution.id, Execution.task_id, Execution.epoch, Execution.turn, Execution.covered_seq, Execution.status, Execution.run_id, Execution.decision, Execution.result_text, raiseload=True),),
        )
        count_query = select(Execution.task_id, func.count(Artifact.id)).join(Artifact, Artifact.execution_id == Execution.id).where(Execution.task_id.in_(all_ids)).group_by(Execution.task_id)
        artifact_counts = dict((await session.execute(count_query)).all())
        refs = defaultdict(list)
        if detail and executions:
            query = self._artifact_query().where(Execution.id.in_([execution.id for execution in executions.values()])).order_by(Execution.turn, Artifact.path, Artifact.id)
            for row in await session.execute(query):
                refs[row.task_id].append(self._artifact_ref(row))

        def worker_view(task):
            assignment = assignments.get(task.id)
            latest = executions.get(task.id)
            execution = _execution_view(latest, task)
            if execution is not None:
                if detail:
                    execution["artifacts"] = refs[task.id]
                    if handoff := _handoff_decision(latest):
                        execution.update(handoff)
                elif execution["result_text"] is not None:
                    execution["result_text"] = execution["result_text"][:600]
            return {"assignment": assignment.to_dict() if assignment else None, "execution": execution}

        items = []
        for task in tasks:
            execution = executions.get(task.id)
            children = children_by_parent.get(task.id, {})
            plan_ids = _plan_ids(execution) if task.coordinator else None
            plan_keys = {child_id: key for key, child_id in (plan_ids or {}).items()}
            current = list(children.values()) if plan_ids is None else [children[child_id] for child_id in plan_ids.values() if child_id in children]
            waiting_count = sum(_waiting(executions.get(child.id)) for child in current)
            summary = _derive_result_summary(task, execution, children, executions)
            item = {
                "task": _snapshot(task),
                **worker_view(task),
                "waiting_for_input": _waiting(execution) or waiting_count > 0,
                "artifact_count": artifact_counts.get(task.id, 0) + sum(artifact_counts.get(child.id, 0) for child in current),
                "result_summary": summary[:600] if summary is not None and not detail else summary,
            }
            if task.coordinator:
                counts = {status.value: 0 for status in TaskStatus}
                for child in current:
                    if not _waiting(executions.get(child.id)):
                        counts[child.status] += 1
                item["child_counts"] = {"total": len(current), **counts, "waiting_for_input": waiting_count}
                if detail:
                    ordered = list(children.values()) if plan_ids is None else [*current, *(child for child in children.values() if child.id not in plan_keys)]
                    item["children"] = [
                        {
                            **_snapshot(child),
                            **worker_view(child),
                            "artifacts_ref": f"/api/coordination/tasks/{child.id}/artifacts",
                            "artifact_count": artifact_counts.get(child.id, 0),
                            "plan_key": plan_keys.get(child.id),
                            "in_current_plan": child.id in plan_keys,
                        }
                        for child in ordered
                    ]
            items.append(item)
        return items

    @asynccontextmanager
    async def _view_snapshot(self):
        """Read task revisions and their related rows from the same committed state."""
        async with self._sessions() as session:
            dialect = session.get_bind().dialect.name
            if dialect == "sqlite":
                # SQLite's legacy transaction mode does not start a transaction on SELECT.
                await session.execute(text("BEGIN"))
            elif dialect == "postgresql":
                # READ COMMITTED would take a fresh snapshot for each hydration query.
                await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            yield session

    async def list_tasks(self, owner: str, *, project_id=PROJECT_FILTER_UNSET, status: TaskStatus | None = None, parent_thread_id: str | None = None, root_only: bool = True, limit: int = 50, offset: int = 0):
        conditions = [CoordinationTaskRow.owner_id == owner]
        if project_id is not PROJECT_FILTER_UNSET:
            conditions.append(CoordinationTaskRow.project_id == project_id)
        if status is not None:
            conditions.append(CoordinationTaskRow.status == status)
        if parent_thread_id is not None:
            conditions.append(CoordinationTaskRow.parent_thread_id == parent_thread_id)
        if root_only:
            conditions.append(CoordinationTaskRow.parent_id.is_(None))
        async with self._view_snapshot() as session:
            total = await session.scalar(select(func.count()).select_from(CoordinationTaskRow).where(*conditions))
            query = select(CoordinationTaskRow).where(*conditions).order_by(CoordinationTaskRow.updated_at.desc(), CoordinationTaskRow.id.desc()).limit(limit).offset(offset)
            tasks = (await session.scalars(query)).all()
            return await self._hydrate(session, owner, tasks), total

    async def view(self, owner, task_id):
        async with self._view_snapshot() as session:
            task = await self._lookup(session, owner, task_id)
            return (await self._hydrate(session, owner, [task], detail=True))[0]

    async def admission(self, owner, task_id, execution_id):
        async with self._sessions() as session:
            task = await self._lookup(session, owner, task_id)
            execution = await session.get(Execution, execution_id)
            if execution is None or execution.task_id != task_id or execution.epoch != task.execution_epoch or task.status != TaskStatus.RUNNING:
                raise TaskConflict("Task no longer accepts this execution")
            worker = await session.get(Assignment, (task_id, execution.epoch))
            root = task if task.root_id == task.id else await self._lookup(session, owner, task.root_id)
            assignment = worker.to_dict()
            if "artifact_handoff" in (execution.decision or {}) or (task.parent_id and (root.run_settings or {}).get("allow_artifact_handoff") is True):
                if binding := await self._prerequisite_artifact(session, task, execution):
                    assignment["artifact_handoff"] = binding
            # Pause identifiers bind replays in storage and are not graph input.
            frozen = {k: v for k, v in execution.frozen_input.items() if k not in ("resumed_execution_id", "resumed_interrupt_id")}
            return assignment, frozen, task.project_id, task.run_settings, root.channel_origin

    async def submit_task_decision(self, owner, task_id, execution_id, run_id, grant_id, tasks):
        if not 1 <= len(tasks) <= 8:
            raise TaskConflict("A Coordinator decision must contain one to eight tasks")
        async with self._write() as session:
            root = await self._lock_tree(session, owner, task_id)
            execution = await session.scalar(self._latest(task_id))
            if not root.coordinator or root.status != TaskStatus.RUNNING or execution is None or execution.id != execution_id or execution.run_id != run_id or execution.epoch != root.execution_epoch or execution.status != "running":
                raise TaskConflict("Coordinator execution is no longer current")
            grant = await session.scalar(select(Grant).filter_by(task_id=task_id).with_for_update())
            if not await _grant_matches(session, owner, grant, grant_id):
                raise PermissionError("Coordinator authorization is no longer current")
            if execution.decision is not None:
                if execution.decision["tasks"] != tasks:
                    raise TaskConflict("This Coordinator decision already has different tasks")
                return execution.decision["task_ids"]
            if root.revision != execution.frozen_input["expected_revision"] or root.latest_input_seq != execution.covered_seq:
                raise TaskConflict("Coordinator decision is based on stale task inputs")

            task_ids = {}
            children = []
            assignments = []
            now = datetime.now(UTC)
            for item in tasks:
                key = item["key"]
                if key in task_ids or any(dep not in task_ids for dep in item["depends_on"]):
                    raise TaskConflict("Task keys must be unique and dependencies must name earlier tasks")
                if (source := item.get("artifact_from")) is not None:
                    if (root.run_settings or {}).get("allow_artifact_handoff") is not True or source not in item["depends_on"]:
                        raise TaskConflict("Artifact handoff requires opt-in and a direct dependency")
                child_id = uuid4().hex
                durable_key = sha256(f"{execution_id}:{key}".encode()).hexdigest()
                children.append(
                    CoordinationTaskRow(
                        id=child_id,
                        request_id=f"decision:{durable_key}",
                        owner_id=owner,
                        project_id=root.project_id,
                        root_id=task_id,
                        parent_id=task_id,
                        depends_on=[task_ids[dep] for dep in item["depends_on"]],
                        objective=item["objective"],
                        run_settings=root.run_settings,
                        status=TaskStatus.QUEUED,
                        revision=0,
                        execution_epoch=0,
                        latest_input_seq=0,
                        created_at=now,
                        updated_at=now,
                    )
                )
                assignments.append(Assignment(task_id=child_id, epoch=0, assistant_id=item["assistant_id"], thread_id=THREAD_PREFIX + uuid4().hex))
                task_ids[key] = child_id
            session.add_all(children)
            await session.flush()
            session.add_all(assignments)
            execution.decision = {"tasks": tasks, "task_ids": task_ids}
            _touch(root)
            return task_ids

    async def _artifact_source(self, session, task) -> Execution | None:
        root = await self._lookup(session, task.owner_id, task.root_id)
        plan = await session.scalar(self._latest(root.id).options(load_only(Execution.decision, Execution.status, Execution.epoch, Execution.covered_seq)))
        ids = _plan_ids(plan) or {}
        if (
            not root.coordinator
            or (root.run_settings or {}).get("allow_artifact_handoff") is not True
            or root.status != TaskStatus.RUNNING
            or root.project_id != task.project_id
            or task.parent_id != root.id
            or task.id not in ids.values()
            or plan is None
            or plan.status != "running"
            or plan.epoch != root.execution_epoch
        ):
            raise ArtifactHandoffError("Artifact handoff requires a current Coordinator plan")
        item = next((item for item in plan.decision["tasks"] if ids.get(item["key"]) == task.id), None)
        if item is None:
            raise ArtifactHandoffError("Worker is missing from the current plan")
        source_key = item.get("artifact_from")
        if source_key is None:
            return None
        if plan.covered_seq != root.latest_input_seq:
            raise ArtifactHandoffError("Artifact handoff requires a current Coordinator plan")
        source_id = ids.get(source_key)
        if source_key not in item["depends_on"] or source_id not in task.depends_on:
            raise ArtifactHandoffError("Artifact source must be a direct dependency")
        source_epoch = await session.scalar(select(CoordinationTaskRow.execution_epoch).filter_by(id=source_id, owner_id=task.owner_id, parent_id=root.id, root_id=root.id, project_id=task.project_id, status=TaskStatus.SUCCEEDED))
        result = await session.scalar(self._latest(source_id).options(load_only(Execution.id, Execution.task_id, Execution.status, Execution.epoch)))
        if source_epoch is None or result is None or result.status != "success" or result.epoch != source_epoch:
            raise ArtifactHandoffError("Prerequisite delivery is unavailable")
        return result

    async def _prerequisite_artifact(self, session, task, execution) -> ArtifactHandoff | None:
        result = await self._artifact_source(session, task)
        if result is None:
            if execution is not None and "artifact_handoff" in (execution.decision or {}):
                raise ArtifactHandoffError("Unexpected prerequisite artifact")
            return None
        files = (await session.execute(select(Artifact.id, Artifact.path, Artifact.size, Artifact.sha256).filter_by(execution_id=result.id).limit(2))).all()
        if not files:
            raise ArtifactHandoffError("Prerequisite presented no files")
        if len(files) != 1:
            raise ArtifactHandoffError("Prerequisite presented multiple files. Present exactly one file.")
        file = files[0]
        if file.size > MAX_PREREQUISITE_BYTES:
            raise ArtifactHandoffError(f"Prerequisite file exceeds {MAX_PREREQUISITE_BYTES} bytes")
        try:
            delivered = ArtifactHandoff(source_task_id=result.task_id, source_execution_id=result.id, artifact_id=file.id, source_path=file.path, sha256=file.sha256, size=file.size)
            if execution is None:
                return delivered
            pinned = ArtifactHandoff.model_validate((execution.decision or {}).get("artifact_handoff"))
        except ValidationError as exc:
            raise ArtifactHandoffError("Missing or invalid prerequisite artifact binding") from exc
        if pinned.model_copy(update={"last_read_execution_id": None}) != delivered:
            raise ArtifactHandoffError("Prerequisite artifact does not match its delivery")
        return pinned

    async def read_prerequisite_artifact[T: (bytes, str)](self, owner: str, task_id: str, execution_id: str, run_id: str, grant_id: str, *, render: Callable[[bytes], T] = bytes) -> T:
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            execution = await session.scalar(self._latest(task_id).options(defer(Execution.frozen_input)))
            if task.status != TaskStatus.RUNNING or execution is None or execution.id != execution_id or execution.run_id != run_id or execution.epoch != task.execution_epoch or execution.status != "running":
                raise PermissionError("Worker execution is no longer current")
            grant = await session.get(Grant, task.root_id)
            if not await _grant_matches(session, owner, grant, grant_id):
                raise PermissionError("Worker authorization is no longer current")
            worker = await session.get(Assignment, (task_id, execution.epoch))
            run = await session.scalar(select(RunRow.metadata_json).filter_by(run_id=run_id, idempotency_key=RUN_KEY_PREFIX + execution_id, user_id=owner, thread_id=worker.thread_id, status="running", cancel_requested_at=None))
            if not run or run.get(RUN_GRANT_METADATA) != grant_id:
                raise PermissionError("Worker run is no longer authorized")
            ref = await self._prerequisite_artifact(session, task, execution)
            if ref is None:
                raise PermissionError("No prerequisite artifact is bound to this worker")
            query = select(Artifact.content).filter_by(id=ref.artifact_id, execution_id=ref.source_execution_id, size=ref.size, sha256=ref.sha256).where(func.length(Artifact.content) == ref.size)
            content = await session.scalar(query)
            if content is None or sha256(content).hexdigest() != ref.sha256:
                raise ArtifactHandoffError("Prerequisite artifact does not match its delivery")
            result = render(content)
            receipt = ref.model_copy(update={"last_read_execution_id": execution_id})
            execution.decision = {**execution.decision, "artifact_handoff": receipt.model_dump()}
            return result

    async def list_artifacts(self, owner, task_id, *, limit, offset):
        async with self._sessions() as session:
            await self._lookup(session, owner, task_id)
            return await self._artifact_refs(session, task_id, limit=limit, offset=offset)

    async def read_artifact(self, owner, task_id, artifact_id):
        async with self._sessions() as session:
            query = select(Artifact).join(Execution, Execution.id == Artifact.execution_id).join(CoordinationTaskRow, CoordinationTaskRow.id == Execution.task_id)
            artifact = await session.scalar(query.where(Artifact.id == artifact_id, Execution.task_id == task_id, CoordinationTaskRow.owner_id == owner))
            if artifact is None:
                raise TaskNotFound(artifact_id)
            return artifact.path, artifact.content

    async def create_and_prepare(self, owner, assistant_id, *, initial_grant, **fields):
        """Commit the task and its recoverable first turn together."""
        async with self._write() as session:
            task = await self._create_locked(session, owner, **fields)
            task = await self._lock_tree(session, owner, task.id)
            turn = await self._prepare_locked(session, task, assistant_id, initial_grant=initial_grant, initial_only=True)
            return _snapshot(task), turn

    async def prepare(self, owner, task_id, assistant_id=None, *, initial_grant=None):
        """Freeze a turn for dispatch or observation. Only dispatch supplies an assistant ID."""
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            return await self._prepare_locked(session, task, assistant_id, initial_grant=initial_grant)

    async def _prepare_locked(self, session, task, assistant_id, *, initial_grant, initial_only=False):
        task_id = task.id
        worker = await session.get(Assignment, (task_id, task.execution_epoch))
        if assistant_id is not None:
            assigned = worker
            if assigned is None and task.execution_epoch:
                assigned = await session.scalar(self._latest_assignment(task_id))
            if assigned is not None and assigned.assistant_id != assistant_id:
                raise TaskConflict("Task already has a different worker")
        if task.status == TaskStatus.QUEUED:
            if worker is not None and task.parent_id is not None and assistant_id is None:
                prereqs = await session.scalars(select(CoordinationTaskRow.status).where(CoordinationTaskRow.id.in_(task.depends_on)))
                states = list(prereqs)
                if any(state in (TaskStatus.FAILED, TaskStatus.CANCELLED) for state in states):
                    await self._finish_locked(session, task, TaskStatus.FAILED, f"/api/coordination/tasks/{task.id}")
                    return None
                if any(state != TaskStatus.SUCCEEDED for state in states):
                    return None
            await self._start_locked(session, task)
        if task.status != TaskStatus.RUNNING:
            return None
        if worker is None:
            if assistant_id is None:
                raise TaskConflict("Task has no assigned worker")
            worker = Assignment(task_id=task_id, epoch=task.execution_epoch, assistant_id=assistant_id, thread_id=THREAD_PREFIX + uuid4().hex)
            session.add(worker)
            if initial_grant is not None and await session.get(Grant, task_id) is None:
                session.add(Grant(task_id=task_id, **initial_grant))
            await session.flush()
        elif assistant_id is not None:
            # A create retry returns the saved task even if a later turn is awaiting admission.
            admitted = select(Execution.run_id).where(Execution.task_id == task_id, Execution.run_id.is_not(None)).limit(1)
            if await session.scalar(admitted) is not None:
                return None
        execution = await session.scalar(self._latest(task_id))
        if initial_only and execution is not None and (execution.turn != 1 or execution.status != "admitting"):
            return None
        if execution is None or (execution.covered_seq < task.latest_input_seq and (execution.status in TERMINAL_EXECUTIONS or _inbox_clarification(execution))):
            previous = execution.covered_seq if execution else 0
            if execution is None:
                messages = [{"role": "user", "content": task.objective}]
            elif execution.run_id is None and execution.status in ("superseded", "admission_failed"):
                # The watermark covers frozen inputs even when no Run received them.
                messages = list(execution.frozen_input.get("messages", []))
            else:
                messages = []
            if execution is None and task.depends_on:
                query = select(CoordinationTaskRow).where(CoordinationTaskRow.id.in_(task.depends_on))
                objectives = {dependency.id: dependency.objective for dependency in await session.scalars(query)}
                results = await self._latest_rows(session, Execution, task.depends_on, Execution.turn, options=(load_only(Execution.task_id, Execution.turn, Execution.status, Execution.result_text),))
                for dependency in task.depends_on:
                    result = results.get(dependency)
                    if result is not None and result.status == "success" and result.result_text:
                        messages.append({"role": "user", "content": f"Result from prerequisite task {dependency} ({objectives[dependency][:160]}):\n{result.result_text[:4000]}"})
            previous = await self._append_queued_inputs(session, task_id, previous, messages)
            frozen_input = {"messages": messages}
            if task.coordinator:
                frozen_input["expected_revision"] = task.revision
            elif task.parent_id is not None and await _grant_task_id(session, task) != task_id:
                frozen_input["collect_result"] = True
            execution = Execution(
                id=uuid4().hex,
                task_id=task_id,
                turn=execution.turn + 1 if execution else 1,
                decision=_handoff_decision(execution),
                epoch=task.execution_epoch,
                covered_seq=previous,
                frozen_input=frozen_input,
                status="admitting",
            )
            if execution.turn == 1 and task.parent_id and (task.run_settings or {}).get("allow_artifact_handoff") is True:
                try:
                    ref = await self._prerequisite_artifact(session, task, None)
                except ArtifactHandoffError as exc:
                    execution.status = "admission_failed"
                    execution.result_text = str(exc)
                    session.add(execution)
                    await self._finish_locked(session, task, TaskStatus.FAILED, f"/api/coordination/tasks/{task.id}")
                    return None
                if ref:
                    execution.decision = {"artifact_handoff": ref.model_dump()}
            session.add(execution)
        return worker.to_dict(), execution.to_dict(), task.project_id

    @staticmethod
    async def _append_queued_inputs(session, task_id, covered_seq, messages):
        inputs = await session.scalars(select(CoordinationInputRow).filter_by(task_id=task_id).where(CoordinationInputRow.sequence > covered_seq).order_by(CoordinationInputRow.sequence).limit(8))
        for item in inputs:
            messages.append({"role": "user", "content": item.content})
            covered_seq = item.sequence
        return covered_seq

    async def _matching_clarification(self, session, task_id, request_id, content, execution_id, interrupt_id):
        receipt = await self._matching_input(session, task_id, request_id, content)
        if receipt is None:
            return None
        paused = await session.scalar(select(Execution).where(Execution.task_id == task_id, Execution.covered_seq < receipt["sequence"]).order_by(Execution.turn.desc()).limit(1))
        if paused is None or paused.id != execution_id or (interrupt_id is not None and (paused.decision or {}).get("resumed_interrupt_id") != interrupt_id):
            raise TaskConflict("Request ID was already used for a different pause")
        return receipt

    async def replay_clarification(self, owner, task_id, *, request_id, content, execution_id, interrupt_id=None):
        async with self._sessions() as session:
            await self._lookup(session, owner, task_id)
            return await self._matching_clarification(session, task_id, request_id, content, execution_id, interrupt_id)

    async def append_clarification(self, owner, task_id, *, request_id, content, execution_id, interrupt_id=None):
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            if (receipt := await self._matching_clarification(session, task_id, request_id, content, execution_id, interrupt_id)) is not None:
                return receipt
            if await session.scalar(select(Execution.id).filter_by(task_id=task_id, resume_key=request_id)) is not None:
                raise TaskConflict("Request ID was already used for a different pause")
            execution = await session.scalar(self._latest(task_id))
            if execution is None or not _inbox_clarification(execution):
                raise TaskConflict("Worker has no pending clarification")
            if execution.id != execution_id:
                raise TaskConflict("Worker pause changed")
            if execution.covered_seq < task.latest_input_seq:
                raise TaskConflict("This legacy clarification already has queued input. Refresh the worker before replying.")
            if interrupt_id is not None:
                execution.decision = {**execution.decision, "resumed_interrupt_id": interrupt_id}
            return await self._append_input_locked(session, task, request_id, content)

    @staticmethod
    def _response_payload(value, *, clarification):
        if clarification:
            return {"messages": [{"role": "user", "content": value}]}
        return {"command": {"resume": value}}

    @staticmethod
    def _check_response(execution, payload, expected_execution_id, expected_interrupt_id):
        frozen = execution.frozen_input
        if any(json.dumps(frozen.get(k), sort_keys=True) != json.dumps(v, sort_keys=True) for k, v in payload.items()):
            raise TaskConflict("Request ID was already used with a different response")
        if expected_execution_id is not None and (frozen.get("resumed_execution_id") != expected_execution_id or frozen.get("resumed_interrupt_id") != expected_interrupt_id):
            raise TaskConflict("Request ID was already used for a different pause")

    async def replay_resume(self, owner, task_id, *, key, value, expected_execution_id=None, expected_interrupt_id=None):
        async with self._sessions() as session:
            task = await self._lookup(session, owner, task_id)
            execution = await session.scalar(select(Execution).filter_by(task_id=task_id, resume_key=key))
            if execution is None:
                return None
            clarification = expected_execution_id is not None and "messages" in execution.frozen_input
            payload = self._response_payload(value.strip() if clarification and isinstance(value, str) else value, clarification=clarification)
            self._check_response(execution, payload, expected_execution_id, expected_interrupt_id)
            worker = await session.get(Assignment, (task_id, execution.epoch))
            return worker.to_dict(), execution.to_dict(), task.project_id

    async def _response_turn(self, session, task, previous, *, key, payload, required_status, expected_execution_id=None, expected_interrupt_id=None):
        execution = await session.scalar(select(Execution).filter_by(task_id=task.id, resume_key=key))
        if execution is not None:
            self._check_response(execution, payload, expected_execution_id, expected_interrupt_id)
        else:
            if previous is None or previous.status != required_status or _inbox_clarification(previous):
                return None
            if task.status != TaskStatus.RUNNING:
                raise TaskConflict("Task is closed")
            if expected_execution_id is not None and previous.id != expected_execution_id:
                raise TaskConflict("Worker pause changed")
            await _ensure_parent_thread_not_deleting(session, task.parent_thread_id)
            frozen_input = {**payload, "resumed_execution_id": previous.id}
            if expected_interrupt_id is not None:
                frozen_input["resumed_interrupt_id"] = expected_interrupt_id
            if previous.frozen_input.get("collect_result"):
                frozen_input["collect_result"] = True
            execution = Execution(
                id=uuid4().hex,
                task_id=task.id,
                turn=previous.turn + 1,
                epoch=task.execution_epoch,
                covered_seq=previous.covered_seq,
                frozen_input=frozen_input,
                status="admitting",
                resume_key=key,
                decision=_handoff_decision(previous),
            )
            session.add(execution)
        worker = await session.get(Assignment, (task.id, execution.epoch))
        return worker.to_dict(), execution.to_dict(), task.project_id

    async def resume(self, owner, task_id, *, key, value, expected_execution_id=None, expected_interrupt_id=None, clarification=False):
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            if key.startswith("resume:"):
                await self._matching_input(session, task_id, key, None)
            previous = await session.scalar(self._latest(task_id))
            turn = await self._response_turn(
                session,
                task,
                previous,
                key=key,
                payload=self._response_payload(value, clarification=clarification),
                required_status=WAITING_FOR_CLARIFICATION if clarification else "waiting_for_input",
                expected_execution_id=expected_execution_id,
                expected_interrupt_id=expected_interrupt_id,
            )
            if turn is None:
                if task.status != TaskStatus.RUNNING:
                    raise TaskConflict("Task is closed")
                raise TaskConflict("Worker has no pending clarification" if clarification else "Worker has no pending interrupt")
            return turn

    async def resumes_checkpoint_run(self, owner, task_id, execution, checkpoint_run):
        """A retry can point to another failed reply before reaching the original pause."""
        async with self._sessions() as session:
            task = await self._lookup(session, owner, task_id)
            while is_interrupt_resume(execution):
                # Older replies only recorded the turn, which is unique within a task.
                previous = await session.scalar(select(Execution).filter_by(task_id=task_id, epoch=task.execution_epoch, turn=execution["turn"] - 1, status="waiting_for_input"))
                if previous is None or execution["frozen_input"].get("resumed_execution_id", previous.id) != previous.id:
                    return False
                if previous.run_id == checkpoint_run:
                    return True
                execution = previous.to_dict()
            return False

    async def abort_unadmitted_resume(self, owner, task_id, execution_id):
        """Remove an interrupt-resume execution rejected before native run admission."""
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            latest = await session.scalar(self._latest(task_id))
            if latest is None or latest.id != execution_id or not _can_abort_resume(task, latest):
                return False
            await session.delete(latest)
            return True

    async def accept_chat(self, owner, task_id, *, key, content, question_execution, allow_reopen=False, reopen_grant=None):
        """Accept a chat once, returning ``(turn, sequence, reused)``.

        ``reused`` is True only when ``key`` had already been accepted for the
        same input or response before this transaction.
        """
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            if receipt := await self._matching_input(session, task_id, key, content):
                return None, receipt["sequence"], True
            previous = await session.scalar(self._latest(task_id)) if question_execution else None
            if previous is not None and previous.id != question_execution:
                previous = None
            resumed = await session.scalar(select(Execution.id).filter_by(task_id=task_id, resume_key=key)) is not None
            turn = await self._response_turn(session, task, previous, key=key, payload=self._response_payload(content, clarification=True), required_status=WAITING_FOR_CLARIFICATION)
            if turn is not None:
                return turn, None, resumed
            receipt = await self._append_input_locked(session, task, key, content, allow_reopen=allow_reopen, reopen_grant=reopen_grant)
            return None, receipt["sequence"], False

    async def recover_checkpoint(self, owner, task_id, execution_id, run_id, checkpoint_id):
        """Freeze one successor from a checkpoint, planner replay or unstarted worker."""
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            previous = await session.scalar(self._latest(task_id))
            if task.status != TaskStatus.RUNNING or previous is None or previous.id != execution_id or previous.epoch != task.execution_epoch or previous.status != "running" or previous.run_id != run_id:
                return False
            if task.coordinator and previous.decision is not None:
                return False
            if task.coordinator and task.revision != previous.frozen_input["expected_revision"]:
                return False
            covered_seq = previous.covered_seq
            if task.coordinator:
                # Replays share the first admission's message IDs, including
                # for executions that started before a replay key was stored.
                planner_input_key = previous.frozen_input.get("planner_input_key", RUN_KEY_PREFIX + previous.id)
                frozen_input = {**previous.frozen_input, "planner_input_key": planner_input_key}
            elif checkpoint_id is None:
                run = await session.get(RunRow, run_id)
                if run is None or run.status not in ("interrupted", "error") or run.cancel_action is not None or run.cancel_requested_at is not None:
                    return False
                # Only the successor can consume these inputs. Retire the
                # predecessor's receipts in the same transaction as the handoff.
                if not _consume_pending_start(previous, replaced=True):
                    return False
                messages = list(previous.frozen_input["messages"])
                covered_seq = await self._append_queued_inputs(session, task_id, covered_seq, messages)
                frozen_input = {**previous.frozen_input, "messages": messages}
            else:
                frozen_input = {"checkpoint_id": checkpoint_id, **({"collect_result": True} if previous.frozen_input.get("collect_result") else {})}
            previous.status = "interrupted"
            session.add(
                Execution(
                    id=uuid4().hex,
                    task_id=task_id,
                    turn=previous.turn + 1,
                    epoch=previous.epoch,
                    covered_seq=covered_seq,
                    decision=_handoff_decision(previous),
                    frozen_input=frozen_input,
                    status="admitting",
                )
            )
            return True

    async def settle(self, owner, task_id, execution_id, run_id, status, artifacts, *, result_text=None, pause_kind=None, orphaned=False):
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            execution = await session.get(Execution, execution_id)
            if execution is None or execution.task_id != task_id or execution.run_id != run_id or execution.status not in ("running", "admitting"):
                return True
            if task.status != TaskStatus.RUNNING or task.execution_epoch != execution.epoch:
                return True
            child_statuses = None
            child_ids = []
            if task.coordinator:
                child_ids = list(execution.decision["task_ids"].values()) if execution.decision is not None else []
                child_statuses = await self._child_statuses(session, task, child_ids=child_ids)
                if any(child in (TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.CANCELLING) for child in child_statuses):
                    return False
                status = "success" if execution.decision is not None and all(child == TaskStatus.SUCCEEDED for child in child_statuses) else "error"
            for path, digest, content in artifacts:
                session.add(Artifact(id=uuid4().hex, execution_id=execution.id, path=path, sha256=digest, size=len(content), content=content))
            if status in WAITING_EXECUTIONS:
                execution.status = status
                execution.result_text = result_text
                if status == "waiting_for_input" and pause_kind == "clarification":
                    if execution.covered_seq < task.latest_input_seq:
                        execution.status = "superseded"
                    else:
                        execution.decision = {**(execution.decision or {}), "pause_kind": "clarification"}
                if _waiting(execution):
                    self._record_wakeup(task, execution, "waiting_for_input")
                _touch(task)
                return True
            # Queued text cannot replace a worker interrupted without a safe continuation.
            if execution.covered_seq < task.latest_input_seq and (task.coordinator or (status != "interrupted" and not orphaned)):
                execution.status = "superseded"
                return True
            worker = await session.get(Assignment, (task_id, task.execution_epoch))
            result_ref = f"/api/threads/{worker.thread_id}/runs/{run_id}/messages" if run_id else None
            outcome = TaskStatus.SUCCEEDED if status == "success" else TaskStatus.FAILED
            await self._finish_locked(session, task, outcome, result_ref or f"/api/coordination/tasks/{task_id}", child_statuses=child_statuses)
            execution.status = status
            execution.result_text = result_text
            self._record_wakeup(task, execution, "completed" if outcome == TaskStatus.SUCCEEDED else "failed")
            if task.channel_origin is not None:
                results, attachments = await self._completion_outputs(session, child_ids) if outcome == TaskStatus.SUCCEEDED else ([], [])
                await self._enqueue_completion(session, task, results=results, artifacts=attachments)
            return True

    async def _completion_outputs(self, session, child_ids):
        results, attachments = [], []
        # Only the final execution of each child in this accepted decision.
        # Select IDs separately from bytes so settlement keeps the tree lock briefly.
        for child_id in child_ids:
            execution = await session.scalar(self._latest(child_id))
            if execution is None or execution.status != "success":
                continue
            if execution.result_text:
                results.append(execution.result_text)
            artifact_ids = await session.scalars(select(Artifact.id).filter_by(execution_id=execution.id).order_by(Artifact.path, Artifact.id))
            attachments.extend((child_id, artifact_id) for artifact_id in artifact_ids)
        return results, attachments

    @staticmethod
    def _admitted_run(task_id, sequence):
        return (
            select(Execution.run_id)
            .where(Execution.task_id == task_id, Execution.covered_seq >= sequence, Execution.run_id.is_not(None), Execution.decision["replaced_before_start"].as_boolean().is_not(True))
            .order_by(Execution.turn)
            .limit(1)
        )

    async def list_worker_inputs(self, owner, task_id, *, after, limit):
        async with self._sessions() as session:
            task = await self._lookup(session, owner, task_id)
            admitted = self._admitted_run(task_id, CoordinationInputRow.sequence).scalar_subquery()
            query = select(CoordinationInputRow, admitted).where(CoordinationInputRow.task_id == task_id, CoordinationInputRow.sequence > after).order_by(CoordinationInputRow.sequence).limit(limit)
            return [
                {
                    "sequence": row.sequence,
                    "content": row.content,
                    "created_at": coerce_iso(row.created_at),
                    "source": INPUT_SOURCES.get(row.request_id.partition(":")[0], "unknown"),
                    "status": "admitted" if run_id else "pending" if task.status in (TaskStatus.QUEUED, TaskStatus.RUNNING) else "not_admitted",
                    "run_id": run_id,
                }
                for row, run_id in (await session.execute(query)).all()
            ]

    async def input_receipts(self, owner, task_id):
        async with self._sessions() as session:
            task = await self._lookup(session, owner, task_id)
            consuming = self._admitted_run(task_id, CoordinationInputRow.sequence).scalar_subquery()
            query = select(CoordinationInputRow, consuming).filter(CoordinationInputRow.task_id == task_id, CoordinationInputRow.request_id.startswith("run-input:")).order_by(CoordinationInputRow.sequence.desc()).limit(32)
            results = [(row.to_dict(), run) for row, run in (await session.execute(query)).all() if row.request_id.count(":") >= 2]
            execution = await session.scalar(self._latest(task_id))
            active = execution.run_id if task.status == TaskStatus.RUNNING and execution and execution.status == "running" else None
            return list(reversed(results)), active, task.status

    async def run_for_input(self, owner, task_id, sequence):
        async with self._sessions() as session:
            task = await self._lookup(session, owner, task_id)
            run_id = await session.scalar(self._admitted_run(task_id, sequence))
            if run_id is None and task.status not in (TaskStatus.RUNNING, TaskStatus.QUEUED):
                raise TaskConflict("Task stopped before this input could run")
            return run_id

    async def cancellations(self, owner, task_id):
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            ids = [row.id for row in await self._subtree(session, task) if row.status == TaskStatus.CANCELLING]
            rows = await session.execute(
                select(Assignment.thread_id, Execution.run_id)
                .join(Execution, (Assignment.task_id == Execution.task_id) & (Assignment.epoch == Execution.epoch))
                .where(Assignment.task_id.in_(ids), Execution.run_id.is_not(None), Execution.status == "running")
            )
            return list(rows)

    async def active_batches(self, owner, task_id):
        from deerflow.persistence.subagent_batches.model import SubagentBatchRow

        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            ids = [row.id for row in await self._subtree(session, task) if row.status == TaskStatus.CANCELLING]
            threads = select(Assignment.thread_id).where(Assignment.task_id.in_(ids))
            query = select(SubagentBatchRow.thread_id, SubagentBatchRow.id).where(SubagentBatchRow.user_id == owner, SubagentBatchRow.thread_id.in_(threads), SubagentBatchRow.status.in_(("queued", "running", "paused")))
            return (await session.execute(query)).all()
