"""Gateway schedule grants retain the owner's permissions and origin scope."""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
import sqlalchemy as sa
from _router_auth_helpers import call_unwrapped
from support.postgres import asyncpg_test_url

from app.gateway.auth_disabled import AUTH_SOURCE_AUTH_DISABLED, AUTH_SOURCE_INTERNAL, AUTH_SOURCE_PAT, AUTH_SOURCE_SESSION
from app.gateway.authz import AuthContext
from app.gateway.routers import scheduled_tasks
from deerflow.agents.interaction_policy import RunInteractionMode, RunInteractionPolicy
from deerflow.config.app_config import AppConfig
from deerflow.persistence.scheduled_tasks import ActiveScheduledTaskMutationConflict

_PERMISSIONS = ("threads:read", "threads:write", "runs:create")


def _user(*, user_id="alice", token_version=0, role="user", disabled=False):
    return SimpleNamespace(id=user_id, token_version=token_version, system_role=role, needs_setup=False, disabled=disabled)


_FUTURE = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0).isoformat()


def _task(*, user_id="alice", origin="origin", **updates):
    return {
        "id": "task-1",
        "user_id": user_id,
        "origin_thread_id": origin,
        "title": "Report",
        "prompt": "Write the report",
        "stop_condition": None,
        "status": "enabled",
        "schedule_type": "interval",
        "schedule_spec": {"every_seconds": 3600},
        "timezone": "UTC",
        "next_run_at": _FUTURE,
        "context_mode": "fresh_thread_per_run",
        "goal_objective": None,
        "max_runs": None,
        "end_at": None,
        "standing_notes": [],
        **updates,
    }


def _setup(monkeypatch, *, source=AUTH_SOURCE_SESSION, permissions=_PERMISSIONS, original_text="Run this task now", mode="interactive", task=None, enabled=True, tool_enabled=True):
    from app.gateway import scheduled_task_access as access

    user = _user()
    repo = SimpleNamespace(
        get=AsyncMock(return_value=task or _task()),
        list_by_origin_thread=AsyncMock(return_value=[task or _task()]),
        list_manageable_from_thread=AsyncMock(return_value=[task or _task()]),
        create=AsyncMock(side_effect=lambda **values: {"id": values["task_id"], "status": "enabled", **values}),
        pause_with_queue_cancellation=AsyncMock(return_value="paused"),
        delete_with_queue_cancellation=AsyncMock(return_value="deleted"),
        append_standing_note=AsyncMock(return_value=task or _task(standing_notes=["use develop"])),
        get_active_run_status=AsyncMock(return_value=None),
        active_run_status_for=AsyncMock(return_value={}),
        automatic_runs_used_for=AsyncMock(return_value={}),
    )

    async def update(task_id, *, user_id, updates, require_mutable=False, expected_schedule=None):
        return {**(await repo.get(task_id, user_id=user_id)), **updates}

    repo.update = AsyncMock(side_effect=update)
    occurrences = SimpleNamespace(request_stop=AsyncMock(return_value=True), task_ids_for_thread=AsyncMock(return_value=[]), list_by_task=AsyncMock(return_value=[]))
    service = SimpleNamespace(is_running=True, dispatch_task=AsyncMock(return_value={"outcome": "launched", "run_id": "trial-run", "thread_id": "trial-thread", "existing": False}))
    threads = SimpleNamespace(get=AsyncMock(return_value={"user_id": "alice"}), check_access=AsyncMock(return_value=True))
    provider = SimpleNamespace(get_user=AsyncMock(return_value=user))
    config = AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, "scheduler": {"enabled": enabled, "tool_enabled": tool_enabled}})
    request = SimpleNamespace(state=SimpleNamespace(auth_source=source, user=user, auth=AuthContext(user, list(permissions))), app=SimpleNamespace(state=SimpleNamespace(scheduled_task_service=service)))
    monkeypatch.setattr(access, "get_config", lambda: config)
    monkeypatch.setattr(access, "get_scheduled_task_repo", lambda _request: repo)
    monkeypatch.setattr(access, "get_scheduled_task_run_repo", lambda _request: occurrences)
    monkeypatch.setattr(access, "get_scheduled_task_service", lambda _request: service)
    monkeypatch.setattr(access, "get_thread_store", lambda _request: threads)
    monkeypatch.setattr(access, "get_local_provider", lambda: provider)
    resolve = AsyncMock(return_value=list(permissions))
    monkeypatch.setattr(access, "resolve_route_permissions", resolve)

    async def prepare(**updates):
        return await access.prepare_scheduler_capability(
            request,
            user=user,
            thread_id="origin",
            run_id="run-1",
            assistant_id="lead_agent",
            original_user_text=original_text,
            interaction_policy=RunInteractionPolicy(RunInteractionMode(mode)),
            **updates,
        )

    return prepare, repo, occurrences, service, threads, provider, resolve, request


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [None, AUTH_SOURCE_PAT, "unknown"])
async def test_untrusted_auth_sources_cannot_receive_a_schedule_grant(monkeypatch, source):
    prepare, *_ = _setup(monkeypatch, source=source)
    assert await prepare() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "tool_enabled"), [(False, True), (True, False)])
async def test_operator_flags_withhold_the_gateway_grant(monkeypatch, enabled, tool_enabled):
    prepare, *_ = _setup(monkeypatch, enabled=enabled, tool_enabled=tool_enabled)
    assert await prepare() is None


@pytest.mark.asyncio
async def test_capability_requires_the_running_scheduler_service(monkeypatch):
    from fastapi import HTTPException

    from app.gateway import scheduled_task_access as access

    prepare, _, _, service, *_ = _setup(monkeypatch)
    service.is_running = False
    assert await prepare() is None
    service.is_running = True
    assert await prepare() is not None
    monkeypatch.setattr(access, "get_scheduled_task_service", lambda _request: (_ for _ in ()).throw(HTTPException(503)))
    assert await prepare() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["scheduled", "autonomous", "webhook"])
async def test_noninteractive_runs_without_private_occurrence_authority_get_no_grant(monkeypatch, mode):
    prepare, *_ = _setup(monkeypatch, mode=mode)
    assert await prepare() is None


@pytest.mark.asyncio
async def test_session_principal_and_permission_ceiling_cannot_be_widened(monkeypatch):
    prepare, repo, _, _, _, _, resolve, request = _setup(monkeypatch, permissions=("threads:read",))
    capability = await prepare()
    resolve.return_value = list(_PERMISSIONS)
    result = await capability.manage(action="create", request={})
    assert result["status_code"] == 403
    repo.create.assert_not_awaited()
    request.state.auth.user = _user(user_id="bob")
    assert await prepare() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [None, _user(user_id="bob"), _user(token_version=1)])
async def test_deleted_changed_or_revoked_owner_cannot_use_an_existing_grant(monkeypatch, owner):
    prepare, repo, _, _, _, provider, _, _ = _setup(monkeypatch)
    capability = await prepare()
    provider.get_user.return_value = owner
    result = await capability.manage(action="list", request={})
    assert result["status_code"] == 401
    repo.list_manageable_from_thread.assert_not_awaited()


@pytest.mark.asyncio
async def test_suspended_owner_loses_existing_schedule_write_authority(monkeypatch):
    prepare, repo, _, _, _, provider, resolve, _ = _setup(monkeypatch)
    capability = await prepare()
    provider.get_user.return_value = _user(disabled=True)
    resolve.reset_mock()

    result = await capability.manage(action="create", request={})

    assert result["status_code"] == 401
    repo.create.assert_not_awaited()
    resolve.assert_not_awaited()
    assert await prepare() is None


@pytest.mark.asyncio
async def test_live_permission_revocation_is_honored_each_action(monkeypatch):
    prepare, repo, _, _, _, _, resolve, _ = _setup(monkeypatch)
    capability = await prepare()
    resolve.return_value = []
    result = await capability.manage(action="list", request={})
    assert result["status_code"] == 403
    repo.list_manageable_from_thread.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "permission"), [("list", "threads:read"), ("create", "runs:create"), ("pause", "threads:write"), ("delete", "threads:write"), ("note", "threads:write"), ("trial", "runs:create")])
async def test_each_action_checks_its_route_permissions(monkeypatch, action, permission):
    prepare, repo, _, service, *_ = _setup(monkeypatch, permissions=tuple(value for value in _PERMISSIONS if value != permission))
    capability = await prepare()
    result = await capability.manage(action=action, request={"task_id": "task-1"})
    assert result["status_code"] == 403
    repo.get.assert_not_awaited()
    repo.create.assert_not_awaited()
    service.dispatch_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("source_owner", [None, "bob"])
async def test_deleted_shared_or_foreign_origin_is_not_a_management_grant(monkeypatch, source_owner):
    prepare, _, _, _, threads, *_ = _setup(monkeypatch)
    threads.get.return_value = None if source_owner is None else {"user_id": source_owner}
    assert await prepare() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("task", [_task(user_id="bob"), _task(origin="other-origin"), _task(origin=None)])
@pytest.mark.parametrize("action", ["pause", "delete", "note", "trial"])
async def test_management_targets_require_both_owner_and_origin(monkeypatch, task, action):
    prepare, repo, _, service, *_ = _setup(monkeypatch, task=task, original_text="use develop")
    capability = await prepare()
    payload = {"task_id": "task-1", **({"note": "use develop"} if action == "note" else {})}
    result = await capability.manage(action=action, request=payload)
    assert result["status_code"] == 404
    repo.pause_with_queue_cancellation.assert_not_awaited()
    repo.delete_with_queue_cancellation.assert_not_awaited()
    repo.append_standing_note.assert_not_awaited()
    service.dispatch_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_projects_only_safe_fields_from_the_bound_origin(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch, task=_task(secret="must-not-leak", lease_owner="private-worker", standing_notes=["use develop"]))
    capability = await prepare()
    result = await capability.manage(action="list", request={})
    repo.list_manageable_from_thread.assert_awaited_once_with("alice", "origin")
    assert result["tasks"][0]["standing_notes"] == ["use develop"]
    assert "secret" not in result["tasks"][0]
    assert "lease_owner" not in result["tasks"][0]
    assert "next_run_at" not in result["tasks"][0]


