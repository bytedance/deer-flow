from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import AwareDatetime, BaseModel, Field

from app.channels.capabilities import supports_proactive_group_notifications
from app.channels.notification_groups import is_notification_group
from app.gateway.authz import require_permission
from app.gateway.deps import (
    get_config,
    get_optional_user_from_request,
    get_scheduled_task_event_repo,
    get_scheduled_task_repo,
    get_scheduled_task_run_repo,
    get_scheduled_task_service,
    get_thread_store,
    get_user_repository,
    is_scheduler_running,
    require_admin_user,
)
from app.gateway.lifecycle import ServiceDrainingError
from app.gateway.routers.auth import require_session_source
from app.gateway.scheduled_task_errors import active_occurrence_error, active_occurrence_message, repository_error, scheduler_error
from app.gateway.scheduled_task_validation import (
    as_utc_datetime,
    expected_schedule_for_update,
    prepare_resume_updates,
    resolve_local_datetime,
    validate_scheduled_task_create,
    validate_scheduled_task_update,
)
from app.scheduler.service import TASK_CHANGED_ERROR
from deerflow.config.agents_config import AGENT_NAME_PATTERN, load_agent_config
from deerflow.persistence.scheduled_tasks import ActiveScheduledTaskMutationConflict, ScheduledTaskQuotaExceeded
from deerflow.persistence.scheduled_tasks.model import ScheduledTaskRunStatus
from deerflow.runtime import RunAdmissionClosedError
from deerflow.scheduler.host_notes import RUN_ERROR_DELETED_WHILE_QUEUED, RUN_ERROR_PAUSED_WHILE_QUEUED
from deerflow.scheduler.schedules import (
    next_run_at as compute_next_run_at,
)
from deerflow.scheduler.schedules import (
    normalize_cron_expression,
    resolve_timezone,
    validate_timezone,
)
from deerflow.trace_context import get_current_trace_id
from deerflow.utils.thread_id import ThreadId

logger = logging.getLogger(__name__)

_DEFAULT_ASSISTANT_ID = "lead_agent"

# Kept under its historical name; the coded wrapper is active_occurrence_error.
_active_occurrence_conflict_detail = active_occurrence_message


def _authentication_required() -> HTTPException:
    return scheduler_error(401, "authentication_required", "Authentication required")


def _task_not_found() -> HTTPException:
    return scheduler_error(404, "task_not_found", "Scheduled task not found")


async def _audit_owner_selection(request: Request) -> AsyncIterator[None]:
    if "owner_user_id" not in request.query_params:
        yield
        return

    endpoint = request.scope["endpoint"]
    status = None
    try:
        # An unsupported selector on a mutation must never silently act on the caller's own task.
        if endpoint not in (list_scheduled_tasks, get_scheduled_task, pause_scheduled_task):
            raise scheduler_error(422, "invalid_request", "This operation does not accept owner_user_id")
        yield
        status = 200
    except HTTPException as exc:
        status = exc.status_code
        raise
    finally:
        logger.info(
            "Scheduled task owner selection action=%s actor=%s owner=%s task=%r status=%s pause_committed=%s trace=%r",
            endpoint.__name__,
            getattr(getattr(request.state, "user", None), "id", None),
            getattr(request.state, "scheduled_task_owner_id", None),
            request.path_params.get("task_id", "")[:128],
            status or "incomplete",
            getattr(request.state, "scheduled_task_pause_committed", False),
            get_current_trace_id(),
        )


router = APIRouter(prefix="/api", tags=["scheduled-tasks"], dependencies=[Depends(_audit_owner_selection)])


async def _task_owner_id(request: Request, owner_user_id: str | None) -> str | None:
    if owner_user_id is None:
        user = await get_optional_user_from_request(request)
        return str(user.id) if user is not None else None

    require_session_source(request)
    await require_admin_user(request, detail="Selecting a scheduled task owner requires an administrator")
    if len(request.query_params.getlist("owner_user_id")) != 1:
        raise scheduler_error(422, "invalid_request", "Provide exactly one owner_user_id")
    try:
        owner_id = str(uuid.UUID(owner_user_id))
    except ValueError:
        raise scheduler_error(422, "invalid_request", "owner_user_id must be a user UUID") from None

    request.state.scheduled_task_owner_id = owner_id
    try:
        owner = await get_user_repository().get_user_by_id(owner_id)
    except Exception:
        logger.exception("Scheduled task owner lookup failed")
        raise scheduler_error(503, "scheduler_unavailable", "User lookup is unavailable") from None
    if owner is None:
        raise _task_not_found()
    return owner_id


