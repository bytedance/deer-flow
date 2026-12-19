"""Transactional task state. Callers verify identity and execution evidence."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from deerflow.persistence.coordination.model import TASK_NOTIFICATION_SOURCE, WAITING_FOR_CLARIFICATION, CoordinationGrantRow, CoordinationInputRow, CoordinationTaskRow, TaskStatus
from deerflow.persistence.notification_deliveries import NotificationDeliveryRepository
from deerflow.persistence.user.im_notifications import ImNotificationPreferencesRepository
from deerflow.utils.time import coerce_iso

_OPEN = {TaskStatus.QUEUED, TaskStatus.RUNNING}


class TaskNotFound(LookupError):
    """The task is absent or belongs to a different owner."""


class TaskConflict(ValueError):
    """The requested update conflicts with the current task state."""


class TaskCancelPermissionRequired(PermissionError):
    """Cancelling active child workers requires runs:cancel permission."""


def _request_id(value: str) -> None:
    if not value.strip() or len(value) > 200:
        raise ValueError("Request ID must contain 1 to 200 characters")


def _touch(row: CoordinationTaskRow) -> None:
    row.revision += 1
    row.updated_at = datetime.now(UTC)


def _check_revision(row: CoordinationTaskRow, expected_revision: int) -> None:
    if row.revision != expected_revision:
        raise TaskConflict("Task revision changed")


def _snapshot(row: CoordinationTaskRow | CoordinationInputRow) -> dict:
    result = row.to_dict()
    result["created_at"] = coerce_iso(result["created_at"])
    if isinstance(row, CoordinationTaskRow):
        result["updated_at"] = coerce_iso(result["updated_at"])
    return result


async def _ensure_parent_thread_not_deleting(session: AsyncSession, parent_thread_id: str | None) -> None:
    if parent_thread_id is None:
        return
    from deerflow.persistence.run.model import RunRow
    from deerflow.persistence.thread_meta.model import ThreadMetaRow
    from deerflow.runtime.runs.schemas import ThreadOperationKind

    # Match wakeup admission lock order (CoordinationTaskRow -> ThreadMetaRow)
    # and serialize with has_active_parent_workers under Postgres READ COMMITTED.
    await session.execute(select(ThreadMetaRow.thread_id).filter_by(thread_id=parent_thread_id).with_for_update())
    deleting = (
        select(RunRow.run_id)
        .where(
            RunRow.thread_id == parent_thread_id,
            RunRow.operation_kind == ThreadOperationKind.delete.value,
            RunRow.status.in_(("pending", "running")),
        )
        .limit(1)
    )
    if await session.scalar(deleting) is not None:
        raise TaskConflict("Parent conversation is being deleted")


class CoordinationTaskRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]):
        self._sessions = session_factory

    @asynccontextmanager
    async def _write(self) -> AsyncIterator[AsyncSession]:
        async with self._sessions.begin() as session:
            if session.get_bind().dialect.name == "sqlite":
                await session.execute(text("BEGIN IMMEDIATE"))
            yield session

    async def _lookup(self, session: AsyncSession, owner_id: str, task_id: str, *, refresh: bool = False) -> CoordinationTaskRow:
        query = select(CoordinationTaskRow).filter_by(id=task_id, owner_id=owner_id).execution_options(populate_existing=refresh)
        row = await session.scalar(query)
        if row is None:
            raise TaskNotFound(task_id)
        return row

    async def _lock_tree(self, session: AsyncSession, owner_id: str, task_id: str) -> CoordinationTaskRow:
        # All writes to an existing tree lock the root first. Fetch the target
        # after taking the lock so a concurrent cancellation cannot leave a
        # stale status in the ORM identity map.
        root_id = await session.scalar(select(CoordinationTaskRow.root_id).filter_by(id=task_id, owner_id=owner_id))
        if root_id is None:
            raise TaskNotFound(task_id)
        await session.execute(select(CoordinationTaskRow.id).filter_by(id=root_id, owner_id=owner_id).with_for_update())
        return await self._lookup(session, owner_id, task_id, refresh=True)

    async def get(self, owner_id: str, task_id: str) -> dict:
        async with self._sessions() as session:
            return _snapshot(await self._lookup(session, owner_id, task_id))

    async def list_root_tasks(
        self,
        owner_id: str,
        *,
        limit: int,
        offset: int,
        status: TaskStatus | None = None,
        project_id: str | None = None,
    ) -> list[dict]:
        if not 1 <= limit <= 100 or not 0 <= offset <= 2**63 - 1:
            raise ValueError("Invalid task page")
        query = select(CoordinationTaskRow).where(CoordinationTaskRow.owner_id == owner_id, CoordinationTaskRow.parent_id.is_(None))
        if status is not None:
            query = query.where(CoordinationTaskRow.status == status)
        if project_id is not None:
            query = query.where(CoordinationTaskRow.project_id == project_id)
        query = query.order_by(CoordinationTaskRow.created_at.desc(), CoordinationTaskRow.id.desc()).limit(limit).offset(offset)
        async with self._sessions() as session:
            return [_snapshot(row) for row in await session.scalars(query)]

    async def create(self, owner_id: str, *, request_id: str, objective: str, **fields) -> dict:
        """Create a task once. Dependencies refer to previously created siblings."""
        async with self._write() as session:
            return _snapshot(await self._create_locked(session, owner_id, request_id=request_id, objective=objective, **fields))

    async def _create_locked(
        self,
        session: AsyncSession,
        owner_id: str,
        *,
        request_id: str,
        objective: str,
        project_id: str | None = None,
        parent_id: str | None = None,
        depends_on: Sequence[str] = (),
        coordinator: bool = False,
        run_settings: dict | None = None,
        channel_origin: dict[str, str] | None = None,
        parent_thread_id: str | None = None,
        parent_run_id: str | None = None,
        title: str | None = None,
        wakeup_state: dict | None = None,
        require_active_project: bool = False,
    ) -> CoordinationTaskRow:
        _request_id(request_id)
        if not objective.strip():
            raise ValueError("Task objective is required")
        if coordinator and parent_id is not None:
            raise TaskConflict("Only a root task can use a Coordinator")
        if channel_origin is not None and not coordinator:
            raise TaskConflict("Only a Coordinator task can have a messaging origin")
        dependencies = sorted(set(depends_on))
        saved_run_settings = dict(run_settings) if run_settings else None
        request_query = select(CoordinationTaskRow).filter_by(owner_id=owner_id, request_id=request_id).execution_options(populate_existing=True)
        existing = await session.scalar(request_query) if require_active_project else None
        if existing is None and require_active_project:
            from deerflow.persistence.projects.model import ProjectRow
            from deerflow.persistence.projects.sql import ProjectNotAssignableError

            # Project deletion locks the project before clearing task membership.
            target_project = project_id
            if target_project is None and parent_id is not None:
                target_project = (await self._lookup(session, owner_id, parent_id)).project_id
            if target_project is not None:
                project = select(ProjectRow.id).filter_by(id=target_project, user_id=owner_id, status="active").with_for_update()
                if await session.scalar(project) is None:
                    existing = await session.scalar(request_query)
                    if existing is None:
                        raise ProjectNotAssignableError("Project not found")
        parent = await self._lock_tree(session, owner_id, parent_id) if parent_id is not None else None
        if parent is not None:
            if project_id is not None and project_id != parent.project_id:
                raise TaskConflict("A child task must use its parent's project")
            project_id = parent.project_id
        if parent is not None or not require_active_project:
            existing = await session.scalar(request_query)
        create_fields = dict(
            objective=objective,
            project_id=project_id,
            parent_id=parent_id,
            depends_on=dependencies,
            coordinator=True if coordinator else None,
            run_settings=saved_run_settings,
            channel_origin=channel_origin,
            parent_thread_id=parent_thread_id,
            title=title,
        )
        if existing is None:
            if parent is not None and parent.status not in _OPEN:
                raise TaskConflict("Parent task is closed")
            if parent_thread_id is not None:
                await _ensure_parent_thread_not_deleting(session, parent_thread_id)
            if dependencies:
                query = select(CoordinationTaskRow.id).filter_by(owner_id=owner_id, project_id=project_id, parent_id=parent_id)
                found = set((await session.scalars(query.where(CoordinationTaskRow.id.in_(dependencies)))).all())
                if found != set(dependencies):
                    raise TaskConflict("Dependencies must be existing tasks with the same owner, project and parent")
            task_id = uuid4().hex
            now = datetime.now(UTC)
            insert = postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
            await session.execute(
                insert(CoordinationTaskRow)
                .values(
                    **create_fields,
                    parent_run_id=parent_run_id,
                    wakeup_state=wakeup_state,
                    id=task_id,
                    owner_id=owner_id,
                    request_id=request_id,
                    root_id=parent.root_id if parent is not None else task_id,
                    status=TaskStatus.QUEUED,
                    revision=0,
                    execution_epoch=0,
                    latest_input_seq=0,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=["owner_id", "request_id"])
            )
            existing = (await session.scalars(request_query)).one()
            if existing.id == task_id and parent is not None:
                _touch(parent)
        if any(getattr(existing, key) != value for key, value in create_fields.items()):
            raise TaskConflict("Request ID was already used with different task data")
        return existing

    @staticmethod
    async def _matching_input(session: AsyncSession, task_id: str, request_id: str, content: str | None) -> dict | None:
        existing = await session.scalar(select(CoordinationInputRow).filter_by(task_id=task_id, request_id=request_id))
        if existing is None:
            return None
        if existing.content != content:
            raise TaskConflict("Request ID was already used with different input")
        return _snapshot(existing)

    async def replay_input(self, owner_id: str, task_id: str, *, request_id: str, content: str | None) -> dict | None:
        """Return the owner's accepted receipt, including for a closed task."""
        async with self._sessions() as session:
            await self._lookup(session, owner_id, task_id)
            return await self._matching_input(session, task_id, request_id, content)

    async def append_input(self, owner_id: str, task_id: str, *, request_id: str, content: str, allow_reopen: bool = False, reopen_grant: dict | None = None) -> dict:
        _request_id(request_id)
        if not content.strip():
            raise ValueError("Task input is required")
        async with self._write() as session:
            task = await self._lock_tree(session, owner_id, task_id)
            if (receipt := await self._matching_input(session, task_id, request_id, content)) is not None:
                return receipt
            return await self._append_input_locked(session, task, request_id, content, allow_reopen=allow_reopen, reopen_grant=reopen_grant)

    @staticmethod
    async def _append_input_locked(session: AsyncSession, task: CoordinationTaskRow, request_id: str, content: str, *, allow_reopen: bool = False, reopen_grant: dict | None = None) -> dict:
        if allow_reopen and not task.coordinator and task.status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED):
            if task.parent_id is not None:
                root = await session.get(CoordinationTaskRow, task.root_id)
                if root is not None and root.coordinator:
                    raise TaskConflict("Task is closed to new input")
            await _ensure_parent_thread_not_deleting(session, task.parent_thread_id)
            task.status = TaskStatus.RUNNING
            task.result_ref = None
            if task.wakeup_state:
                task.wakeup_state = {**task.wakeup_state, "events": {}, "pending": False}
            if reopen_grant is not None:
                grant = await session.get(CoordinationGrantRow, task.id)
                if grant is None:
                    session.add(CoordinationGrantRow(task_id=task.id, **reopen_grant))
                else:
                    for key, value in reopen_grant.items():
                        setattr(grant, key, value)
        if task.status not in _OPEN:
            raise TaskConflict("Task is closed to new input")
        task.latest_input_seq += 1
        _touch(task)
        row = CoordinationInputRow(task_id=task.id, sequence=task.latest_input_seq, request_id=request_id, content=content, created_at=task.updated_at)
        session.add(row)
        return _snapshot(row)

    async def list_inputs(self, owner_id: str, task_id: str, *, after: int = 0, limit: int = 100) -> list[dict]:
        if after < 0 or not 1 <= limit <= 100:
            raise ValueError("Invalid input page")
        async with self._sessions() as session:
            query = (
                select(CoordinationInputRow)
                .join(CoordinationTaskRow, CoordinationTaskRow.id == CoordinationInputRow.task_id)
                .where(CoordinationTaskRow.owner_id == owner_id, CoordinationInputRow.task_id == task_id, CoordinationInputRow.sequence > after)
                .order_by(CoordinationInputRow.sequence)
                .limit(limit)
            )
            return [_snapshot(row) for row in (await session.scalars(query)).all()]

    async def start(self, owner_id: str, task_id: str, *, expected_revision: int) -> dict:
        """Claim the task for work and return the revision and input watermark."""
        async with self._write() as session:
            task = await self._lock_tree(session, owner_id, task_id)
            _check_revision(task, expected_revision)
            await self._start_locked(session, task)
            return _snapshot(task)

    async def _start_locked(self, session: AsyncSession, task: CoordinationTaskRow) -> None:
        if task.status != TaskStatus.QUEUED:
            raise TaskConflict("Only a queued task can start")
        if task.parent_id is not None:
            parent = await self._lookup(session, task.owner_id, task.parent_id)
            if parent.status != TaskStatus.RUNNING:
                raise TaskConflict("Parent task has not started")
        if task.depends_on:
            query = select(CoordinationTaskRow.id).filter_by(owner_id=task.owner_id, status=TaskStatus.SUCCEEDED)
            ready = set((await session.scalars(query.where(CoordinationTaskRow.id.in_(task.depends_on)))).all())
            if ready != set(task.depends_on):
                raise TaskConflict("Task dependencies have not succeeded")
        task.status = TaskStatus.RUNNING
        _touch(task)

    async def finish(
        self,
        owner_id: str,
        task_id: str,
        *,
        expected_revision: int,
        execution_epoch: int,
        covered_input_seq: int,
        outcome: TaskStatus,
        result_ref: str,
    ) -> dict:
        if outcome not in (TaskStatus.SUCCEEDED, TaskStatus.FAILED) or not result_ref.strip():
            raise ValueError("A success or failure outcome and a result reference are required")
        async with self._write() as session:
            task = await self._lock_tree(session, owner_id, task_id)
            if task.status != TaskStatus.RUNNING or task.execution_epoch != execution_epoch:
                raise TaskConflict("Task no longer accepts results from this execution")
            _check_revision(task, expected_revision)
            if task.latest_input_seq != covered_input_seq:
                raise TaskConflict("Result does not cover the current task inputs")
            await self._finish_locked(session, task, outcome, result_ref)
            await self._enqueue_completion(session, task)
            return _snapshot(task)

    @staticmethod
    async def _child_statuses(session: AsyncSession, task: CoordinationTaskRow, *, child_ids: Sequence[str] | None = None) -> Sequence[str]:
        query = select(CoordinationTaskRow.status).filter_by(parent_id=task.id, owner_id=task.owner_id)
        if child_ids is not None:
            query = query.where(CoordinationTaskRow.id.in_(child_ids))
        return (await session.scalars(query)).all()

    async def _finish_locked(self, session: AsyncSession, task: CoordinationTaskRow, outcome: TaskStatus, result_ref: str, *, child_statuses: Sequence[str] | None = None) -> None:
        if child_statuses is None:
            child_statuses = await self._child_statuses(session, task)
        accepted = {TaskStatus.SUCCEEDED} if outcome == TaskStatus.SUCCEEDED else {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED}
        if any(status not in accepted for status in child_statuses):
            raise TaskConflict("Child tasks have not settled for this outcome")
        task.status = outcome
        task.result_ref = result_ref
        _touch(task)

    async def _enqueue_completion(self, session, task, *, results=(), artifacts=()) -> None:
        origin = task.channel_origin
        if origin is None:
            return
        provider = origin["provider"]
        preferences = await ImNotificationPreferencesRepository.get_in_session(session, task.owner_id, lock_owner=True)
        if not preferences.get(provider, False):
            return
        outbox = NotificationDeliveryRepository(self._sessions)
        fields = {
            "source_kind": TASK_NOTIFICATION_SOURCE,
            "event": task.status,
            "provider": provider,
            "target": origin["account_id"],
            "owner_user_id": task.owner_id,
        }
        payload = {"task_id": task.id, "origin": origin}
        await outbox.enqueue_in_session(session, source_key=task.id, payload={**payload, "results": list(results), "attachment_count": len(artifacts)}, **fields)
        for worker_task_id, artifact_id in artifacts:
            await outbox.enqueue_in_session(
                session,
                source_key=f"{task.id}:{artifact_id}",
                payload={**payload, "worker_task_id": worker_task_id, "artifact_id": artifact_id},
                **fields,
            )

    async def _subtree(self, session: AsyncSession, task: CoordinationTaskRow) -> list[CoordinationTaskRow]:
        rows = (await session.scalars(select(CoordinationTaskRow).filter_by(owner_id=task.owner_id, root_id=task.root_id))).all()
        children = defaultdict(list)
        for row in rows:
            children[row.parent_id].append(row)
        result = []
        pending = deque([task])
        while pending:
            row = pending.popleft()
            result.append(row)
            pending.extend(children[row.id])
        return result

    @staticmethod
    def _begin_cancellation(rows: Sequence[CoordinationTaskRow]) -> None:
        for row in rows:
            if row.status in _OPEN:
                row.status = TaskStatus.CANCELLING
                row.execution_epoch += 1
                _touch(row)

    async def has_active_parent_workers(self, owner_id: str, thread_id: str) -> bool:
        """Check under locks for child workers that require runs:cancel before deleting a parent."""
        from deerflow.persistence.thread_meta.model import ThreadMetaRow

        async with self._write() as session:
            query = select(CoordinationTaskRow).filter_by(owner_id=owner_id, parent_thread_id=thread_id)
            roots = query.with_only_columns(CoordinationTaskRow.root_id).distinct().order_by(CoordinationTaskRow.root_id)
            for root_id in (await session.scalars(roots)).all():
                await session.execute(select(CoordinationTaskRow.id).filter_by(id=root_id, owner_id=owner_id).with_for_update())
            await session.execute(select(ThreadMetaRow.thread_id).filter_by(thread_id=thread_id).with_for_update())
            active = (
                select(CoordinationTaskRow.id)
                .where(
                    CoordinationTaskRow.owner_id == owner_id,
                    CoordinationTaskRow.parent_thread_id == thread_id,
                    CoordinationTaskRow.status.in_((*_OPEN, TaskStatus.CANCELLING)),
                )
                .limit(1)
            )
            return await session.scalar(active) is not None

    async def suppress_parent_thread(self, owner_id: str, thread_id: str, *, allow_cancel: bool = True) -> list[tuple[str, int]]:
        """Fence admission and wakeups before deleting a parent conversation."""
        async with self._write() as session:
            query = select(CoordinationTaskRow).filter_by(owner_id=owner_id, parent_thread_id=thread_id)
            roots = query.with_only_columns(CoordinationTaskRow.root_id).distinct().order_by(CoordinationTaskRow.root_id)
            for root_id in (await session.scalars(roots)).all():
                await session.execute(select(CoordinationTaskRow.id).filter_by(id=root_id, owner_id=owner_id).with_for_update())
            tasks = (await session.scalars(query.execution_options(populate_existing=True))).all()
            if not allow_cancel and any(task.status in _OPEN or task.status == TaskStatus.CANCELLING for task in tasks):
                raise TaskCancelPermissionRequired("Deleting a thread with active child workers requires runs:cancel")
            cancelling = []
            for task in tasks:
                task.wakeup_state = None
                if task.status in _OPEN:
                    self._begin_cancellation(await self._subtree(session, task))
                if task.status == TaskStatus.CANCELLING:
                    cancelling.append((task.id, task.execution_epoch))
                else:
                    task.parent_thread_id = None
                    task.parent_run_id = None
            return cancelling

    async def request_cancel(self, owner_id: str, task_id: str, *, expected_revision: int) -> dict:
        """Stop accepting work in the ownership subtree before stopping its runs."""
        async with self._write() as session:
            task = await self._lock_tree(session, owner_id, task_id)
            if task.status in (TaskStatus.CANCELLING, TaskStatus.CANCELLED):
                return _snapshot(task)
            _check_revision(task, expected_revision)
            if task.status not in _OPEN:
                raise TaskConflict("Task has already finished")
            self._begin_cancellation(await self._subtree(session, task))
            return _snapshot(task)

    async def confirm_cancel(self, owner_id: str, task_id: str, *, execution_epoch: int) -> dict:
        """Record cancellation after the caller confirms all subtree runs stopped."""
        async with self._write() as session:
            task = await self._lock_tree(session, owner_id, task_id)
            if task.status not in (TaskStatus.CANCELLING, TaskStatus.CANCELLED) or task.execution_epoch != execution_epoch:
                raise TaskConflict("Cancellation no longer matches the task")
            rows = await self._subtree(session, task)
            await self._confirm_stopped(session, rows)
            for row in rows:
                if row.status == TaskStatus.CANCELLING:
                    row.status = TaskStatus.CANCELLED
                    _touch(row)
                    await self._enqueue_completion(session, row)
            return _snapshot(task)

    async def _confirm_stopped(self, session, rows):
        """Close active execution records in the same transaction as their tasks."""
        from sqlalchemy import update

        from deerflow.persistence.coordination.model import CoordinationExecutionRow

        ids = [row.id for row in rows if row.status == TaskStatus.CANCELLING]
        if ids:
            await session.execute(
                update(CoordinationExecutionRow).where(CoordinationExecutionRow.task_id.in_(ids), CoordinationExecutionRow.status.in_(("admitting", "running", "waiting_for_input", WAITING_FOR_CLARIFICATION))).values(status="cancelled")
            )