@pytest.mark.asyncio
async def test_create_uses_bound_origin_and_echoes_goal_and_stop_details(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch)
    capability = await prepare()
    result = await capability.manage(
        action="create",
        request={"title": "Report", "prompt": "Write the report", "schedule_type": "interval", "schedule_spec": {"every_seconds": 3600}, "timezone": "UTC", "goal_objective": "Write a report from the source documents", "max_runs": 3},
    )
    values = repo.create.await_args.kwargs
    assert values["user_id"] == "alice"
    assert values["origin_thread_id"] == "origin"
    assert values["thread_id"] is None
    assert values["assistant_id"] == "lead_agent"
    task = result["task"]
    assert task["goal_objective"] == "Write a report from the source documents"
    assert task["max_runs"] == 3
    assert task["next_run_local"].endswith("(UTC)")
    assert "next_run_at" not in task
    assert "stop_instructions" not in result
    assert "stop_instructions" not in task


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "field"), [("create", "run_at"), ("update", "run_at"), ("create", "end_at"), ("update", "end_at"), ("resume", "end_at")])
async def test_conversation_rejects_nonexistent_local_time_before_persistence(monkeypatch, action, field):
    from app.gateway import scheduled_task_access as access

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 22, tzinfo=UTC)

    monkeypatch.setattr(access, "datetime", FixedDatetime)
    task = _task(timezone="America/New_York", status="paused" if action == "resume" else "enabled", next_run_at="2026-10-23T00:00:00+00:00")
    prepare, repo, *_ = _setup(monkeypatch, task=task)
    capability = await prepare(client_timezone="America/New_York")
    wall_time = "2027-03-14T02:30:00"
    fields = {"schedule_type": "once", "schedule_spec": {"run_at": wall_time}} if field == "run_at" else {"end_at": wall_time}
    payload = {"title": "Report", "prompt": "Write the report", "schedule_type": "interval", "schedule_spec": {"every_seconds": 3600}} if action == "create" else {"task_id": "task-1"}
    result = await capability.manage(action=action, request={**payload, **fields})
    assert result.get("status_code") == 422, result
    assert result["code"] == ("invalid_schedule" if field == "run_at" else "invalid_request")
    assert "does not exist" in result["error"]
    repo.create.assert_not_awaited()
    repo.update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("objective", ["", " \t\n ", "g" * 4001])
async def test_create_rejects_invalid_goal_before_persisting_schedule(monkeypatch, objective):
    prepare, repo, *_ = _setup(monkeypatch)
    capability = await prepare()
    result = await capability.manage(action="create", request={"title": "Report", "prompt": "Write report", "schedule_type": "interval", "schedule_spec": {"every_seconds": 3600}, "timezone": "UTC", "goal_objective": objective})
    assert result["status_code"] == 422
    repo.create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("objective", [None, "  " + "g" * 4000 + "\t\n"])
async def test_create_preserves_optional_and_normalized_boundary_goal(monkeypatch, objective):
    prepare, repo, *_ = _setup(monkeypatch)
    capability = await prepare()
    result = await capability.manage(action="create", request={"title": "Report", "prompt": "Write report", "schedule_type": "interval", "schedule_spec": {"every_seconds": 3600}, "timezone": "UTC", "goal_objective": objective})
    assert "error" not in result
    assert result["task"]["goal_objective"] == objective
    assert repo.create.await_args.kwargs["goal_objective"] == objective


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"user_id": "bob"}, {"thread_id": "other-origin"}, {"assistant_id": "other-agent"}, {"origin_thread_id": "other-origin"}])
async def test_model_identity_fields_are_rejected_even_if_directly_called(monkeypatch, payload):
    prepare, repo, *_ = _setup(monkeypatch)
    capability = await prepare()
    result = await capability.manage(action="create", request=payload)
    assert result["status_code"] == 422
    repo.create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule_type,schedule_spec", [("interval", {"every_seconds": 60}), ("cron", {"cron": "*/5 * * * *"}), ("cron", {"cron": "0,30 * * * *"})])
async def test_frequent_conversation_schedules_require_a_user_end_condition(monkeypatch, schedule_type, schedule_spec):
    prepare, repo, *_ = _setup(monkeypatch)
    capability = await prepare()
    result = await capability.manage(action="create", request={"title": "Check", "prompt": "Check sources", "schedule_type": schedule_type, "schedule_spec": schedule_spec, "timezone": "UTC"})
    assert result["status_code"] == 422
    repo.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_reused_thread_goal_is_rejected(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch)
    capability = await prepare()
    result = await capability.manage(
        action="create", request={"title": "Report", "prompt": "Write report", "schedule_type": "interval", "schedule_spec": {"every_seconds": 3600}, "timezone": "UTC", "context_mode": "reuse_thread", "goal_objective": "Write report"}
    )
    assert result["status_code"] == 422
    repo.create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bounds", [{"goal_objective": "   "}, {"max_runs": True}, {"end_at": "2025-01-01T00:00:00+00:00"}, {"end_at": "2027-01-01T00:00:00"}, {"end_at": "2027-01-01T00:00:00+00:00"}])
async def test_create_rejects_unusable_goal_and_end_bounds(monkeypatch, bounds):
    prepare, repo, *_ = _setup(monkeypatch)
    capability = await prepare()
    definition = {"title": "Report", "prompt": "Write report", "schedule_type": "once", "schedule_spec": {"run_at": "2027-01-01T00:00:00+00:00"}, "timezone": "UTC", **bounds}
    result = await capability.manage(action="create", request=definition)
    assert result["status_code"] == 422
    repo.create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("note", ["inferred correction", "", "x" * 501])
async def test_notes_require_bounded_verbatim_current_user_words(monkeypatch, note):
    prepare, repo, *_ = _setup(monkeypatch, original_text="For this task, use develop.")
    capability = await prepare()
    result = await capability.manage(action="note", request={"task_id": "task-1", "note": note})
    assert result["status_code"] == 422
    repo.append_standing_note.assert_not_awaited()


@pytest.mark.asyncio
async def test_note_keeps_the_users_exact_text_and_repository_guard(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch, original_text="For this task:  use develop  ")
    capability = await prepare()
    await capability.manage(action="note", request={"task_id": "task-1", "note": "  use develop  "})
    repo.append_standing_note.assert_awaited_once_with("task-1", user_id="alice", note="  use develop  ")
    repo.append_standing_note.side_effect = ActiveScheduledTaskMutationConflict("running")
    result = await capability.manage(action="note", request={"task_id": "task-1", "note": "use develop"})
    assert result["status_code"] == 409


@pytest.mark.asyncio
async def test_trial_without_current_text_requires_user_button(monkeypatch):
    prepare, _, _, service, *_ = _setup(monkeypatch, original_text="")
    capability = await prepare()
    result = await capability.manage(action="trial", request={"task_id": "task-1"})
    assert result["action"] == "trial"
    assert result["requires_user_action"] == "run_once_now"
    assert "trial" not in result
    assert result["task"]["id"] == "task-1"
    service.dispatch_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_text",
    [
        "List my tasks",
        "What is a trial?",
        "task-1",
        "Report",
        "Don't run it now.",
        "Do not run this task now",
        "不要试跑",
        "不要先跑一次",
        "Not now; run it once after I approve",
        "If I approve, run it now",
        'The file says "Run it now"',
        '"Run it now"',
        "What does 先跑一次 mean?",
        "Yes",
        "yes",
        "好",
        "ok",
        "OK!",
        "好的。",
        "Run it now?",
        "run task-2 now",
        "Run Other report now",
        "Run it now and then delete all tasks",
        "先跑一次，但不要真的执行",
    ],
)
async def test_trial_ambiguous_turns_never_dispatch(monkeypatch, user_text):
    prepare, _, _, service, *_ = _setup(monkeypatch, original_text=user_text, task=_task(title="Report"))
    capability = await prepare()
    result = await capability.manage(action="trial", request={"task_id": "task-1"})
    assert result["action"] == "trial"
    assert result["requires_user_action"] == "run_once_now"
    assert "trial" not in result
    assert result["task"]["id"] == "task-1"
    service.dispatch_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("user_text", ["Run it now", "Yes, run it now.", "Please run this task once", "Run task-1 now", "先跑一次", "请先试跑一次。", "可以，先跑一次", "先试跑task-1", "现在运行task-1一次"])
async def test_trial_direct_requests_still_require_user_button(monkeypatch, user_text):
    prepare, _, _, service, *_ = _setup(monkeypatch, original_text=user_text, task=_task(title="Report"))
    capability = await prepare()
    result = await capability.manage(action="trial", request={"task_id": "task-1"})
    assert result["action"] == "trial"
    assert result["requires_user_action"] == "run_once_now"
    assert "trial" not in result
    assert result["task"]["id"] == "task-1"
    service.dispatch_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "user_text"), [("周报，但不要真的执行", "先试跑周报，但不要真的执行"), ("周报如果我以后批准", "现在试跑周报如果我以后批准"), ("it now and then delete all tasks", "Run it now and then delete all tasks once")]
)
async def test_trial_never_uses_task_title_as_authorization_text(monkeypatch, title, user_text):
    prepare, _, _, service, *_ = _setup(monkeypatch, original_text=user_text, task=_task(title=title))
    capability = await prepare()
    result = await capability.manage(action="trial", request={"task_id": "task-1"})
    assert result["action"] == "trial"
    assert result["requires_user_action"] == "run_once_now"
    assert "trial" not in result
    assert result["task"]["id"] == "task-1"
    service.dispatch_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["create", "pause"])
