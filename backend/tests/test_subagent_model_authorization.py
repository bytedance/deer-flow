"""Subagent and durable batch model:use authorization regression tests."""

from __future__ import annotations

import asyncio
import importlib
from enum import Enum
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from deerflow.authz.provider import AuthzDecision, Principal
from deerflow.config.authorization_config import AuthorizationConfig
from deerflow.subagents.config import SubagentConfig

pytestmark = pytest.mark.asyncio

task_tool_module = importlib.import_module("deerflow.tools.builtins.task_tool")
batch_tool_module = importlib.import_module("deerflow.tools.builtins.batch_task_tool")
batch_service_module = importlib.import_module("deerflow.subagents.batch_service")


class _FakeSubagentStatus(Enum):
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


def _app_config(*, enabled: bool = True, fail_closed: bool = True, models: tuple[str, ...] = ("cheap-model", "pro-opus")):
    model_objs = [SimpleNamespace(name=name) for name in models]
    return SimpleNamespace(
        models=model_objs,
        get_model_config=lambda name: next((m for m in model_objs if m.name == name), None),
        authorization=AuthorizationConfig(enabled=enabled, fail_closed=fail_closed, default_role="viewer"),
    )


def _policy_provider(allowed_by_role: dict[str, set[str]], calls: list):
    def authorize(request):
        calls.append((request.principal.role, request.resource, request.action, request.target))
        return AuthzDecision(allow=request.target in allowed_by_role.get(request.principal.role, set()))

    return SimpleNamespace(authorize=authorize)


def _subagent(model: str = "pro-opus") -> SubagentConfig:
    return SubagentConfig(name="researcher", description="Research helper", system_prompt="Research", model=model)


def _task_runtime(app_config, *, role: str = "viewer", parent_model: str = "cheap-model"):
    return SimpleNamespace(
        state={"messages": [], "sandbox": None, "thread_data": None},
        context={"thread_id": "thread-1", "user_id": "alice", "user_role": role, "app_config": app_config},
        config={"metadata": {"model_name": parent_model}, "configurable": {"thread_id": "thread-1"}},
    )


def _stub_task_execution(monkeypatch, *, result_text: str = "ok") -> list[str]:
    seen_models: list[str] = []

    class _FakeExecutor:
        def __init__(self, **kwargs):
            seen_models.append(kwargs["config"].model)

        def execute_async(self, *_args, **_kwargs):
            return "exec-1"

    done = SimpleNamespace(status=_FakeSubagentStatus.COMPLETED, result=result_text, error=None, stop_reason=None, ai_messages=[], token_usage_records=[])
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **_kw: [])
    monkeypatch.setattr(task_tool_module, "SubagentStatus", _FakeSubagentStatus)
    monkeypatch.setattr(task_tool_module, "get_stream_writer", lambda: lambda _event: None)
    monkeypatch.setattr(task_tool_module, "SubagentExecutor", _FakeExecutor)
    monkeypatch.setattr(task_tool_module, "get_background_task_result", lambda _eid: done)
    monkeypatch.setattr(task_tool_module, "cleanup_background_task", lambda _eid: None)
    return seen_models


def _batch_runtime(app_config, *, role: str = "viewer", parent_model: str = "cheap-model"):
    call_id = "call-batch-1"
    dispatch = AIMessage(
        content="",
        id="ai-1",
        tool_calls=[{"name": "batch_task", "id": call_id, "args": {"title": "Research", "items": [{"key": "item-1", "prompt": "Analyze"}], "subagent_type": "researcher"}}],
    )
    return call_id, SimpleNamespace(
        state={"messages": [dispatch]},
        context={"thread_id": "thread-1", "run_id": "run-1", "user_id": "alice", "user_role": role, "app_config": app_config},
        config={"metadata": {"model_name": parent_model, "allowed_subagents": ["researcher"]}, "configurable": {"thread_id": "thread-1"}},
    )


