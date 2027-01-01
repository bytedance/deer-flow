import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio
from _router_auth_helpers import call_unwrapped, make_authed_test_app
from _scheduled_rows import create_task, occurrence
from fastapi import HTTPException

from app.gateway.auth.models import User
from app.gateway.auth.repositories.sqlite import SQLiteUserRepository
from app.gateway.auth_disabled import AUTH_SOURCE_AUTH_DISABLED, AUTH_SOURCE_INTERNAL, AUTH_SOURCE_PAT, AUTH_SOURCE_SESSION
from app.gateway.routers import scheduled_tasks
from app.scheduler.service import ScheduledTaskService
from deerflow.config.database_config import DatabaseConfig
from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
from deerflow.persistence.scheduled_task_runs import ScheduledTaskRunRepository
from deerflow.persistence.scheduled_task_runs.finalization import AGENT_STOP_LAST_ERROR_PREFIX
from deerflow.persistence.scheduled_tasks import ScheduledTaskRepository
from deerflow.persistence.scheduled_tasks.model import ScheduledTaskRow
from deerflow.scheduler import schedules


@pytest.fixture(autouse=True)
def scheduler_running(monkeypatch):
    """Creation requires this process's poller (409 scheduler_not_running otherwise)."""
    monkeypatch.setattr(scheduled_tasks, "is_scheduler_running", lambda _request: True)


@pytest.mark.parametrize(
    "model",
    [
        scheduled_tasks.ScheduledTaskCreateRequest,
        scheduled_tasks.ScheduledTaskUpdateRequest,
    ],
)
@pytest.mark.parametrize("thread_id", ["", "thread.with.dot", "../escape", "x" * 65])
def test_scheduled_task_models_reject_invalid_thread_ids(model, thread_id):
    from pydantic import ValidationError

    kwargs = {"thread_id": thread_id}
    if model is scheduled_tasks.ScheduledTaskCreateRequest:
        kwargs.update(
            title="Task",
            prompt="Prompt",
            schedule_type="cron",
            schedule_spec={"cron": "0 * * * *"},
            timezone="UTC",
        )

    with pytest.raises(ValidationError):
        model(**kwargs)


@pytest.mark.parametrize(
    ("status", "offers_pause_cancellation"),
    [
        ("queued", True),
        ("launching", False),
        ("running", False),
    ],
)
def test_active_occurrence_conflict_detail_only_offers_pause_for_queued(status, offers_pause_cancellation):
    detail = scheduled_tasks._active_occurrence_conflict_detail(status)

    assert f"active {status} occurrence" in detail
    assert ("cancel the queued occurrence by pausing the task" in detail) is offers_pause_cancellation


class _Repo:
    def __init__(self) -> None:
        self.created = []
        self.items = {}
        self.active_status = None
        self.cancelled_queue = False

    async def list_by_user(self, user_id: str):
        return [item for item in self.items.values() if item["user_id"] == user_id]

    async def list_by_user_and_thread(self, user_id: str, thread_id: str):
        return [item for item in self.items.values() if item["user_id"] == user_id and item["thread_id"] == thread_id]

    async def create(self, **kwargs):
        item = {
            "id": kwargs["task_id"],
            "user_id": kwargs["user_id"],
            "thread_id": kwargs["thread_id"],
            "context_mode": kwargs["context_mode"],
            "assistant_id": kwargs.get("assistant_id"),
            "title": kwargs["title"],
            "prompt": kwargs["prompt"],
            "schedule_type": kwargs["schedule_type"],
            "schedule_spec": kwargs["schedule_spec"],
            "timezone": kwargs["timezone"],
            "status": "enabled",
            "next_run_at": kwargs["next_run_at"],
        }
        self.items[item["id"]] = item
        self.created.append(item)
        return item

    async def get(self, task_id: str, *, user_id: str, for_schedule_change: bool = False):
        item = self.items.get(task_id)
        if item is None or item["user_id"] != user_id:
            return None
        return item

    async def update(self, task_id: str, *, user_id: str, updates, require_mutable: bool = False, expected_schedule=None, expected_updated_at=None, expected_next_run_at=None):
        item = await self.get(task_id, user_id=user_id)
        if item is None:
            return None
        item.update(updates)
        return item

    async def get_active_run_status(self, task_id: str):
        return self.active_status

    async def active_run_status_for(self, task_ids):
        return {task_id: self.active_status for task_id in task_ids if self.active_status is not None}

    async def automatic_runs_used_for(self, task_ids):
        return {task_id: 0 for task_id in task_ids}

    async def pause_with_queue_cancellation(self, task_id: str, *, user_id: str, **_kwargs):
        item = await self.get(task_id, user_id=user_id)
        if item is None:
            return "not_found"
        if self.active_status in {"launching", "running"}:
            return "executing"
        if self.active_status == "queued":
            self.cancelled_queue = True
            self.active_status = None
        item["status"] = "paused"
        return "paused"

    async def delete_with_queue_cancellation(self, task_id: str, *, user_id: str, **_kwargs):
        item = await self.get(task_id, user_id=user_id)
        if item is None:
            return "not_found"
        if self.active_status in {"launching", "running"}:
            return "executing"
        if self.active_status == "queued":
            self.cancelled_queue = True
            self.active_status = None
        self.items.pop(task_id, None)
        return "deleted"

    async def list_by_task(self, task_id: str):
        return []


class _Service:
    def __init__(self) -> None:
        self.calls = []
        self.result = {"outcome": "launched"}

    async def dispatch_task(self, task, *, now, trigger):
        self.calls.append((task, now, trigger))
        return self.result


class _RunStore:
    def __init__(self, runs):
        self.runs = runs

    async def get(self, run_id: str, *, user_id: str):
        run = self.runs.get(run_id)
        if run is None or run.get("user_id") != user_id:
            return None
        return run


class _Config:
    sidebar_run_status = False

    def __init__(self, min_once_delay_seconds: int = 60) -> None:
        self.scheduler = SimpleNamespace(min_once_delay_seconds=min_once_delay_seconds)