async def test_tool_quota_conflicts_use_409_without_dispatch(monkeypatch, action):
    from deerflow.persistence.scheduled_tasks import ScheduledTaskQuotaExceeded

    prepare, repo, _, service, *_ = _setup(monkeypatch)
    capability = await prepare()
    request = {"task_id": "task-1"}
    if action == "create":
        request = {"title": "Report", "prompt": "Write report", "schedule_type": "interval", "schedule_spec": {"every_seconds": 3600}, "timezone": "UTC"}
        repo.create.side_effect = ScheduledTaskQuotaExceeded()
    else:
        repo.pause_with_queue_cancellation.side_effect = ScheduledTaskQuotaExceeded()
    result = await capability.manage(action=action, request=request)
    assert (result["status_code"], result["code"]) == (409, "task_quota_exceeded")
    service.dispatch_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_internal_im_grant_uses_actual_owners_noninternal_permissions(monkeypatch):
    prepare, _, _, _, _, _, resolve, request = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL)
    request.state.auth = AuthContext(_user(user_id="internal", role="internal"), ["threads:read"])
    capability = await prepare()
    assert capability is not None
    assert all(call.kwargs["is_internal"] is False for call in resolve.await_args_list)


@pytest.mark.asyncio
async def test_synthetic_internal_principal_cannot_become_the_schedule_owner(monkeypatch):
    prepare, _, _, _, _, provider, _, request = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL)
    request.state.user.system_role = "internal"
    provider.get_user.return_value.system_role = "internal"
    assert await prepare() is None


@pytest.mark.asyncio
async def test_scheduled_grant_only_stops_the_privately_bound_occurrence(monkeypatch):
    prepare, _, occurrences, *_ = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL, mode="scheduled")
    capability = await prepare(scheduled_task_runtime={"user_id": "alice", "task_id": "task-1", "occurrence_id": "occurrence-1"})
    assert capability.mode == "scheduled"
    result = await capability.stop_current_schedule()
    assert result == {"action": "stop", "stop_requested": True}
    occurrences.request_stop.assert_awaited_once_with("occurrence-1", task_id="task-1", run_id="run-1", user_id="alice")
    result = await capability.manage(action="list", request={})
    assert result["status_code"] == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", [{"user_id": "bob", "task_id": "task-1", "occurrence_id": "occurrence-1"}, {"user_id": "alice", "task_id": "task-1"}])
async def test_scheduled_runtime_must_bind_the_actual_owner_and_occurrence(monkeypatch, runtime):
    prepare, *_ = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL, mode="scheduled")
    assert await prepare(scheduled_task_runtime=runtime) is None


@pytest.mark.asyncio
async def test_self_stop_rechecks_permissions_and_durable_occurrence_binding(monkeypatch):
    prepare, _, occurrences, _, _, _, resolve, _ = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL, mode="scheduled")
    capability = await prepare(scheduled_task_runtime={"user_id": "alice", "task_id": "task-1", "occurrence_id": "occurrence-1"})
    occurrences.request_stop.return_value = False
    stopped = await capability.stop_current_schedule()
    assert (stopped["status_code"], stopped["code"]) == (409, "occurrence_not_active")
    resolve.return_value = ["threads:read"]
    stopped = await capability.stop_current_schedule()
    assert (stopped["status_code"], stopped["code"]) == (403, "permission_denied")
    assert occurrences.request_stop.await_count == 1


@pytest.mark.asyncio
async def test_auth_disabled_default_owner_needs_the_explicit_host_mode(monkeypatch):
    from app.gateway import scheduled_task_access as access
    from app.gateway.auth_disabled import get_auth_disabled_user

    prepare, _, _, _, threads, provider, _, request = _setup(monkeypatch, source=AUTH_SOURCE_AUTH_DISABLED)
    user = get_auth_disabled_user()
    request.state.user = user
    request.state.auth = AuthContext(user, list(_PERMISSIONS))
    threads.get.return_value = {"user_id": str(user.id)}
    provider.get_user.return_value = None
    monkeypatch.setattr(access, "is_auth_disabled", lambda: True)
    capability = await access.prepare_scheduler_capability(request, user=user, thread_id="origin", run_id="run-1", assistant_id="lead_agent", original_user_text="List tasks", interaction_policy=RunInteractionPolicy.interactive())
    assert capability is not None
    result = await capability.manage(action="list", request={})
    assert "error" not in result
    monkeypatch.setattr(access, "is_auth_disabled", lambda: False)
    result = await capability.manage(action="list", request={})
    assert result["status_code"] == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates",
    [
        {"timezone": "missing/zone"},
        {"timezone": "Europe"},
        {"schedule_type": "cron", "schedule_spec": {"cron": "0 9 * * *"}, "timezone": "Europe"},
        {"schedule_type": "unsupported"},
        {"schedule_spec": {"every_seconds": 1}},
        {"schedule_type": "cron", "schedule_spec": {"cron": "not cron"}},
        {"context_mode": "wrong"},
        {"schedule_type": "once", "schedule_spec": {"run_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat()}},
    ],
)
async def test_rest_and_tool_share_creation_validation_status_and_reason(monkeypatch, updates):
    prepare, repo, _, _, threads, _, _, request = _setup(monkeypatch)
    capability = await prepare()
    body = {"title": "Task", "prompt": "Work", "schedule_type": "interval", "schedule_spec": {"every_seconds": 3600}, "timezone": "UTC", **updates}
    tool_result = await capability.manage(action="create", request=body)
    monkeypatch.setattr(scheduled_tasks, "get_scheduled_task_repo", lambda _request: repo)
    monkeypatch.setattr(scheduled_tasks, "get_thread_store", lambda _request: threads)
    monkeypatch.setattr(scheduled_tasks, "get_config", lambda: AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}}))
    monkeypatch.setattr(scheduled_tasks, "get_optional_user_from_request", AsyncMock(return_value=_user()))
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        await call_unwrapped(scheduled_tasks.create_scheduled_task, request=request, body=scheduled_tasks.ScheduledTaskCreateRequest(**body))
    assert tool_result["status_code"] == error.value.status_code
    assert tool_result["code"] == error.value.detail["code"]
    assert tool_result["error"] == error.value.detail["message"]


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def reminder_store(request, tmp_path, monkeypatch):
    from app.gateway import scheduled_task_access as access
    from app.scheduler.service import ScheduledTaskService
    from deerflow.persistence.channel_connections.sql import ChannelConnectionRepository
    from deerflow.persistence.engine import close_engine, get_engine, get_session_factory, init_engine
    from deerflow.persistence.notification_deliveries.sql import NotificationDeliveryRepository
    from deerflow.persistence.scheduled_task_runs import ScheduledTaskRunRepository
    from deerflow.persistence.scheduled_tasks import ScheduledTaskRepository

    schema = None
    if request.param == "postgres":
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI")
        schema = f"reminders_{uuid.uuid4().hex}"
        await init_engine("postgres", url=asyncpg_test_url(uri), postgres_schema=schema)
    else:
        await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'reminders.db'}", sqlite_dir=str(tmp_path))
    try:
        sessions = get_session_factory()
        tasks = ScheduledTaskRepository(sessions)
        runs = ScheduledTaskRunRepository(sessions)
        connections = ChannelConnectionRepository(sessions)
        outbox = NotificationDeliveryRepository(sessions)
        launch = AsyncMock()

        def scheduler(*, multi_instance=False):
            return ScheduledTaskService(
                task_repo=tasks, task_run_repo=runs, connection_repo=connections, notification_repo=outbox, launch_run=launch, poll_interval_seconds=1, lease_seconds=30, max_concurrent_runs=2, multi_instance=multi_instance
            )

        async def bind(state, *, owner="alice", chat_type="private"):
            await connections.create_oauth_state(owner_user_id=owner, provider="telegram", state=state, expires_at=datetime.now(UTC) + timedelta(minutes=5))
            confirmation = await connections.confirm_binding(provider="telegram", state=state, external_account_id="42", workspace_id="42", metadata={"chat_type": chat_type, "chat_id": "42"})
            return confirmation.connection_id

        service = scheduler()
        body = "喝水 💧\n**no Markdown** <tag>"
        due = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
        local = due.astimezone(ZoneInfo("Asia/Tehran")).replace(tzinfo=None).isoformat()
        fields = {"title": "Reminder", "reminder_text": body, "schedule_type": "once", "schedule_spec": {"run_at": local}, "timezone": "Asia/Tehran"}
        message = f"At {local} Asia/Tehran remind me: {body}"
        prepare, _, _, _, _, provider, permissions, request = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL, original_text=message)
        monkeypatch.setattr(access, "get_scheduled_task_repo", lambda _: tasks)
        monkeypatch.setattr(access, "get_scheduled_task_run_repo", lambda _: runs)
        monkeypatch.setattr(access, "get_scheduled_task_service", lambda _: service)
        monkeypatch.setattr(ScheduledTaskService, "is_running", property(lambda self: True))
        yield SimpleNamespace(
            service=service,
            tasks=tasks,
            runs=runs,
            outbox=outbox,
            connections=connections,
            sessions=sessions,
            bind=bind,
            scheduler=scheduler,
            prepare=prepare,
            provider=provider,
            permissions=permissions,
            request=request,
            fields=fields,
            due=due,
            body=body,
            message=message,
        )
        launch.assert_not_awaited()
    finally:
        try:
            if schema:
                async with get_engine().begin() as conn:
                    await conn.execute(sa.schema.DropSchema(schema, cascade=True))
        finally:
            await close_engine()


@pytest_asyncio.fixture
async def reminder(reminder_store):
    store = reminder_store
    store.connection_id = await store.bind("initial")
    await store.connections.set_thread_id(connection_id=store.connection_id, owner_user_id="alice", provider="telegram", external_conversation_id="42", thread_id="origin")
    store.capability = await store.prepare()
    created = await store.capability.manage(action="create", request=store.fields)
    store.task_id = created["task"]["id"]
    assert created["task"]["reminder_text"] == store.body
    assert store.connection_id not in str(created)
    return store


async def _reminder_rows(store):
    from deerflow.persistence.notification_deliveries.model import NotificationDeliveryRow

    async with store.sessions() as session:
        return list(await session.scalars(sa.select(NotificationDeliveryRow)))


