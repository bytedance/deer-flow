"""Session-authorized task execution shared by coordination entry points."""

import json
import mimetypes
from datetime import datetime
from hashlib import sha256
from pathlib import PurePosixPath
from typing import Annotated, Any

from deerflow_extension_api.agent_runs import AgentRunError
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, field_validator, model_validator

from app.gateway.authz import require_permission
from app.gateway.coordination_workers import worker_context, worker_error
from deerflow.persistence.coordination.model import TaskStatus
from deerflow.persistence.coordination.sql import TaskConflict, TaskNotFound
from deerflow.persistence.projects import ProjectNotAssignableError
from deerflow.utils.file_io import await_drained, run_file_io
from deerflow.utils.thread_id import ThreadId

router = APIRouter(prefix="/api/coordination/tasks", tags=["coordination"])
RequestId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
TaskText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16384)]


class WorkerRunSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recursion_limit: int | None = Field(default=None, strict=True, ge=1)
    thinking_enabled: StrictBool | None = None
    is_plan_mode: StrictBool | None = None
    allow_artifact_handoff: StrictBool | None = None


class CreateWorkerTask(BaseModel):
    request_id: RequestId
    objective: TaskText
    assistant_id: str = Field(default="lead_agent", min_length=1, max_length=128)
    project_id: str | None = Field(default=None, min_length=1, max_length=64)
    coordinator: StrictBool = False
    run: WorkerRunSettings | None = None

    @model_validator(mode="after")
    def validate_artifact_handoff(self):
        if self.run and self.run.allow_artifact_handoff and not self.coordinator:
            raise ValueError("Artifact handoff requires a coordinator")
        return self


class WorkerTaskSummary(BaseModel):
    id: str
    objective: str
    project_id: str | None
    status: TaskStatus
    run_settings: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime


class WorkerInput(BaseModel):
    request_id: RequestId
    content: TaskText


class ResumeWorkerTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: RequestId
    expected_execution_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    expected_interrupt_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)] | None = None
    value: TaskText | dict[str, Any]

    @field_validator("value")
    @classmethod
    def validate_value(cls, value):
        if isinstance(value, dict):
            try:
                size = len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())
            except (ValueError, OverflowError, RecursionError) as exc:
                raise ValueError("Resume value must be a valid JSON object") from exc
            if size > 64 * 1024:
                raise ValueError("Resume object may not exceed 64 KiB")
        return value


class CancelTask(BaseModel):
    expected_revision: int = Field(ge=0)


@router.post("")
@require_permission("runs", "create")
async def create_worker_task(body: CreateWorkerTask, request: Request):
    service, owner, runs = worker_context(request)

    try:
        return await await_drained(
            service.create_and_dispatch(
                runs,
                owner,
                body.assistant_id,
                request_id=body.request_id,
                objective=body.objective,
                project_id=body.project_id,
                require_active_project=True,
                coordinator=body.coordinator,
                run_settings=body.run.model_dump(exclude_none=True) if body.run is not None else None,
            )
        )
    except ProjectNotAssignableError as exc:
        raise HTTPException(404, "Project not found") from exc
    except (TaskConflict, TaskNotFound, AgentRunError) as exc:
        raise worker_error(exc) from exc


@router.get("", response_model=list[WorkerTaskSummary])
@require_permission("runs", "read")
async def list_worker_tasks(
    request: Request,
    status: TaskStatus | None = None,
    project_id: str | None = Query(default=None, min_length=1, max_length=64),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
):
    service, owner, _runs = worker_context(request)
    return await service.repo.list_root_tasks(owner, status=status, project_id=project_id, limit=limit, offset=offset)


@router.get("/by-thread/{thread_id}")
@require_permission("runs", "read")
async def get_worker_task_by_thread(thread_id: ThreadId, request: Request):
    service, owner, _runs = worker_context(request)
    task_id = await service.repo.task_for_thread(thread_id)
    if task_id is not None:
        try:
            return await service.view(owner, task_id)
        except TaskNotFound:
            pass
    raise HTTPException(404, "Task not found")


@router.get("/{task_id}")
@require_permission("runs", "read")
async def get_worker_task(task_id: str, request: Request):
    service, owner, _runs = worker_context(request)
    try:
        return await service.view(owner, task_id)
    except TaskNotFound as exc:
        raise HTTPException(404, "Task not found") from exc