@pytest.mark.asyncio
async def test_create_scheduled_task_uses_repo(fixed_schedule_clock):
    repo = _Repo()
    request = SimpleNamespace()
    body = scheduled_tasks.ScheduledTaskCreateRequest(
        thread_id="thread-1",
        title="Daily summary",
        prompt="Summarize thread",
        schedule_type="once",
        schedule_spec={"run_at": "2027-01-01T01:00:00+00:00"},
        timezone="UTC",
    )

    user = SimpleNamespace(id="user-1")
    thread_store = SimpleNamespace(check_access=AsyncMock(return_value=True))
    config = _Config()

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_thread_store = scheduled_tasks.get_thread_store
    old_config = scheduled_tasks.get_config
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_thread_store = lambda _request: thread_store
        scheduled_tasks.get_config = lambda: config
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        created = await call_unwrapped(
            scheduled_tasks.create_scheduled_task,
            request=request,
            body=body,
        )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_thread_store = old_thread_store
        scheduled_tasks.get_config = old_config
        scheduled_tasks.get_optional_user_from_request = old_user

    assert created["title"] == "Daily summary"
    assert created["user_id"] == "user-1"
    assert created["assistant_id"] == "lead_agent"
    assert created["next_run_at"] == datetime(2027, 1, 1, 1, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_create_fresh_thread_task_does_not_require_thread_id():
    repo = _Repo()
    request = SimpleNamespace()
    body = scheduled_tasks.ScheduledTaskCreateRequest(
        context_mode="fresh_thread_per_run",
        thread_id=None,
        title="Fresh task",
        prompt="Run in fresh thread",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
    )

    user = SimpleNamespace(id="user-1")
    thread_store = SimpleNamespace(check_access=AsyncMock(return_value=True))
    config = _Config()

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_thread_store = scheduled_tasks.get_thread_store
    old_config = scheduled_tasks.get_config
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_thread_store = lambda _request: thread_store
        scheduled_tasks.get_config = lambda: config
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        created = await call_unwrapped(
            scheduled_tasks.create_scheduled_task,
            request=request,
            body=body,
        )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_thread_store = old_thread_store
        scheduled_tasks.get_config = old_config
        scheduled_tasks.get_optional_user_from_request = old_user

    assert created["context_mode"] == "fresh_thread_per_run"
    assert created["thread_id"] is None


@pytest.mark.asyncio
async def test_trigger_scheduled_task_dispatches_manual_run():
    repo = _Repo()
    service = _Service()
    task = await repo.create(
        task_id="task-1",
        user_id="user-1",
        thread_id="thread-1",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Daily summary",
        prompt="Summarize thread",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_service = scheduled_tasks.get_scheduled_task_service
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_scheduled_task_service = lambda _request: service
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        result = await call_unwrapped(
            scheduled_tasks.trigger_scheduled_task,
            task_id=task["id"],
            request=request,
        )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_scheduled_task_service = old_service
        scheduled_tasks.get_optional_user_from_request = old_user

    assert result == {"id": "task-1", "triggered": True, "outcome": "launched", "existing": False, "thread_id": None}
    assert len(service.calls) == 1
    assert service.calls[0][2] == "manual"


@pytest.mark.asyncio
async def test_trigger_scheduled_task_returns_conflict_when_dispatch_conflicts():
    repo = _Repo()
    service = _Service()
    service.result = {"outcome": "conflict", "error": "Thread thread-1 already has an active run"}
    task = await repo.create(
        task_id="task-1",
        user_id="user-1",
        thread_id="thread-1",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Daily summary",
        prompt="Summarize thread",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_service = scheduled_tasks.get_scheduled_task_service
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_scheduled_task_service = lambda _request: service
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        with pytest.raises(Exception) as exc_info:
            await call_unwrapped(
                scheduled_tasks.trigger_scheduled_task,
                task_id=task["id"],
                request=request,
            )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_scheduled_task_service = old_service
        scheduled_tasks.get_optional_user_from_request = old_user

    assert "already has an active run" in str(exc_info.value)


@pytest.mark.asyncio
async def test_update_scheduled_task_writes_repo():
    repo = _Repo()
    task = await repo.create(
        task_id="task-1",
        user_id="user-1",
        thread_id="thread-1",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Daily summary",
        prompt="Summarize thread",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")
    config = _Config()
    thread_store = SimpleNamespace(check_access=AsyncMock(return_value=True))

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_thread_store = scheduled_tasks.get_thread_store
    old_config = scheduled_tasks.get_config
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_thread_store = lambda _request: thread_store
        scheduled_tasks.get_config = lambda: config
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        result = await call_unwrapped(
            scheduled_tasks.update_scheduled_task,
            task_id=task["id"],
            request=request,
            body=scheduled_tasks.ScheduledTaskUpdateRequest(title="Updated title"),
        )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_thread_store = old_thread_store
        scheduled_tasks.get_config = old_config
        scheduled_tasks.get_optional_user_from_request = old_user

    assert result["title"] == "Updated title"


@pytest.mark.asyncio
async def test_update_rechecks_atomic_mutability_after_router_precheck(tmp_path):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_thread_store = scheduled_tasks.get_thread_store
    old_config = scheduled_tasks.get_config
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        sf = get_session_factory()
        assert sf is not None

        class PrecheckBarrierRepository(ScheduledTaskRepository):
            def __init__(self, session_factory):
                super().__init__(session_factory)
                self.prechecked = asyncio.Event()
                self.resume = asyncio.Event()

            async def get_active_run_status(self, task_id: str):
                status = await super().get_active_run_status(task_id)
                if status is None:
                    self.prechecked.set()
                    await self.resume.wait()
                return status

        repo = PrecheckBarrierRepository(sf)
        run_repo = ScheduledTaskRunRepository(sf)
        task = await repo.create(
            task_id="task-router-atomic-patch",
            user_id="user-1",
            thread_id="thread-1",
            context_mode="reuse_thread",
            assistant_id="lead_agent",
            title="Atomic patch",
            prompt="original prompt",
            schedule_type="cron",
            schedule_spec={"cron": "0 9 * * *"},
            timezone="UTC",
            next_run_at=None,
        )
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_thread_store = lambda _request: SimpleNamespace(check_access=AsyncMock(return_value=True))
        scheduled_tasks.get_config = lambda: _Config()
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=SimpleNamespace(id="user-1"))

        patch_call = asyncio.create_task(
            call_unwrapped(
                scheduled_tasks.update_scheduled_task,
                task_id=task["id"],
                request=SimpleNamespace(),
                body=scheduled_tasks.ScheduledTaskUpdateRequest(prompt="changed after admission"),
            )
        )
        await repo.prechecked.wait()
        await run_repo.create(
            run_record_id="task-run-router-atomic-patch",
            task_id=task["id"],
            thread_id="thread-1",
            scheduled_for=datetime.now(UTC),
            trigger="manual",
            status="queued",
        )
        repo.resume.set()

        with pytest.raises(HTTPException) as exc_info:
            await patch_call
        assert exc_info.value.status_code == 409
        assert "active queued occurrence" in exc_info.value.detail["message"]
        current = await repo.get(task["id"], user_id="user-1")
        assert current is not None
        assert current["prompt"] == "original prompt"
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_thread_store = old_thread_store
        scheduled_tasks.get_config = old_config
        scheduled_tasks.get_optional_user_from_request = old_user
        await close_engine()


@pytest.mark.asyncio
@pytest.mark.parametrize("cadence_changed", [False, True], ids=["same-cadence", "new-cadence"])
async def test_update_interval_task_metadata_through_the_sql_repository(tmp_path, cadence_changed):
    """The edit dialog always sends ``schedule_spec`` beside the changed field. For an interval
    task whose cadence did not change the router keeps ``existing["next_run_at"]`` — which the
    repository hands back serialized as an ISO string — and passes it straight to
    ``repo.update``. The SQL store assigned it to a ``DateTime`` column untouched, so renaming an
    interval task failed with a 500 on SQLite and Postgres alike; the in-memory stand-in the other
    router tests use never noticed. Drive the real router against the real SQLite repository."""
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_thread_store = scheduled_tasks.get_thread_store
    old_config = scheduled_tasks.get_config
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        sf = get_session_factory()
        assert sf is not None
        repo = ScheduledTaskRepository(sf)
        original_next_run_at = datetime(2030, 1, 1, 9, 0, tzinfo=UTC)
        task = await repo.create(
            task_id="task-router-interval-rename",
            user_id="user-1",
            thread_id=None,
            context_mode="fresh_thread_per_run",
            assistant_id="lead_agent",
            title="Hourly digest",
            prompt="summarize",
            schedule_type="interval",
            schedule_spec={"every_seconds": 3600},
            timezone="UTC",
            next_run_at=original_next_run_at,
        )
        assert isinstance(task["next_run_at"], str)  # the serialized form the router reuses
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_thread_store = lambda _request: SimpleNamespace(check_access=AsyncMock(return_value=True))
        scheduled_tasks.get_config = lambda: _Config()
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=SimpleNamespace(id="user-1"))

        every_seconds = 7200 if cadence_changed else 3600
        updated = await call_unwrapped(
            scheduled_tasks.update_scheduled_task,
            task_id=task["id"],
            request=SimpleNamespace(),
            body=scheduled_tasks.ScheduledTaskUpdateRequest(title="Hourly digest (renamed)", schedule_spec={"every_seconds": every_seconds}),
        )

        assert updated["title"] == "Hourly digest (renamed)"
        assert updated["schedule_spec"] == {"every_seconds": every_seconds}
        stored = await repo.get(task["id"], user_id="user-1")
        assert stored is not None and stored["title"] == "Hourly digest (renamed)"
        stored_next_run_at = datetime.fromisoformat(stored["next_run_at"].replace("Z", "+00:00"))
        if cadence_changed:
            assert stored_next_run_at != original_next_run_at  # recomputed from the new cadence
        else:
            assert stored_next_run_at == original_next_run_at  # a pure rename keeps the next occurrence
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_thread_store = old_thread_store
        scheduled_tasks.get_config = old_config
        scheduled_tasks.get_optional_user_from_request = old_user
        await close_engine()


@pytest.mark.asyncio
async def test_delete_scheduled_task_deletes_repo_row():
    repo = _Repo()
    task = await repo.create(
        task_id="task-1",
        user_id="user-1",
        thread_id="thread-1",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Daily summary",
        prompt="Summarize thread",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        result = await call_unwrapped(
            scheduled_tasks.delete_scheduled_task,
            task_id=task["id"],
            request=request,
        )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_optional_user_from_request = old_user

    assert result == {"id": "task-1", "deleted": True}
    assert repo.items == {}


@pytest.mark.asyncio
async def test_pause_and_resume_scheduled_task_update_status():
    repo = _Repo()
    task = await repo.create(
        task_id="task-1",
        user_id="user-1",
        thread_id="thread-1",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Daily summary",
        prompt="Summarize thread",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        paused = await call_unwrapped(
            scheduled_tasks.pause_scheduled_task,
            task_id=task["id"],
            request=request,
        )
        paused_status = paused["status"]
        resumed = await call_unwrapped(
            scheduled_tasks.resume_scheduled_task,
            task_id=task["id"],
            request=request,
        )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_optional_user_from_request = old_user

    assert paused_status == "paused"
    assert resumed["status"] == "enabled"


@pytest.mark.asyncio
async def test_pause_cancels_waiting_occurrence_before_pausing_task():
    repo = _Repo()
    task = await repo.create(
        task_id="task-queued",
        user_id="user-1",
        thread_id="thread-1",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Queued task",
        prompt="Prompt",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    repo.active_status = "queued"
    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)
        result = await call_unwrapped(
            scheduled_tasks.pause_scheduled_task,
            task_id=task["id"],
            request=request,
        )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_optional_user_from_request = old_user

    assert result["status"] == "paused"
    assert repo.cancelled_queue is True


@pytest.mark.asyncio
async def test_delete_rejects_occurrence_that_has_started_launching():
    repo = _Repo()
    task = await repo.create(
        task_id="task-launching",
        user_id="user-1",
        thread_id="thread-1",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Launching task",
        prompt="Prompt",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    repo.active_status = "launching"
    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)
        with pytest.raises(Exception) as exc_info:
            await call_unwrapped(
                scheduled_tasks.delete_scheduled_task,
                task_id=task["id"],
                request=request,
            )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_optional_user_from_request = old_user

    assert "launching or running" in str(exc_info.value)
    assert task["id"] in repo.items


@pytest.mark.asyncio
async def test_pause_rejects_running_task():
    repo = _Repo()
    task = await repo.create(
        task_id="task-1",
        user_id="user-1",
        thread_id="thread-1",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Daily summary",
        prompt="Summarize thread",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    task["status"] = "running"
    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        with pytest.raises(Exception) as exc_info:
            await call_unwrapped(
                scheduled_tasks.pause_scheduled_task,
                task_id=task["id"],
                request=request,
            )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_optional_user_from_request = old_user

    assert "currently running" in str(exc_info.value)


@pytest.mark.asyncio
async def test_update_rejects_running_task():
    repo = _Repo()
    task = await repo.create(
        task_id="task-1",
        user_id="user-1",
        thread_id="thread-1",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Daily summary",
        prompt="Summarize thread",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    task["status"] = "running"
    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")
    config = _Config()
    thread_store = SimpleNamespace(check_access=AsyncMock(return_value=True))

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_thread_store = scheduled_tasks.get_thread_store
    old_config = scheduled_tasks.get_config
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_thread_store = lambda _request: thread_store
        scheduled_tasks.get_config = lambda: config
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        with pytest.raises(Exception) as exc_info:
            await call_unwrapped(
                scheduled_tasks.update_scheduled_task,
                task_id=task["id"],
                request=request,
                body=scheduled_tasks.ScheduledTaskUpdateRequest(title="Updated title"),
            )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_thread_store = old_thread_store
        scheduled_tasks.get_config = old_config
        scheduled_tasks.get_optional_user_from_request = old_user

    assert "currently running" in str(exc_info.value)


@pytest.mark.asyncio
async def test_update_rejects_queued_task_definition_until_occurrence_finishes():
    repo = _Repo()
    task = await repo.create(
        task_id="task-queued",
        user_id="user-1",
        thread_id="thread-1",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Queued task",
        prompt="Original prompt",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    repo.active_status = "queued"
    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")
    config = _Config()

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_config = scheduled_tasks.get_config
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_config = lambda: config
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        with pytest.raises(Exception) as exc_info:
            await call_unwrapped(
                scheduled_tasks.update_scheduled_task,
                task_id=task["id"],
                request=request,
                body=scheduled_tasks.ScheduledTaskUpdateRequest(prompt="Changed while queued"),
            )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_config = old_config
        scheduled_tasks.get_optional_user_from_request = old_user

    assert "active queued occurrence" in str(exc_info.value)
    assert repo.items[task["id"]]["prompt"] == "Original prompt"


@pytest.mark.asyncio
async def test_list_thread_scheduled_tasks_filters_by_thread_id():
    repo = _Repo()
    await repo.create(
        task_id="task-1",
        user_id="user-1",
        thread_id="thread-1",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Thread one task",
        prompt="Prompt",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    await repo.create(
        task_id="task-2",
        user_id="user-1",
        thread_id="thread-2",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Thread two task",
        prompt="Prompt",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )

    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        result = await call_unwrapped(
            scheduled_tasks.list_thread_scheduled_tasks,
            thread_id="thread-1",
            request=request,
        )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_optional_user_from_request = old_user

    assert [task["id"] for task in result] == ["task-1"]


@pytest.mark.asyncio
async def test_list_scheduled_task_runs_returns_persisted_rows_without_side_effects():
    repo = _Repo()
    task = await repo.create(
        task_id="task-1",
        user_id="user-1",
        thread_id="thread-1",
        context_mode="reuse_thread",
        assistant_id="lead_agent",
        title="Task",
        prompt="Prompt",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    run_repo = SimpleNamespace(
        list_by_task=AsyncMock(
            return_value=[
                {
                    "id": "task-run-1",
                    "task_id": "task-1",
                    "thread_id": "thread-1",
                    "run_id": "run-1",
                    "status": "running",
                    "error": None,
                }
            ]
        ),
    )
    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")

    old_task_repo = scheduled_tasks.get_scheduled_task_repo
    old_run_repo = scheduled_tasks.get_scheduled_task_run_repo
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_scheduled_task_run_repo = lambda _request: run_repo
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        result = await call_unwrapped(
            scheduled_tasks.list_scheduled_task_runs,
            task_id=task["id"],
            request=request,
        )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_task_repo
        scheduled_tasks.get_scheduled_task_run_repo = old_run_repo
        scheduled_tasks.get_optional_user_from_request = old_user

    assert result[0]["status"] == "running"


@pytest.mark.asyncio
async def test_create_once_task_enforces_minimum_delay():
    repo = _Repo()
    request = SimpleNamespace()
    body = scheduled_tasks.ScheduledTaskCreateRequest(
        thread_id="thread-1",
        title="Soon task",
        prompt="Run soon",
        schedule_type="once",
        schedule_spec={"run_at": (datetime.now(UTC) + timedelta(seconds=30)).isoformat()},
        timezone="UTC",
    )
    user = SimpleNamespace(id="user-1")
    thread_store = SimpleNamespace(check_access=AsyncMock(return_value=True))
    config = _Config(min_once_delay_seconds=60)

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_thread_store = scheduled_tasks.get_thread_store
    old_config = scheduled_tasks.get_config
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_thread_store = lambda _request: thread_store
        scheduled_tasks.get_config = lambda: config
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        with pytest.raises(Exception) as exc_info:
            await call_unwrapped(
                scheduled_tasks.create_scheduled_task,
                request=request,
                body=body,
            )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_thread_store = old_thread_store
        scheduled_tasks.get_config = old_config
        scheduled_tasks.get_optional_user_from_request = old_user

    assert "once schedule must be at least" in str(exc_info.value)


@pytest.mark.asyncio
async def test_update_terminal_once_task_with_future_run_at_rearms_it():
    """PATCHing a fresh future run_at onto a completed/failed/cancelled once
    task must reset status to enabled — claim_due_tasks only admits enabled
    rows, so keeping the terminal status returns a next_run_at that never fires."""
    repo = _Repo()
    task = await repo.create(
        task_id="task-terminal",
        user_id="user-1",
        thread_id=None,
        context_mode="fresh_thread_per_run",
        assistant_id="lead_agent",
        title="Once done",
        prompt="p",
        schedule_type="once",
        schedule_spec={"run_at": "2026-07-01T00:00:00+00:00"},
        timezone="UTC",
        next_run_at=None,
    )
    task["status"] = "completed"
    future_run_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    request = SimpleNamespace()
    user = SimpleNamespace(id="user-1")

    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_config = scheduled_tasks.get_config
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_config = lambda: _Config()
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)

        result = await call_unwrapped(
            scheduled_tasks.update_scheduled_task,
            task_id=task["id"],
            request=request,
            body=scheduled_tasks.ScheduledTaskUpdateRequest(schedule_spec={"run_at": future_run_at}),
        )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_config = old_config
        scheduled_tasks.get_optional_user_from_request = old_user

    assert result["status"] == "enabled"
    assert result["next_run_at"] is not None


def _interval_create_request(**overrides):
    kwargs = {
        "title": "Every 90 minutes",
        "prompt": "Ping",
        "schedule_type": "interval",
        "schedule_spec": {"every_seconds": 90},
        "timezone": "UTC",
    }
    kwargs.update(overrides)
    return scheduled_tasks.ScheduledTaskCreateRequest(**kwargs)


async def _call_create(body, repo=None, config=None):
    repo = repo or _Repo()
    user = SimpleNamespace(id="user-1")
    thread_store = SimpleNamespace(check_access=AsyncMock(return_value=True))
    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_thread_store = scheduled_tasks.get_thread_store
    old_config = scheduled_tasks.get_config
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_thread_store = lambda _request: thread_store
        scheduled_tasks.get_config = lambda: config or _Config()
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=user)
        return await call_unwrapped(
            scheduled_tasks.create_scheduled_task,
            request=SimpleNamespace(),
            body=body,
        )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_thread_store = old_thread_store
        scheduled_tasks.get_config = old_config
        scheduled_tasks.get_optional_user_from_request = old_user


async def _call_update(repo, task_id, body):
    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_config = scheduled_tasks.get_config
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_config = lambda: _Config()
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=SimpleNamespace(id="user-1"))
        return await call_unwrapped(
            scheduled_tasks.update_scheduled_task,
            task_id=task_id,
            request=SimpleNamespace(),
            body=body,
        )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_config = old_config
        scheduled_tasks.get_optional_user_from_request = old_user


def _create_request(**overrides):
    kwargs = {
        "title": "Daily summary",
        "prompt": "Summarize thread",
        "schedule_type": "cron",
        "schedule_spec": {"cron": "0 9 * * *"},
        "timezone": "UTC",
    }
    kwargs.update(overrides)
    return scheduled_tasks.ScheduledTaskCreateRequest(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"subagent_enabled": False}, {"subagent_enabled": True}])
async def test_delegation_setting_create_patch_and_get(tmp_path, monkeypatch, options):
    config = DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path))
    await init_engine_from_config(config)
    try:
        repo = ScheduledTaskRepository(get_session_factory())
        task = await _call_create(_create_request(**options), repo=repo)
        assert task["subagent_enabled"] is options.get("subagent_enabled", False)
        task_id = task["id"]

        for enabled in (True, False):
            body = scheduled_tasks.ScheduledTaskUpdateRequest(subagent_enabled=enabled)
            assert (await _call_update(repo, task_id, body))["subagent_enabled"] is enabled
            for unchanged in (
                scheduled_tasks.ScheduledTaskUpdateRequest(title="Updated title"),
                scheduled_tasks.ScheduledTaskUpdateRequest(subagent_enabled=None),
            ):
                assert (await _call_update(repo, task_id, unchanged))["subagent_enabled"] is enabled

        await _call_update(repo, task_id, scheduled_tasks.ScheduledTaskUpdateRequest(subagent_enabled=True))
    finally:
        await close_engine()

    await init_engine_from_config(config)
    try:
        monkeypatch.setattr(scheduled_tasks, "get_scheduled_task_repo", lambda _: ScheduledTaskRepository(get_session_factory()))
        monkeypatch.setattr(scheduled_tasks, "get_optional_user_from_request", AsyncMock(return_value=SimpleNamespace(id="user-1")))
        response = await call_unwrapped(scheduled_tasks.get_scheduled_task, task_id=task_id, request=SimpleNamespace())
        assert response["subagent_enabled"] is True
    finally:
        await close_engine()


async def _seed_task(repo: _Repo | ScheduledTaskRepository, **overrides):
    kwargs = {
        "task_id": "task-1",
        "user_id": "user-1",
        "thread_id": None,
        "context_mode": "fresh_thread_per_run",
        "assistant_id": "lead_agent",
        "title": "Daily summary",
        "prompt": "Summarize thread",
        "schedule_type": "cron",
        "schedule_spec": {"cron": "0 9 * * *"},
        "timezone": "UTC",
        "next_run_at": None,
    }
    kwargs.update(overrides)
    return await repo.create(**kwargs)


@pytest.mark.asyncio
async def test_create_interval_task_sets_next_run_from_now():
    before = datetime.now(UTC)
    created = await _call_create(
        _interval_create_request(
            schedule_spec={"every_seconds": 90},
            timezone="Asia/Shanghai",
        )
    )
    after = datetime.now(UTC)
    assert created["schedule_type"] == "interval"
    assert created["schedule_spec"] == {"every_seconds": 90}
    assert created["timezone"] == "Asia/Shanghai"
    assert before + timedelta(seconds=90) <= created["next_run_at"] <= after + timedelta(seconds=90)
    assert created["next_run_at"].utcoffset() == timedelta(0)


@pytest.mark.asyncio
async def test_create_interval_task_rejects_below_minimum_delay():
    with pytest.raises(HTTPException) as exc_info:
        await _call_create(_interval_create_request(schedule_spec={"every_seconds": 30}))
    assert exc_info.value.status_code == 422
    assert "at least 60 seconds" in exc_info.value.detail["message"]


@pytest.mark.asyncio
async def test_create_interval_task_rejects_above_maximum():
    with pytest.raises(HTTPException) as exc_info:
        await _call_create(_interval_create_request(schedule_spec={"every_seconds": 30 * 24 * 3600 + 1}))
    assert exc_info.value.status_code == 422
    assert "at most" in exc_info.value.detail["message"]


@pytest.mark.asyncio
async def test_create_interval_task_rejects_missing_every_seconds():
    with pytest.raises(HTTPException) as exc_info:
        await _call_create(_interval_create_request(schedule_spec={}))
    assert exc_info.value.status_code == 422
    assert "every_seconds" in exc_info.value.detail["message"]


@pytest.mark.asyncio
async def test_update_interval_task_recomputes_next_run():
    repo = _Repo()
    task = await repo.create(
        task_id="task-interval",
        user_id="user-1",
        thread_id=None,
        context_mode="fresh_thread_per_run",
        assistant_id="lead_agent",
        title="Interval",
        prompt="p",
        schedule_type="interval",
        schedule_spec={"every_seconds": 90},
        timezone="UTC",
        next_run_at=datetime(2026, 7, 1, 0, 0, tzinfo=UTC),
    )
    before = datetime.now(UTC)
    updated = await _call_update(
        repo,
        task["id"],
        scheduled_tasks.ScheduledTaskUpdateRequest(schedule_spec={"every_seconds": 120}),
    )
    after = datetime.now(UTC)
    assert updated["schedule_spec"] == {"every_seconds": 120}
    assert before + timedelta(seconds=120) <= updated["next_run_at"] <= after + timedelta(seconds=120)


@pytest.mark.asyncio
async def test_update_interval_task_rejects_below_minimum_delay():
    repo = _Repo()
    task = await repo.create(
        task_id="task-interval",
        user_id="user-1",
        thread_id=None,
        context_mode="fresh_thread_per_run",
        assistant_id="lead_agent",
        title="Interval",
        prompt="p",
        schedule_type="interval",
        schedule_spec={"every_seconds": 90},
        timezone="UTC",
        next_run_at=datetime(2026, 7, 1, 0, 0, tzinfo=UTC),
    )
    with pytest.raises(HTTPException) as exc_info:
        await _call_update(
            repo,
            task["id"],
            scheduled_tasks.ScheduledTaskUpdateRequest(schedule_spec={"every_seconds": 30}),
        )
    assert exc_info.value.status_code == 422
    assert "at least 60 seconds" in exc_info.value.detail["message"]


@pytest.mark.asyncio
async def test_update_interval_task_keeps_next_run_when_spec_unchanged():
    repo = _Repo()
    original_next = datetime(2026, 7, 1, 0, 0, tzinfo=UTC)
    task = await repo.create(
        task_id="task-interval",
        user_id="user-1",
        thread_id=None,
        context_mode="fresh_thread_per_run",
        assistant_id="lead_agent",
        title="Interval",
        prompt="p",
        schedule_type="interval",
        schedule_spec={"every_seconds": 90},
        timezone="UTC",
        next_run_at=original_next,
    )
    updated = await _call_update(
        repo,
        task["id"],
        scheduled_tasks.ScheduledTaskUpdateRequest(
            schedule_spec={"every_seconds": 90},
            timezone="Asia/Shanghai",
        ),
    )
    assert updated["timezone"] == "Asia/Shanghai"
    assert updated["next_run_at"] == original_next


@pytest.mark.asyncio
async def test_create_interval_task_rejects_non_integer_every_seconds():
    with pytest.raises(HTTPException) as exc_info:
        await _call_create(_interval_create_request(schedule_spec={"every_seconds": True}))
    assert exc_info.value.status_code == 422
    assert "every_seconds" in exc_info.value.detail["message"]


@pytest.mark.asyncio
async def test_create_interval_task_uses_configured_minimum_delay():
    with pytest.raises(HTTPException) as exc_info:
        await _call_create(
            _interval_create_request(schedule_spec={"every_seconds": 90}),
            config=_Config(min_once_delay_seconds=120),
        )
    assert exc_info.value.status_code == 422
    assert "at least 120 seconds" in exc_info.value.detail["message"]


@pytest.mark.asyncio
async def test_create_explicit_lead_agent_is_accepted():
    created = await _call_create(_create_request(assistant_id="lead_agent"))
    assert created["assistant_id"] == "lead_agent"


@pytest.mark.asyncio
async def test_create_lead_agent_is_accepted_case_insensitively():
    # Callers writing LEAD_AGENT / lead-agent mean the default, not a custom agent.
    for raw in ("LEAD_AGENT", "Lead_Agent", "lead-agent"):
        created = await _call_create(_create_request(assistant_id=raw))
        assert created["assistant_id"] == "lead_agent"


@pytest.mark.asyncio
async def test_create_custom_assistant_id_is_normalized_and_persisted():
    with patch(
        "app.gateway.routers.scheduled_tasks.load_agent_config",
        return_value=object(),
    ) as loader:
        created = await _call_create(_create_request(assistant_id="Research_Bot"))
    assert created["assistant_id"] == "research-bot"
    loader.assert_called_once_with("research-bot", user_id="user-1")


@pytest.mark.asyncio
async def test_create_unknown_assistant_id_is_rejected():
    with patch(
        "app.gateway.routers.scheduled_tasks.load_agent_config",
        side_effect=FileNotFoundError("missing"),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await _call_create(_create_request(assistant_id="missing-bot"))
    assert exc_info.value.status_code == 422
    assert "Unknown assistant_id" in exc_info.value.detail["message"]


@pytest.mark.asyncio
async def test_create_invalid_assistant_id_is_rejected():
    with pytest.raises(HTTPException) as exc_info:
        await _call_create(_create_request(assistant_id="bad agent"))
    assert exc_info.value.status_code == 422
    assert "Invalid assistant_id" in exc_info.value.detail["message"]


@pytest.mark.asyncio
async def test_create_unparsable_assistant_config_keeps_host_path_out_of_422(caplog):
    config_file = "/srv/deer-flow/users/user-1/agents/broken-bot/config.yaml"
    with patch(
        "app.gateway.routers.scheduled_tasks.load_agent_config",
        side_effect=ValueError(f"Failed to parse agent config {config_file}: mapping values are not allowed here"),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await _call_create(_create_request(assistant_id="broken-bot"))
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == {
        "code": "invalid_assistant",
        "message": "Agent config for assistant_id 'broken-bot' could not be loaded",
    }
    assert config_file in caplog.text


@pytest.mark.asyncio
async def test_update_custom_assistant_id_is_persisted():
    repo = _Repo()
    task = await repo.create(
        task_id="task-1",
        user_id="user-1",
        thread_id=None,
        context_mode="fresh_thread_per_run",
        assistant_id="lead_agent",
        title="Daily summary",
        prompt="Summarize thread",
        schedule_type="cron",
        schedule_spec={"cron": "0 9 * * *"},
        timezone="UTC",
        next_run_at=None,
    )
    old_repo = scheduled_tasks.get_scheduled_task_repo
    old_config = scheduled_tasks.get_config
    old_user = scheduled_tasks.get_optional_user_from_request
    try:
        scheduled_tasks.get_scheduled_task_repo = lambda _request: repo
        scheduled_tasks.get_config = lambda: _Config()
        scheduled_tasks.get_optional_user_from_request = AsyncMock(return_value=SimpleNamespace(id="user-1"))
        with patch(
            "app.gateway.routers.scheduled_tasks.load_agent_config",
            return_value=object(),
        ):
            updated = await call_unwrapped(
                scheduled_tasks.update_scheduled_task,
                task_id=task["id"],
                request=SimpleNamespace(),
                body=scheduled_tasks.ScheduledTaskUpdateRequest(assistant_id="triage-bot"),
            )
    finally:
        scheduled_tasks.get_scheduled_task_repo = old_repo
        scheduled_tasks.get_config = old_config
        scheduled_tasks.get_optional_user_from_request = old_user
    assert updated["assistant_id"] == "triage-bot"


@pytest.mark.asyncio
async def test_update_unknown_assistant_id_is_rejected():
    repo = _Repo()
    task = await _seed_task(repo)
    with patch(
        "app.gateway.routers.scheduled_tasks.load_agent_config",
        side_effect=FileNotFoundError("missing"),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await _call_update(
                repo,
                task["id"],
                scheduled_tasks.ScheduledTaskUpdateRequest(assistant_id="missing-bot"),
            )
    assert exc_info.value.status_code == 422
    assert "Unknown assistant_id" in exc_info.value.detail["message"]
    assert repo.items[task["id"]]["assistant_id"] == "lead_agent"


@pytest.mark.asyncio
async def test_update_invalid_assistant_id_is_rejected():
    repo = _Repo()
    task = await _seed_task(repo)
    with pytest.raises(HTTPException) as exc_info:
        await _call_update(
            repo,
            task["id"],
            scheduled_tasks.ScheduledTaskUpdateRequest(assistant_id="bad agent"),
        )
    assert exc_info.value.status_code == 422
    assert "Invalid assistant_id" in exc_info.value.detail["message"]


@pytest.mark.asyncio
async def test_update_explicit_null_assistant_id_resets_to_lead_agent():
    repo = _Repo()
    task = await _seed_task(repo, assistant_id="research-bot")
    with patch(
        "app.gateway.routers.scheduled_tasks.load_agent_config",
        side_effect=FileNotFoundError("missing"),
    ) as loader:
        updated = await _call_update(
            repo,
            task["id"],
            scheduled_tasks.ScheduledTaskUpdateRequest(assistant_id=None),
        )
    loader.assert_not_called()
    assert updated["assistant_id"] == "lead_agent"
    assert repo.items[task["id"]]["assistant_id"] == "lead_agent"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload,expected_assistant", [({"assistant_id": None}, "lead_agent"), ({}, "research-bot")], ids=["explicit-null", "omitted"])
async def test_update_assistant_id_through_the_sql_repository(tmp_path, payload, expected_assistant):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sf = get_session_factory()
        assert sf is not None
        repo = ScheduledTaskRepository(sf)
        task = await _seed_task(repo, assistant_id="research-bot")
        with patch(
            "app.gateway.routers.scheduled_tasks.load_agent_config",
            side_effect=FileNotFoundError("missing"),
        ) as loader:
            updated = await _call_update(
                repo,
                task["id"],
                scheduled_tasks.ScheduledTaskUpdateRequest.model_validate({"title": "Renamed", **payload}),
            )
        loader.assert_not_called()
        assert updated["assistant_id"] == expected_assistant
        stored = await repo.get(task["id"], user_id="user-1")
        assert stored is not None
        assert stored["assistant_id"] == expected_assistant
        assert stored["title"] == "Renamed"
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_update_omitting_assistant_id_keeps_existing_even_if_agent_is_gone():
    # Unrelated PATCH (rename, reschedule) must not re-resolve assistant_id.
    # Otherwise a since-deleted custom agent makes the task uneditable.
    repo = _Repo()
    task = await _seed_task(repo, assistant_id="research-bot")
    with patch(
        "app.gateway.routers.scheduled_tasks.load_agent_config",
        side_effect=FileNotFoundError("missing"),
    ) as loader:
        updated = await _call_update(
            repo,
            task["id"],
            scheduled_tasks.ScheduledTaskUpdateRequest(title="Renamed"),
        )
    loader.assert_not_called()
    assert updated["title"] == "Renamed"
    assert updated["assistant_id"] == "research-bot"


# --- PR1: lifecycle, limits, stop condition and coded errors over HTTP ----------------------


_CONTRACT = json.loads((Path(__file__).resolve().parents[2] / "contracts" / "scheduled_task_errors_contract.json").read_text(encoding="utf-8"))
_CONTRACT_CODES = set(_CONTRACT["ui_codes"]) | set(_CONTRACT["agent_only_codes"])
_OWNER = User(id=UUID("12345678-1234-1234-1234-123456789abc"), email="lifecycle@example.com", password_hash="unused", system_role="user")
OWNER = str(_OWNER.id)


def coded(response, status: int, code: str) -> dict:
    """Assert a well-typed request failed with a contract-coded ``{code, message}``."""
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, dict) and detail["code"] == code and isinstance(detail["message"], str) and detail["message"]
    assert detail["code"] in _CONTRACT_CODES
    return detail


@pytest_asyncio.fixture
async def http(tmp_path, monkeypatch):
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    sf = get_session_factory()
    repo, run_repo = ScheduledTaskRepository(sf), ScheduledTaskRunRepository(sf)
    launches = []

    async def launch(**kwargs):
        launches.append(kwargs)
        return {"run_id": f"run-{len(launches)}", "thread_id": kwargs["thread_id"]}

    caller = SimpleNamespace(user=_OWNER, source=AUTH_SOURCE_SESSION)
    app = make_authed_test_app(user_factory=lambda: caller.user, bind_current_user=True)

    @app.middleware("http")
    async def mark_session_source(request, call_next):
        request.state.auth_source = caller.source
        return await call_next(request)

    app.state.scheduled_task_repo = repo
    app.state.scheduled_task_run_repo = run_repo
    app.state.scheduled_task_service = ScheduledTaskService(task_repo=repo, task_run_repo=run_repo, launch_run=launch, poll_interval_seconds=60, lease_seconds=120, max_concurrent_runs=3)
    app.include_router(scheduled_tasks.router)
    monkeypatch.setattr(scheduled_tasks, "get_config", lambda: _Config())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://lifecycle.test") as client:
            yield SimpleNamespace(client=client, app=app, repo=repo, runs=run_repo, sf=sf, launches=launches, caller=caller)
    finally:
        await close_engine()


async def _seed(repo, task_id="task-l", *, schedule_type="interval", schedule_spec=None, timezone="UTC", next_run_at=None, origin_thread_id=None, **extra):
    return await repo.create(
        task_id=task_id,
        user_id=OWNER,
        thread_id=None,
        context_mode="fresh_thread_per_run",
        assistant_id="lead_agent",
        title="Checklist",
        prompt="Check release-checklist.md.",
        schedule_type=schedule_type,
        schedule_spec=schedule_spec or {"every_seconds": 3600},
        timezone=timezone,
        next_run_at=next_run_at,
        origin_thread_id=origin_thread_id,
        **extra,
    )


async def _exhaust(env, task_id="task-l", runs=2):
    async with env.sf() as session:
        session.add_all([occurrence(f"{task_id}-{index}", task_id, seq=index) for index in range(1, runs + 1)])
        await session.commit()
    await env.repo.update(task_id, user_id=OWNER, updates={"status": "completed", "next_run_at": None})


def _when(body):
    return datetime.fromisoformat(body["next_run_at"].replace("Z", "+00:00"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored_cron", "edit", "expected_hour"),
    [
        ("0 0 * * *", "unchanged", 0),
        ("0  0 * * *", "unchanged", 0),
        ("0 0 * * *", "clock", 1),
        ("0  0 * * *", "clock", 1),
        ("0 0 * * *", "zone", 15),
        ("0  0 * * *", "zone", 15),
        ("invalid", "clock", 1),
    ],
)
async def test_cron_patch_before_due_poll(http, fixed_schedule_clock, stored_cron, edit, expected_hour):
    due = datetime(2026, 10, 22, tzinfo=UTC)
    await _seed(http.repo, schedule_type="cron", schedule_spec={"cron": stored_cron}, next_run_at=due)
    new_cron = "0 1 * * *" if edit == "clock" else "0 0 * * *"
    body = {"title": "Renamed", "schedule_spec": {"cron": new_cron}, "timezone": "Asia/Tokyo" if edit == "zone" else "UTC"}

    saved = await http.client.patch("/api/scheduled-tasks/task-l", json=body)
    assert saved.status_code == 200, saved.text
    assert _when(saved.json()) == due.replace(hour=expected_hour)
    assert saved.json()["schedule_spec"]["cron"] == new_cron
    claimed = await http.repo.claim_due_tasks(now=due, lease_owner="worker", lease_seconds=60, limit=1)
    if edit == "unchanged":
        assert [row["id"] for row in claimed] == ["task-l"]
    else:
        assert claimed == []


@pytest.mark.asyncio
async def test_fixed_cron_cursor_reads_cold_zone_off_event_loop(http, tmp_path, monkeypatch, run_lease_clock, set_launch_db_time):
    from support.detectors.blocking_io_runtime import detect_blocking_io_strict

    # Force a file read even if earlier validation warmed the ZoneInfo cache.
    offset = tmp_path / "offset"
    offset.write_text("8", encoding="ascii")

    def load_zone(_name):
        return timezone(timedelta(hours=int(offset.read_text(encoding="ascii"))))

    monkeypatch.setattr(schedules, "ZoneInfo", load_zone)
    for module in ("app.scheduler.service", "deerflow.persistence.scheduled_task_runs.sql", "deerflow.persistence.scheduled_tasks.sql"):
        monkeypatch.setattr(f"{module}.datetime", run_lease_clock)
    due = datetime(2027, 7, 15, 1, 30, tzinfo=UTC)
    run_lease_clock.current = due
    with detect_blocking_io_strict():
        await _seed(http.repo, schedule_type="cron", schedule_spec={"cron": "30 9 * * *"}, timezone="Test/Cold", next_run_at=due)
        assert (await http.repo.get_internal("task-l"))["cron_cursor_local"] == "2027-07-15T09:30:00+08:00"
        await http.runs.create(run_record_id="expired", task_id="task-l", thread_id="thread", scheduled_for=due, trigger="scheduled", status="queued")
        expired = await http.runs.expire_queued_runs(created_before=due, error="timeout", now=due)
        assert len(expired) == 1
        assert (await http.repo.get_internal("task-l"))["cron_cursor_local"] == "2027-07-16T09:30:00+08:00"
        run_lease_clock.current = due + timedelta(days=1)
        set_launch_db_time(run_lease_clock.current)
        await http.app.state.scheduled_task_service.run_once(now=run_lease_clock.current)
    assert len(http.launches) == 1
    assert (await http.repo.get_internal("task-l"))["cron_cursor_local"] == "2027-07-17T09:30:00+08:00"


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored_cron", "new_hour"), [("30 9 * * *", 9), ("30  9 * * *", 9), ("05 09 * * *", 9), ("30  9 * * *", 20)])
async def test_cron_patch_before_due_poll_preserves_the_original_day(http, monkeypatch, run_lease_clock, set_launch_db_time, stored_cron, new_hour):
    # The same instant is July 16 at +13 and July 15 at +00.
    zone = timezone(timedelta(hours=13))
    minute = int(stored_cron.split()[0])
    local = datetime(2027, 7, 16, 9, minute, tzinfo=zone)
    due = local.astimezone(UTC)
    monkeypatch.setattr(schedules, "ZoneInfo", lambda _: zone)
    for module in (scheduled_tasks.__name__, "app.scheduler.service", "deerflow.persistence.scheduled_task_runs.sql", "deerflow.persistence.scheduled_tasks.sql"):
        monkeypatch.setattr(f"{module}.datetime", run_lease_clock)
    run_lease_clock.current = due - timedelta(minutes=5)
    await _seed(http.repo, schedule_type="cron", schedule_spec={"cron": stored_cron}, timezone="Test/Shift", next_run_at=due)

    zone = UTC
    body = {"title": "Renamed", "schedule_spec": {"cron": f"{minute} {new_hour} * * *"}, "timezone": "Test/Shift"}
    response = await http.client.patch("/api/scheduled-tasks/task-l", json=body)
    assert response.status_code == 200, response.text
    assert _when(response.json()) == due
    assert response.json()["schedule_spec"] == body["schedule_spec"]
    saved = await http.repo.get_internal("task-l")

    service = http.app.state.scheduled_task_service
    for now in (due, datetime(2027, 7, 16, 9, minute, tzinfo=UTC)):
        run_lease_clock.current = now
        set_launch_db_time(now)
        await service.run_once(now=now)
        if now == due:
            first = (await http.runs.list_by_task("task-l"))[0]
            assert await http.repo.complete_run("task-l", user_id=OWNER, task_run_id=first["id"], run_id=first["run_id"], status="success", error=None, finished_at=now)
    row = await http.repo.get_internal("task-l")
    assert len(http.launches) == row["run_count"] == 1
    assert [run["status"] for run in await http.runs.list_by_task("task-l")] == ["success"]
    assert await http.repo.automatic_runs_used_for(["task-l"]) == {"task-l": 1}
    assert saved["cron_cursor_local"] == (local if new_hour == 9 else due).isoformat()
    assert row["next_run_at"] == datetime(2027, 7, 17 if new_hour == 9 else 16, new_hour, minute, tzinfo=UTC).isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["paused-echo", "paused-overdue", "padded-hour", "renew", "renew-patch", "renew-two-steps", "renew-after-trial"])
async def test_fixed_cron_edit_after_launch_keeps_the_next_day(http, monkeypatch, run_lease_clock, set_launch_db_time, edit):
    # Moving the date line while paused can put the 15th ahead of us
    # even after the old UTC instant for the 16th has passed.
    overdue = edit == "paused-overdue"
    zone = timezone(timedelta(hours=13 if overdue else 1))
    new_zone = timezone(timedelta(hours=-12)) if overdue else UTC
    monkeypatch.setattr(schedules, "ZoneInfo", lambda _: zone)
    for module in (scheduled_tasks.__name__, "app.scheduler.service", "deerflow.persistence.scheduled_task_runs.sql", "deerflow.persistence.scheduled_tasks.sql"):
        monkeypatch.setattr(f"{module}.datetime", run_lease_clock)
    local = datetime(2027, 7, 15, 9, 30)
    due = local.replace(tzinfo=zone).astimezone(UTC)
    later = local.replace(tzinfo=new_zone).astimezone(UTC)
    tomorrow = later + timedelta(days=1)

    def clock(now):
        run_lease_clock.current = now
        set_launch_db_time(now)

    clock(due - timedelta(minutes=5))
    spec = {"cron": "30 9 * * *"}
    renew = edit.startswith("renew")
    await _seed(http.repo, schedule_type="cron", schedule_spec=spec, timezone="Test/Shift", next_run_at=due, max_runs=1 if renew else 2)
    if not overdue:
        zone = new_zone
    url = "/api/scheduled-tasks/task-l"

    async def poll(now):
        clock(now)
        await http.app.state.scheduled_task_service.run_once(now=now)
        for run in await http.runs.list_by_task("task-l"):
            if run["status"] == "running":
                assert await http.repo.complete_run("task-l", user_id=OWNER, task_run_id=run["id"], run_id=run["run_id"], status="success", error=None, finished_at=now)

    await poll(due)
    first = (await http.client.get(url)).json()
    assert first["status"] == ("completed" if renew else "enabled")
    assert first["automatic_runs_used"] == len(http.launches) == 1
    assert "cron_cursor_local" not in first and "cron_not_before" not in first
    clock(due + timedelta(minutes=5))
    if edit.startswith("paused"):
        assert (await http.client.post(f"{url}/pause")).status_code == 200
        if overdue:
            zone = new_zone
            clock(run_lease_clock.current + timedelta(days=1))
        saved = await http.client.patch(url, json={"title": "Renamed", "schedule_spec": spec})
        assert saved.status_code == 200 and saved.json()["status"] == "paused"
        result = await http.client.post(f"{url}/resume")
    elif edit == "padded-hour":
        result = await http.client.patch(url, json={"schedule_spec": {"cron": "30 09 * * *"}})
    elif edit == "renew-after-trial":
        trial = await http.client.post(f"{url}/trigger")
        assert trial.status_code == 200 and trial.json()["outcome"] == "launched"
        await poll(run_lease_clock.current)
        result = await http.client.post(f"{url}/resume", json={"max_runs": 2})
    elif edit == "renew":
        assert first["next_run_at"] is None
        # The new cap must leave room for the next *eligible* occurrence.
        too_soon = await http.client.post(f"{url}/resume", json={"max_runs": 2, "end_at": tomorrow.isoformat()})
        coded(too_soon, 422, "end_at_before_first_run")
        result = await http.client.post(f"{url}/resume", json={"max_runs": 2})
    elif edit == "renew-two-steps":
        raised = await http.client.patch(url, json={"max_runs": 2})
        assert raised.status_code == 200 and raised.json()["status"] == "completed"
        result = await http.client.post(f"{url}/resume")
    else:
        result = await http.client.patch(url, json={"schedule_spec": spec, "max_runs": 2})
    assert result.status_code == 200, result.text
    assert "cron_cursor_local" not in result.json() and "cron_not_before" not in result.json()
    await poll(later)
    task = (await http.client.get(url)).json()
    trials = int(edit == "renew-after-trial")
    assert len(http.launches) == task["run_count"] == 1 + trials
    assert task["automatic_runs_used"] == 1
    assert task["status"] == "enabled" and _when(task) == _when(result.json()) == tomorrow
    await poll(tomorrow)
    final = (await http.client.get(url)).json()
    assert final["status"] == "completed" and final["next_run_at"] is None
    assert len(http.launches) == final["run_count"] == 2 + trials
    assert final["automatic_runs_used"] == 2
    history = await http.runs.list_by_task("task-l")
    assert len(history) == 2 + trials and all(row["status"] == "success" for row in history)
    assert sorted(datetime.fromisoformat(row["scheduled_for"]) for row in history if row["trigger"] == "scheduled") == [due, tomorrow]


_CREATE = {"title": "Checklist", "prompt": "Check release-checklist.md.\nList the unchecked items.", "schedule_type": "interval", "schedule_spec": {"every_seconds": 3600}, "timezone": "UTC"}


@pytest_asyncio.fixture
async def admin_http(http, monkeypatch):
    users = SQLiteUserRepository(http.sf)
    await users.create_user(_OWNER)
    admin = await users.create_user(User(email="operator@example.com", system_role="admin"))
    http.caller.user = admin
    monkeypatch.setattr(scheduled_tasks, "get_user_repository", lambda: users)
    return http


@pytest.mark.asyncio
@pytest.mark.parametrize("sidebar_enabled", [False, True])
async def test_admin_can_inspect_and_pause_only_the_selected_owners_task(admin_http, caplog, monkeypatch, sidebar_enabled):
    monkeypatch.setattr(_Config, "sidebar_run_status", sidebar_enabled)
    env = admin_http
    admin_id = str(env.caller.user.id)
    await create_task(env.repo, "operators-task", user_id=admin_id)
    await _seed(env.repo, "owners-task")
    async with env.sf() as session:
        session.add(occurrence("waiting", "owners-task", seq=1, status="queued", accounted=False))
        await session.commit()

    url = "/api/scheduled-tasks"
    params = {"owner_user_id": OWNER}
    caplog.set_level(logging.INFO, logger=scheduled_tasks.__name__)
    personal = await env.client.get(url)
    assert [row["id"] for row in personal.json()] == ["operators-task"]
    assert "prompt" in personal.json()[0]
    assert ("latest_occurrence_status" in personal.json()[0]) is sidebar_enabled
    listed = await env.client.get(url, params=params)
    detail = await env.client.get(f"{url}/owners-task", params=params)
    assert listed.status_code == detail.status_code == 200
    assert listed.json() == [detail.json()]
    assert set(detail.json()) == {"id", "title", "status", "next_run_at", "active_run_status"}
    assert detail.json()["id"] == "owners-task" and detail.json()["active_run_status"] == "queued"

    wrong_owner = await env.client.post(f"{url}/operators-task/pause", params=params)
    coded(wrong_owner, 404, "task_not_found")
    paused = await env.client.post(f"{url}/owners-task/pause", params=params)
    assert paused.status_code == 200
    assert set(paused.json()) == set(detail.json())
    assert paused.json()["status"] == "paused" and paused.json()["active_run_status"] is None
    assert (await env.runs.list_by_task("owners-task"))[0]["status"] == "interrupted"
    assert (await env.repo.get("operators-task", user_id=admin_id))["status"] == "enabled"
    assert not env.launches
    assert f"actor={admin_id} owner={OWNER}" in caplog.text
    assert "status=200 pause_committed=True" in caplog.text
    assert "status=404 pause_committed=False" in caplog.text
    assert "Check release-checklist.md" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "source"), [("user", AUTH_SOURCE_SESSION), ("guest", AUTH_SOURCE_SESSION), ("admin", AUTH_SOURCE_PAT), ("admin", AUTH_SOURCE_INTERNAL), ("admin", AUTH_SOURCE_AUTH_DISABLED)])
async def test_owner_selection_requires_an_interactive_system_admin(http, role, source, monkeypatch):
    http.caller.user = User(email="caller@example.com", system_role=role)
    http.caller.source = source
    lookup = AsyncMock()
    monkeypatch.setattr(scheduled_tasks, "get_user_repository", lambda: SimpleNamespace(get_user_by_id=lookup))
    await _seed(http.repo)
    for method, suffix in [("GET", ""), ("GET", "/task-l"), ("POST", "/task-l/pause")]:
        response = await http.client.request(method, "/api/scheduled-tasks" + suffix, params={"owner_user_id": OWNER})
        assert response.status_code == 403
    lookup.assert_not_awaited()
    assert (await http.repo.get("task-l", user_id=OWNER))["status"] == "enabled"


@pytest.mark.asyncio
async def test_admin_scope_still_requires_route_permission(admin_http, monkeypatch):
    monkeypatch.setattr("_router_auth_helpers._STUB_PERMISSIONS", ["threads:read"])
    await _seed(admin_http.repo)
    response = await admin_http.client.post("/api/scheduled-tasks/task-l/pause", params={"owner_user_id": OWNER})
    assert response.status_code == 403
    assert (await admin_http.repo.get("task-l", user_id=OWNER))["status"] == "enabled"


@pytest.mark.asyncio
async def test_owner_selector_validation_and_account_existence(admin_http):
    client = admin_http.client
    url = "/api/scheduled-tasks"
    for value in ["", "unknown", "default"]:
        coded(await client.get(url, params={"owner_user_id": value}), 422, "invalid_request")
    coded(await client.get(url, params=[("owner_user_id", OWNER), ("owner_user_id", OWNER)]), 422, "invalid_request")
    coded(await client.get(url, params={"owner_user_id": "00000000-0000-0000-0000-000000000001"}), 404, "task_not_found")
    empty = await client.get(url, params={"owner_user_id": OWNER})
    assert empty.status_code == 200 and empty.json() == []


@pytest.mark.asyncio
async def test_admin_can_inspect_disabled_owner_but_cannot_pause_launching_run(admin_http):
    await SQLiteUserRepository(admin_http.sf).set_disabled(OWNER, True)
    await _seed(admin_http.repo)
    async with admin_http.sf() as session:
        session.add(occurrence("starting", "task-l", seq=1, status="launching", accounted=False))
        await session.commit()

    url = "/api/scheduled-tasks/task-l"
    params = {"owner_user_id": OWNER}
    detail = await admin_http.client.get(url, params=params)
    assert detail.status_code == 200 and detail.json()["active_run_status"] == "launching"
    coded(await admin_http.client.post(f"{url}/pause", params=params), 409, "task_running")
    assert (await admin_http.repo.get("task-l", user_id=OWNER))["status"] == "enabled"
    assert (await admin_http.runs.list_by_task("task-l"))[0]["status"] == "launching"


@pytest.mark.asyncio
async def test_owner_lookup_failure_prevents_pause(admin_http, monkeypatch):
    await _seed(admin_http.repo)
    lookup = AsyncMock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(scheduled_tasks, "get_user_repository", lambda: SimpleNamespace(get_user_by_id=lookup))
    response = await admin_http.client.post("/api/scheduled-tasks/task-l/pause", params={"owner_user_id": OWNER})
    coded(response, 503, "scheduler_unavailable")
    assert (await admin_http.repo.get("task-l", user_id=OWNER))["status"] == "enabled"


@pytest.mark.asyncio
async def test_unsupported_owner_selector_cannot_update_delete_or_trigger_even_the_callers_own_task(admin_http):
    admin_id = str(admin_http.caller.user.id)
    await create_task(admin_http.repo, "personal", user_id=admin_id)
    url = "/api/scheduled-tasks/personal"
    for method, path, body in [("PATCH", url, {"title": "Changed"}), ("DELETE", url, None), ("POST", f"{url}/trigger", None), ("POST", f"{url}/resume", None)]:
        response = await admin_http.client.request(method, path, params={"owner_user_id": OWNER}, json=body)
        coded(response, 422, "invalid_request")
    assert (await admin_http.repo.get("personal", user_id=admin_id))["title"] == "personal"
    assert not admin_http.launches


@pytest.fixture
def fixed_schedule_clock(monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 22, tzinfo=UTC)

    monkeypatch.setattr(scheduled_tasks, "datetime", FixedDatetime)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clock", "utc_clock"),
    [
        ("09:30:00+08", "01:30:00"),
        ("09:30:00,5+08", "01:30:00.500000"),
        ("09:30.5+08", "01:30:00.500000"),
        ("09:30:30+08:00:30", "01:30:00"),
    ],
)
async def test_once_api_stores_explicit_instants_in_utc(http, fixed_schedule_clock, clock, utc_clock):
    expected = f"2026-12-12T{utc_clock}+00:00"
    fields = {"schedule_type": "once", "schedule_spec": {"run_at": f"2026-12-12T{clock}"}, "timezone": "Asia/Shanghai"}
    response = await http.client.post("/api/scheduled-tasks", json={**_CREATE, **fields})
    assert response.status_code == 200, response.text
    task = response.json()
    assert task["schedule_spec"]["run_at"] == task["next_run_at"] == expected
    async with http.sf() as session:
        assert (await session.get(ScheduledTaskRow, task["id"])).schedule_spec["run_at"] == expected
    moved = await http.client.patch(f"/api/scheduled-tasks/{task['id']}", json={"timezone": "UTC"})
    assert moved.json()["next_run_at"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("echo", ["title_only", "timezone", "schedule_spec"])
async def test_once_patch_keeps_the_stored_instant_after_zone_rules_change(http, fixed_schedule_clock, echo):
    # Model a task admitted with a different offset, independent of the installed tzdata.
    zone = "Africa/Casablanca"
    local = datetime(2027, 7, 15, 9, 30)
    due = local.replace(tzinfo=ZoneInfo(zone)).astimezone(UTC) - timedelta(hours=1)
    spec = {"run_at": local.isoformat()}
    task = await _seed(http.repo, schedule_type="once", schedule_spec=spec, timezone=zone, next_run_at=due)
    edit = {"title": "Renamed"}
    if echo != "title_only":
        edit[echo] = task[echo]

    saved = await http.client.patch(f"/api/scheduled-tasks/{task['id']}", json=edit)
    assert saved.status_code == 200, saved.text
    assert _when(saved.json()) == due
    claimed = await http.repo.claim_due_tasks(now=due, lease_owner="worker", lease_seconds=60, limit=1)
    assert [row["id"] for row in claimed] == [task["id"]]


@pytest.mark.asyncio
async def test_duplicate_previews_long_cron_from_saved_task(http, fixed_schedule_clock):
    path = "/api/scheduled-tasks"
    minutes, hours, days = (",".join(map(str, values)) for values in (range(60), range(24), range(3, 29)))
    cron = f"{minutes} {hours} {days} * *"
    assert len(cron) > 256
    payload = {**_CREATE, "schedule_type": "cron", "schedule_spec": {"cron": cron}}
    created = await http.client.post(path, json=payload)
    assert created.status_code == 200, created.text
    source = created.json()
    assert source["schedule_spec"]["cron"] == cron

    preview = await http.client.post(f"{path}/preview-cron", json={"cron": source["schedule_spec"]["cron"], "timezone": source["timezone"], "count": 1})
    assert preview.status_code == 200, preview.text
    expected = preview.json()["occurrences"][0]["run_at"]
    duplicate = await http.client.post(path, json={**payload, "title": "Copy", "schedule_spec": source["schedule_spec"], "expected_next_run_at": expected})
    assert duplicate.status_code == 200, duplicate.text
    copy = duplicate.json()
    assert copy["id"] != source["id"]
    assert copy["schedule_spec"] == source["schedule_spec"]
    assert _when(copy) == _when(source) == datetime.fromisoformat(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(("server_zone", "hour"), [("Etc/GMT-1", 8), ("UTC", 9)])
async def test_wall_time_preview_matches_daily_creation_and_dispatch(http, monkeypatch, server_zone, hour):
    from app.gateway import scheduled_task_validation
    from deerflow.scheduler import schedules

    # Model both releases without relying on the host's Morocco rules.
    zone = "Africa/Casablanca"
    for module in (schedules, scheduled_task_validation, scheduled_tasks):
        monkeypatch.setattr(module, "ZoneInfo", lambda name: ZoneInfo(server_zone if name == zone else name))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 7, 15, 6, tzinfo=UTC)

    monkeypatch.setattr(scheduled_tasks, "datetime", Clock)
    path = "/api/scheduled-tasks"
    local = "2027-07-15T09:30"
    once = (await http.client.post(f"{path}/preview-time", json={"timezone": zone, "time": local})).json()
    cron = (await http.client.post(f"{path}/preview-cron", json={"timezone": zone, "cron": "30 9 * * *", "count": 1})).json()
    assert once == cron["occurrences"][0]
    due = datetime(2027, 7, 15, hour, 30, tzinfo=UTC)
    ids = set()
    for kind, spec in [("once", {"run_at": once["run_at"]}), ("once", {"run_at": local}), ("cron", {"cron": "30 9 * * *"})]:
        response = await http.client.post(path, json={**_CREATE, "timezone": zone, "schedule_type": kind, "schedule_spec": spec, "expected_next_run_at": once["run_at"]})
        assert response.status_code == 200, response.text
        task = response.json()
        ids.add(task["id"])
        assert _when(task) == due
        assert datetime.fromisoformat(task["local_times"]["next_run_at"]).replace(tzinfo=None) == datetime.fromisoformat(local)
    service = http.app.state.scheduled_task_service
    await service.run_once(now=due - timedelta(seconds=1))
    assert not http.launches
    await service.run_once(now=due)
    assert {launch["metadata"]["scheduled_task_id"] for launch in http.launches} == ids


@pytest.mark.asyncio
async def test_local_times_project_stored_instants_including_a_pending_old_rule(http, fixed_schedule_clock):
    due = datetime(2027, 7, 15, 8, 30, 45, 123456, tzinfo=UTC)
    await _seed(http.repo, schedule_type="once", schedule_spec={"run_at": "2027-07-15T09:30:45.123456"}, next_run_at=due, end_at=due + timedelta(hours=2))
    path = "/api/scheduled-tasks/task-l"
    [listed] = (await http.client.get("/api/scheduled-tasks")).json()
    detail = (await http.client.get(path)).json()
    renamed = (await http.client.patch(path, json={"title": "Renamed"})).json()
    for task in (listed, detail, renamed):
        assert task["local_times"] == {"next_run_at": due.isoformat(), "end_at": (due + timedelta(hours=2)).isoformat()}
        assert _when(task) == due
        assert task["schedule_spec"]["run_at"] == "2027-07-15T09:30:45.123456"


@pytest.mark.asyncio
@pytest.mark.parametrize(("run_at", "expected"), [("2027-07-15T23:15:00Z", {"run_at": "2027-07-16T05:00:00+05:45"}), ("2027-07-15T23:15:00", {})])
async def test_once_without_a_next_run_projects_only_an_explicit_instant(http, run_at, expected):
    await _seed(http.repo, schedule_type="once", schedule_spec={"run_at": run_at}, timezone="Asia/Kathmandu")
    await http.repo.update("task-l", user_id=OWNER, updates={"status": "completed", "next_run_at": None})
    task = (await http.client.get("/api/scheduled-tasks/task-l")).json()
    assert task["next_run_at"] is None
    assert task["local_times"] == expected


@pytest.mark.asyncio
async def test_stale_preview_cannot_move_a_run_or_overwrite_an_edit(http, fixed_schedule_clock):
    path = "/api/scheduled-tasks"
    body = {**_CREATE, "schedule_type": "cron", "schedule_spec": {"cron": "0 9 * * *"}}
    stale = {"expected_next_run_at": "2026-10-21T09:00:00Z"}
    coded(await http.client.post(path, json={**body, **stale}), 409, "task_changed")
    assert await http.repo.list_by_user(OWNER) == []
    task = await _seed(http.repo)
    url = f"{path}/{task['id']}"
    coded(await http.client.patch(url, json={**body, **stale}), 409, "task_changed")
    stale_limit = {"expected_updated_at": (datetime.fromisoformat(task["updated_at"]) - timedelta(seconds=1)).isoformat(), "end_at": "2027-07-15T09:30Z"}
    coded(await http.client.patch(url, json=stale_limit), 409, "task_changed")
    # Another editor already resumed it. Do not report an unapplied renewal as successful.
    coded(await http.client.post(f"{url}/resume", json=stale_limit), 409, "task_changed")
    assert await http.repo.get(task["id"], user_id=OWNER) == task

    # A fresh preview pins the proposed cron instant, not the previous interval cursor.
    saved = await http.client.patch(url, json={**body, "expected_updated_at": task["updated_at"], "expected_next_run_at": "2026-10-22T17:00:00+08:00"})
    assert saved.status_code == 200, saved.text
    assert _when(saved.json()) == datetime(2026, 10, 22, 9, tzinfo=UTC)


@pytest.mark.asyncio
async def test_rescheduled_wall_time_follows_the_task_zone(http, fixed_schedule_clock):
    task = await _seed(http.repo)
    url = f"/api/scheduled-tasks/{task['id']}"
    local = "2026-12-12T09:30:00.123456"
    response = await http.client.patch(url, json={"schedule_type": "once", "schedule_spec": {"run_at": "2026-12-12T09:30,123456"}, "timezone": "Asia/Shanghai"})
    assert response.status_code == 200, response.text
    assert response.json()["schedule_spec"]["run_at"] == local
    assert response.json()["next_run_at"] == "2026-12-12T01:30:00.123456+00:00"
    async with http.sf() as session:
        assert (await session.get(ScheduledTaskRow, task["id"])).schedule_spec["run_at"] == local
    moved = await http.client.patch(url, json={"timezone": "UTC"})
    assert moved.json()["next_run_at"] == local + "+00:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_list_projects_latest_occurrence_only_for_sidebar_opt_in(http, monkeypatch, enabled):
    config = _Config()
    config.sidebar_run_status = enabled
    monkeypatch.setattr(scheduled_tasks, "get_config", lambda: config)
    task = await _seed(http.repo)
    async with http.sf.begin() as session:
        session.add(occurrence("unchecked", task["id"], seq=1, status="unmet", error="evaluator_failed"))

    response = await http.client.get("/api/scheduled-tasks")
    assert response.status_code == 200, response.text
    [listed] = response.json()
    assert listed["id"] == task["id"]
    assert listed["status"] == "enabled"
    assert listed["active_run_status"] is None
    if enabled:
        assert listed["latest_occurrence_status"] == "unmet"
        assert listed["latest_occurrence_created_at"] == "2026-10-01T01:01:00+00:00"
        assert listed["latest_occurrence_goal_check_failed"] is True
    else:
        assert "latest_occurrence_status" not in listed
        assert "latest_occurrence_created_at" not in listed
        assert "latest_occurrence_goal_check_failed" not in listed


@pytest.mark.asyncio
async def test_legacy_once_reads_work_without_a_next_run_or_a_backfill(http):
    raw = "20261212T093000+08"
    expected = "2026-12-12T01:30:00+00:00"
    for task_id, value in [("old", raw), ("invalid", "unparseable")]:
        await _seed(http.repo, task_id=task_id)
        async with http.sf.begin() as session:
            row = await session.get(ScheduledTaskRow, task_id)
            row.schedule_type = "once"
            row.schedule_spec = {"run_at": value}
            row.status = "completed"
            row.next_run_at = None
    url = "/api/scheduled-tasks/old"
    listed = (await http.client.get("/api/scheduled-tasks")).json()
    assert {task["id"]: task["schedule_spec"]["run_at"] for task in listed} == {"old": expected, "invalid": "unparseable"}
    for response in [await http.client.get(url), await http.client.patch(url, json={"title": "Renamed"})]:
        assert response.json()["schedule_spec"]["run_at"] == expected
        assert response.json()["next_run_at"] is None
    async with http.sf() as session:
        assert (await session.get(ScheduledTaskRow, "old")).schedule_spec["run_at"] == raw


@pytest.mark.asyncio
async def test_resume_recomputes_a_past_interval_run_from_now(http):
    await _seed(http.repo, next_run_at=datetime.now(UTC) - timedelta(hours=5))
    await http.repo.update("task-l", user_id=OWNER, updates={"status": "paused"})
    before = datetime.now(UTC)
    response = await http.client.post("/api/scheduled-tasks/task-l/resume")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "enabled"
    assert before + timedelta(seconds=3590) <= _when(body) <= datetime.now(UTC) + timedelta(seconds=3610)
    assert http.launches == []  # no catch-up run


@pytest.mark.asyncio
async def test_resume_of_a_daily_cron_paused_yesterday_moves_to_the_next_local_nine(http):
    yesterday = datetime.now(UTC) - timedelta(days=1)
    await _seed(http.repo, schedule_type="cron", schedule_spec={"cron": "0 9 * * *"}, timezone="Asia/Shanghai", next_run_at=yesterday)
    await http.repo.update("task-l", user_id=OWNER, updates={"status": "paused"})
    response = await http.client.post("/api/scheduled-tasks/task-l/resume")
    assert response.status_code == 200, response.text
    local = _when(response.json()).astimezone(ZoneInfo("Asia/Shanghai"))
    assert (local.hour, local.minute) == (9, 0)
    assert datetime.now(UTC) < _when(response.json()) <= datetime.now(UTC) + timedelta(days=1)


@pytest.mark.asyncio
async def test_resume_keeps_a_future_next_run_and_clears_the_agent_stop_marker(http):
    future = datetime(2031, 5, 6, 7, 8, tzinfo=UTC)
    await _seed(http.repo, next_run_at=future)
    await http.repo.update("task-l", user_id=OWNER, updates={"status": "paused", "last_error": f"{AGENT_STOP_LAST_ERROR_PREFIX}run-7"})
    response = await http.client.post("/api/scheduled-tasks/task-l/resume")
    assert response.status_code == 200, response.text
    assert _when(response.json()) == future
    assert response.json()["last_error"] is None
    again = await http.client.post("/api/scheduled-tasks/task-l/resume")
    assert again.status_code == 200 and again.json()["updated_at"] == response.json()["updated_at"]


@pytest.mark.asyncio
async def test_resume_of_a_one_time_task_whose_time_passed_asks_for_a_new_time(http):
    await _seed(http.repo, schedule_type="once", schedule_spec={"run_at": "2020-01-01T09:00:00+00:00"})
    await http.repo.update("task-l", user_id=OWNER, updates={"status": "paused"})
    coded(await http.client.post("/api/scheduled-tasks/task-l/resume"), 422, "once_time_passed")
    assert (await http.repo.get("task-l", user_id=OWNER))["status"] == "paused"


@pytest.mark.asyncio
async def test_resume_renewal_raises_the_cap_or_clears_it(http):
    await _seed(http.repo, max_runs=2)
    await _exhaust(http)
    detail = coded(await http.client.post("/api/scheduled-tasks/task-l/resume"), 409, "limits_exhausted")
    assert detail["params"] == {"limit": "max_runs", "used": 2, "max_runs": 2, "end_at": None}
    assert detail["message"] == "All 2 automatic runs are used. Raise max_runs above 2 or clear it (max_runs: null) in the same request to reactivate."
    # A later end time does not renew a used-up run limit.
    later = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    coded(await http.client.post("/api/scheduled-tasks/task-l/resume", json={"end_at": later}), 409, "limits_exhausted")
    coded(await http.client.post("/api/scheduled-tasks/task-l/resume", json={"max_runs": 2}), 422, "max_runs_not_above_used")
    raised = await http.client.post("/api/scheduled-tasks/task-l/resume", json={"max_runs": 5})
    assert raised.status_code == 200, raised.text
    assert (raised.json()["status"], raised.json()["max_runs"], raised.json()["automatic_runs_used"]) == ("enabled", 5, 2)
    await http.repo.update("task-l", user_id=OWNER, updates={"status": "completed", "max_runs": 2})
    cleared = await http.client.post("/api/scheduled-tasks/task-l/resume", json={"max_runs": None})
    assert cleared.status_code == 200, cleared.text
    assert (cleared.json()["status"], cleared.json()["max_runs"]) == ("enabled", None)


@pytest.mark.asyncio
async def test_clearing_the_only_cap_of_a_sub_hourly_chat_task_is_refused(http):
    await _seed(http.repo, schedule_spec={"every_seconds": 600}, origin_thread_id="origin", max_runs=2)
    await _exhaust(http)
    before = await http.repo.get("task-l", user_id=OWNER)
    coded(await http.client.post("/api/scheduled-tasks/task-l/resume", json={"max_runs": None}), 422, "frequent_requires_limit")
    assert await http.repo.get("task-l", user_id=OWNER) == before
    later = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    renewed = await http.client.post("/api/scheduled-tasks/task-l/resume", json={"max_runs": None, "end_at": later})
    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["status"] == "enabled"


@pytest.mark.asyncio
async def test_resume_reports_an_end_time_that_passed(http):
    past = datetime.now(UTC) - timedelta(hours=1)
    await _seed(http.repo, end_at=past)
    await http.repo.update("task-l", user_id=OWNER, updates={"status": "completed"})
    detail = coded(await http.client.post("/api/scheduled-tasks/task-l/resume"), 409, "limits_exhausted")
    assert detail["params"]["limit"] == "end_at"
    assert detail["message"].startswith("The end time ") and detail["message"].endswith("has passed. Set a later end_at or clear it (end_at: null) in the same request to reactivate.")
    coded(await http.client.post("/api/scheduled-tasks/task-l/resume", json={"end_at": past.isoformat()}), 422, "end_at_in_past")


@pytest.mark.asyncio
async def test_patch_that_only_raises_the_cap_leaves_a_finished_task_finished(http):
    await _seed(http.repo, max_runs=2)
    await _exhaust(http)
    response = await http.client.patch("/api/scheduled-tasks/task-l", json={"max_runs": 10})
    assert response.status_code == 200, response.text
    assert (response.json()["status"], response.json()["max_runs"]) == ("completed", 10)


@pytest.mark.asyncio
async def test_patch_rearm_of_an_exhausted_task_needs_a_higher_cap_in_the_same_body(http):
    await _seed(http.repo, max_runs=2)
    await _exhaust(http)
    detail = coded(await http.client.patch("/api/scheduled-tasks/task-l", json={"schedule_spec": {"every_seconds": 7200}}), 409, "limits_exhausted")
    assert detail["params"]["used"] == 2
    assert (await http.repo.get("task-l", user_id=OWNER))["status"] == "completed"
    rearmed = await http.client.patch("/api/scheduled-tasks/task-l", json={"schedule_spec": {"every_seconds": 7200}, "max_runs": 4})
    assert rearmed.status_code == 200, rearmed.text
    assert (rearmed.json()["status"], rearmed.json()["max_runs"]) == ("enabled", 4)


@pytest.mark.asyncio
async def test_schedule_edits_and_resume_keep_room_before_a_future_end_time(http):
    now = datetime.now(UTC)
    await _seed(http.repo, next_run_at=now + timedelta(minutes=30), end_at=now + timedelta(minutes=90))
    url = "/api/scheduled-tasks/task-l"
    # A new cadence whose next run falls after the end time could never run.
    coded(await http.client.patch(url, json={"schedule_spec": {"every_seconds": 7200}}), 422, "end_at_before_first_run")
    assert (await http.client.patch(url, json={"title": "Renamed"})).status_code == 200
    await http.repo.update("task-l", user_id=OWNER, updates={"status": "paused", "next_run_at": now + timedelta(hours=3)})
    coded(await http.client.post(f"{url}/resume"), 422, "end_at_before_first_run")
    assert (await http.repo.get("task-l", user_id=OWNER))["status"] == "paused"
    renewed = await http.client.post(f"{url}/resume", json={"end_at": (now + timedelta(days=1)).isoformat()})
    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["status"] == "enabled"
    # An end time that already passed is the reactivation check's job (409), not a 422.
    await http.repo.update("task-l", user_id=OWNER, updates={"status": "completed", "next_run_at": None, "end_at": now - timedelta(hours=1)})
    assert (await http.client.patch(url, json={"title": "Finished checklist"})).status_code == 200
    detail = coded(await http.client.patch(url, json={"schedule_spec": {"every_seconds": 3600}}), 409, "limits_exhausted")
    assert detail["params"]["limit"] == "end_at"


@pytest.mark.asyncio
async def test_task_responses_report_the_active_run_of_a_recurring_task(http):
    await _seed(http.repo, next_run_at=datetime.now(UTC) + timedelta(hours=1))
    idle = await http.client.get("/api/scheduled-tasks/task-l")
    assert (idle.json()["active_run_status"], idle.json()["automatic_runs_used"]) == (None, 0)
    async with http.sf() as session:
        session.add(occurrence("live", "task-l", seq=1, status="running", accounted=False))
        await session.commit()
    single = (await http.client.get("/api/scheduled-tasks/task-l")).json()
    listed = (await http.client.get("/api/scheduled-tasks")).json()
    assert single["status"] == "enabled"
    assert single["active_run_status"] == "running"
    assert [task["active_run_status"] for task in listed] == ["running"]
    coded(await http.client.patch("/api/scheduled-tasks/task-l", json={"title": "Renamed"}), 409, "task_running")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["scheduled_task_repo", "scheduled_task_service"])
async def test_missing_scheduler_backend_is_a_coded_503(http, missing):
    kept = getattr(http.app.state, missing)
    setattr(http.app.state, missing, None)
    try:
        response = await (http.client.get("/api/scheduled-tasks") if missing == "scheduled_task_repo" else http.client.post("/api/scheduled-tasks/task-x/trigger"))
        coded(response, 503, "scheduler_unavailable")
    finally:
        setattr(http.app.state, missing, kept)


@pytest.mark.asyncio
async def test_wrong_types_keep_fastapis_list_detail(http):
    response = await http.client.post("/api/scheduled-tasks", json={**_CREATE, "max_runs": "abc"})
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "code", "params"),
    [
        ({"max_runs": 0}, "invalid_max_runs", None),
        ({"max_runs": -1}, "invalid_max_runs", None),
        ({"max_runs": True}, "invalid_max_runs", None),
        ({"max_runs": 2**31}, "invalid_max_runs", None),
        ({"max_runs": 10**30}, "invalid_max_runs", None),
        ({"stop_condition": "x" * 501}, "invalid_stop_condition", {"max_chars": 500}),
        ({"end_at": "2020-01-01T09:00:00"}, "end_at_in_past", None),
        ({"goal_objective": "   "}, "invalid_goal", {"max_chars": 4000}),
        ({"context_mode": "reuse_thread", "thread_id": "thread-1", "goal_objective": "report"}, "goal_requires_fresh_thread", None),
        ({"schedule_spec": {"every_seconds": 30}}, "interval_too_short", {"min_seconds": 60}),
        ({"timezone": "Mars/Base"}, "invalid_timezone", None),
        ({"timezone": "Europe"}, "invalid_timezone", None),
        ({"schedule_type": "cron", "schedule_spec": {"cron": "0 9 * * *"}, "timezone": "Europe"}, "invalid_timezone", None),
        ({"schedule_type": "weekly"}, "invalid_schedule_type", None),
    ],
)
async def test_value_rules_are_coded_errors(http, extra, code, params):
    detail = coded(await http.client.post("/api/scheduled-tasks", json={**_CREATE, **extra}), 422, code)
    assert detail.get("params") == params
    assert await http.repo.list_by_user(OWNER) == []