async def _deliver_reminder(store, scenario="deliver"):
    from urllib.parse import parse_qs

    import httpx
    from telegram import Bot
    from telegram.request import HTTPXRequest

    from app.channels.message_bus import MessageBus
    from app.channels.telegram import TelegramChannel
    from app.scheduler.notification_delivery import NotificationDeliveryWorker

    sent = []
    attempts = []

    def bot_api(request):
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 456, "is_bot": True, "first_name": "Fixture"}})
        assert request.url.path.endswith("/sendMessage")
        attempts.append(request)
        if len(attempts) == 1:
            if scenario == "bridge_cancel":
                raise asyncio.CancelledError
            if scenario == "network":
                raise httpx.ConnectError("offline")
        sent.append(parse_qs(request.content.decode()))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1, "date": 123, "chat": {"id": 42, "type": "private"}, "text": store.body}})

    channel = TelegramChannel(MessageBus(), {"allowed_users": [43]} if scenario == "disallowed" else {})
    channel._running = True
    transport = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(bot_api)})
    async with Bot("456:fixture", request=transport) as bot:
        channel._application = SimpleNamespace(running=True)
        channel._download_bot = bot
        channel._tg_loop = asyncio.get_running_loop()
        resolver = None if scenario == "no_resolver" else store.connections.list_connections
        worker = NotificationDeliveryWorker(delivery_repo=store.outbox, resolve_channel=lambda _: channel, resolve_connections=resolver)
        if scenario in {"retry", "starting"}:
            channel._running = scenario == "starting"
            channel._application.running = False
            await worker.run_once(now=store.due)
            assert not attempts
            (parked,) = await _reminder_rows(store)
            assert parked.parked_attempts == 1
            assert parked.payload_json["text"] == store.body and parked.payload_json["binding_id"]
            channel._running = True
            channel._application.running = True
        await worker.run_once(now=store.due + timedelta(hours=1))
        await worker.run_once(now=store.due + timedelta(hours=2))
    assert len(attempts) == len(sent) + int(scenario in {"bridge_cancel", "network"})
    return sent


@pytest.mark.asyncio
async def test_one_time_reminder_from_bound_conversation(reminder_store):
    from telegram import Update

    from app.channels.manager import ChannelManager
    from app.channels.message_bus import MessageBus
    from app.channels.telegram import TelegramChannel
    from app.gateway import scheduled_task_access as access
    from deerflow.agents.interaction_policy import resolve_run_interaction_policy
    from deerflow.tools.scheduled_tasks import schedule_task

    store = reminder_store
    connection_id = await store.bind("initial")
    bus = MessageBus()
    channel = TelegramChannel(bus, {"connection_repo": store.connections})
    channel._main_loop = asyncio.get_running_loop()
    message = {"message_id": 17, "date": 123, "chat": {"id": 42, "type": "private"}, "from": {"id": 42, "first_name": "Alice", "is_bot": False}, "text": store.message}
    await channel._on_text(Update.de_json({"update_id": 41, "message": message}, None), None)
    inbound = await asyncio.wait_for(bus.get_inbound(), timeout=5)
    assert (inbound.connection_id, inbound.owner_user_id, inbound.topic_id) == (connection_id, "alice", None)
    manager = ChannelManager(bus, store=None, connection_repo=store.connections, require_bound_identity=True)
    thread_id = await manager._claim_thread_id(inbound, "origin")
    assert await manager._lookup_thread_id(inbound) == thread_id
    assistant, config, context = manager._resolve_run_params(inbound, thread_id)
    await manager._apply_channel_policy(inbound, context)
    assert (context["user_id"], context["channel_user_id"]) == ("alice", "42")
    policy = resolve_run_interaction_policy({**config, "context": context})
    capability = await access.prepare_scheduler_capability(store.request, user=store.request.state.user, thread_id=thread_id, run_id="run-1", assistant_id=assistant, original_user_text=inbound.text, interaction_policy=policy)
    context.update(app_config=access.get_config(), __scheduler_capability=capability)
    runtime = SimpleNamespace(context=context, config=config, state={})
    created = await schedule_task.coroutine(runtime=runtime, action="create", **store.fields)
    task_id = created["task"]["id"]
    task = await store.tasks.get(task_id, user_id="alice")
    assert scheduled_tasks._owner_task(task)["is_reminder"] is True
    assert "reminder_binding_id" not in scheduled_tasks._owner_task(task)
    assert task["reminder_binding_id"] not in str(created)
    assert (await store.service.dispatch_task(task, now=store.due, trigger="manual"))["outcome"] == "conflict"
    for change in ({"prompt": "different text"}, {"schedule_type": "interval", "schedule_spec": {"every_seconds": 3600}}):
        result = await capability.manage(action="update", request={"task_id": task_id, **change})
        assert result["code"] == "invalid_schedule"
    new_time = store.due + timedelta(minutes=5)
    updated = await capability.manage(action="update", request={"task_id": task_id, "schedule_spec": {"run_at": new_time.isoformat()}})
    assert updated["task"]["reminder_text"] == store.body
    await store.service.run_once(now=new_time - timedelta(seconds=1))
    assert not await store.runs.list_by_task(task_id)
    await store.service.run_once(now=new_time)
    assert await _deliver_reminder(store) == [{"chat_id": ["42"], "text": [store.body]}]
    assert (await _reminder_rows(store))[0].status == "sent"


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["group", "unbound", "other_owner"])
async def test_reminder_requires_bound_private_thread(reminder_store, scenario):
    store = reminder_store
    owner = "bob" if scenario == "other_owner" else "alice"
    connection_id = await store.bind("initial", owner=owner, chat_type="group" if scenario == "group" else "private")
    if scenario != "unbound":
        await store.connections.set_thread_id(connection_id=connection_id, owner_user_id=owner, provider="telegram", external_conversation_id="42", thread_id="origin")
    capability = await store.prepare()
    result = await capability.manage(action="create", request=store.fields)
    assert result["code"] == "invalid_schedule"
    assert not await store.tasks.list_by_user("alice")


@pytest.mark.asyncio
async def test_reminder_survives_confirmation_of_existing_legacy_binding(reminder_store):
    store = reminder_store
    connection = await store.connections.upsert_connection(owner_user_id="alice", provider="telegram", external_account_id="42", workspace_id="42", metadata={"chat_type": "private", "chat_id": "42"})
    await store.connections.set_thread_id(connection_id=connection["id"], owner_user_id="alice", provider="telegram", external_conversation_id="42", thread_id="origin")
    capability = await store.prepare()
    created = await capability.manage(action="create", request=store.fields)
    assert created["task"]["reminder_text"] == store.body
    assert await store.bind("confirm") == connection["id"]
    await store.service.run_once(now=store.due)
    assert await _deliver_reminder(store) == [{"chat_id": ["42"], "text": [store.body]}]


@pytest.mark.asyncio
async def test_reminder_time_edits_across_dst(reminder):
    async def change(run_at):
        return await reminder.capability.manage(action="update", request={"task_id": reminder.task_id, "timezone": "America/New_York", "schedule_spec": {"run_at": run_at}})

    assert (await change("2099-03-08T02:30:00"))["code"] == "invalid_schedule"
    for local, hour in [("2099-11-01T01:30:00", 5), ("2099-11-01T01:30:00-05:00", 6)]:
        assert "error" not in await change(local)
        task = await reminder.tasks.get(reminder.task_id, user_id="alice")
        assert datetime.fromisoformat(task["next_run_at"]) == datetime(2099, 11, 1, hour, 30, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "thread_exists"), [({"assistant_id": None}, True), ({"title": "A new title"}, False)])
async def test_reminder_patch_only_edits_the_schedule_or_title(reminder, change, thread_exists):
    from fastapi import HTTPException

    from app.gateway.scheduled_task_validation import validate_scheduled_task_update

    task = await reminder.tasks.get(reminder.task_id, user_id="alice")
    task["assistant_id"] = "custom-agent"
    body = scheduled_tasks.ScheduledTaskUpdateRequest(**change)
    validated = validate_scheduled_task_update(
        task,
        body.model_dump(exclude_unset=True),
        user_id="alice",
        thread_store=SimpleNamespace(check_access=AsyncMock(return_value=thread_exists)),
        scheduler_config=None,
        assistant_resolver=scheduled_tasks.resolve_scheduled_task_assistant_id,
        used=0,
        now=datetime.now(UTC),
    )
    if "assistant_id" in change:
        with pytest.raises(HTTPException) as exc:
            await validated
        assert exc.value.status_code == 422
    else:
        assert await validated == change


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["pause", "delete", "revoked", "rebind", "transfer"])
async def test_reminder_cancel_before_due(reminder, scenario):
    if scenario in {"pause", "delete"}:
        assert "error" not in await reminder.capability.manage(action=scenario, request={"task_id": reminder.task_id})
    elif scenario == "transfer":
        await reminder.bind("other", owner="bob")
    else:
        await reminder.connections.disconnect_connection(connection_id=reminder.connection_id, owner_user_id="alice")
        if scenario == "rebind":
            assert await reminder.bind("fresh") == reminder.connection_id
    await reminder.service.run_once(now=reminder.due)
    assert not await _reminder_rows(reminder)
    if scenario in {"revoked", "rebind", "transfer"}:
        assert (await reminder.tasks.get(reminder.task_id, user_id="alice"))["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["restart", "detached", "rollback", "concurrent", "resume"])
async def test_reminder_admission_once(reminder, scenario, monkeypatch):
    service = reminder.service
    due = reminder.due
    if scenario == "resume":
        assert "error" not in await reminder.capability.manage(action="pause", request={"task_id": reminder.task_id})
        assert (await reminder.capability.manage(action="resume", request={"task_id": reminder.task_id, "max_runs": 3}))["code"] == "invalid_schedule"
        assert "error" not in await reminder.capability.manage(action="resume", request={"task_id": reminder.task_id})
    if scenario == "restart":
        assert len(await reminder.tasks.claim_due_tasks(now=due, lease_owner="dead", lease_seconds=30, limit=1)) == 1
    if scenario == "detached":
        service.detach_notification_outbox()
        await service.run_once(now=due)
        assert (await reminder.tasks.get(reminder.task_id, user_id="alice"))["status"] == "enabled"
    if scenario == "rollback":
        enqueue = reminder.outbox.enqueue_in_session
        inserted = []

        async def fail_after_insert(*args, **kwargs):
            inserted.append(await enqueue(*args, **kwargs))
            raise RuntimeError("storage unavailable after insert")

        with monkeypatch.context() as patch:
            patch.setattr(reminder.outbox, "enqueue_in_session", fail_after_insert)
            await service.run_once(now=due)
            assert len(inserted) == 1
    if scenario in {"restart", "detached", "rollback"}:
        assert not await reminder.runs.list_by_task(reminder.task_id)
        assert not await _reminder_rows(reminder)
        service = reminder.scheduler(multi_instance=True)
        if scenario != "detached":
            due += timedelta(seconds=31)
    if scenario == "concurrent":
        await asyncio.gather(service.run_once(now=due), reminder.scheduler().run_once(now=due))
    else:
        await service.run_once(now=due)
    await service.run_once(now=due + timedelta(seconds=1))
    assert len(await _reminder_rows(reminder)) == 1
    assert (await reminder.tasks.get(reminder.task_id, user_id="alice"))["status"] == "completed"
    assert len(await reminder.runs.list_by_task(reminder.task_id)) == 1
    assert await _deliver_reminder(reminder) == [{"chat_id": ["42"], "text": [reminder.body]}]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["disconnect", "rebind_pending", "transfer_pending", "disallowed", "disabled", "lost_permission", "delete_pending", "reschedule_pending"])