def _admin_task_summary(task: dict[str, Any], active_status: str | None) -> dict[str, Any]:
    # Allowlist fields so new owner-private task data cannot enter the management response.
    return {"id": task["id"], "title": task["title"], "status": task["status"], "next_run_at": task.get("next_run_at"), "active_run_status": active_status}


async def resolve_scheduled_task_assistant_id(raw: str | None, *, user_id: str) -> str:
    """Return a stored assistant id, defaulting to lead_agent.

    Custom names are normalized the same way IM/run creation already does
    (lowercase, underscore to hyphen) and must exist for this owner.
    """
    if raw is None:
        return _DEFAULT_ASSISTANT_ID
    value = raw.strip()
    if not value:
        raise scheduler_error(422, "invalid_assistant", "assistant_id must not be empty")
    normalized = value.lower().replace("_", "-")
    if normalized == _DEFAULT_ASSISTANT_ID.replace("_", "-"):
        return _DEFAULT_ASSISTANT_ID
    if not AGENT_NAME_PATTERN.fullmatch(normalized):
        raise scheduler_error(
            422,
            "invalid_assistant",
            f"Invalid assistant_id {raw!r}. Use 'lead_agent' or a custom agent name containing only letters, digits, and hyphens.",
        )
    try:
        config = await asyncio.to_thread(load_agent_config, normalized, user_id=user_id)
    except FileNotFoundError as exc:
        raise scheduler_error(422, "unknown_assistant", f"Unknown assistant_id {raw!r}") from exc
    except ValueError as exc:
        # The store's parse error names the config file's host path.
        logger.warning("Failed to load agent config for assistant_id %r: %s", raw, exc)
        raise scheduler_error(422, "invalid_assistant", f"Agent config for assistant_id {raw!r} could not be loaded") from exc
    if config is None:
        raise scheduler_error(422, "unknown_assistant", f"Unknown assistant_id {raw!r}")
    return normalized


async def _ensure_task_mutable(task: dict[str, Any], repo) -> None:
    if task.get("status") == "running":
        raise scheduler_error(409, "task_running", "Scheduled task is currently running; retry after the active execution finishes")
    active_status = await repo.get_active_run_status(task["id"])
    if active_status is not None:
        raise active_occurrence_error(active_status)


def _local_times(task: dict[str, Any]) -> dict[str, str]:
    """Project the stored instants, even when today's rules would schedule them differently."""
    try:
        zone = resolve_timezone(task.get("timezone"))
    except ValueError:
        return {}
    result = {}
    instants = {key: task.get(key) for key in ("next_run_at", "end_at")}
    spec = task.get("schedule_spec")
    if task.get("schedule_type") == "once" and instants["next_run_at"] is None and isinstance(spec, dict):
        # Dispatch clears the cursor. Only an explicit run_at still names an
        # instant. Never reinterpret a historical wall time under new rules.
        instants["run_at"] = spec.get("run_at")
    for key, value in instants.items():
        try:
            if key == "run_at":
                instant = datetime.fromisoformat(value) if isinstance(value, str) else None
            else:
                instant = as_utc_datetime(value)
            if instant is not None and instant.tzinfo is not None:
                result[key] = instant.astimezone(zone).isoformat()
        except (ValueError, OverflowError):
            # A legacy value outside the local calendar range must not hide the task.
            continue
    return result