async def test_task_tool_denies_subagent_configured_with_disallowed_model(monkeypatch):
    calls: list = []
    monkeypatch.setattr("deerflow.authz.runtime.resolve_authorization_provider", lambda _a: _policy_provider({"viewer": {"cheap-model"}}, calls))
    monkeypatch.setattr(task_tool_module, "get_available_subagent_names", lambda **_kw: ["researcher"])
    monkeypatch.setattr(task_tool_module, "get_subagent_config", lambda _n, **_kw: _subagent("pro-opus"))
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **_kw: (_ for _ in ()).throw(AssertionError("tools must not assemble")))
    monkeypatch.setattr(task_tool_module, "SubagentExecutor", lambda **_kw: (_ for _ in ()).throw(AssertionError("executor must not run")))

    cmd = await task_tool_module.task_tool.coroutine(
        runtime=_task_runtime(_app_config(), role="viewer"),
        description="Run research",
        prompt="Find facts",
        subagent_type="researcher",
        tool_call_id="tc-deny-1",
    )
    msg = cmd.update["messages"][0]
    assert isinstance(msg, ToolMessage)
    assert "not available for your role" in msg.content
    assert calls == [("viewer", "model", "use", "pro-opus")]


@pytest.mark.parametrize("fail_closed", [True, False])
async def test_task_tool_provider_failure_honors_fail_closed(monkeypatch, fail_closed):
    monkeypatch.setattr("deerflow.authz.runtime.resolve_authorization_provider", lambda _a: (_ for _ in ()).throw(RuntimeError("offline")))
    monkeypatch.setattr(task_tool_module, "get_available_subagent_names", lambda **_kw: ["researcher"])
    monkeypatch.setattr(task_tool_module, "get_subagent_config", lambda _n, **_kw: _subagent("pro-opus"))
    _stub_task_execution(monkeypatch, result_text="ok-fail-open")

    cmd = await task_tool_module.task_tool.coroutine(
        runtime=_task_runtime(_app_config(fail_closed=fail_closed), role="viewer"),
        description="Run research",
        prompt="Find facts",
        subagent_type="researcher",
        tool_call_id="tc-policy-err",
    )
    msg = cmd.update["messages"][0]
    if fail_closed:
        assert "authorization is unavailable" in msg.content
    else:
        assert "ok-fail-open" in msg.content


async def test_task_tool_allows_subagent_configured_with_authorized_model(monkeypatch):
    calls: list = []
    monkeypatch.setattr("deerflow.authz.runtime.resolve_authorization_provider", lambda _a: _policy_provider({"admin": {"cheap-model", "pro-opus"}}, calls))
    monkeypatch.setattr(task_tool_module, "get_available_subagent_names", lambda **_kw: ["researcher"])
    monkeypatch.setattr(task_tool_module, "get_subagent_config", lambda _n, **_kw: _subagent("pro-opus"))
    seen = _stub_task_execution(monkeypatch, result_text="ok")

    cmd = await task_tool_module.task_tool.coroutine(
        runtime=_task_runtime(_app_config(), role="admin"),
        description="Run research",
        prompt="Find facts",
        subagent_type="researcher",
        tool_call_id="tc-allow-1",
    )
    assert "ok" in cmd.update["messages"][0].content
    assert calls == [("admin", "model", "use", "pro-opus")]
    assert seen == ["pro-opus"]


async def test_task_tool_disabled_authorization_allows_unconfigured_test_model(monkeypatch):
    monkeypatch.setattr(task_tool_module, "get_available_subagent_names", lambda **_kw: ["researcher"])
    monkeypatch.setattr(task_tool_module, "get_subagent_config", lambda _n, **_kw: _subagent("custom-mock-model"))
    _stub_task_execution(monkeypatch, result_text="ok-disabled")

    cmd = await task_tool_module.task_tool.coroutine(
        runtime=_task_runtime(_app_config(enabled=False, models=("cheap-model",)), role="viewer"),
        description="Test",
        prompt="Go",
        subagent_type="researcher",
        tool_call_id="tc-disabled-1",
    )
    assert "ok-disabled" in cmd.update["messages"][0].content