@pytest.mark.asyncio
async def test_max_runs_accepts_the_largest_sql_integer_and_rejects_the_next(http):
    created = await http.client.post("/api/scheduled-tasks", json={**_CREATE, "max_runs": 2**31 - 1})
    assert created.status_code == 200, created.text
    assert created.json()["max_runs"] == 2**31 - 1
    url = f"/api/scheduled-tasks/{created.json()['id']}"
    coded(await http.client.patch(url, json={"max_runs": 2**31}), 422, "invalid_max_runs")
    assert (await http.client.get(url)).json()["max_runs"] == 2**31 - 1


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["title", "title-and-limit", "pinned-occurrence", "resume"])
async def test_editor_preconditions_are_rechecked_under_the_write_lock(http, fixed_schedule_clock, run_lease_clock, monkeypatch, edit):
    now = scheduled_tasks.datetime.now(UTC)
    run_lease_clock.current = now
    monkeypatch.setattr("deerflow.persistence.scheduled_tasks.sql.datetime", run_lease_clock)
    url = "/api/scheduled-tasks/task-l"
    await _seed(http.repo, next_run_at=now + timedelta(hours=1))
    if edit == "resume":
        assert (await http.client.post(f"{url}/pause")).status_code == 200
    before = (await http.client.get(url)).json()
    version = {"expected_updated_at": before["updated_at"]}
    first = {"title": "Stale title", **version}
    other = {"title": "Winning title", **version}
    if edit == "title-and-limit":
        first["end_at"] = (now + timedelta(days=1)).isoformat()
    elif edit == "pinned-occurrence":
        first = {"title": "Stale title", "expected_next_run_at": before["next_run_at"]}
        other["schedule_spec"] = {"every_seconds": 7200}

    update = http.repo.update
    winner = None

    async def commit_other_edit_first(*args, **kwargs):
        nonlocal winner
        # The first request has validated its snapshot but has not acquired the writer.
        monkeypatch.setattr(http.repo, "update", update)
        run_lease_clock.current += timedelta(seconds=1)
        response = await http.client.patch(url, json=other)
        assert response.status_code == 200, response.text
        winner = response.json()
        return await update(*args, **kwargs)

    monkeypatch.setattr(http.repo, "update", commit_other_edit_first)
    stale = await http.client.post(f"{url}/resume", json=version) if edit == "resume" else await http.client.patch(url, json=first)
    coded(stale, 409, "task_changed")
    assert winner is not None and winner["updated_at"] != before["updated_at"]
    if edit == "pinned-occurrence":
        assert winner["next_run_at"] != before["next_run_at"]
    assert (await http.client.get(url)).json() == winner


