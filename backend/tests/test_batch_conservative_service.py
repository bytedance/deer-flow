"""Dispatch intent must commit before a native child can have effects."""

import asyncio
from enum import Enum
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from deerflow.config.subagent_batches_config import SubagentBatchesConfig
from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
from deerflow.skills import projection as projection_module
from deerflow.skills.projection import ThreadSkillViewPin, ThreadSkillViewRevision
from deerflow.subagents import batch_service as service_module
from deerflow.subagents.batch_runtime import BatchSubmitRequest
from deerflow.subagents.batch_service import SubagentBatchService


class Status(Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"

    @property
    def is_terminal(self):
        return self is not Status.RUNNING


@pytest.fixture
def execution(monkeypatch):
    monkeypatch.setattr(service_module, "SubagentStatus", Status)
    repository = SimpleNamespace(
        renew_item_lease=AsyncMock(return_value={"valid": True, "cancel_requested": False}),
        mark_item_dispatch_started=AsyncMock(return_value=True),
        mark_item_running=AsyncMock(return_value=True),
        mark_item_outcome_unknown=AsyncMock(return_value=True),
        finalize_item=AsyncMock(return_value=True),
        requeue_item_after_admission_failure=AsyncMock(return_value=True),
    )
    result = SimpleNamespace(status=service_module.SubagentStatus.COMPLETED, result="done", error=None, stop_reason=None, token_usage_records=None)
    executor = SimpleNamespace(execute_async=Mock(return_value="execution-1"))
    monkeypatch.setattr(service_module, "SubagentExecutor", lambda **_kwargs: executor)
    monkeypatch.setattr(service_module, "get_background_task_result", lambda _execution_id: result)
    # Exercise the real release path without touching the executor registry.
    monkeypatch.setattr(service_module, "cleanup_background_task", lambda _execution_id: None)
    monkeypatch.setattr(service_module, "resolve_subagent_model_name", lambda *_args, **_kwargs: "test-model")
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **_kwargs: [])
    # The stored policy, not the new worker's configuration, governs old batches.
    service = SubagentBatchService(repository=repository, config=SubagentBatchesConfig(), runtime_config=SubagentRuntimeConfig(), app_config=SimpleNamespace())
    item = {
        "id": "item-1",
        "item_key": "write",
        "prompt": "Write once",
        "batch": {
            "id": "batch-1",
            "thread_id": "thread-1",
            "user_id": "owner",
            "run_id": "run-1",
            "recovery_policy": "conservative",
            "execution_spec": {"subagent_config": {"name": "general-purpose", "description": "Test", "system_prompt": "Work carefully."}},
        },
    }
    return service, repository, executor, result, item


@pytest.mark.asyncio
async def test_conservative_launch_waits_for_committed_dispatch_intent(execution):
    service, repository, executor, _result, item = execution
    entered, release = asyncio.Event(), asyncio.Event()

    async def commit(*_args, **_kwargs):
        entered.set()
        await release.wait()
        return True

    repository.mark_item_dispatch_started.side_effect = commit
    task = asyncio.create_task(service._execute_item(item, lease_owner="claim-1"))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        executor.execute_async.assert_not_called()
    finally:
        release.set()
        await asyncio.wait_for(task, 2)
    executor.execute_async.assert_called_once()
    repository.finalize_item.assert_awaited_once()
    assert repository.finalize_item.call_args.kwargs["succeeded"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_during_commit", [False, True])
async def test_dispatch_commit_rechecks_the_skill_view_before_launch(execution, monkeypatch, tmp_path, expires_during_commit):
    service, repository, executor, _result, item = execution
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(projection_module, "_now", lambda: clock.now)
    pin = ThreadSkillViewPin(
        storage=SimpleNamespace(),
        scope_root=tmp_path,
        owner="item-1:claim-1",
        holder="batch batch-1",
        skills=("my-skill",),
        revision=ThreadSkillViewRevision(policy=("my-skill",), source_signature="src", view_signature="view"),
        ttl_seconds=2,
        expires_at=2,
    )
    monkeypatch.setattr(service_module, "_pin_for_item", AsyncMock(return_value=pin))
    construct = Mock(return_value=executor)
    monkeypatch.setattr(service_module, "SubagentExecutor", construct)
    entered, release = asyncio.Event(), asyncio.Event()

    async def commit(*_args, **_kwargs):
        entered.set()
        await release.wait()
        return True

    repository.mark_item_dispatch_started.side_effect = commit
    task = asyncio.create_task(service._execute_item(item, lease_owner="claim-1"))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        executor.execute_async.assert_not_called()
        # Both acquisition and the post-assembly authorization check ran before
        # entering the database wait, using the same owner as the marker.
        assert repository.renew_item_lease.await_count == 2
        assert repository.renew_item_lease.await_args.kwargs["lease_owner"] == "claim-1"
        assert repository.mark_item_dispatch_started.await_args.kwargs["lease_owner"] == "claim-1"
        if expires_during_commit:
            clock.now = 3.0
    finally:
        release.set()
        await asyncio.wait_for(task, 2)
        # Expired pins release off-loop to keep the launch window await-free.
        await asyncio.gather(*service_module._abandoned_pin_releases)

    executor.execute_async.assert_called_once()
    assert construct.call_args.kwargs.get("parent_sandbox_skills") == (None if expires_during_commit else pin.skills)
    repository.finalize_item.assert_awaited_once()
    assert repository.finalize_item.await_args.kwargs["succeeded"] is True
    repository.mark_item_outcome_unknown.assert_not_awaited()
    repository.requeue_item_after_admission_failure.assert_not_awaited()
    assert pin._released


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_during_commit", [False, True])
async def test_shutdown_during_dispatch_commit_does_not_launch_or_requeue(execution, cancel_during_commit):
    service, repository, executor, _result, item = execution
    entered, release = asyncio.Event(), asyncio.Event()

    async def commit(*_args, **_kwargs):
        entered.set()
        await release.wait()
        return True

    repository.mark_item_dispatch_started.side_effect = commit
    task = asyncio.create_task(service._execute_item(item, lease_owner="claim-1"))
    try:
        await asyncio.wait_for(entered.wait(), 10)
    finally:
        service._stop.set()
        if cancel_during_commit:
            task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)

    repository.mark_item_dispatch_started.assert_awaited_once()
    executor.execute_async.assert_not_called()
    repository.requeue_item_after_admission_failure.assert_not_awaited()
    repository.finalize_item.assert_not_awaited()