async def test_batch_task_tool_denies_subagent_with_disallowed_model(monkeypatch):
    calls: list = []
    monkeypatch.setattr("deerflow.authz.runtime.resolve_authorization_provider", lambda _a: _policy_provider({"viewer": {"cheap-model"}}, calls))
    monkeypatch.setattr(batch_tool_module, "get_available_subagent_names", lambda **_kw: ["researcher"])
    monkeypatch.setattr(batch_tool_module, "get_subagent_config", lambda _n, **_kw: _subagent("pro-opus"))
    submitter = SimpleNamespace(submit=AsyncMock(side_effect=AssertionError("submit must not be called")))
    monkeypatch.setattr(batch_tool_module, "_batch_submitter", lambda: submitter)

    call_id, runtime = _batch_runtime(_app_config(), role="viewer")
    cmd = await batch_tool_module.batch_task.coroutine(
        runtime=runtime,
        title="Research",
        items=[batch_tool_module.BatchTaskItem(key="item-1", prompt="Analyze")],
        subagent_type="researcher",
        tool_call_id=call_id,
    )
    assert "not available for your role" in cmd.update["messages"][0].content
    assert calls == [("viewer", "model", "use", "pro-opus")]
    submitter.submit.assert_not_awaited()


async def test_batch_task_tool_allows_subagent_with_authorized_model(monkeypatch):
    calls: list = []
    monkeypatch.setattr("deerflow.authz.runtime.resolve_authorization_provider", lambda _a: _policy_provider({"admin": {"cheap-model", "pro-opus"}}, calls))
    monkeypatch.setattr(batch_tool_module, "get_available_subagent_names", lambda **_kw: ["researcher"])
    monkeypatch.setattr(batch_tool_module, "get_subagent_config", lambda _n, **_kw: _subagent("pro-opus"))
    submitter = SimpleNamespace(submit=AsyncMock(return_value={"id": "batch-ok-1", "status": "queued", "total_items": 1, "max_live_items": 4}))
    monkeypatch.setattr(batch_tool_module, "_batch_submitter", lambda: submitter)

    call_id, runtime = _batch_runtime(_app_config(), role="admin")
    cmd = await batch_tool_module.batch_task.coroutine(
        runtime=runtime,
        title="Research",
        items=[batch_tool_module.BatchTaskItem(key="item-1", prompt="Analyze")],
        subagent_type="researcher",
        tool_call_id=call_id,
    )
    assert "batch-ok-1" in cmd.update["messages"][0].content
    assert calls == [("admin", "model", "use", "pro-opus")]
    submitter.submit.assert_awaited_once()


async def test_batch_service_enforces_live_principal_model_authorization(monkeypatch):
    calls: list = []
    monkeypatch.setattr("deerflow.authz.runtime.resolve_authorization_provider", lambda _a: _policy_provider({"admin": {"pro-opus"}, "viewer": {"cheap-model"}}, calls))
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **_kw: (_ for _ in ()).throw(AssertionError("tools must not assemble")))
    monkeypatch.setattr(batch_service_module, "SubagentExecutor", lambda **_kw: (_ for _ in ()).throw(AssertionError("executor must not run")))

    finalize_calls: list[dict] = []

    async def finalize_item(item_id, **kwargs):
        finalize_calls.append({"item_id": item_id, **kwargs})

    async def renew_item_lease(_item_id, **_kwargs):
        return {"valid": True, "cancel_requested": False}

    # Owner originally submitted as admin, then was downgraded to viewer before item execution/retry.
    async def resolve_live_principal(_batch):
        return Principal(user_id="alice", role="viewer")

    service = batch_service_module.SubagentBatchService(
        repository=SimpleNamespace(finalize_item=finalize_item, renew_item_lease=renew_item_lease),
        config=SimpleNamespace(lease_seconds=10.0, poll_interval_seconds=1.0, max_result_chars=1000, result_preview_max_chars=200),
        runtime_config=SimpleNamespace(),
        app_config=_app_config(),
        execution_capacity=None,
        resolve_principal=resolve_live_principal,
    )
    item = {
        "id": "item-revoked-1",
        "item_key": "k1",
        "prompt": "Analyze",
        "batch": {
            "id": "batch-1",
            "thread_id": "thread-1",
            "user_id": "alice",
            "run_id": "run-1",
            "execution_spec": {
                "parent_model": "pro-opus",
                "user_role": "admin",
                "subagent_config": {"name": "general-purpose", "description": "Helper", "system_prompt": "Base", "model": "inherit", "max_turns": 5, "timeout_seconds": 10},
            },
        },
    }

    await service._execute_item(item, lease_owner="worker-1")
    assert calls == [("viewer", "model", "use", "pro-opus")]
    assert len(finalize_calls) == 1
    assert finalize_calls[0]["succeeded"] is False
    assert "not available for your role" in (finalize_calls[0]["error"] or "")