@pytest.mark.asyncio
async def test_timezone_patch_cannot_restore_an_interval_spec_after_a_cron_edit(http, monkeypatch):
    await _seed(http.repo, next_run_at=datetime.now(UTC) + timedelta(hours=1))
    url = "/api/scheduled-tasks/task-l"
    cron = {"cron": "0 9 * * *"}
    update = http.repo.update

    async def commit_cron_before_timezone(*args, **kwargs):
        # The timezone PATCH has already validated against the interval schedule.
        if kwargs["updates"].get("timezone") == "Asia/Shanghai":
            changed = await http.client.patch(url, json={"schedule_type": "cron", "schedule_spec": cron})
            assert changed.status_code == 200, changed.text
        return await update(*args, **kwargs)

    with monkeypatch.context() as race:
        race.setattr(http.repo, "update", commit_cron_before_timezone)
        response = await http.client.patch(url, json={"timezone": "Asia/Shanghai"})
    coded(response, 409, "task_changed")

    stored = (await http.client.get(url)).json()
    assert (stored["schedule_type"], stored["schedule_spec"], stored["timezone"], stored["status"]) == ("cron", cron, "UTC", "enabled")
    retry = await http.client.patch(url, json={"timezone": "Asia/Shanghai"})
    assert retry.status_code == 200, retry.text
    assert retry.json()["schedule_spec"] == cron
    assert _when(retry.json()).hour == 1  # 09:00 Asia/Shanghai