@pytest.mark.asyncio
async def test_lost_lease_before_dispatch_never_records_intent_or_launches(execution):
    service, repository, executor, _result, item = execution
    repository.renew_item_lease.side_effect = [
        {"valid": True, "cancel_requested": False},
        {"valid": False, "cancel_requested": True},
    ]
    await service._execute_item(item, lease_owner="claim-1")
    assert repository.renew_item_lease.await_count == 2
    repository.mark_item_dispatch_started.assert_not_awaited()
    executor.execute_async.assert_not_called()
    repository.finalize_item.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejected_dispatch_intent_never_launches(execution):
    service, repository, executor, _result, item = execution
    repository.mark_item_dispatch_started.return_value = False
    await service._execute_item(item, lease_owner="claim-1")
    executor.execute_async.assert_not_called()
    repository.finalize_item.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["dispatch_commit", "construction", "launch", "missing_execution", "result_commit", "timeout"])
async def test_uncertain_dispatch_never_enters_ordinary_retry(execution, monkeypatch, failure):
    service, repository, executor, result, item = execution
    if failure == "dispatch_commit":
        repository.mark_item_dispatch_started.side_effect = OSError("commit acknowledgement lost")
    elif failure == "construction":
        monkeypatch.setattr(service_module, "SubagentExecutor", Mock(side_effect=RuntimeError("executor construction failed")))
    elif failure == "launch":
        executor.execute_async.side_effect = RuntimeError("launch acknowledgement lost")
    elif failure == "missing_execution":
        monkeypatch.setattr(service_module, "get_background_task_result", lambda _execution_id: None)
    elif failure == "result_commit":
        repository.finalize_item.side_effect = OSError("result acknowledgement lost")
    else:
        result.status = service_module.SubagentStatus.TIMED_OUT
        result.error = "execution timed out"
    result.token_usage_records = [{"total_tokens": 17, "model_name": "provider-model"}, {"usage_missing": 1, "model_name": "other-model"}]
    await service._execute_item(item, lease_owner="claim-1")
    repository.mark_item_outcome_unknown.assert_awaited_once()
    usage = repository.mark_item_outcome_unknown.await_args.kwargs["token_usage"]
    if failure in {"result_commit", "timeout"}:
        assert usage["total_tokens"] == usage["by_model"]["provider-model"]["total_tokens"] == 17
        assert repository.mark_item_outcome_unknown.await_args.kwargs["missing_usage"] == {"other-model": 1}
    else:
        assert usage is None
    repository.requeue_item_after_admission_failure.assert_not_awaited()
    # A lost success acknowledgement may already have committed. The repository
    # must reject unknown over a saved result, and the service must never issue
    # a second finalization that changes success into a retryable failure.
    assert repository.finalize_item.await_count == (1 if failure == "result_commit" else 0)


@pytest.mark.asyncio
async def test_proven_admission_failure_can_requeue(execution):
    service, repository, _executor, result, item = execution
    result.status = service_module.SubagentStatus.FAILED
    result.admission_failure = True
    await service._execute_item(item, lease_owner="claim-1")
    repository.requeue_item_after_admission_failure.assert_awaited_once()
    repository.mark_item_outcome_unknown.assert_not_awaited()
    repository.finalize_item.assert_not_awaited()


@pytest.mark.asyncio
async def test_submit_freezes_host_recovery_policy():
    repository = SimpleNamespace(create_batch=AsyncMock(return_value={"id": "batch-1"}))
    service = SubagentBatchService(repository=repository, config=SubagentBatchesConfig(recovery_policy="conservative"), runtime_config=SubagentRuntimeConfig())
    request = BatchSubmitRequest(
        user_id="owner",
        thread_id="thread-1",
        run_id="run-1",
        tool_call_id="call-1",
        submission_key="run-1:call-1",
        title="Write",
        subagent_type="general-purpose",
        items=[{"key": "write", "prompt": "Write once"}],
        max_live_items=None,
        max_running_items=None,
        execution_spec={"recovery_policy": "retry"},
    )
    await service.submit(request)
    assert repository.create_batch.call_args.kwargs["recovery_policy"] == "conservative"