@router.post("/{task_id}/inputs")
@require_permission("runs", "create")
async def add_worker_input(task_id: str, body: WorkerInput, request: Request):
    service, owner, runs = worker_context(request)
    try:
        return await service.submit_input(owner, task_id, request_id="input:" + sha256(body.request_id.encode()).hexdigest(), content=body.content, runs=runs)
    except (TaskNotFound, TaskConflict, AgentRunError) as exc:
        raise worker_error(exc) from exc


@router.post("/{task_id}/resume")
@require_permission("runs", "create")
async def resume_worker_task(task_id: str, body: ResumeWorkerTask, request: Request):
    service, owner, _runs = worker_context(request)
    try:
        return await await_drained(
            service.resume_task(
                owner,
                task_id,
                request_id=body.request_id,
                value=body.value,
                expected_execution_id=body.expected_execution_id,
                expected_interrupt_id=body.expected_interrupt_id,
            )
        )
    except (TaskNotFound, TaskConflict, AgentRunError) as exc:
        raise worker_error(exc) from exc


@router.get("/{task_id}/inputs")
@require_permission("runs", "read")
async def list_worker_inputs(task_id: str, request: Request, after: int = Query(0, ge=0, le=2**63 - 1), limit: int = Query(100, ge=1, le=100)):
    service, owner, _runs = worker_context(request)
    try:
        return await service.repo.list_worker_inputs(owner, task_id, after=after, limit=limit)
    except TaskNotFound as exc:
        raise HTTPException(404, "Task not found") from exc


@router.post("/{task_id}/cancel", responses={202: {"description": "Cancellation is still in progress"}})
@require_permission("runs", "cancel")
async def cancel_worker_task(task_id: str, body: CancelTask, request: Request, response: Response):
    service, owner, runs = worker_context(request)
    try:
        task = await await_drained(service.cancel(runs, owner, task_id, body.expected_revision))
    except (TaskConflict, TaskNotFound, AgentRunError) as exc:
        raise worker_error(exc) from exc
    if task["status"] == TaskStatus.CANCELLING:
        response.status_code = 202
    return task


@router.put("/{task_id}/authorization")
@require_permission("runs", "create")
async def authorize_worker_task(task_id: str, request: Request):
    service, owner, runs = worker_context(request)
    try:
        return await service.authorize(runs, owner, task_id)
    except (TaskNotFound, TaskConflict, AgentRunError) as exc:
        raise worker_error(exc) from exc


@router.delete("/{task_id}/authorization", status_code=204)
@require_permission("runs", "cancel")
async def revoke_worker_task(task_id: str, request: Request):
    service, owner, _runs = worker_context(request)
    try:
        await service.repo.set_grant(owner, task_id, None)
    except (TaskNotFound, TaskConflict) as exc:
        raise worker_error(exc) from exc
    return Response(status_code=204)


@router.get("/{task_id}/artifacts")
@require_permission("threads", "read")
async def list_worker_artifacts(task_id: str, request: Request, limit: int = Query(100, ge=1, le=100), offset: int = Query(0, ge=0, le=2**63 - 1)):
    service, owner, _runs = worker_context(request)
    try:
        return await service.repo.list_artifacts(owner, task_id, limit=limit, offset=offset)
    except TaskNotFound as exc:
        raise HTTPException(404, "Task not found") from exc


@router.get("/{task_id}/artifacts/{artifact_id}")
@require_permission("threads", "read")
async def download_worker_artifact(task_id: str, artifact_id: str, request: Request, download: bool = Query(default=True)):
    from app.gateway.routers.artifacts import _build_content_disposition
    from app.gateway.routers.project_documents import _is_inline_viewable_mime_type

    service, owner, _runs = worker_context(request)
    try:
        path, content = await service.repo.read_artifact(owner, task_id, artifact_id)
    except TaskNotFound as exc:
        raise HTTPException(404, "Artifact not found") from exc
    guessed_type = None
    if not download:
        guessed_type, _ = await run_file_io(mimetypes.guess_type, path)
    media_type = guessed_type or "application/octet-stream"
    inline = not download and (_is_inline_viewable_mime_type(media_type) or media_type == "application/json")
    headers = {
        "Content-Disposition": _build_content_disposition("inline" if inline else "attachment", PurePosixPath(path).name),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if inline:
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'; base-uri 'none'; form-action 'none'"
    return Response(content, media_type=media_type if inline else "application/octet-stream", headers=headers)