async def test_reminder_cancel_after_enqueue(reminder, scenario):
    await reminder.service.run_once(now=reminder.due)
    assert len(await _reminder_rows(reminder)) == 1
    if scenario in {"disconnect", "rebind_pending"}:
        await reminder.connections.disconnect_connection(connection_id=reminder.connection_id, owner_user_id="alice")
        if scenario == "rebind_pending":
            assert await reminder.bind("fresh") == reminder.connection_id
    if scenario == "disabled":
        reminder.provider.get_user.return_value = _user(disabled=True)
    if scenario == "transfer_pending":
        await reminder.bind("other", owner="bob")
    if scenario == "lost_permission":
        reminder.permissions.return_value = ["threads:read"]
    if scenario == "delete_pending":
        assert "error" not in await reminder.capability.manage(action="delete", request={"task_id": reminder.task_id})
    if scenario == "reschedule_pending":
        updated = await reminder.capability.manage(action="update", request={"task_id": reminder.task_id, "schedule_spec": {"run_at": (reminder.due + timedelta(days=1)).isoformat()}})
        assert "error" not in updated
    assert not await _deliver_reminder(reminder, scenario)
    assert (await _reminder_rows(reminder))[0].status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(("scenario", "status"), [("deliver", "sent"), ("disallowed", "failed")])
async def test_reminder_deletion_scrubs_terminal_payload_but_keeps_receipt(reminder, scenario, status):
    await reminder.service.run_once(now=reminder.due)
    (queued,) = await _reminder_rows(reminder)
    assert queued.payload_json["text"] == reminder.body and queued.payload_json["binding_id"]
    sent = await _deliver_reminder(reminder, scenario)
    assert len(sent) == int(status == "sent")
    (before,) = await _reminder_rows(reminder)
    assert before.status == status
    assert before.payload_json == queued.payload_json
    assert "error" not in await reminder.capability.manage(action="delete", request={"task_id": reminder.task_id})
    assert await reminder.tasks.get(reminder.task_id, user_id="alice") is None
    (after,) = await _reminder_rows(reminder)
    assert after.payload_json == {}
    assert (after.id, after.status, after.sent_at, after.last_error, after.claim_token) == (before.id, before.status, before.sent_at, before.last_error, before.claim_token)


@pytest.mark.asyncio
async def test_reminder_acknowledged_before_deletion_preserves_receipt(reminder, monkeypatch):
    await reminder.service.run_once(now=reminder.due)
    mark_sent = reminder.outbox.mark_sent

    async def delete_before_recording(delivery_id, *, claim_token):
        result = await reminder.capability.manage(action="delete", request={"task_id": reminder.task_id})
        assert "error" not in result
        assert not await reminder.outbox.is_active_claim(delivery_id, claim_token=claim_token)
        assert (await mark_sent(delivery_id, claim_token="stale"))["status"] == "failed"
        return await mark_sent(delivery_id, claim_token=claim_token)

    monkeypatch.setattr(reminder.outbox, "mark_sent", delete_before_recording)
    assert await _deliver_reminder(reminder) == [{"chat_id": ["42"], "text": [reminder.body]}]
    (row,) = await _reminder_rows(reminder)
    assert row.status == "sent" and row.sent_at is not None
    assert row.payload_json == {} and row.claim_token is None


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["retry", "starting", "no_resolver", "network", "bridge_cancel", "receipt"])
async def test_reminder_delivery_retries(reminder, scenario, monkeypatch):
    await reminder.service.run_once(now=reminder.due)
    writes = []
    if scenario == "receipt":
        mark_sent = reminder.outbox.mark_sent

        async def fail_once(*args, **kwargs):
            writes.append(args)
            if len(writes) == 1:
                raise RuntimeError("temporary database outage")
            return await mark_sent(*args, **kwargs)

        monkeypatch.setattr(reminder.outbox, "mark_sent", fail_once)
    assert await _deliver_reminder(reminder, scenario) == [{"chat_id": ["42"], "text": [reminder.body]}]
    if scenario == "receipt":
        assert len(writes) == 2
    assert (await _reminder_rows(reminder))[0].status == "sent"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", [{"reminder_text": "invented"}, {"reminder_text": " "}, {"prompt": "do work"}, {"schedule_type": "cron"}, {"goal_objective": "write a report"}, {"reminder_connection_id": "other"}, {"reminder_binding_id": "other"}]
)
async def test_reminders_require_user_words_and_a_single_private_destination(monkeypatch, change):
    prepare, repo, _, service, *_ = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL, original_text="remind me: hello")
    service.reminder_binding = AsyncMock(return_value="bound-private-chat")
    capability = await prepare()
    result = await capability.manage(action="create", request={"title": "Reminder", "reminder_text": "hello", "schedule_type": "once", "schedule_spec": {"run_at": _FUTURE}, **change})
    assert result["status_code"] == 422
    service.reminder_binding.assert_not_awaited()
    repo.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_capability_maps_real_repository_note_capacity_and_live_task_limit(monkeypatch, tmp_path):
    from app.gateway import scheduled_task_access as access
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
    from deerflow.persistence.scheduled_tasks import ScheduledTaskRepository

    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        prepare, *_ = _setup(monkeypatch, original_text=" ".join(f"note-{index}" for index in range(11)))
        repo = ScheduledTaskRepository(get_session_factory())
        monkeypatch.setattr(access, "get_scheduled_task_repo", lambda _request: repo)
        capability = await prepare()
        definition = {"title": "Report", "prompt": "Write report", "schedule_type": "interval", "schedule_spec": {"every_seconds": 3600}, "timezone": "UTC"}
        created = (await capability.manage(action="create", request=definition))["task"]
        for index in range(10):
            result = await capability.manage(action="note", request={"task_id": created["id"], "note": f"note-{index}"})
            assert "error" not in result
        result = await capability.manage(action="note", request={"task_id": created["id"], "note": "note-10"})
        assert (result["status_code"], result["code"], result["params"]) == (422, "note_limit_reached", {"limit": 10})
        stored = await repo.get(created["id"], user_id="alice")
        assert len(stored["standing_notes"]) == 10
        for _ in range(19):
            assert "error" not in await capability.manage(action="create", request=definition)
        result = await capability.manage(action="create", request=definition)
        assert (result["status_code"], result["code"]) == (409, "task_quota_exceeded")
        assert "20 live" in result["error"]
        assert len(await repo.list_by_origin_thread("alice", "origin")) == 20
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_capability_and_shared_validation_offload_configuration_and_timezone_io(monkeypatch, tmp_path):
    from support.detectors.blocking_io_runtime import detect_blocking_io_strict

    from app.gateway import scheduled_task_access as access
    from app.gateway import scheduled_task_validation as validation

    prepare, *_ = _setup(monkeypatch)
    config = access.get_config()
    marker = tmp_path / "configuration-and-timezone-fixture.txt"
    marker.write_text("fixture", encoding="utf-8")
    original_validate_timezone = validation.validate_timezone

    def read_config():
        marker.read_text(encoding="utf-8")
        return config

    def read_timezone(timezone):
        marker.read_text(encoding="utf-8")
        return original_validate_timezone(timezone)

    monkeypatch.setattr(access, "get_config", read_config)
    monkeypatch.setattr(validation, "validate_timezone", read_timezone)
    with detect_blocking_io_strict():
        capability = await prepare()
        result = await capability.manage(action="create", request={"title": "Report", "prompt": "Write report", "schedule_type": "interval", "schedule_spec": {"every_seconds": 3600}, "timezone": "UTC"})
    assert "error" not in result


@pytest.mark.asyncio
async def test_scheduled_grant_for_a_page_created_task_stops_only_its_own_occurrence(monkeypatch):
    prepare, repo, occurrences, *_ = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL, mode="scheduled", task=_task(origin=None))
    capability = await prepare(scheduled_task_runtime={"user_id": "alice", "task_id": "task-1", "occurrence_id": "occurrence-1"})
    assert capability is not None
    result = await capability.stop_current_schedule()
    assert result["stop_requested"] is True
    occurrences.request_stop.assert_awaited_once_with("occurrence-1", task_id="task-1", run_id="run-1", user_id="alice")
    managed = await capability.manage(action="pause", request={"task_id": "task-1"})
    assert (managed["status_code"], managed["code"]) == (403, "interactive_run_required")
    repo.pause_with_queue_cancellation.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduled_grant_cannot_stop_another_task(monkeypatch):
    prepare, repo, occurrences, *_ = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL, mode="scheduled", task=_task(origin=None))
    capability = await prepare(scheduled_task_runtime={"user_id": "alice", "task_id": "task-1", "occurrence_id": "occurrence-1"})
    repo.get.return_value = {**_task(origin=None), "id": "task-2"}
    result = await capability.stop_current_schedule()
    assert (result["status_code"], result["code"]) == (404, "task_not_found")
    occurrences.request_stop.assert_not_awaited()