async def test_authorize_subagent_model_async_supports_loop_affine_provider(monkeypatch):
    from deerflow.authz.provider import AuthzDecision
    from deerflow.config.authorization_config import AuthorizationConfig, AuthorizationProviderConfig
    from deerflow.models.selection import authorize_subagent_model_async

    running_loop = asyncio.get_running_loop()
    observed_loops: list[asyncio.AbstractEventLoop] = []

    class _LoopAffineModelProvider:
        name = "loop_affine_model"

        def __init__(self, **_kwargs):
            self.loop = asyncio.get_running_loop()
            observed_loops.append(self.loop)

        def authorize(self, _request):
            raise AssertionError("async path should await aauthorize")

        async def aauthorize(self, request):
            assert asyncio.get_running_loop() is self.loop
            return AuthzDecision(allow=request.target == "cheap-model")

        def filter_resources(self, _principal, _resource_type, candidates):
            return list(candidates)

    monkeypatch.setattr("deerflow.authz.runtime.resolve_variable", lambda _path, expected_type=None: _LoopAffineModelProvider)
    app_config = SimpleNamespace(
        get_model_config=lambda name: SimpleNamespace(name=name) if name in {"cheap-model", "pro-opus"} else None,
        authorization=AuthorizationConfig(
            enabled=True,
            fail_closed=True,
            default_role="viewer",
            provider=AuthorizationProviderConfig(use="custom.module:LoopAffineModelProvider"),
        ),
    )

    await authorize_subagent_model_async("cheap-model", context={"user_role": "viewer"}, app_config=app_config)
    with pytest.raises(ValueError, match="not available for your role"):
        await authorize_subagent_model_async("pro-opus", context={"user_role": "viewer"}, app_config=app_config)
    assert observed_loops == [running_loop, running_loop]


def _load_real_executor_module(monkeypatch, module_name: str):
    import importlib.util
    import sys
    from pathlib import Path

    # conftest installs an executor stub; load the real executor module.
    exec_path = Path(__file__).parents[1] / "packages/harness/deerflow/subagents/executor.py"
    spec = importlib.util.spec_from_file_location(module_name, exec_path)
    executor_module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, executor_module)
    spec.loader.exec_module(executor_module)
    return executor_module


async def test_executor_rechecks_model_authorization_after_capacity_admission(monkeypatch):
    from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
    from deerflow.subagents.capacity import SubagentExecutionCapacity

    executor_module = _load_real_executor_module(monkeypatch, "_subagent_model_authz_executor")

    calls: list = []
    monkeypatch.setattr(
        "deerflow.authz.runtime.resolve_authorization_provider",
        lambda _a: _policy_provider({"admin": {"pro-opus"}, "viewer": {"cheap-model"}}, calls),
    )

    capacity = SubagentExecutionCapacity(SubagentRuntimeConfig(max_running=1))
    current_role = "admin"

    async def resolve_live_principal():
        return Principal(user_id="alice", role=current_role)

    executor = executor_module.SubagentExecutor(
        config=_subagent("pro-opus"),
        tools=[],
        app_config=_app_config(),
        parent_model="pro-opus",
        thread_id="thread-1",
        user_id="alice",
        user_role="admin",
        execution_capacity=capacity,
        principal_resolver=resolve_live_principal,
    )
    monkeypatch.setattr(
        executor,
        "_aexecute_admitted",
        AsyncMock(side_effect=AssertionError("task must not start after post-admission model deny")),
    )

    task = None
    try:
        async with capacity.slot():
            task = asyncio.create_task(executor._aexecute("Analyze"))
            async with asyncio.timeout(5):
                while capacity.snapshot().queued != 1:
                    await asyncio.sleep(0)
            assert calls == []
            # Role is downgraded while waiting for a capacity slot.
            current_role = "viewer"
        result = await asyncio.wait_for(task, 10)
        assert result.status == executor_module.SubagentStatus.FAILED
        assert result.started_at is None
        assert result.admission_failure is False
        assert "not available for your role" in (result.error or "")
        assert calls == [("viewer", "model", "use", "pro-opus")]
        assert capacity.snapshot().running == 0
        assert capacity.snapshot().queued == 0
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        executor_module._shutdown_isolated_subagent_loop()