@pytest.mark.asyncio
async def test_timezone_patch_preserves_a_concurrently_selected_thread(http):
    original = await _seed(http.repo, next_run_at=datetime.now(UTC) + timedelta(hours=1))
    url = "/api/scheduled-tasks/task-l"
    selected = await http.client.patch(url, json={"context_mode": "reuse_thread", "thread_id": "thread-1"})
    assert selected.status_code == 200, selected.text

    # The timezone PATCH read the task while it still used a fresh thread per run.
    with patch.object(http.repo, "get", AsyncMock(return_value=original)):
        updated = await http.client.patch(url, json={"timezone": "Asia/Shanghai"})
    assert updated.status_code == 200, updated.text
    saved = (await http.client.get(url)).json()
    assert (saved["timezone"], saved["context_mode"], saved["thread_id"]) == ("Asia/Shanghai", "reuse_thread", "thread-1")
    triggered = await http.client.post(f"{url}/trigger")
    assert triggered.status_code == 200, triggered.text
    assert http.launches[0]["thread_id"] == "thread-1"


@pytest.mark.asyncio
async def test_switching_to_fresh_thread_clears_the_selected_thread(http):
    task = await _seed_task(http.repo, user_id=OWNER, context_mode="reuse_thread", thread_id="thread-1")
    updated = await http.client.patch(f"/api/scheduled-tasks/{task['id']}", json={"context_mode": "fresh_thread_per_run"})
    assert updated.status_code == 200, updated.text
    assert (updated.json()["context_mode"], updated.json()["thread_id"]) == ("fresh_thread_per_run", None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("first_field", "next_hours", "end_hours"), [("end_at", 1, 2), ("schedule_spec", 4, 6)])