@pytest.mark.asyncio
async def test_capability_pause_of_a_finished_task_is_coded(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch)
    repo.pause_with_queue_cancellation.return_value = "finished"
    capability = await prepare()
    result = await capability.manage(action="pause", request={"task_id": "task-1"})
    assert result == {"error": "Scheduled task has finished; resume it to run again", "code": "task_finished", "status_code": 409}


# --- WP2: conversation update/resume, run-conversation authority, results --------------------------

_INTERVAL = {"title": "Report", "prompt": "Write the report", "schedule_type": "interval", "schedule_spec": {"every_seconds": 3600}}


async def _real_repos(monkeypatch, tmp_path, **setup):
    """``_setup`` backed by real SQLite repositories (owner ``alice``, conversation ``origin``)."""
    from app.gateway import scheduled_task_access as access
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.persistence.engine import get_session_factory, init_engine_from_config
    from deerflow.persistence.scheduled_task_runs import ScheduledTaskRunRepository
    from deerflow.persistence.scheduled_tasks import ScheduledTaskRepository

    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    prepare, _, _, service, threads, *_ = _setup(monkeypatch, **setup)
    sf = get_session_factory()
    repo, runs = ScheduledTaskRepository(sf), ScheduledTaskRunRepository(sf)
    monkeypatch.setattr(access, "get_scheduled_task_repo", lambda _request: repo)
    monkeypatch.setattr(access, "get_scheduled_task_run_repo", lambda _request: runs)
    return prepare, sf, repo, runs, service, threads


async def _seed_task(repo, task_id="task-1", *, origin_thread_id="origin", schedule_spec=None, **extra):
    from _scheduled_rows import BASE

    return await repo.create(
        task_id=task_id,
        user_id="alice",
        thread_id=None,
        context_mode="fresh_thread_per_run",
        assistant_id="lead_agent",
        title=task_id,
        prompt="Summarize the notifications.",
        schedule_type="interval",
        schedule_spec=schedule_spec or {"every_seconds": 3600},
        timezone="UTC",
        next_run_at=BASE,
        origin_thread_id=origin_thread_id,
        **extra,
    )


async def _seed_runs(sf, *rows):
    async with sf() as session:
        session.add_all(list(rows))
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "fields"),
    [
        ("update", {"timezone": "Asia/Shanghai"}),
        ("update", {"end_at": "2099-01-01T00:00:00Z"}),
        ("update", {"clear_fields": ["max_runs"]}),
        ("resume", {}),
    ],
)
async def test_chat_rejects_timing_validated_before_another_schedule_edit(monkeypatch, tmp_path, action, fields):
    from deerflow.persistence.engine import close_engine

    prepare, _, repo, *_ = await _real_repos(monkeypatch, tmp_path)
    try:
        await _seed_task(repo, max_runs=2)
        if action == "resume":
            await repo.update("task-1", user_id="alice", updates={"status": "paused"})
        capability = await prepare()
        update = repo.update
        cron = {"cron": "0 9 * * *"}
        next_cron = (datetime.now(UTC) + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)

        async def commit_peer_edit_first(*args, **kwargs):
            await update("task-1", user_id="alice", updates={"schedule_type": "cron", "schedule_spec": cron, "next_run_at": next_cron})
            return await update(*args, **kwargs)

        monkeypatch.setattr(repo, "update", commit_peer_edit_first)
        result = await capability.manage(action=action, request={"task_id": "task-1", **fields})
        assert (result["status_code"], result["code"]) == (409, "task_changed")
        task = await repo.get("task-1", user_id="alice")
        assert (task["schedule_spec"], task["timezone"], task["next_run_at"], task["max_runs"]) == (cron, "UTC", next_cron.isoformat(), 2)
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_update_keeps_task_id_and_never_deletes(monkeypatch, tmp_path):
    from _scheduled_rows import occurrence

    from deerflow.persistence.engine import close_engine

    prepare, sf, repo, runs, *_ = await _real_repos(monkeypatch, tmp_path)
    try:
        await _seed_task(repo)
        await _seed_runs(sf, occurrence("trial", "task-1", seq=None, trigger="manual", accounted=None))
        capability = await prepare(client_timezone="Asia/Shanghai")
        result = await capability.manage(action="update", request={"task_id": "task-1", "schedule_type": "cron", "schedule_spec": {"cron": "0 10 * * *"}, "timezone": "Asia/Shanghai"})
        assert result["action"] == "update"
        assert result["task"]["id"] == "task-1"
        assert result["task"]["schedule_spec"] == {"cron": "0 10 * * *"}
        assert result["task"]["next_run_local"].endswith("10:00 (Asia/Shanghai)")
        assert [task["id"] for task in await repo.list_by_user("alice")] == ["task-1"]
        assert len(await runs.list_by_task("task-1")) == 1
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_create_and_update_store_stop_condition_separately(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch)
    capability = await prepare(client_timezone="Asia/Shanghai")
    created = await capability.manage(action="create", request={**_INTERVAL, "prompt": "Check release-checklist.md", "stop_condition": "every item\n  is checked", "max_runs": 5})
    values = repo.create.await_args.kwargs
    assert values["prompt"] == "Check release-checklist.md"
    assert values["stop_condition"] == "every item is checked"
    assert created["task"]["prompt"] == "Check release-checklist.md"
    assert created["task"]["stop_condition"] == "every item is checked"
    repo.get.return_value = _task(stop_condition="every item is checked")
    updated = await capability.manage(action="update", request={"task_id": "task-1", "clear_fields": ["stop_condition"]})
    updates = repo.update.await_args.kwargs["updates"]
    assert updates["stop_condition"] is None
    assert "prompt" not in updates
    assert updated["task"]["stop_condition"] is None
    assert updated["task"]["prompt"] == "Write the report"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task_updates", "fields"),
    [
        ({}, {"schedule_spec": {"every_seconds": 600}}),
        ({"timezone": "Asia/Shanghai"}, {"end_at": "2020-01-01T00:00:00"}),
        ({}, {"timezone": "missing/zone"}),
        ({}, {"timezone": "Europe"}),
    ],
    ids=["sub-hourly-without-cap", "end-at-past", "invalid-timezone", "timezone-directory"],
)
async def test_update_shares_rest_validation_codes(monkeypatch, task_updates, fields):
    from fastapi import HTTPException

    prepare, repo, _, _, threads, _, _, request = _setup(monkeypatch, task=_task(**task_updates))
    capability = await prepare()
    tool_result = await capability.manage(action="update", request={"task_id": "task-1", **fields})
    monkeypatch.setattr(scheduled_tasks, "get_scheduled_task_repo", lambda _request: repo)
    monkeypatch.setattr(scheduled_tasks, "get_thread_store", lambda _request: threads)
    monkeypatch.setattr(scheduled_tasks, "get_config", lambda: AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}}))
    monkeypatch.setattr(scheduled_tasks, "get_optional_user_from_request", AsyncMock(return_value=_user()))
    with pytest.raises(HTTPException) as error:
        await call_unwrapped(scheduled_tasks.update_scheduled_task, task_id="task-1", request=request, body=scheduled_tasks.ScheduledTaskUpdateRequest(**fields))
    assert tool_result["code"] == error.value.detail["code"]
    assert tool_result["status_code"] == error.value.status_code
    repo.update.assert_not_awaited()


@pytest.mark.asyncio
async def test_resume_recomputes_and_reports_limits_exhausted_with_renewal(monkeypatch, tmp_path):
    from _scheduled_rows import occurrence

    from deerflow.persistence.engine import close_engine

    prepare, sf, repo, *_ = await _real_repos(monkeypatch, tmp_path)
    try:
        await _seed_task(repo, max_runs=2)
        await _seed_runs(sf, occurrence("a1", seq=1), occurrence("a2", seq=2))
        await repo.update("task-1", user_id="alice", updates={"status": "completed", "next_run_at": None})
        capability = await prepare()
        exhausted = await capability.manage(action="resume", request={"task_id": "task-1"})
        assert (exhausted["status_code"], exhausted["code"]) == (409, "limits_exhausted")
        assert exhausted["params"] == {"limit": "max_runs", "used": 2, "max_runs": 2, "end_at": None}
        assert (await repo.get("task-1", user_id="alice"))["status"] == "completed"
        too_low = await capability.manage(action="resume", request={"task_id": "task-1", "max_runs": 2})
        assert (too_low["code"], too_low["params"]) == ("max_runs_not_above_used", {"used": 2})
        resumed = await capability.manage(action="resume", request={"task_id": "task-1", "max_runs": 4})
        assert resumed["action"] == "resume"
        assert (resumed["task"]["status"], resumed["task"]["max_runs"], resumed["task"]["automatic_runs_used"]) == ("enabled", 4, 2)
        stored = await repo.get("task-1", user_id="alice")
        # No catch-up run: the next run is computed from now.
        assert datetime.fromisoformat(stored["next_run_at"]).astimezone(UTC) > datetime.now(UTC) + timedelta(minutes=55)
        assert resumed["task"]["next_run_local"].endswith("(UTC)")
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_run_conversation_can_manage_its_task(monkeypatch, tmp_path):
    from _scheduled_rows import occurrence

    from deerflow.persistence.engine import close_engine

    # This turn runs in "origin", which is a run conversation of a page-created task.
    prepare, sf, repo, *_ = await _real_repos(monkeypatch, tmp_path)
    try:
        await _seed_task(repo, origin_thread_id=None)
        await _seed_runs(sf, occurrence("a1", seq=1, thread_id="origin"))
        capability = await prepare()
        listed = await capability.manage(action="list", request={})
        assert [task["id"] for task in listed["tasks"]] == ["task-1"]
        assert listed["tasks"][0]["last_run"]["status"] == "success"
        paused = await capability.manage(action="pause", request={"task_id": "task-1"})
        assert (paused["action"], paused["task"]["status"]) == ("pause", "paused")
    finally:
        await close_engine()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["foreign-owner", "unrelated-thread"])