async def _with_run_state(repo, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add ``automatic_runs_used`` and ``active_run_status`` (one query each)."""
    ids = [task["id"] for task in tasks]
    used = await repo.automatic_runs_used_for(ids)
    active = await repo.active_run_status_for(ids)

    def project() -> list[dict[str, Any]]:
        return [{**task, "local_times": _local_times(task), "automatic_runs_used": used.get(task["id"], 0), "active_run_status": active.get(task["id"])} for task in tasks]

    # ZoneInfo can read files on a cache miss. Project the whole page off-loop.
    return await asyncio.to_thread(project)


async def _task_response(repo, task: dict[str, Any], *, summary: bool = False) -> dict[str, Any]:
    if summary:
        return _admin_task_summary(task, await repo.get_active_run_status(task["id"]))
    used = await repo.automatic_runs_used_for([task["id"]])
    return {**task, "local_times": await asyncio.to_thread(_local_times, task), "automatic_runs_used": used.get(task["id"], 0), "active_run_status": await repo.get_active_run_status(task["id"])}


async def _validate_notification_group(request: Request, connection_id: str | None, *, user_id: str) -> str | None:
    """Resolve an explicitly selected group without changing personal delivery."""
    if connection_id is None:
        return None
    if not connection_id.strip() or len(connection_id) > 64:
        raise scheduler_error(422, "invalid_notification_group", "Select a connected notification group belonging to this user")

    # Reuse the connection UI's current config and owner-scoped repository.
    # Keep this REST-only: the conversation scheduling tools have no group field.
    from app.gateway.routers import channel_connections

    try:
        config = await channel_connections._get_channel_connections_config(request)
        connections = await channel_connections._get_repository(request, config).list_connections(user_id) if config.enabled else []
    except Exception as exc:
        raise scheduler_error(503, "scheduler_unavailable", "Notification group lookup is unavailable; retry later") from exc
    if not isinstance(connections, list):
        raise scheduler_error(503, "scheduler_unavailable", "Notification group lookup is unavailable; retry later")
    for connection in connections:
        if not isinstance(connection, dict) or connection.get("id") != connection_id or connection.get("owner_user_id") != user_id:
            continue
        provider = connection.get("provider")
        if (
            isinstance(provider, str)
            and supports_proactive_group_notifications(provider)
            and is_notification_group(
                provider=provider,
                status=connection.get("status"),
                workspace_id=connection.get("workspace_id"),
                metadata=connection.get("metadata"),
            )
        ):
            return connection_id
    raise scheduler_error(422, "invalid_notification_group", "Select a connected notification group belonging to this user")


class ScheduledTaskCreateRequest(BaseModel):
    # Types only: value rules (max_runs >= 1, lengths, end-time rules) raise
    # coded errors from the shared validation, never a FastAPI list detail.
    thread_id: ThreadId | None = None
    context_mode: str = "fresh_thread_per_run"
    assistant_id: str | None = Field(default=None, min_length=1)
    subagent_enabled: bool = False
    title: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    schedule_type: str
    schedule_spec: dict[str, Any]
    timezone: str
    expected_next_run_at: AwareDatetime | None = None
    goal_objective: str | None = None
    # ``bool`` stays a bool here (not 1) so validation can reject it.
    max_runs: int | bool | None = None
    # Naive = wall-clock time in the task's timezone.
    end_at: datetime | None = None
    # The user's "stop when ..." rule, stored in its own column.
    stop_condition: str | None = None
    notification_group_connection_id: str | None = None


class ScheduledTaskUpdateRequest(BaseModel):
    expected_updated_at: AwareDatetime | None = None
    expected_next_run_at: AwareDatetime | None = None
    context_mode: str | None = None
    thread_id: ThreadId | None = None
    assistant_id: str | None = Field(default=None, min_length=1)
    subagent_enabled: bool | None = None
    title: str | None = Field(default=None, min_length=1)
    prompt: str | None = Field(default=None, min_length=1)
    # Allowed; when it changes, schedule_spec is required.
    schedule_type: str | None = None
    schedule_spec: dict[str, Any] | None = None
    timezone: str | None = None
    # Sent as null, these four clear the field (model_fields_set).
    goal_objective: str | None = None
    max_runs: int | bool | None = None
    end_at: datetime | None = None
    stop_condition: str | None = None
    notification_group_connection_id: str | None = None


class ScheduledTaskResumeRequest(BaseModel):
    """Optional renewal sent with Resume; a field sent as null clears that cap."""

    expected_updated_at: AwareDatetime | None = None
    max_runs: int | bool | None = None
    end_at: datetime | None = None


def _check_expected_time(expected: datetime | None, actual: datetime | str | None) -> None:
    if expected is not None and expected != as_utc_datetime(actual):
        raise scheduler_error(409, "task_changed", "The task or its preview changed. Refresh and try again.")


class TimePreviewRequest(BaseModel):
    time: str = Field(min_length=1, max_length=64)
    timezone: str = Field(min_length=1, max_length=128)


class CronPreviewRequest(BaseModel):
    cron: str = Field(min_length=1)
    timezone: str = Field(min_length=1, max_length=128)
    count: int = Field(default=5, ge=1, le=10, strict=True)
    start_at: AwareDatetime | None = None


class CronPreviewOccurrence(BaseModel):
    run_at: datetime
    local_time: datetime


class CronPreviewResponse(BaseModel):
    cron: str
    timezone: str
    start_at: datetime
    occurrences: list[CronPreviewOccurrence]


def _preview_time(body: TimePreviewRequest) -> CronPreviewOccurrence:
    try:
        zone = ZoneInfo(validate_timezone(body.timezone))
    except ValueError as exc:
        raise scheduler_error(422, "invalid_timezone", str(exc)) from exc
    try:
        instant = resolve_local_datetime(datetime.fromisoformat(body.time), body.timezone)
        return CronPreviewOccurrence(run_at=instant, local_time=instant.astimezone(zone))
    except (ValueError, OverflowError) as exc:
        raise scheduler_error(422, "invalid_schedule", f"Cannot preview time: {exc}") from exc


@router.post("/scheduled-tasks/preview-time", response_model=CronPreviewOccurrence)
@require_permission("threads", "read")
async def preview_schedule_time(request: Request, body: TimePreviewRequest):
    """Resolve a one-time run or cutoff with the same gap and fold policy as admission."""
    if await get_optional_user_from_request(request) is None:
        raise _authentication_required()
    return await asyncio.to_thread(_preview_time, body)


def _preview_cron(body: CronPreviewRequest, reference: datetime) -> CronPreviewResponse:
    """Calculate advisory occurrences with the same semantics as scheduling."""
    try:
        cron = normalize_cron_expression(body.cron)
        zone = ZoneInfo(validate_timezone(body.timezone))
        reference = reference.astimezone(UTC)
        cursor = reference
        occurrences = []
        for _ in range(body.count):
            upcoming = compute_next_run_at("cron", {"cron": cron}, body.timezone, now=cursor)
            if upcoming is None or upcoming <= cursor:
                raise ValueError("Cron expression did not produce a future occurrence")
            occurrences.append(CronPreviewOccurrence(run_at=upcoming, local_time=upcoming.astimezone(zone)))
            cursor = upcoming
    except (ValueError, OverflowError) as exc:
        raise scheduler_error(422, "invalid_schedule", f"Cannot preview cron schedule: {exc}") from exc
    return CronPreviewResponse(cron=cron, timezone=body.timezone, start_at=reference, occurrences=occurrences)


@router.post("/scheduled-tasks/preview-cron", response_model=CronPreviewResponse)
@require_permission("threads", "read")
async def preview_cron_schedule(request: Request, body: CronPreviewRequest):
    """Preview future cron instants without creating or dispatching a task."""
    user = await get_optional_user_from_request(request)
    if user is None:
        raise _authentication_required()
    reference = body.start_at if body.start_at is not None else datetime.now(UTC)
    return await asyncio.to_thread(_preview_cron, body, reference)


@router.get("/scheduled-tasks")
@require_permission("threads", "read")
async def list_scheduled_tasks(request: Request, owner_user_id: str | None = None):
    """List personal tasks, or task summaries for the owner selected by an administrator."""
    owner_id = await _task_owner_id(request, owner_user_id)
    repo = get_scheduled_task_repo(request)
    if owner_id is None:
        return []
    if owner_user_id is not None:
        tasks = await repo.list_by_user(owner_id, include_latest_occurrence=False)
        active = await repo.active_run_status_for([task["id"] for task in tasks])
        return [_admin_task_summary(task, active.get(task["id"])) for task in tasks]
    try:
        include_latest_occurrence = (await asyncio.to_thread(get_config)).sidebar_run_status
    except Exception:
        logger.warning("Could not load sidebar run status configuration", exc_info=True)
        include_latest_occurrence = False
    return await _with_run_state(repo, await repo.list_by_user(owner_id, include_latest_occurrence=include_latest_occurrence))


@router.post("/scheduled-tasks")
@require_permission("threads", "write")
@require_permission("runs", "create")
async def create_scheduled_task(request: Request, body: ScheduledTaskCreateRequest):
    """Create a task (also used by the page's Duplicate)."""
    config = await asyncio.to_thread(get_config)
    repo = get_scheduled_task_repo(request)
    thread_store = get_thread_store(request)
    user = await get_optional_user_from_request(request)
    if user is None:
        raise _authentication_required()
    definition = await validate_scheduled_task_create(
        body,
        user_id=str(user.id),
        thread_store=thread_store,
        scheduler_config=config.scheduler,
        assistant_resolver=resolve_scheduled_task_assistant_id,
        now=datetime.now(UTC),
    )
    _check_expected_time(body.expected_next_run_at, definition["next_run_at"])
    definition["notification_group_connection_id"] = await _validate_notification_group(request, body.notification_group_connection_id, user_id=str(user.id))
    # After validation, so a bad request still reports what to fix: a task
    # created while this process's poller is off would silently never run.
    if not is_scheduler_running(request):
        raise scheduler_error(
            409,
            "scheduler_not_running",
            "The scheduler is not running in this Gateway process, so a new task would not run on schedule. Check the scheduler configuration and Gateway logs.",
        )
    try:
        created = await repo.create(
            task_id=f"task-{uuid.uuid4().hex}",
            user_id=str(user.id),
            subagent_enabled=body.subagent_enabled,
            **definition,
        )
    except ValueError as exc:
        raise repository_error(exc) from exc
    return await _task_response(repo, created)


@router.get("/scheduled-tasks/{task_id}")
@require_permission("threads", "read")
async def get_scheduled_task(task_id: str, request: Request, owner_user_id: str | None = None):
    """Get a personal task, or its management summary when an administrator selects its owner."""
    owner_id = await _task_owner_id(request, owner_user_id)
    repo = get_scheduled_task_repo(request)
    if owner_id is None:
        raise _authentication_required()
    task = await repo.get(task_id, user_id=owner_id)
    if task is None:
        raise _task_not_found()
    return await _task_response(repo, task, summary=owner_user_id is not None)


@router.patch("/scheduled-tasks/{task_id}")
@require_permission("threads", "write")
@require_permission("runs", "create")
async def update_scheduled_task(task_id: str, request: Request, body: ScheduledTaskUpdateRequest):
    """Edit a task; null clears goal_objective, max_runs, end_at and stop_condition.

    A schedule change on a finished task re-arms it (then its safety cap is
    checked); changing only the limits of a finished task leaves it finished,
    since reactivating is an explicit Resume.
    """
    config = await asyncio.to_thread(get_config)
    repo = get_scheduled_task_repo(request)
    user = await get_optional_user_from_request(request)
    if user is None:
        raise _authentication_required()
    existing = await repo.get(task_id, user_id=str(user.id), for_schedule_change=True)
    if existing is None:
        raise _task_not_found()
    await _ensure_task_mutable(existing, repo)
    used = (await repo.automatic_runs_used_for([task_id])).get(task_id, 0)
    _check_expected_time(body.expected_updated_at, existing.get("updated_at"))
    fields = body.model_dump(exclude_unset=True, exclude={"expected_updated_at", "expected_next_run_at"})
    # Group destination edits are independent of schedule/goal lifecycle rules.
    fields.pop("notification_group_connection_id", None)
    # Only a reused conversation needs the thread store (access check).
    reuses_thread = (fields.get("context_mode") or existing["context_mode"]) == "reuse_thread"
    updates = await validate_scheduled_task_update(
        existing,
        fields,
        user_id=str(user.id),
        thread_store=get_thread_store(request) if reuses_thread else None,
        scheduler_config=config.scheduler,
        assistant_resolver=resolve_scheduled_task_assistant_id,
        used=used,
        now=datetime.now(UTC),
    )
    _check_expected_time(body.expected_next_run_at, updates.get("next_run_at", existing.get("next_run_at")))
    if "notification_group_connection_id" in body.model_fields_set:
        updates["notification_group_connection_id"] = await _validate_notification_group(request, body.notification_group_connection_id, user_id=str(user.id))
    try:
        updated = await repo.update(
            task_id,
            user_id=str(user.id),
            updates=updates,
            require_mutable=True,
            expected_schedule=expected_schedule_for_update(existing, updates),
            expected_updated_at=body.expected_updated_at,
            # A recalculated preview describes the new schedule. Its old
            # inputs are already protected by expected_schedule.
            expected_next_run_at=body.expected_next_run_at if "next_run_at" not in updates else None,
        )
    except (ActiveScheduledTaskMutationConflict, ValueError) as exc:
        raise repository_error(exc) from exc
    if updated is None:
        raise _task_not_found()
    return await _task_response(repo, updated)


@router.post("/scheduled-tasks/{task_id}/pause")
@require_permission("threads", "write")
async def pause_scheduled_task(task_id: str, request: Request, owner_user_id: str | None = None):
    """Pause a personal task, or pause it on behalf of its explicitly selected owner."""
    owner_id = await _task_owner_id(request, owner_user_id)
    repo = get_scheduled_task_repo(request)
    if owner_id is None:
        raise _authentication_required()
    existing = await repo.get(task_id, user_id=owner_id)
    if existing is None:
        raise _task_not_found()
    if existing.get("status") == "running":
        raise scheduler_error(409, "task_running", "Scheduled task is currently running; retry after the active execution finishes")
    try:
        result = await repo.pause_with_queue_cancellation(
            task_id,
            user_id=owner_id,
            error=RUN_ERROR_PAUSED_WHILE_QUEUED,
            now=datetime.now(UTC),
        )
    except ScheduledTaskQuotaExceeded as exc:
        raise repository_error(exc) from exc
    if result == "not_found":
        raise _task_not_found()
    if result == "executing":
        raise scheduler_error(409, "task_running", "Scheduled task is already launching or running; retry after the active execution finishes")
    if result == "finished":
        raise scheduler_error(409, "task_finished", "Scheduled task has finished; resume it to run again")
    if owner_user_id is not None:
        request.state.scheduled_task_pause_committed = True
    paused = await repo.get(task_id, user_id=owner_id)
    if paused is None:
        raise _task_not_found()
    return await _task_response(repo, paused, summary=owner_user_id is not None)


@router.post("/scheduled-tasks/{task_id}/resume")
@require_permission("threads", "write")
@require_permission("runs", "create")
async def resume_scheduled_task(task_id: str, request: Request, body: ScheduledTaskResumeRequest | None = None):
    """Resume a paused or finished task, optionally renewing its safety cap.

    The next run is computed from now (no catch-up run); the unmet streak is
    kept. A body field sent as null clears that cap. Resuming an active task
    changes nothing.
    """
    repo = get_scheduled_task_repo(request)
    user = await get_optional_user_from_request(request)
    if user is None:
        raise _authentication_required()
    existing = await repo.get(task_id, user_id=str(user.id), for_schedule_change=True)
    if existing is None:
        raise _task_not_found()
    await _ensure_task_mutable(existing, repo)
    if body is not None:
        _check_expected_time(body.expected_updated_at, existing.get("updated_at"))
    if existing.get("status") == "enabled":
        return await _task_response(repo, existing)
    used = (await repo.automatic_runs_used_for([task_id])).get(task_id, 0)
    renewal = body.model_dump(exclude_unset=True, exclude={"expected_updated_at"}) if body is not None else {}
    updates = await asyncio.to_thread(prepare_resume_updates, existing, renewal, used=used, now=datetime.now(UTC))
    try:
        updated = await repo.update(
            task_id,
            user_id=str(user.id),
            updates=updates,
            require_mutable=True,
            expected_schedule=existing,
            expected_updated_at=body.expected_updated_at if body is not None else None,
        )
    except (ActiveScheduledTaskMutationConflict, ValueError) as exc:
        raise repository_error(exc) from exc
    if updated is None:
        raise _task_not_found()
    return await _task_response(repo, updated)


@router.post("/scheduled-tasks/{task_id}/trigger")
@require_permission("threads", "write")
@require_permission("runs", "create")
async def trigger_scheduled_task(task_id: str, request: Request):
    """Start one trial run now; ``existing`` means a run was already waiting."""
    repo = get_scheduled_task_repo(request)
    service = get_scheduled_task_service(request)
    user = await get_optional_user_from_request(request)
    if user is None:
        raise _authentication_required()
    task = await repo.get(task_id, user_id=str(user.id))
    if task is None:
        raise _task_not_found()
    state = getattr(getattr(request, "app", None), "state", None)
    manager = getattr(state, "run_manager", None)
    if manager is not None and manager.is_draining:
        raise ServiceDrainingError()
    hold_admission = getattr(manager, "hold_admission", None)
    admission = {"admission": hold_admission} if callable(hold_admission) else {}
    try:
        result = await service.dispatch_task(task, now=datetime.now(UTC), trigger="manual", **admission)
    except RunAdmissionClosedError as exc:
        raise ServiceDrainingError() from exc
    outcome = result.get("outcome")
    if outcome == "not_found":
        raise scheduler_error(404, "task_not_found", result.get("error") or "Scheduled task not found")
    if outcome == "conflict":
        error = result.get("error") or "Scheduled task trigger conflicted with an active run"
        raise scheduler_error(409, "task_changed" if error == TASK_CHANGED_ERROR else "task_running", error)
    if outcome == "failed":
        raise scheduler_error(502, "trigger_failed", result.get("error") or "Scheduled task trigger failed")
    return {"id": task_id, "triggered": True, "outcome": outcome, "existing": bool(result.get("existing")), "thread_id": result.get("thread_id")}


@router.delete("/scheduled-tasks/{task_id}")
@require_permission("threads", "write")
async def delete_scheduled_task(task_id: str, request: Request):
    repo = get_scheduled_task_repo(request)
    user = await get_optional_user_from_request(request)
    if user is None:
        raise _authentication_required()
    result = await repo.delete_with_queue_cancellation(
        task_id,
        user_id=str(user.id),
        error=RUN_ERROR_DELETED_WHILE_QUEUED,
        now=datetime.now(UTC),
    )
    if result == "not_found":
        raise _task_not_found()
    if result == "executing":
        raise scheduler_error(409, "task_running", "Scheduled task is already launching or running; retry after the active execution finishes")
    return {"id": task_id, "deleted": True}


@router.get("/scheduled-tasks/{task_id}/runs")
@require_permission("threads", "read")
async def list_scheduled_task_runs(
    task_id: str,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    status: ScheduledTaskRunStatus | None = None,
):
    """Run history, newest first, with run numbers, token totals and summaries."""
    task_repo = get_scheduled_task_repo(request)
    run_repo = get_scheduled_task_run_repo(request)
    user = await get_optional_user_from_request(request)
    if user is None:
        raise _authentication_required()
    task = await task_repo.get(task_id, user_id=str(user.id))
    if task is None:
        raise _task_not_found()
    return await run_repo.list_by_task(task_id, limit=limit, offset=offset, status=status)


@router.get("/threads/{thread_id}/scheduled-tasks")
@require_permission("threads", "read", owner_check=True)
async def list_thread_scheduled_tasks(thread_id: ThreadId, request: Request):
    """Tasks created in, running in, or run by this conversation (``thread_relation``)."""
    repo = get_scheduled_task_repo(request)
    user = await get_optional_user_from_request(request)
    if user is None:
        raise _authentication_required()
    return await _with_run_state(repo, await repo.list_by_user_and_thread(str(user.id), thread_id))


@router.get("/threads/{thread_id}/scheduled-task-events")
@require_permission("threads", "read", owner_check=True)
async def list_thread_scheduled_task_events(thread_id: ThreadId, request: Request, limit: int = Query(default=50, ge=1, le=200)):
    """Lifecycle events of the caller's tasks for this originating chat, oldest first.

    Each row is one line in the chat ("Paused by agent", "Auto-paused",
    "Finished"). Rows outlive their task (they carry a title snapshot), so
    this route does not look the task up. IDs are for links only.
    """
    repo = get_scheduled_task_event_repo(request)
    user = await get_optional_user_from_request(request)
    if user is None:
        raise _authentication_required()
    return {"events": await repo.list_for_thread(user_id=str(user.id), thread_id=thread_id, limit=limit)}