async def test_deadline_and_interval_edits_cannot_commit_incompatible_values(http, monkeypatch, fixed_schedule_clock, first_field, next_hours, end_hours):
    now = scheduled_tasks.datetime.now(UTC)
    await _seed(http.repo, next_run_at=now + timedelta(hours=1), end_at=now + timedelta(hours=6))
    url = "/api/scheduled-tasks/task-l"
    edits = {"end_at": (now + timedelta(hours=2)).isoformat(), "schedule_spec": {"every_seconds": 4 * 3600}}
    first = {first_field: edits.pop(first_field)}
    update = http.repo.update

    async def commit_first_patch(*args, **kwargs):
        # The outer PATCH has validated. Commit the other PATCH before it acquires the row lock.
        monkeypatch.setattr(http.repo, "update", update)
        committed = await http.client.patch(url, json=first)
        assert committed.status_code == 200, committed.text
        return await update(*args, **kwargs)

    monkeypatch.setattr(http.repo, "update", commit_first_patch)
    coded(await http.client.patch(url, json=edits), 409, "task_changed")
    coded(await http.client.patch(url, json=edits), 422, "end_at_before_first_run")

    stored = (await http.client.get(url)).json()
    assert stored["status"] == "enabled"
    assert stored["schedule_spec"] == {"every_seconds": next_hours * 3600}
    assert _when(stored) == now + timedelta(hours=next_hours)
    assert datetime.fromisoformat(stored["end_at"]) == now + timedelta(hours=end_hours)