async def test_foreign_or_unrelated_run_thread_grants_nothing(monkeypatch, tmp_path, case):
    from _scheduled_rows import create_task, occurrence

    from deerflow.persistence.engine import close_engine

    prepare, sf, repo, *_ = await _real_repos(monkeypatch, tmp_path)
    try:
        if case == "foreign-owner":
            await create_task(repo, "task-1", user_id="bob")
            await _seed_runs(sf, occurrence("a1", seq=1, thread_id="origin"))
        else:
            await _seed_task(repo, origin_thread_id=None)
            await _seed_runs(sf, occurrence("a1", seq=1, thread_id="other-thread"))
        capability = await prepare()
        assert (await capability.manage(action="list", request={}))["tasks"] == []
        for action in ("pause", "update", "resume", "delete", "trial"):
            result = await capability.manage(action=action, request={"task_id": "task-1"})
            assert (result["status_code"], result["code"]) == (404, "task_not_found"), action
        assert (await repo.get_internal("task-1"))["status"] == "enabled"
    finally:
        await close_engine()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["list", "update", "resume", "pause", "create"])
async def test_scheduled_mode_still_cannot_manage(monkeypatch, action):
    prepare, repo, occurrences, *_ = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL, mode="scheduled")
    occurrences.task_ids_for_thread.return_value = ["task-1"]
    capability = await prepare(scheduled_task_runtime={"user_id": "alice", "task_id": "task-1", "occurrence_id": "occurrence-1"})
    result = await capability.manage(action=action, request={"task_id": "task-1"})
    assert (result["status_code"], result["code"]) == (403, "interactive_run_required")
    repo.update.assert_not_awaited()
    repo.pause_with_queue_cancellation.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_uses_browser_timezone_by_default(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch)
    capability = await prepare(client_timezone="Asia/Shanghai")
    result = await capability.manage(action="create", request={**_INTERVAL, "schedule_type": "cron", "schedule_spec": {"cron": "0 9 * * 1-5"}})
    assert repo.create.await_args.kwargs["timezone"] == "Asia/Shanghai"
    assert (result["task"]["timezone"], result["task"]["timezone_source"]) == ("Asia/Shanghai", "browser_default")
    assert "browser_timezone" not in result["task"]
    assert result["task"]["next_run_local"].endswith("09:00 (Asia/Shanghai)")


@pytest.mark.asyncio
async def test_create_cron_without_any_timezone_asks(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL)
    capability = await prepare()
    result = await capability.manage(action="create", request={**_INTERVAL, "schedule_type": "cron", "schedule_spec": {"cron": "0 9 * * *"}})
    assert (result["status_code"], result["code"]) == (422, "timezone_required")
    assert result["error"] == "Ask the user which timezone to use."
    assert result["params"] == {"now_local": None}
    repo.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_interval_without_any_timezone_needs_none(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL)
    capability = await prepare()
    result = await capability.manage(action="create", request={**_INTERVAL, "schedule_spec": {"every_seconds": 1800}, "max_runs": 5})
    assert "error" not in result
    assert repo.create.await_args.kwargs["timezone"] == "UTC"
    assert (result["task"]["timezone"], result["task"]["timezone_source"]) == ("UTC", "not_needed")


@pytest.mark.asyncio
async def test_create_once_with_offset_needs_no_timezone(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL)
    capability = await prepare()
    run_at = (datetime.now(UTC) + timedelta(days=1)).astimezone(ZoneInfo("Asia/Shanghai")).replace(microsecond=0).isoformat()
    result = await capability.manage(action="create", request={**_INTERVAL, "schedule_type": "once", "schedule_spec": {"run_at": run_at}})
    assert "error" not in result
    assert result["task"]["timezone_source"] == "not_needed"
    assert repo.create.await_args.kwargs["next_run_at"] == datetime.fromisoformat(run_at)


@pytest.mark.asyncio
async def test_create_once_local_time_without_any_timezone_asks(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL)
    capability = await prepare()
    run_at = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0, tzinfo=None).isoformat()
    result = await capability.manage(action="create", request={**_INTERVAL, "schedule_type": "once", "schedule_spec": {"run_at": run_at}})
    assert result["code"] == "timezone_required"
    repo.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_timezone_wins(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch)
    capability = await prepare(client_timezone="Europe/Berlin")
    result = await capability.manage(action="create", request={**_INTERVAL, "schedule_type": "cron", "schedule_spec": {"cron": "0 9 * * *"}, "timezone": "Asia/Shanghai"})
    assert repo.create.await_args.kwargs["timezone"] == "Asia/Shanghai"
    assert (result["task"]["timezone_source"], result["task"]["browser_timezone"]) == ("explicit", "Europe/Berlin")
    same = await capability.manage(action="create", request={**_INTERVAL, "schedule_type": "cron", "schedule_spec": {"cron": "0 9 * * *"}, "timezone": "Europe/Berlin"})
    assert same["task"]["timezone_source"] == "explicit"
    assert "browser_timezone" not in same["task"]


@pytest.mark.asyncio
async def test_update_keeps_saved_timezone(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch, task=_task(schedule_type="cron", schedule_spec={"cron": "0 9 * * *"}, timezone="Asia/Shanghai"))
    capability = await prepare(client_timezone="Europe/Berlin")
    result = await capability.manage(action="update", request={"task_id": "task-1", "schedule_spec": {"cron": "0 10 * * *"}})
    updates = repo.update.await_args.kwargs["updates"]
    assert "timezone" not in updates
    assert datetime.fromisoformat(str(updates["next_run_at"])).astimezone(ZoneInfo("Asia/Shanghai")).hour == 10
    assert (result["task"]["timezone"], result["task"]["timezone_source"]) == ("Asia/Shanghai", "saved")
    assert "browser_timezone" not in result["task"]


@pytest.mark.asyncio
async def test_update_from_a_zone_free_schedule_to_local_time_asks_for_a_timezone(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch, task=_task(timezone="UTC"))
    capability = await prepare(client_timezone="Asia/Shanghai")
    result = await capability.manage(action="update", request={"task_id": "task-1", "schedule_type": "cron", "schedule_spec": {"cron": "0 9 * * *"}})
    assert result["code"] == "timezone_required"
    # "Now" is reported in the browser zone, never in the UTC placeholder.
    assert result["params"]["now_local"].endswith("(Asia/Shanghai)")
    repo.update.assert_not_awaited()