async def test_executor_marks_transient_model_authz_outage_as_admission_failure(monkeypatch):
    from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
    from deerflow.subagents.capacity import SubagentExecutionCapacity

    executor_module = _load_real_executor_module(monkeypatch, "_subagent_model_authz_outage_executor")

    monkeypatch.setattr(
        "deerflow.authz.runtime.resolve_authorization_provider",
        lambda _a: (_ for _ in ()).throw(RuntimeError("policy backend down")),
    )

    async def resolve_live_principal():
        return Principal(user_id="alice", role="admin")

    executor = executor_module.SubagentExecutor(
        config=_subagent("pro-opus"),
        tools=[],
        app_config=_app_config(fail_closed=True),
        parent_model="pro-opus",
        thread_id="thread-1",
        user_id="alice",
        user_role="admin",
        execution_capacity=SubagentExecutionCapacity(SubagentRuntimeConfig(max_running=1)),
        principal_resolver=resolve_live_principal,
    )
    monkeypatch.setattr(
        executor,
        "_aexecute_admitted",
        AsyncMock(side_effect=AssertionError("task must not start when authz is unavailable")),
    )
    try:
        result = await executor._aexecute("Analyze")
        assert result.status == executor_module.SubagentStatus.FAILED
        assert result.started_at is None
        assert result.admission_failure is True
        assert "Model authorization is unavailable." in (result.error or "")
    finally:
        executor_module._shutdown_isolated_subagent_loop()


async def test_batch_service_requeues_item_on_transient_model_authz_outage(monkeypatch):
    monkeypatch.setattr(
        "deerflow.authz.runtime.resolve_authorization_provider",
        lambda _a: (_ for _ in ()).throw(RuntimeError("policy backend down")),
    )
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **_kw: (_ for _ in ()).throw(AssertionError("tools must not assemble")))

    requeue_calls: list[dict] = []
    finalize_calls: list[dict] = []

    async def requeue_item_after_admission_failure(item_id, **kwargs):
        requeue_calls.append({"item_id": item_id, **kwargs})

    async def finalize_item(item_id, **kwargs):
        finalize_calls.append({"item_id": item_id, **kwargs})

    async def renew_item_lease(_item_id, **_kwargs):
        return {"valid": True, "cancel_requested": False}

    async def resolve_live_principal(_batch):
        return Principal(user_id="alice", role="admin")

    service = batch_service_module.SubagentBatchService(
        repository=SimpleNamespace(
            requeue_item_after_admission_failure=requeue_item_after_admission_failure,
            finalize_item=finalize_item,
            renew_item_lease=renew_item_lease,
        ),
        config=SimpleNamespace(lease_seconds=10.0, poll_interval_seconds=1.0, max_result_chars=1000, result_preview_max_chars=200),
        runtime_config=SimpleNamespace(),
        app_config=_app_config(fail_closed=True),
        execution_capacity=None,
        resolve_principal=resolve_live_principal,
    )
    item = {
        "id": "item-outage-1",
        "item_key": "k1",
        "prompt": "Analyze",
        "batch": {
            "id": "batch-1",
            "thread_id": "thread-1",
            "user_id": "alice",
            "run_id": "run-1",
            "execution_spec": {
                "parent_model": "pro-opus",
                "user_role": "admin",
                "subagent_config": {"name": "general-purpose", "description": "Helper", "system_prompt": "Base", "model": "inherit", "max_turns": 5, "timeout_seconds": 10},
            },
        },
    }

    await service._execute_item(item, lease_owner="worker-1")
    assert finalize_calls == []
    assert len(requeue_calls) == 1
    assert requeue_calls[0]["item_id"] == "item-outage-1"
    assert "Model authorization is unavailable." in (requeue_calls[0]["error"] or "")
