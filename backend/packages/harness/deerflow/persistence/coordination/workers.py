"""Durable admission, cancellation and result ownership for managed workers."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import case, or_, select
from sqlalchemy.orm import aliased

from deerflow.persistence.clock import db_now
from deerflow.persistence.coordination.model import WAITING_FOR_CLARIFICATION, CoordinationInputRow, CoordinationTaskRow, TaskStatus
from deerflow.persistence.coordination.model import CoordinationArtifactRow as Artifact
from deerflow.persistence.coordination.model import CoordinationAssignmentRow as Assignment
from deerflow.persistence.coordination.model import CoordinationExecutionRow as Execution
from deerflow.persistence.coordination.model import CoordinationGrantRow as Grant
from deerflow.persistence.coordination.sql import CoordinationTaskRepository, TaskConflict, TaskNotFound, _touch

THREAD_PREFIX = "coord-worker-"
RUN_KEY_PREFIX = "coord-execution:"
RUN_GRANT_METADATA = "_coordination_grant_id"
WORKER_CHECKPOINT_RUN = "_coordination_checkpoint_run"
WORKER_SHUTDOWN = "coordination_gateway_shutdown"
INPUT_SOURCES = {"input": "task_api", "chat": "worker_chat", "run-input": "run_input"}


def is_interrupt_resume(execution) -> bool:
    """Return True for interrupt-resume executions (as opposed to chat replies)."""
    if isinstance(execution, dict):
        resume_key = execution.get("resume_key")
        frozen_input = execution.get("frozen_input")
    else:
        resume_key = execution.resume_key
        frozen_input = execution.frozen_input
    return resume_key is not None and isinstance(frozen_input, dict) and "command" in frozen_input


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
    grant = await session.get(Grant, await _grant_task_id(session, task))
    # Old tasks and older Gateways have no grant. Once a grant is installed,
    # only its current generation may admit the next Run under the tree lock.
    if grant is not None:
        if not await _grant_matches(session, owner_id, grant, grant_id):
            raise ConflictError("Task run authorization is no longer current")
    execution.run_id = run_id
    execution.status = "running"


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
    from deerflow.utils.time import coerce_iso

    query = select(ChannelConnectionRow).filter_by(id=channel["id"], owner_user_id=owner, status="connected")
    row = await session.scalar(query.with_for_update() if lock else query)
    return row is not None and coerce_iso(row.updated_at) == channel["updated_at"]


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
    async def _artifact_refs(session, task_id, *, execution_id=None, limit=None, offset=0):
        query = (
            select(Artifact.id, Artifact.path, Artifact.sha256, Artifact.size, Execution.run_id, Execution.turn)
            .join(Execution, Execution.id == Artifact.execution_id)
            .where(Execution.task_id == task_id)
            .order_by(Execution.turn, Artifact.path, Artifact.id)
        )
        if execution_id is not None:
            query = query.where(Execution.id == execution_id)
        rows = await session.execute(query.limit(limit).offset(offset))
        return [
            {
                "id": row.id,
                "source_path": row.path,
                "sha256": row.sha256,
                "size": row.size,
                "run_id": row.run_id,
                "turn": row.turn,
                "url": f"/api/coordination/tasks/{task_id}/artifacts/{row.id}",
            }
            for row in rows
        ]

    async def view(self, owner, task_id):
        async with self._sessions() as session:
            task = await self._lookup(session, owner, task_id)
            assignment = await session.scalar(self._latest_assignment(task_id))
            execution = await session.scalar(self._latest(task_id))
            result = None
            if execution is not None:
                result = execution.to_dict(exclude={"frozen_input", "resume_key", "decision", "result_text"})
                result["artifacts"] = await self._artifact_refs(session, task_id, execution_id=execution.id)
            view = {
                "task": task.to_dict(),
                "assignment": assignment.to_dict() if assignment else None,
                "execution": result,
            }
            if task.coordinator:
                children = await session.scalars(select(CoordinationTaskRow).filter_by(owner_id=owner, parent_id=task_id).order_by(CoordinationTaskRow.created_at, CoordinationTaskRow.id))
                view["children"] = [{**child.to_dict(), "artifacts_ref": f"/api/coordination/tasks/{child.id}/artifacts"} for child in children]
            return view

    async def admission(self, owner, task_id, execution_id):
        async with self._sessions() as session:
            task = await self._lookup(session, owner, task_id)
            execution = await session.get(Execution, execution_id)
            if execution is None or execution.task_id != task_id or execution.epoch != task.execution_epoch or task.status != TaskStatus.RUNNING:
                raise TaskConflict("Task no longer accepts this execution")
            worker = await session.get(Assignment, (task_id, execution.epoch))
            root = task if task.root_id == task.id else await self._lookup(session, owner, task.root_id)
            return worker.to_dict(), execution.frozen_input, task.project_id, task.run_settings, root.channel_origin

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

    async def prepare(self, owner, task_id, assistant_id=None, *, initial_grant=None):
        """Freeze a turn for dispatch or observation. Only dispatch supplies an assistant ID."""
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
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
            if execution is None or (execution.status == "superseded" and execution.covered_seq < task.latest_input_seq):
                previous = execution.covered_seq if execution else 0
                if execution is None:
                    messages = [{"role": "user", "content": task.objective}]
                elif execution.run_id is None:
                    messages = list(execution.frozen_input.get("messages", []))
                else:
                    messages = []
                if execution is None and task.depends_on:
                    query = select(Execution.task_id, Execution.result_text).where(Execution.task_id.in_(task.depends_on), Execution.status == "success")
                    results = dict((await session.execute(query)).all())
                    for dependency in task.depends_on:
                        if result := results.get(dependency):
                            messages.append({"role": "user", "content": f"Result from prerequisite task {dependency}:\n{result[:4000]}"})
                inputs = await session.scalars(select(CoordinationInputRow).filter_by(task_id=task_id).where(CoordinationInputRow.sequence > previous).order_by(CoordinationInputRow.sequence).limit(8))
                for item in inputs:
                    messages.append({"role": "user", "content": item.content})
                    previous = item.sequence
                frozen_input = {"messages": messages}
                if task.coordinator:
                    frozen_input["expected_revision"] = task.revision
                elif task.parent_id is not None and await _grant_task_id(session, task) != task_id:
                    frozen_input["collect_result"] = True
                execution = Execution(
                    id=uuid4().hex,
                    task_id=task_id,
                    turn=execution.turn + 1 if execution else 1,
                    epoch=task.execution_epoch,
                    covered_seq=previous,
                    frozen_input=frozen_input,
                    status="admitting",
                )
                session.add(execution)
            return worker.to_dict(), execution.to_dict(), task.project_id

    async def _response_turn(self, session, task, previous, *, key, payload, required_status):
        execution = await session.scalar(select(Execution).filter_by(task_id=task.id, resume_key=key))
        if execution is not None:
            if any(execution.frozen_input.get(k) != v for k, v in payload.items()):
                raise TaskConflict("Request ID was already used with a different response")
        else:
            if previous is None or previous.status != required_status:
                return None
            if task.status != TaskStatus.RUNNING:
                raise TaskConflict("Task is closed")
            execution = Execution(
                id=uuid4().hex,
                task_id=task.id,
                turn=previous.turn + 1,
                epoch=task.execution_epoch,
                covered_seq=previous.covered_seq,
                frozen_input={**payload, **({"collect_result": True} if previous.frozen_input.get("collect_result") else {})},
                status="admitting",
                resume_key=key,
            )
            session.add(execution)
        worker = await session.get(Assignment, (task.id, execution.epoch))
        return worker.to_dict(), execution.to_dict(), task.project_id

    async def resume(self, owner, task_id, *, key, value):
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            previous = await session.scalar(self._latest(task_id))
            turn = await self._response_turn(session, task, previous, key=key, payload={"command": {"resume": value}}, required_status="waiting_for_input")
            if turn is None:
                if task.status != TaskStatus.RUNNING:
                    raise TaskConflict("Task is closed")
                raise TaskConflict("Worker has no pending interrupt")
            return turn

    async def abort_unadmitted_resume(self, owner, task_id, execution_id):
        """Remove an interrupt-resume execution rejected before native run admission."""
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            if task.status != TaskStatus.RUNNING:
                return False
            execution = await session.get(Execution, execution_id)
            if execution is None or execution.task_id != task_id or execution.epoch != task.execution_epoch or execution.status != "admitting" or execution.run_id is not None or not is_interrupt_resume(execution):
                return False
            latest = await session.scalar(self._latest(task_id))
            if latest is None or latest.id != execution.id:
                return False
            await session.delete(execution)
            return True

    async def accept_chat(self, owner, task_id, *, key, content, question_execution):
        """Accept a chat once, either as an explicit reply or as an ordered inbox entry."""
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            if receipt := await self._matching_input(session, task_id, key, content):
                return None, receipt["sequence"]
            previous = await session.scalar(self._latest(task_id)) if question_execution else None
            if previous is not None and previous.id != question_execution:
                previous = None
            turn = await self._response_turn(session, task, previous, key=key, payload={"messages": [{"role": "user", "content": content}]}, required_status=WAITING_FOR_CLARIFICATION)
            if turn is not None:
                return turn, None
            receipt = self._append_new_input(session, task, key, content)
            return None, receipt["sequence"]

    async def recover_checkpoint(self, owner, task_id, execution_id, run_id, checkpoint_id):
        """Freeze a single successor for a known stopped run and pinned checkpoint."""
        async with self._write() as session:
            task = await self._lock_tree(session, owner, task_id)
            previous = await session.scalar(self._latest(task_id))
            if task.status != TaskStatus.RUNNING or previous is None or previous.id != execution_id or previous.epoch != task.execution_epoch or previous.status != "running" or previous.run_id != run_id:
                return False
            if task.coordinator and previous.decision is not None:
                return False
            if task.coordinator and task.revision != previous.frozen_input["expected_revision"]:
                return False
            if task.coordinator:
                # Replays share the first admission's message IDs, including
                # for executions that started before a replay key was stored.
                planner_input_key = previous.frozen_input.get("planner_input_key", RUN_KEY_PREFIX + previous.id)
                frozen_input = {**previous.frozen_input, "planner_input_key": planner_input_key}
            else:
                frozen_input = {"checkpoint_id": checkpoint_id, **({"collect_result": True} if previous.frozen_input.get("collect_result") else {})}
            previous.status = "interrupted"
            session.add(
                Execution(
                    id=uuid4().hex,
                    task_id=task_id,
                    turn=previous.turn + 1,
                    epoch=previous.epoch,
                    covered_seq=previous.covered_seq,
                    frozen_input=frozen_input,
                    status="admitting",
                )
            )
            return True

    async def settle(self, owner, task_id, execution_id, run_id, status, artifacts, *, result_text=None):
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
            if status in ("waiting_for_input", WAITING_FOR_CLARIFICATION):
                execution.status = status
                return True
            if execution.covered_seq < task.latest_input_seq:
                execution.status = "superseded"
                return True
            worker = await session.get(Assignment, (task_id, task.execution_epoch))
            result_ref = f"/api/threads/{worker.thread_id}/runs/{run_id}/messages" if run_id else None
            outcome = TaskStatus.SUCCEEDED if status == "success" else TaskStatus.FAILED
            await self._finish_locked(session, task, outcome, result_ref or f"/api/coordination/tasks/{task_id}", child_statuses=child_statuses)
            execution.status = status
            execution.result_text = result_text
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
        return select(Execution.run_id).where(Execution.task_id == task_id, Execution.covered_seq >= sequence, Execution.run_id.is_not(None)).order_by(Execution.turn).limit(1)

    async def list_worker_inputs(self, owner, task_id, *, after, limit):
        async with self._sessions() as session:
            task = await self._lookup(session, owner, task_id)
            admitted = self._admitted_run(task_id, CoordinationInputRow.sequence).scalar_subquery()
            query = select(CoordinationInputRow, admitted).where(CoordinationInputRow.task_id == task_id, CoordinationInputRow.sequence > after).order_by(CoordinationInputRow.sequence).limit(limit)
            return [
                {
                    "sequence": row.sequence,
                    "content": row.content,
                    "created_at": row.created_at,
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
            return list(reversed(results)), active, task.status in (TaskStatus.CANCELLING, TaskStatus.CANCELLED)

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