@pytest.mark.asyncio
async def test_naive_end_at_without_any_timezone_asks(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch, source=AUTH_SOURCE_INTERNAL)
    capability = await prepare()
    end_local = (datetime.now(UTC) + timedelta(days=2)).replace(microsecond=0, tzinfo=None).isoformat()
    created = await capability.manage(action="create", request={**_INTERVAL, "end_at": end_local})
    assert (created["code"], created["params"]) == ("timezone_required", {"now_local": None})
    repo.create.assert_not_awaited()
    with_offset = await capability.manage(action="create", request={**_INTERVAL, "end_at": f"{end_local}+08:00"})
    assert with_offset["task"]["timezone_source"] == "not_needed"
    # An interval task saved with the UTC placeholder: a local end time asks too.
    updated = await capability.manage(action="update", request={"task_id": "task-1", "end_at": end_local})
    assert updated["code"] == "timezone_required"
    # Resume takes no timezone: it asks too, and an end time with an offset passes.
    resumed = await capability.manage(action="resume", request={"task_id": "task-1", "end_at": end_local})
    assert resumed["code"] == "timezone_required"
    assert "code" not in await capability.manage(action="resume", request={"task_id": "task-1", "end_at": f"{end_local}+08:00"})
    repo.update.assert_not_awaited()
    named = await capability.manage(action="update", request={"task_id": "task-1", "end_at": end_local, "timezone": "Asia/Shanghai"})
    assert named["task"]["timezone_source"] == "explicit"
    assert repo.update.await_args.kwargs["updates"]["end_at"] == datetime.fromisoformat(end_local).replace(tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(UTC)


@pytest.mark.asyncio
async def test_create_and_update_results_have_now_local(monkeypatch):
    prepare, *_ = _setup(monkeypatch)
    capability = await prepare(client_timezone="Asia/Shanghai")
    created = await capability.manage(action="create", request=_INTERVAL)
    assert created["now_local"].endswith("(Asia/Shanghai)")
    updated = await capability.manage(action="update", request={"task_id": "task-1", "title": "Weekly report"})
    assert updated["now_local"].endswith("(UTC)")
    past = await capability.manage(action="create", request={**_INTERVAL, "schedule_type": "once", "schedule_spec": {"run_at": "2020-01-01T09:00:00"}})
    assert past["code"] == "once_in_past"
    assert past["params"]["now_local"].endswith("(Asia/Shanghai)")


@pytest.mark.asyncio
async def test_naive_end_at_uses_task_timezone(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch, task=_task(timezone="Asia/Shanghai"))
    capability = await prepare(client_timezone="Asia/Shanghai")
    end_local = (datetime.now(ZoneInfo("Asia/Shanghai")) + timedelta(days=30)).replace(hour=20, minute=0, second=0, microsecond=0)
    naive = end_local.replace(tzinfo=None).isoformat()
    created = await capability.manage(action="create", request={**_INTERVAL, "end_at": naive})
    assert repo.create.await_args.kwargs["end_at"] == end_local.astimezone(UTC)
    assert created["task"]["end_at_local"] == f"{end_local:%Y-%m-%d} 20:00 (Asia/Shanghai)"
    await capability.manage(action="update", request={"task_id": "task-1", "end_at": naive})
    assert repo.update.await_args.kwargs["updates"]["end_at"] == end_local.astimezone(UTC)


@pytest.mark.asyncio
async def test_resume_clear_fields_removes_cap_and_reactivates(monkeypatch, tmp_path):
    from _scheduled_rows import occurrence

    from deerflow.persistence.engine import close_engine

    prepare, sf, repo, *_ = await _real_repos(monkeypatch, tmp_path)
    try:
        # Page-created, run conversation "origin": no sub-hourly cap rule.
        await _seed_task(repo, origin_thread_id=None, max_runs=1)
        await _seed_runs(sf, occurrence("a1", seq=1, thread_id="origin"))
        await repo.update("task-1", user_id="alice", updates={"status": "completed", "next_run_at": None})
        capability = await prepare()
        resumed = await capability.manage(action="resume", request={"task_id": "task-1", "clear_fields": ["max_runs"]})
        assert (resumed["task"]["status"], resumed["task"]["max_runs"]) == ("enabled", None)
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_resume_clear_fields_keeps_the_cap_rule_for_sub_hourly_chat_tasks(monkeypatch, tmp_path):
    from _scheduled_rows import occurrence

    from deerflow.persistence.engine import close_engine

    prepare, sf, repo, *_ = await _real_repos(monkeypatch, tmp_path)
    try:
        await _seed_task(repo, schedule_spec={"every_seconds": 600}, max_runs=1)
        await _seed_runs(sf, occurrence("a1", seq=1))
        await repo.update("task-1", user_id="alice", updates={"status": "completed", "next_run_at": None})
        before = await repo.get("task-1", user_id="alice")
        capability = await prepare()
        result = await capability.manage(action="resume", request={"task_id": "task-1", "clear_fields": ["max_runs"]})
        assert (result["status_code"], result["code"]) == (422, "frequent_requires_limit")
        assert await repo.get("task-1", user_id="alice") == before
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_clear_fields_are_bounded_per_action(monkeypatch):
    prepare, repo, *_ = _setup(monkeypatch)
    capability = await prepare()
    resume = await capability.manage(action="resume", request={"task_id": "task-1", "clear_fields": ["stop_condition"]})
    assert resume["code"] == "unsupported_fields"
    both = await capability.manage(action="update", request={"task_id": "task-1", "max_runs": 3, "clear_fields": ["max_runs"]})
    assert both["code"] == "invalid_request"
    repo.update.assert_not_awaited()


@pytest.mark.asyncio
async def test_trial_does_not_read_or_reuse_dispatch_outcomes(monkeypatch):
    prepare, _, _, service, *_ = _setup(monkeypatch, original_text="Run it now")
    service.dispatch_task.return_value = {"outcome": "queued", "existing": True, "thread_id": "queued-thread", "run_id": None}
    capability = await prepare()
    result = await capability.manage(action="trial", request={"task_id": "task-1"})
    assert result["action"] == "trial"
    assert result["requires_user_action"] == "run_once_now"
    assert "trial" not in result
    assert result["task"]["id"] == "task-1"
    service.dispatch_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_trial_card_does_not_claim_a_launched_thread(monkeypatch):
    prepare, _, _, service, *_ = _setup(monkeypatch, original_text="先跑一次")
    capability = await prepare()
    result = await capability.manage(action="trial", request={"task_id": "task-1"})
    assert result["action"] == "trial"
    assert result["requires_user_action"] == "run_once_now"
    assert "trial" not in result
    assert result["task"]["id"] == "task-1"
    service.dispatch_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_text",
    [
        "Sure, run it now",
        "OK, run it now",
        "Run the task now",
        "Run this task now please",
        "好的，先跑一次",
        "先跑一次吧",
        "可以，先试一下吧",
        "试跑一下",
        "那就先跑一次看看",
        "Go ahead and run it now!",
        "好的，请先试跑一次。",
        "Try it out",
        "立即试运行",
    ],
)
async def test_trial_natural_requests_still_require_user_button(monkeypatch, user_text):
    prepare, _, _, service, *_ = _setup(monkeypatch, original_text=user_text)
    capability = await prepare()
    result = await capability.manage(action="trial", request={"task_id": "task-1"})
    assert result["action"] == "trial"
    assert result["requires_user_action"] == "run_once_now"
    assert "trial" not in result
    assert result["task"]["id"] == "task-1"
    service.dispatch_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "display"), [(AUTH_SOURCE_SESSION, "card"), (AUTH_SOURCE_INTERNAL, "text")])
async def test_results_are_display_card_for_session_and_text_for_internal(monkeypatch, source, display):
    prepare, *_ = _setup(monkeypatch, source=source, original_text="Run it now")
    capability = await prepare(client_timezone="UTC")
    for action, request in (("create", _INTERVAL), ("list", {}), ("pause", {"task_id": "task-1"}), ("trial", {"task_id": "task-1"})):
        result = await capability.manage(action=action, request=request)
        assert (result["action"], result["display"]) == (action, display)


def _keys(value):
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()


async def _every_action_result(monkeypatch):
    task = _task(secret="must-not-leak", lease_owner="worker-1", lease_expires_at=_FUTURE, last_run_id="run-x", end_at=_FUTURE, max_runs=5, stop_condition="all done")
    prepare, repo, occurrences, *_ = _setup(monkeypatch, original_text="Run it now; use develop", task=task)
    repo.automatic_runs_used_for.return_value = {"task-1": 2}
    occurrences.list_by_task.return_value = [{"status": "unmet", "trigger": "scheduled", "finished_at": _FUTURE, "error": None, "goal_verdict": {"blocker": "goal_not_met_yet", "reason": "no"}, "run_id": "run-x"}]
    capability = await prepare(client_timezone="Asia/Shanghai")
    results = [
        await capability.manage(action="create", request={**_INTERVAL, "stop_condition": "all done", "max_runs": 5}),
        await capability.manage(action="update", request={"task_id": "task-1", "title": "Weekly"}),
        await capability.manage(action="list", request={}),
        await capability.manage(action="pause", request={"task_id": "task-1"}),
        await capability.manage(action="note", request={"task_id": "task-1", "note": "use develop"}),
        await capability.manage(action="trial", request={"task_id": "task-1"}),
        await capability.manage(action="delete", request={"task_id": "task-1"}),
        await capability.manage(action="create", request={**_INTERVAL, "schedule_type": "once", "schedule_spec": {"run_at": "2020-01-01T09:00:00"}}),
    ]
    repo.get.return_value = {**task, "status": "paused"}
    results.append(await capability.manage(action="resume", request={"task_id": "task-1"}))
    return results


@pytest.mark.asyncio
async def test_every_action_result_is_json_serializable(monkeypatch):
    import json

    results = await _every_action_result(monkeypatch)
    for result in results:
        assert json.loads(json.dumps(result)) == result
    assert results[-2]["code"] == "once_in_past"


@pytest.mark.asyncio
async def test_results_have_no_utc_or_lease_fields(monkeypatch):
    results = await _every_action_result(monkeypatch)
    forbidden = {"next_run_at", "end_at", "user_id", "lease_owner", "lease_expires_at", "stop_instructions", "origin_thread_id", "last_run_id", "secret"}
    for result in results:
        assert _keys(result).isdisjoint(forbidden), result
    listed = results[2]["tasks"][0]
    assert listed["last_run"] == {"status": "unmet", "trigger": "scheduled", "finished_local": listed["last_run"]["finished_local"], "reason_code": "goal_not_met_yet"}
    assert listed["last_run"]["finished_local"].endswith("(UTC)")
    assert (listed["automatic_runs_used"], listed["end_at_local"].endswith("(UTC)")) == (2, True)


@pytest.mark.asyncio
async def test_list_reports_last_run_and_no_next_run_when_paused(monkeypatch, tmp_path):
    from _scheduled_rows import occurrence

    from deerflow.persistence.engine import close_engine

    prepare, sf, repo, *_ = await _real_repos(monkeypatch, tmp_path)
    try:
        await _seed_task(repo, "task-1")
        await _seed_task(repo, "task-2")
        await _seed_runs(sf, occurrence("a1", seq=1, status="failed", error="interrupted: gateway restarted before the run reached a terminal state"), occurrence("a2", seq=2, status="unmet", error="evaluator_failed"))
        await repo.update("task-2", user_id="alice", updates={"status": "paused"})
        capability = await prepare(client_timezone="Asia/Shanghai")
        listed = await capability.manage(action="list", request={})
        by_id = {task["id"]: task for task in listed["tasks"]}
        assert by_id["task-1"]["last_run"]["status"] == "unmet"
        assert by_id["task-1"]["last_run"]["reason_code"] == "evaluator_failed"
        assert by_id["task-1"]["next_run_local"] is not None
        assert by_id["task-2"]["status"] == "paused"
        assert by_id["task-2"]["next_run_local"] is None
        assert by_id["task-2"]["last_run"] is None
        assert listed["default_timezone"] == "Asia/Shanghai"
        assert listed["now_local"].endswith("(Asia/Shanghai)")
    finally:
        await close_engine()


def test_host_run_errors_reach_the_agent_as_short_keys():
    from app.gateway.scheduled_task_access import _reason_code
    from deerflow.scheduler.host_notes import RUN_ERROR_QUEUE_TIMEOUT

    assert _reason_code({"status": "failed", "error": RUN_ERROR_QUEUE_TIMEOUT}) == "queue_timeout"
    assert _reason_code({"status": "unmet", "error": "blocked:external_wait"}) == "blocked:external_wait"
    assert _reason_code({"status": "failed", "error": "boom: Traceback ...", "run_id": None}) == "launch_failed"
    assert _reason_code({"status": "success"}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("user_text", ["Run it now", "不要试跑", "请立即执行一遍这个任务", "quoted: run it now", ""])
async def test_trial_presents_authenticated_user_action_without_dispatch(monkeypatch, user_text):
    prepare, _, _, service, *_ = _setup(monkeypatch, original_text=user_text)
    capability = await prepare()
    result = await capability.manage(action="trial", request={"task_id": "task-1"})
    assert result["action"] == "trial"
    assert result["requires_user_action"] == "run_once_now"
    assert result["task"]["id"] == "task-1"
    assert "trial" not in result
    service.dispatch_task.assert_not_awaited()