@pytest.mark.asyncio
@pytest.mark.parametrize("cap_first", [True, False], ids=["max-runs-first", "max-runs-last"])
@pytest.mark.parametrize(
    ("initial", "other_edit"),
    [
        ({}, {"schedule_spec": {"every_seconds": 1800}}),
        ({"schedule_spec": {"every_seconds": 1800}, "end_at": datetime(2099, 1, 1, tzinfo=UTC)}, {"end_at": None}),
    ],
    ids=["change-interval", "clear-deadline"],
)
async def test_chat_created_task_cannot_lose_its_only_cap_on_a_stale_patch(http, fixed_schedule_clock, initial, other_edit, cap_first):
    now = scheduled_tasks.datetime.now(UTC)
    original = await _seed(http.repo, origin_thread_id="origin", max_runs=2, next_run_at=now + timedelta(minutes=30), **initial)
    url = "/api/scheduled-tasks/task-l"
    clear_cap = {"max_runs": None}
    first, stale = (clear_cap, other_edit) if cap_first else (other_edit, clear_cap)
    committed = await http.client.patch(url, json=first)
    assert committed.status_code == 200, committed.text
    saved = await http.repo.get("task-l", user_id=OWNER)

    # The other PATCH read the task before the first edit committed.
    with patch.object(http.repo, "get", AsyncMock(return_value=original)):
        coded(await http.client.patch(url, json=stale), 409, "task_changed")
    coded(await http.client.patch(url, json=stale), 422, "frequent_requires_limit")
    assert await http.repo.get("task-l", user_id=OWNER) == saved


@pytest.mark.asyncio
async def test_patch_with_a_timezone_directory_name_is_invalid_timezone(http):
    created = (await http.client.post("/api/scheduled-tasks", json={**_CREATE, "schedule_type": "cron", "schedule_spec": {"cron": "0 9 * * *"}})).json()
    detail = coded(await http.client.patch(f"/api/scheduled-tasks/{created['id']}", json={"timezone": "Europe"}), 422, "invalid_timezone")
    assert "zoneinfo" not in detail["message"].lower()


@pytest.mark.asyncio
async def test_naive_end_at_is_wall_clock_time_in_the_task_timezone(http):
    response = await http.client.post("/api/scheduled-tasks", json={**_CREATE, "timezone": "Asia/Shanghai", "end_at": "2030-01-01T09:00:00"})
    assert response.status_code == 200, response.text
    assert datetime.fromisoformat(response.json()["end_at"]) == datetime(2030, 1, 1, 1, 0, tzinfo=UTC)
    patched = await http.client.patch(f"/api/scheduled-tasks/{response.json()['id']}", json={"end_at": "2030-06-01T18:30:00"})
    assert datetime.fromisoformat(patched.json()["end_at"]) == datetime(2030, 6, 1, 10, 30, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "field"), [("create", "run_at"), ("update", "run_at"), ("create", "end_at"), ("update", "end_at"), ("resume", "end_at")])
async def test_http_rejects_nonexistent_local_time_without_writing(http, fixed_schedule_clock, operation, field):
    wall_time = "2027-03-14T02:30:00"
    fields = {"schedule_type": "once", "schedule_spec": {"run_at": wall_time}} if field == "run_at" else {"end_at": wall_time}
    if operation == "create":
        response = await http.client.post("/api/scheduled-tasks", json={**_CREATE, "timezone": "America/New_York", **fields})
    else:
        await _seed(http.repo, timezone="America/New_York", next_run_at=datetime(2026, 10, 23, tzinfo=UTC))
        if operation == "resume":
            await http.repo.update("task-l", user_id=OWNER, updates={"status": "paused"})
        before = await http.repo.get("task-l", user_id=OWNER)
        if operation == "update":
            response = await http.client.patch("/api/scheduled-tasks/task-l", json=fields)
        else:
            response = await http.client.post("/api/scheduled-tasks/task-l/resume", json=fields)
    detail = coded(response, 422, "invalid_schedule" if field == "run_at" else "invalid_request")
    assert "does not exist" in detail["message"]
    if operation == "create":
        assert await http.repo.list_by_user(OWNER) == []
    else:
        assert await http.repo.get("task-l", user_id=OWNER) == before
    assert http.launches == []


@pytest.mark.asyncio
async def test_create_keeps_the_prompt_and_stores_the_stop_condition_apart(http):
    response = await http.client.post(
        "/api/scheduled-tasks",
        json={**_CREATE, "goal_objective": "List every unchecked item with its owner", "max_runs": 30, "end_at": "2031-01-01T00:00:00+00:00", "stop_condition": "every item\n on the checklist   is checked"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["prompt"] == _CREATE["prompt"]
    assert body["stop_condition"] == "every item on the checklist is checked"
    assert (body["goal_objective"], body["max_runs"], body["automatic_runs_used"], body["active_run_status"]) == ("List every unchecked item with its owner", 30, 0, None)
    stored = await http.repo.get(body["id"], user_id=OWNER)
    assert stored["prompt"] == _CREATE["prompt"]
    assert "unmet_streak_after_seq" not in body
    blank = await http.client.post("/api/scheduled-tasks", json={**_CREATE, "stop_condition": "  \n "})
    assert blank.json()["stop_condition"] is None


@pytest.mark.asyncio
async def test_patch_sets_and_clears_goal_limits_and_stop_condition(http):
    created = (await http.client.post("/api/scheduled-tasks", json={**_CREATE, "stop_condition": "all checked"})).json()
    url = f"/api/scheduled-tasks/{created['id']}"
    only_stop = await http.client.patch(url, json={"stop_condition": "the release shipped"})
    assert (only_stop.json()["stop_condition"], only_stop.json()["prompt"]) == ("the release shipped", _CREATE["prompt"])
    for empty in (None, ""):
        await http.client.patch(url, json={"stop_condition": "the release shipped"})
        assert (await http.client.patch(url, json={"stop_condition": empty})).json()["stop_condition"] is None
    end_at = "2031-02-03T04:05:00+00:00"
    updated = (await http.client.patch(url, json={"goal_objective": "Report sent", "max_runs": 9, "end_at": end_at})).json()
    assert (updated["goal_objective"], updated["max_runs"], datetime.fromisoformat(updated["end_at"])) == ("Report sent", 9, datetime.fromisoformat(end_at))
    cleared = (await http.client.patch(url, json={"goal_objective": None, "max_runs": None, "end_at": None})).json()
    assert (cleared["goal_objective"], cleared["max_runs"], cleared["end_at"]) == (None, None, None)
    untouched = (await http.client.patch(url, json={"title": "Renamed", "prompt": None})).json()
    assert (untouched["title"], untouched["prompt"]) == ("Renamed", _CREATE["prompt"])
    await http.client.patch(url, json={"goal_objective": "Report sent"})
    coded(await http.client.patch(url, json={"context_mode": "reuse_thread", "thread_id": "thread-1"}), 422, "goal_requires_fresh_thread")


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
async def test_pause_of_a_finished_task_is_task_finished(http, terminal):
    await _seed(http.repo)
    await http.repo.update("task-l", user_id=OWNER, updates={"status": terminal})
    coded(await http.client.post("/api/scheduled-tasks/task-l/pause"), 409, "task_finished")
    assert (await http.repo.get("task-l", user_id=OWNER))["status"] == terminal


@pytest.mark.asyncio
async def test_create_and_duplicate_need_a_running_scheduler_but_validate_first(http, monkeypatch):
    monkeypatch.setattr(scheduled_tasks, "is_scheduler_running", lambda _request: False)
    coded(await http.client.post("/api/scheduled-tasks", json={**_CREATE, "schedule_spec": {"every_seconds": 1}}), 422, "interval_too_short")
    detail = coded(await http.client.post("/api/scheduled-tasks", json=_CREATE), 409, "scheduler_not_running")
    assert "this Gateway process" in detail["message"]
    # The page's Duplicate is a create with the copied definition.
    duplicate = {**_CREATE, "title": "Checklist (copy)", "goal_objective": "Report sent", "max_runs": 3, "stop_condition": "all checked"}
    coded(await http.client.post("/api/scheduled-tasks", json=duplicate), 409, "scheduler_not_running")
    assert await http.repo.list_by_user(OWNER) == []


def test_is_scheduler_running_reads_the_service_of_this_process():
    from app.gateway.deps import is_scheduler_running

    assert is_scheduler_running(SimpleNamespace()) is False
    assert is_scheduler_running(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(scheduled_task_service=None)))) is False
    assert is_scheduler_running(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(scheduled_task_service=SimpleNamespace(is_running=True))))) is True


@pytest.mark.asyncio
async def test_trigger_reports_outcome_thread_and_an_already_waiting_run(http):
    await _seed(http.repo, next_run_at=datetime.now(UTC) + timedelta(hours=1), subagent_enabled=True)
    launched = await http.client.post("/api/scheduled-tasks/task-l/trigger")
    assert launched.status_code == 200, launched.text
    body = launched.json()
    assert (body["id"], body["triggered"], body["outcome"], body["existing"]) == ("task-l", True, "launched", False)
    assert body["thread_id"] == http.launches[0]["thread_id"]
    assert http.launches[0]["subagent_enabled"] is True
    assert http.launches[0]["owner_user_id"] == OWNER
    await _seed(http.repo, "task-q", next_run_at=datetime.now(UTC) + timedelta(hours=1))
    async with http.sf() as session:
        session.add(occurrence("waiting", "task-q", seq=1, status="queued", accounted=False, thread_id="thread-waiting"))
        await session.commit()
    waiting = await http.client.post("/api/scheduled-tasks/task-q/trigger")
    assert waiting.status_code == 200, waiting.text
    assert {key: waiting.json()[key] for key in ("outcome", "existing", "thread_id")} == {"outcome": "queued", "existing": True, "thread_id": "thread-waiting"}
    assert len(await http.runs.list_by_task("task-q")) == 1


@pytest.mark.asyncio
async def test_missing_tasks_and_thread_relations_over_http(http):
    coded(await http.client.get("/api/scheduled-tasks/task-missing"), 404, "task_not_found")
    coded(await http.client.post("/api/scheduled-tasks/task-missing/resume"), 404, "task_not_found")
    coded(await http.client.get("/api/scheduled-tasks/task-missing/runs"), 404, "task_not_found")
    await _seed(http.repo, origin_thread_id="thread-origin")
    async with http.sf() as session:
        session.add(occurrence("ran", "task-l", seq=1, thread_id="thread-run"))
        await session.commit()
    origin = (await http.client.get("/api/threads/thread-origin/scheduled-tasks")).json()
    run = (await http.client.get("/api/threads/thread-run/scheduled-tasks")).json()
    assert [(task["id"], task["thread_relation"]) for task in origin] == [("task-l", "origin")]
    assert [(task["id"], task["thread_relation"], task["thread_run"]["run_number"]) for task in run] == [("task-l", "run", 1)]
    assert run[0]["automatic_runs_used"] == 1
