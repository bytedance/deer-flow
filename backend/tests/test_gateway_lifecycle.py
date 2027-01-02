"""Offline Gateway drain probe: admission, control-plane auth and natural completion."""

import asyncio
import json
import secrets
import threading
from datetime import UTC, datetime
from functools import partial
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import yaml
from deerflow_extension_api.agent_runs import AgentRunError
from fastapi import FastAPI, HTTPException, Request
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import MessagesState, StateGraph
from langgraph.store.memory import InMemoryStore

from app.gateway.auth.models import User
from app.gateway.authz import AuthContext
from app.gateway.coordination_workers import CoordinationWorkers
from app.gateway.csrf_middleware import CSRF_COOKIE_NAME, CSRF_HEADER_NAME, generate_csrf_token
from app.gateway.extension_agent_runs import GatewayAgentRunsHost
from app.gateway.internal_auth import create_internal_auth_headers
from app.gateway.lifecycle import DrainOutcome, GatewayLifecycle
from app.gateway.routers import scheduled_tasks
from app.gateway.routers.thread_runs import _scope_http_run_idempotency_key
from app.gateway.run_inputs import dispatch_queued_inputs
from app.gateway.services import launch_mcp_task_notification_run, launch_scheduled_thread_run
from app.mcp_tasks.service import McpTaskService
from app.scheduler.service import ScheduledTaskService
from app.subagent_batches.continuation import BatchContinuations
from deerflow.agents.memory import manager as memory
from deerflow.approvals.store import ApprovalStore
from deerflow.config.app_config import AppConfig
from deerflow.config.authorization_config import AuthorizationConfig
from deerflow.mcp.tasks import McpTaskDriverRegistry
from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore
from deerflow.runtime import MemoryStreamBridge
from deerflow.runtime.checkpoint_state import CheckpointStateAccessor
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.runs.inputs import RunInputs
from deerflow.runtime.runs.manager import RunManager, RunStartOutcome
from deerflow.runtime.runs.schemas import RunStatus
from deerflow.runtime.runs.store.memory import MemoryRunStore
from deerflow.subagents.batch_runtime import BATCH_CONTINUATION_NAMESPACE

pytestmark = [pytest.mark.asyncio, pytest.mark.no_auto_user]

DRAIN = "/api/lifecycle/drain"
WAIT = "/api/lifecycle/wait-drained"


@pytest_asyncio.fixture
async def gateway(monkeypatch):
    from app.gateway.app import create_app

    monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "")
    monkeypatch.setattr(memory, "_memory_manager", None)
    monkeypatch.setattr("app.gateway.authz._get_route_authorization_config", lambda: AuthorizationConfig())
    config = AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    monkeypatch.setattr("app.gateway.deps.get_config", lambda: config)
    monkeypatch.setattr("app.gateway.run_inputs.get_config", lambda: config)
    user = User(id=uuid4(), email="drain@example.com", password_hash="unused", system_role="admin")
    monkeypatch.setattr("app.gateway.deps.get_current_user_from_request", AsyncMock(return_value=user))
    app = create_app()
    state = app.state
    state.run_store = MemoryRunStore()
    state.run_manager = RunManager(store=state.run_store)
    state.lifecycle = GatewayLifecycle(state.run_manager)
    state.stream_bridge = MemoryStreamBridge()
    state.checkpointer = InMemorySaver()
    state.run_event_store = MemoryRunEventStore()
    state.thread_store = MemoryThreadMetaStore(InMemoryStore())
    state.approval_store = ApprovalStore()
    state.agent_runs_host = SimpleNamespace(bind=lambda request: object())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        csrf = generate_csrf_token()
        client.cookies.set(CSRF_COOKIE_NAME, csrf)
        client.headers[CSRF_HEADER_NAME] = csrf
        client.cookies.set("access_token", secrets.token_urlsafe())
        try:
            yield client, state, user
        finally:
            await state.stream_bridge.close()


async def test_lifecycle_authority_and_csrf(gateway, monkeypatch):
    client, state, user = gateway
    session = client.cookies.pop("access_token")
    authenticate = AsyncMock(return_value=(user, frozenset({"runs:create"})))
    monkeypatch.setattr("app.gateway.auth.pat.authenticate_pat", authenticate)
    routes = [("GET", DRAIN), ("POST", DRAIN), ("POST", WAIT)]
    for method, url in routes:
        assert (await client.request(method, url)).status_code == 401
        assert (await client.request(method, url, headers={"Authorization": f"Bearer {secrets.token_urlsafe()}"})).status_code == 403
    assert authenticate.await_count == len(routes)
    client.cookies.set("access_token", session)
    user.system_role = "user"
    for method, url in routes:
        assert (await client.request(method, url)).status_code == 403
    user.system_role = "admin"
    assert (await client.post(DRAIN, headers={CSRF_HEADER_NAME: ""})).status_code == 403
    assert state.lifecycle.drain_status().accepting
    assert (await client.post(WAIT, json={})).status_code == 409
    assert (await client.post(WAIT, json={"timeout": -1})).status_code == 422
    assert (await client.post(WAIT, json={"force": True})).status_code == 422
    client.cookies.pop("access_token")
    headers = create_internal_auth_headers()
    assert (await client.post(DRAIN, headers={**headers, CSRF_HEADER_NAME: ""})).status_code == 403
    started = await client.post(DRAIN, headers=headers)
    assert started.status_code == 200
    status = await client.get(DRAIN, headers=headers)
    assert status.headers["cache-control"] == "private, no-store"
    assert status.json() == started.json()
    assert status.json()["admission_state"] == "draining"
    assert (await client.post(WAIT, json={}, headers=headers)).json()["outcome"] == "drained"
    assert memory.peek_memory_manager() is None


async def test_control_plane_redacts_unexpected_failures(gateway, monkeypatch):
    client, state, _ = gateway
    state.lifecycle.begin_drain()
    for method, url, operation in (("GET", DRAIN, "drain_status"), ("POST", DRAIN, "begin_drain"), ("POST", WAIT, "wait_drained")):
        failure = AsyncMock if operation == "wait_drained" else Mock
        injected = failure(side_effect=RuntimeError("private runtime detail"))
        with monkeypatch.context() as patch:
            patch.setattr(state.lifecycle, operation, injected)
            response = await client.request(method, url)
        injected.assert_called_once()
        assert response.status_code == 500
        assert response.json() == {"detail": "Gateway drain failed"}


def _assert_rejected(response):
    assert response.status_code == 503, (response.request.url.path, response.text)
    assert response.json() == {"detail": {"code": "gateway_draining", "message": "Gateway is draining; new runs are not admitted"}}
    assert response.headers["retry-after"] == "5"


async def test_drain_admission_probe(gateway):
    client, state, user = gateway
    owner = str(user.id)
    thread = await state.thread_store.create("thread", user_id=owner)
    request = SimpleNamespace(state=SimpleNamespace(user=user))
    key = _scope_http_run_idempotency_key(request, "thread", "existing")
    record = await state.run_manager.create_or_reject("thread", user_id=owner, idempotency_key=key)
    run_id = record.run_id
    runs = "/api/threads/thread/runs"
    run = f"{runs}/{run_id}"
    inputs = RunInputs(state.run_store, run_id, owner, record.owner_worker_id)
    await inputs.reopen()
    for request_id in ("remove", "retry"):
        receipt = await client.post(run + "/inputs", json={"request_id": request_id, "text": "queued", "mode": "queue"})
        assert receipt.status_code == 200, receipt.text
    started = await client.post(DRAIN)
    assert started.status_code == 200, started.text
    assert started.json()["active_run_ids"] == [run_id]
    assert (await client.post(DRAIN)).json() == started.json()
    assert (await client.get("/health")).status_code == 200
    ready = await client.get("/health/ready")
    assert ready.status_code == 503
    assert ready.json() == {"status": "draining", "service": "deer-flow-gateway", "admission": "draining"}
    waiting = await client.post(WAIT, json={"timeout": 0})
    assert waiting.status_code == 504
    assert waiting.json()["outcome"] == "runs_timed_out"
    assert waiting.json()["status"]["active_run_ids"] == [run_id]
    assert waiting.json()["memory_flush"] is None

    message = {"input": {"messages": [{"role": "user", "content": "new work"}]}}
    for body in (message, {"command": {"resume": "continue"}}):
        for suffix in ("", "/stream", "/wait"):
            _assert_rejected(await client.post(runs + suffix, json=body))
        for suffix in ("/stream", "/wait"):
            for config in ({}, {"configurable": {"thread_id": "thread"}}):
                _assert_rejected(await client.post("/api/runs" + suffix, json={**body, "config": config}))
    _assert_rejected(await client.post(runs, json={**message, "multitask_strategy": "interrupt"}, headers={"Idempotency-Key": "existing"}))
    assert not record.abort_event.is_set()
    for mode in ("steer", "queue"):
        body = {"request_id": mode, "text": "new input", "mode": mode}
        _assert_rejected(await client.post(run + "/inputs", json=body))
    upload = {"request_id": "upload", "text": "file", "mode": "queue"}
    _assert_rejected(await client.post(run + "/inputs", data={"input": json.dumps(upload)}, files={"files": ("note.txt", b"text")}))
    assert [item["id"] for item in (await inputs.read())["items"]] == ["remove", "retry"]
    assert (await client.delete(run + "/inputs/remove")).status_code == 200
    assert (await client.get(run)).json()["run_id"] == run_id
    action = {"request_id": "approval", "tool_call_id": "call"}
    await state.approval_store.create(
        {
            "request_id": "approval",
            "thread_id": "thread",
            "user_id": owner,
            "incarnation": thread["incarnation"],
            "run_id": run_id,
            "kind": "live",
            "status": "pending",
            "expires_at": None,
            "fingerprint": "binding",
            "payload": {"actions": [action], "allowed_decisions": ["approve"]},
        }
    )
    answer = {"responses": [{**action, "option_id": "approve"}]}
    assert (await client.post(run + "/tool-approvals/approval", json=answer)).json()["accepted"]
    assert (await client.post(run + "/cancel")).status_code == 202
    assert record.abort_event.is_set()
    await inputs.pause()
    await state.run_manager.set_status(run_id, RunStatus.interrupted)
    _assert_rejected(await client.post(run + "/inputs/retry/retry"))
    await state.stream_bridge.publish(run_id, "metadata", {"run_id": run_id})
    await state.stream_bridge.publish_end(run_id)
    for method, path in (("GET", "/join"), ("GET", "/stream"), ("POST", "/stream")):
        async with asyncio.timeout(5):
            stream = await client.request(method, run + path)
        assert stream.status_code == 200 and run_id in stream.text
    assert [item["run_id"] for item in (await client.get(runs)).json()] == [run_id]
    assert [item["thread_id"] for item in await state.thread_store.search(user_id=owner)] == ["thread"]
    assert (await client.post(WAIT, json={})).json()["outcome"] == "drained"


@pytest.mark.parametrize("start", ["attaches", "fails"])
async def test_cancelled_resume_stays_inflight_until_worker_attachment_settles(gateway, monkeypatch, start):
    client, state, user = gateway
    await state.thread_store.create("thread", user_id=str(user.id))
    marking, answer = asyncio.Event(), asyncio.Event()
    settling, settle = asyncio.Event(), asyncio.Event()
    agent_factory = Mock(side_effect=RuntimeError("no agent in this test"))

    async def mark_approval_answered(*_args, **_kwargs):
        marking.set()
        await answer.wait()
        if start == "fails":
            raise HTTPException(status_code=409, detail="injected start failure")

    def hold(target, name):
        original = getattr(target, name)

        async def held(*args, **kwargs):
            settling.set()
            await settle.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(target, name, held)

    monkeypatch.setattr("app.gateway.services.get_app_config", lambda: AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}}))
    monkeypatch.setattr("app.gateway.services.resolve_agent_factory", lambda *_args, **_kwargs: agent_factory)
    monkeypatch.setattr("app.gateway.hitl_approval.validate_resume_request", AsyncMock(return_value=None))
    monkeypatch.setattr("app.gateway.hitl_approval.mark_approval_answered", mark_approval_answered)
    if start == "attaches":
        hold(state.stream_bridge, "publish_end")
    else:
        hold(state.run_manager, "fail_start_if_pending")

    async def assert_still_inflight(run_id):
        waiting = await client.post(WAIT, json={"timeout": 0})
        assert waiting.status_code == 504, waiting.text
        assert waiting.json()["status"]["active_run_ids"] == [run_id]
        assert not waiter.done()

    resume = asyncio.create_task(client.post("/api/threads/thread/runs", json={"command": {"resume": "continue"}}))
    waiter = None
    try:
        await asyncio.wait_for(marking.wait(), 5)
        (run_id,) = (await client.post(DRAIN)).json()["active_run_ids"]
        waiter = asyncio.create_task(state.lifecycle.wait_drained())
        assert (await client.post(f"/api/threads/thread/runs/{run_id}/cancel")).status_code == 202
        record = await state.run_manager.get(run_id, user_id=str(user.id))
        assert record.status == RunStatus.interrupted and record.task is None
        await assert_still_inflight(run_id)
        builds = agent_factory.call_count
        answer.set()
        await asyncio.wait_for(settling.wait(), 5)
        await assert_still_inflight(run_id)
        settle.set()
        response = await asyncio.wait_for(resume, 5)
        assert (await asyncio.wait_for(waiter, 5)).outcome == DrainOutcome.DRAINED
        assert response.status_code == (200 if start == "attaches" else 409), response.text
        assert (await state.run_store.get(run_id))["status"] == "interrupted"
        if start == "attaches":
            assert record.task.done()
            assert await state.stream_bridge.stream_exists(run_id)
            async with asyncio.timeout(5):
                assert "event: end" in (await client.get(f"/api/threads/thread/runs/{run_id}/stream")).text
        else:
            assert record.task is None
        assert agent_factory.call_count == builds
        status = state.lifecycle.drain_status()
        assert status.inflight_runs == status.admitting_runs == 0
    finally:
        answer.set()
        settle.set()
        for task in filter(None, (resume, waiter)):
            task.cancel()
        await asyncio.gather(*filter(None, (resume, waiter)), return_exceptions=True)


APPROVAL = {"request_id": "approval", "pending_tool_call_ids": ["call"], "actions": [{"request_id": "approval", "tool_call_id": "call"}]}


@pytest_asyncio.fixture
async def paused_resume(gateway, monkeypatch):
    """A thread waiting for one approval, and a second Gateway worker on the same store."""
    client, state, user = gateway
    owner = str(user.id)
    await state.thread_store.create("thread", user_id=owner)
    paused = await state.run_manager.create_or_reject("thread", "lead_agent", user_id=owner, metadata={"hitl_approval": APPROVAL})
    await state.run_manager.set_status(paused.run_id, RunStatus.waiting_for_input)
    executed = []

    async def run_agent(_bridge, manager, record, **_kwargs):
        if await manager.try_start(record.run_id) == RunStartOutcome.started:
            executed.append(record.run_id)
            await manager.set_status(record.run_id, RunStatus.success)

    config = AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    monkeypatch.setattr("app.gateway.services.get_app_config", lambda: config)
    monkeypatch.setattr("app.gateway.services.resolve_agent_factory", lambda *_args, **_kwargs: object())
    monkeypatch.setattr("app.gateway.hitl_approval.validate_resume_request", AsyncMock(return_value={"call": "approval"}))
    body = {"command": {"resume": {"responses": [{"tool_call_id": "call", "request_id": "approval", "option_id": "approve"}]}}}

    def post():
        return client.post("/api/threads/thread/runs", json=body, headers={"Idempotency-Key": "decision"})

    async def retry_on_peer():
        """Retry the same key twice elsewhere: the decision executes exactly once."""
        restored = await state.run_store.get(paused.run_id)
        assert restored["status"] == "waiting_for_input"
        assert restored["metadata"]["hitl_approval"] == APPROVAL
        monkeypatch.setattr("app.gateway.services.run_agent", run_agent)
        state.run_manager = RunManager(store=state.run_store)
        responses = [await post(), await post()]
        assert [response.status_code for response in responses] == [200, 200], responses[0].text
        (run_id,) = {response.json()["run_id"] for response in responses}
        record = await state.run_manager.get(run_id, user_id=owner)
        await asyncio.wait_for(record.task, 5)
        assert executed == [run_id]
        assert (await state.run_store.get(run_id))["status"] == "success"
        assert (await state.run_store.get(paused.run_id))["status"] == "success"

    return SimpleNamespace(state=state, owner=owner, paused=paused, post=post, retry_on_peer=retry_on_peer, executed=executed)


@pytest.mark.parametrize("shutdown_first_step", ["before_attach", "after_attach"])
async def test_shutdown_before_the_resume_worker_runs_keeps_the_decision_retryable(paused_resume, monkeypatch, shutdown_first_step):
    manager = paused_resume.state.run_manager
    mark, restore, shutdowns = manager.mark_approval_answered, manager.restore_approval_answer, []

    async def slow_restore(answer):
        for _ in range(50):
            await asyncio.sleep(0)
        assert not shutdowns[0].done(), "shutdown must wait for the approval"
        return await restore(answer)

    monkeypatch.setattr(manager, "restore_approval_answer", slow_restore)

    async def answer_then_shut_down(*args, **kwargs):
        answer = await mark(*args, **kwargs)
        assert answer is not None
        shutdowns.append(asyncio.create_task(manager.shutdown(timeout=5)))
        if shutdown_first_step == "before_attach":
            async with asyncio.timeout(5):
                while not manager.is_draining:
                    await asyncio.sleep(0)
        return answer

    monkeypatch.setattr(manager, "mark_approval_answered", answer_then_shut_down)
    response = await asyncio.wait_for(paused_resume.post(), 5)
    await asyncio.wait_for(shutdowns[0], 5)
    if shutdown_first_step == "before_attach":
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "gateway_draining"
    else:
        assert response.status_code == 200, response.text
    assert not paused_resume.executed
    await paused_resume.retry_on_peer()


@pytest.mark.parametrize("start", ["attaches", "fails"])
async def test_resume_that_outlasts_shutdown_gives_back_its_approval(paused_resume, monkeypatch, start):
    manager = paused_resume.state.run_manager
    mark = manager.mark_approval_answered

    async def answer_after_shutdown(*args, **kwargs):
        answer = await mark(*args, **kwargs)
        await manager.shutdown(timeout=0.03)
        return answer

    monkeypatch.setattr(manager, "mark_approval_answered", answer_after_shutdown)
    if start == "fails":
        monkeypatch.setattr(manager, "attach_task", Mock(side_effect=HTTPException(status_code=500, detail="attach failed")))
    response = await asyncio.wait_for(paused_resume.post(), 5)
    assert response.status_code == (503 if start == "attaches" else 500), response.text
    assert not paused_resume.executed
    assert manager.drain_snapshot().inflight_runs == 0
    await paused_resume.retry_on_peer()


async def test_busy_worker_does_not_starve_the_withdrawal_of_a_resume(paused_resume, monkeypatch):
    manager = paused_resume.state.run_manager
    busy = await manager.create("other")
    entered, release = asyncio.Event(), asyncio.Event()

    async def ignore_cancellation():
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()

    worker = asyncio.create_task(ignore_cancellation())
    manager.attach_task(busy.run_id, worker)
    await asyncio.wait_for(entered.wait(), 5)
    mark, shutdowns = manager.mark_approval_answered, []

    async def answer_then_shut_down(*args, **kwargs):
        answer = await mark(*args, **kwargs)
        shutdowns.append(asyncio.create_task(manager.shutdown(timeout=0.2)))
        return answer

    monkeypatch.setattr(manager, "mark_approval_answered", answer_then_shut_down)
    try:
        assert (await asyncio.wait_for(paused_resume.post(), 5)).status_code == 200
        await asyncio.wait_for(shutdowns[0], 5)
        assert not worker.done()
        await paused_resume.retry_on_peer()
    finally:
        release.set()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize("action", ["interrupt", "rollback"])
async def test_accepted_peer_cancellation_wins_over_withdrawing_a_resume(paused_resume, monkeypatch, action):
    from deerflow.config.run_ownership_config import RunOwnershipConfig

    state = paused_resume.state
    manager = state.run_manager = RunManager(store=state.run_store, run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True))
    mark, admitted, shutdowns = manager.mark_approval_answered, [], []

    async def answer_then_cancel_on_peer(*args, **kwargs):
        answer = await mark(*args, **kwargs)
        (run_id,) = manager.drain_snapshot().active_run_ids
        admitted.append(run_id)
        await state.run_store.request_cancel(run_id, action=action)
        shutdowns.append(asyncio.create_task(manager.shutdown(timeout=5)))
        async with asyncio.timeout(5):
            while not manager.is_draining:
                await asyncio.sleep(0)
        return answer

    monkeypatch.setattr(manager, "mark_approval_answered", answer_then_cancel_on_peer)
    assert (await asyncio.wait_for(paused_resume.post(), 5)).status_code == 503
    await asyncio.wait_for(shutdowns[0], 5)
    row = await state.run_store.get(admitted[0])
    assert (row["status"], row["cancel_action"]) == ("interrupted" if action == "interrupt" else "error", action)
    assert "Failed to attach" not in (row["error"] or "")
    assert (await state.run_store.get(paused_resume.paused.run_id))["status"] == "success"


@pytest.mark.parametrize("stop", ["shutdown", "user"])
async def test_only_shutdown_withdraws_a_resume_that_has_not_started(paused_resume, monkeypatch, stop):
    """The real worker is parked in its last await before the agent is built."""
    state = paused_resume.state
    manager = state.run_manager
    parked = asyncio.Event()

    async def park(*_args, abort_event, **_kwargs):
        parked.set()
        await abort_event.wait()

    monkeypatch.setattr(manager, "wait_for_prior_finalizing", park)
    response = await paused_resume.post()
    assert response.status_code == 200, response.text
    run_id = response.json()["run_id"]
    record = await manager.get(run_id, user_id=paused_resume.owner)
    await asyncio.wait_for(parked.wait(), 5)
    if stop == "user":
        await manager.cancel(run_id)
        await asyncio.wait_for(asyncio.wait({record.task}), 5)
        assert (await state.run_store.get(run_id))["status"] == "interrupted"
        assert (await state.run_store.get(paused_resume.paused.run_id))["status"] == "success"
        return
    await asyncio.wait_for(manager.shutdown(timeout=5), 5)
    assert (await state.run_store.get(run_id))["status"] == "error"
    await paused_resume.retry_on_peer()


async def test_rejected_and_reused_starts_leave_no_expected_worker(gateway, monkeypatch):
    client, state, user = gateway
    await state.thread_store.create("thread", user_id=str(user.id))
    release = asyncio.Event()

    async def run_agent(_bridge, manager, record, **_kwargs):
        await release.wait()
        await manager.set_status(record.run_id, RunStatus.success)

    monkeypatch.setattr("app.gateway.services.get_app_config", lambda: AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}}))
    monkeypatch.setattr("app.gateway.services.resolve_agent_factory", lambda *_args, **_kwargs: object())
    monkeypatch.setattr("app.gateway.services.run_agent", run_agent)
    message = {"input": {"messages": [{"role": "user", "content": "work"}]}}
    keyed = {"Idempotency-Key": "same"}
    try:
        first = await client.post("/api/threads/thread/runs", json=message, headers=keyed)
        assert first.status_code == 200, first.text
        reused = await client.post("/api/threads/thread/runs", json=message, headers=keyed)
        assert reused.json()["run_id"] == first.json()["run_id"]
        assert (await client.post("/api/threads/thread/runs", json=message)).status_code == 409
        assert not state.run_manager._awaiting_worker
        assert state.lifecycle.begin_drain().active_run_ids == (first.json()["run_id"],)
    finally:
        release.set()
    assert (await state.lifecycle.wait_drained(timeout=5)).outcome == DrainOutcome.DRAINED


async def test_run_wait_timeout_and_cancellation_leave_worker_and_memory_alone(monkeypatch):
    backend = Mock(spec=memory.MemoryManager, supports_online_drain=True)
    backend.drain_snapshot.return_value = memory.MemoryDrainSnapshot()
    monkeypatch.setattr(memory, "_memory_manager", backend)
    manager = RunManager()
    lifecycle = GatewayLifecycle(manager)
    with pytest.raises(RuntimeError):
        await lifecycle.wait_drained()
    record = await manager.create("thread")
    release = asyncio.Event()
    worker = asyncio.create_task(release.wait())
    manager.attach_task(record.run_id, worker)
    lifecycle.begin_drain()
    entered = asyncio.Event()

    async def wait():
        entered.set()
        return await lifecycle.wait_drained()

    waiter = asyncio.create_task(wait())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        with pytest.raises(ValueError):
            await lifecycle.wait_drained(timeout=-1)
        timed_out = await lifecycle.wait_drained(timeout=0)
        assert timed_out.outcome == DrainOutcome.RUNS_TIMED_OUT
        assert not worker.done() and not record.abort_event.is_set()
        assert timed_out.status.active_run_ids == (record.run_id,)
    finally:
        release.set()
        waiter.cancel()
        await asyncio.gather(worker, waiter, return_exceptions=True)
    await manager.set_status(record.run_id, RunStatus.success)
    assert (await lifecycle.wait_drained(timeout=5, flush_memory=False)).completed
    backend.drain_pending.assert_not_called()


async def test_cancelled_memory_waiter_shares_flush_with_next_waiter(monkeypatch):
    started = asyncio.Event()
    joined = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def drain_pending(timeout):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(10)
        return memory.MemoryDrainReport()

    backend = Mock(spec=memory.MemoryManager, supports_online_drain=True)
    backend.drain_pending.side_effect = drain_pending
    backend.drain_snapshot.return_value = memory.MemoryDrainSnapshot()
    monkeypatch.setattr(memory, "_memory_manager", backend)
    lifecycle = GatewayLifecycle(RunManager())
    lifecycle.begin_drain()

    async def rejoin():
        joined.set()
        return await lifecycle.wait_drained(timeout=5)

    first = asyncio.create_task(lifecycle.wait_drained())
    waiters = [first]
    try:
        await asyncio.wait_for(started.wait(), 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert lifecycle.admission == "draining"
        assert (await lifecycle.wait_drained(timeout=0)).outcome == DrainOutcome.MEMORY_FLUSH_TIMED_OUT
        second = asyncio.create_task(rejoin())
        waiters.append(second)
        await asyncio.wait_for(joined.wait(), 5)
        assert not second.done()
    finally:
        release.set()
        await asyncio.gather(*waiters, return_exceptions=True)
        await lifecycle.join_memory_flush(5)
    assert second.result().outcome == DrainOutcome.DRAINED
    backend.drain_pending.assert_called_once()
    backend.shutdown_flush.assert_not_called()
    backend.close.assert_not_called()


async def test_longer_waiter_continues_after_short_shared_flush(monkeypatch):
    started = asyncio.Event()
    joined = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    budgets = []

    def drain_pending(timeout):
        budgets.append(timeout)
        if len(budgets) == 1:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(10)
            return memory.MemoryDrainReport(completed=False, pending=1)
        return memory.MemoryDrainReport()

    backend = Mock(spec=memory.MemoryManager, supports_online_drain=True)
    backend.drain_pending.side_effect = drain_pending
    backend.drain_snapshot.return_value = memory.MemoryDrainSnapshot()
    monkeypatch.setattr(memory, "_memory_manager", backend)
    lifecycle = GatewayLifecycle(RunManager())
    lifecycle.begin_drain()

    async def longer_wait():
        joined.set()
        return await lifecycle.wait_drained(timeout=20)

    waiters = [asyncio.create_task(lifecycle.wait_drained(timeout=5))]
    try:
        await asyncio.wait_for(started.wait(), 5)
        waiters.append(asyncio.create_task(longer_wait()))
        await asyncio.wait_for(joined.wait(), 5)
        assert len(budgets) == 1
    finally:
        release.set()
        await asyncio.gather(*waiters, return_exceptions=True)
        await lifecycle.join_memory_flush(5)
    assert waiters[0].result().outcome == DrainOutcome.MEMORY_FLUSH_TIMED_OUT
    assert waiters[1].result().outcome == DrainOutcome.DRAINED
    assert len(budgets) == 2 and budgets[0] < budgets[1] <= 20


async def test_memory_timeout_retry_and_redacted_sticky_exception(gateway, monkeypatch):
    client, state, _ = gateway
    backend = Mock(spec=memory.MemoryManager, supports_online_drain=True)
    backend.drain_snapshot.return_value = memory.MemoryDrainSnapshot(pending_updates=1)
    backend.drain_pending.side_effect = [memory.MemoryDrainReport(completed=False, pending=1), RuntimeError("private backend detail")]
    monkeypatch.setattr(memory, "_memory_manager", backend)
    assert (await client.post(DRAIN)).json()["memory"]["pending_updates"] == 1
    response = await client.post(WAIT, json={"timeout": 5})
    assert response.status_code == 504 and response.json()["outcome"] == "memory_flush_timed_out"
    assert response.json()["memory_flush"]["pending"] == 1
    backend.drain_snapshot.return_value = memory.MemoryDrainSnapshot(last_error="private backend detail")
    for _ in range(2):
        response = await client.post(WAIT, json={"timeout": 5})
        assert response.status_code == 503
        assert response.json()["outcome"] == "memory_flush_failed"
        assert response.json()["memory_flush"]["error"] == "Memory drain failed"
        assert "private backend detail" not in response.text
        assert "private backend detail" not in (await client.post(DRAIN)).text
    assert backend.drain_pending.call_count == 2
    assert (await state.lifecycle.wait_drained(flush_memory=False)).outcome == DrainOutcome.DRAINED
    assert (await state.lifecycle.wait_drained()).outcome == DrainOutcome.MEMORY_FLUSH_FAILED
    backend.begin_drain.assert_called_once()
    assert state.lifecycle.admission == "draining"


async def test_deermem_extraction_failure_survives_empty_queue(tmp_path, monkeypatch):
    from deerflow.agents.memory.backends.deermem.deer_mem import DeerMem

    backend = DeerMem(backend_config={"storage_path": str(tmp_path), "token_counting": "char"})
    monkeypatch.setattr(memory, "_memory_manager", backend)
    monkeypatch.setattr(backend._queue, "_schedule_timer", lambda delay: None)
    update = Mock(return_value=False)
    monkeypatch.setattr(backend._updater, "update_memory", update)
    lifecycle = GatewayLifecycle(RunManager())
    try:
        backend._queue.add(thread_id="previous", messages=["before drain"])
        await asyncio.to_thread(backend._queue.flush)
        assert lifecycle.drain_status().memory == memory.MemoryDrainSnapshot()
        backend._queue.add(thread_id="thread", messages=["extract"])
        assert lifecycle.begin_drain().memory.pending_updates == 1
        for _ in range(2):
            result = await lifecycle.wait_drained(timeout=5)
            assert result.outcome == DrainOutcome.MEMORY_FLUSH_FAILED
            assert result.memory_flush.failed == 1
            assert result.status.memory.pending_updates == 0
            assert result.status.memory.failed_since_drain == 1
        assert update.call_count == 2
    finally:
        await lifecycle.join_memory_flush(5)
        backend.close()


class LegacyMemory(memory.MemoryManager):
    """A custom backend written before online drain existed."""

    buffer: list = []

    @classmethod
    def from_config(cls, backend_config=None, **_kwargs):
        return cls(backend_config=backend_config or {})

    def add(self, thread_id, messages, **_kwargs):
        self.buffer.append(messages)

    def get_context(self, user_id, **_kwargs):
        return ""

    def shutdown_flush(self, timeout):
        self.buffer.clear()
        return True


async def test_online_drain_reports_a_backend_that_only_flushes_at_shutdown(gateway, monkeypatch):
    from app.gateway.app import _shutdown_memory_backend

    client, state, _ = gateway
    backend = LegacyMemory.from_config()
    monkeypatch.setattr(memory, "_memory_manager", backend)
    backend.add("thread", ["remember"])
    assert (await client.post(DRAIN)).json()["memory_flush_supported"] is False
    for _ in range(2):
        response = await client.post(WAIT, json={"timeout": 5})
        assert response.status_code == 501
        assert (response.json()["outcome"], response.json()["completed"]) == ("memory_flush_unsupported", False)
    assert backend.buffer == [["remember"]]
    assert (await client.post(WAIT, json={"timeout": 5, "flush_memory": False})).status_code == 200

    config = SimpleNamespace(memory=SimpleNamespace(enabled=True, shutdown_flush_timeout_seconds=1))
    monkeypatch.setattr("app.gateway.app.get_app_config", lambda: config)
    monkeypatch.setattr("deerflow.agents.memory.get_memory_manager", lambda: backend)
    await _shutdown_memory_backend(retrieval_warm_finished=True, lifecycle=state.lifecycle)
    assert backend.buffer == []


async def test_online_drain_support_follows_the_class_that_flushes():
    class Unbuffered(LegacyMemory):
        shutdown_flush = memory.MemoryManager.shutdown_flush
        drain_pending = memory.MemoryManager.drain_pending

    class OptedIn(LegacyMemory):
        def drain_pending(self, timeout):
            return memory.MemoryDrainReport()

    class NewFlush(OptedIn):
        def shutdown_flush(self, timeout):
            return True

    assert [cls.from_config().supports_online_drain for cls in (LegacyMemory, Unbuffered, OptedIn, NewFlush)] == [False, True, True, False]


@pytest.fixture
def write_memory_config(tmp_path, monkeypatch):
    from deerflow.config.app_config import reset_app_config
    from deerflow.config.memory_config import load_memory_config_from_dict
    from deerflow.config.paths import Paths

    config_path = tmp_path / "config.yaml"

    def write_config(*, enabled, **memory_settings):
        settings = {
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "database": {"backend": "memory"},
            "memory": {"enabled": enabled, "backend_config": {"storage_path": str(tmp_path / "memory"), "debounce_seconds": 300, "token_counting": "char"}, **memory_settings},
        }
        config_path.write_text(yaml.safe_dump(settings), encoding="utf-8")

    (tmp_path / "extensions_config.json").write_text('{"mcpServers": {}, "skills": {}}', encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(tmp_path / "extensions_config.json"))
    monkeypatch.setattr("deerflow.config.paths._paths", Paths(tmp_path))
    memory.reset_memory_manager()
    reset_app_config()
    try:
        yield write_config
    finally:
        backend = memory.peek_memory_manager()
        if backend is not None:
            backend._queue.clear()
            backend.close()
        memory.reset_memory_manager()
        load_memory_config_from_dict({})
        reset_app_config()


async def test_drain_flushes_memory_enabled_by_config_reload(write_memory_config, monkeypatch):
    from app.gateway.deps import langgraph_runtime
    from deerflow.agents.memory.backends.deermem.deer_mem import DeerMem
    from deerflow.config.app_config import get_app_config

    write_memory_config(enabled=False)
    app = FastAPI()
    startup_config = get_app_config()
    assert not startup_config.memory.enabled
    async with langgraph_runtime(app, startup_config):
        lifecycle = app.state.lifecycle
        write_memory_config(enabled=True)
        assert get_app_config().memory.enabled
        assert lifecycle.drain_status().memory == memory.MemoryDrainSnapshot()
        assert memory.peek_memory_manager() is None, "status must not build a backend"

        backend = memory.get_memory_manager()
        assert isinstance(backend, DeerMem)
        update = Mock(return_value=True)
        monkeypatch.setattr(backend._updater, "update_memory", update)
        backend._queue.add(thread_id="thread", messages=["remember"])
        assert lifecycle.begin_drain().memory.pending_updates == 1
        update.assert_not_called()
        result = await lifecycle.wait_drained(timeout=5)
        assert result.outcome == DrainOutcome.DRAINED
        update.assert_called_once()
        assert result.status.memory == memory.MemoryDrainSnapshot()


async def test_shutdown_flushes_memory_disabled_by_config_reload(write_memory_config, monkeypatch):
    from app.gateway.app import _shutdown_memory_backend
    from deerflow.agents.memory.backends.deermem.deer_mem import DeerMem
    from deerflow.config.app_config import get_app_config

    prescreen = {"mode": "enforce", "use": "deerflow.agents.memory.prescreen.typesafe:TypeSafeMemoryPrescreen", "config": {"api_key": secrets.token_urlsafe()}}
    write_memory_config(enabled=True, prescreen=prescreen)
    assert get_app_config().memory.enabled
    backend = memory.get_memory_manager()
    assert isinstance(backend, DeerMem)
    assert backend._config.judge is not None
    events = []

    def update_memory(**_kwargs):
        events.append(("update", backend._config.judge))
        return True

    close_storage = backend._storage.close
    monkeypatch.setattr(backend._updater, "update_memory", update_memory)
    monkeypatch.setattr(backend._storage, "close", lambda: events.append(("close", None)) or close_storage())
    backend._queue.add(thread_id="thread", messages=["remember"])
    write_memory_config(enabled=False)

    await _shutdown_memory_backend(retrieval_warm_finished=True, lifecycle=GatewayLifecycle(RunManager()))

    assert not get_app_config().memory.enabled
    assert events == [("update", None), ("close", None)]
    assert backend.drain_snapshot() == memory.MemoryDrainSnapshot()


@pytest.mark.parametrize("busy", [False, True])
async def test_shutdown_drains_isolated_memory_disabled_by_config_reload(busy, write_memory_config, monkeypatch):
    """A manager cached for another extension snapshot follows the same shutdown rules."""
    from app.gateway.app import _shutdown_memory_backend
    from deerflow.config.app_config import get_app_config
    from deerflow.extensions import ExtensionRegistry

    write_memory_config(enabled=True, shutdown_flush_timeout_seconds=1)
    assert get_app_config().memory.enabled
    snapshot = ExtensionRegistry().build()
    backend = memory.get_memory_manager(extensions=snapshot)
    assert memory.peek_memory_manager() is None
    release = threading.Event()
    if not busy:
        release.set()
    update = Mock(side_effect=lambda **_kwargs: release.wait(20))
    close = Mock(wraps=backend._storage.close)
    monkeypatch.setattr(backend._updater, "update_memory", update)
    monkeypatch.setattr(backend._storage, "close", close)
    backend._queue.add(thread_id="thread", messages=["remember"])
    write_memory_config(enabled=False, shutdown_flush_timeout_seconds=1)
    try:
        await _shutdown_memory_backend(retrieval_warm_finished=True, lifecycle=GatewayLifecycle(RunManager()))
        update.assert_called_once()
        assert close.call_count == (0 if busy else 1)
    finally:
        release.set()
        assert backend.shutdown_flush(5)


@pytest.mark.parametrize("enabled", [True, False])
async def test_shutdown_does_not_build_an_absent_memory_backend(enabled, write_memory_config, caplog):
    from app.gateway.app import _shutdown_memory_backend

    write_memory_config(enabled=enabled)
    await _shutdown_memory_backend(retrieval_warm_finished=True, lifecycle=GatewayLifecycle(RunManager()))
    assert memory.peek_memory_manager() is None
    assert "Failed to" not in caplog.text


@pytest_asyncio.fixture
async def internal_dispatch(monkeypatch, tmp_path):
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    config = AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    monkeypatch.setattr("app.gateway.deps.get_config", lambda: config)
    monkeypatch.setattr("app.gateway.services.get_app_config", lambda: config)
    app = FastAPI()
    user = User(email="dispatch@example.com")
    owner = str(user.id)
    permissions = ["threads:read", "threads:write", "runs:create", "runs:read", "runs:cancel"]
    request = Request({"type": "http", "app": app, "method": "POST", "path": "/api/threads", "headers": []})
    request.state.user = user
    request.state.auth_source = "session"
    request.state.auth = AuthContext(user, permissions)
    monkeypatch.setattr("app.gateway.extension_agent_runs.resolve_route_permissions", AsyncMock(return_value=permissions))
    state = app.state
    state.agent_runs_host = GatewayAgentRunsHost(app, load_user=AsyncMock(return_value=user))
    state.store = InMemoryStore()
    state.thread_store = MemoryThreadMetaStore(state.store)
    state.checkpointer = InMemorySaver()
    state.run_event_store = MemoryRunEventStore()
    state.run_store = MemoryRunStore()
    state.run_manager = RunManager(store=state.run_store)
    state.stream_bridge = MemoryStreamBridge()
    thread = await state.thread_store.create("parent", user_id=owner, assistant_id="lead_agent")
    record = await state.run_manager.create("parent", "lead_agent", user_id=owner)
    try:
        yield request, state.agent_runs_host.bind(request), record, thread
    finally:
        state.agent_runs_host.close()
        if record.status in (RunStatus.pending, RunStatus.running):
            await state.run_manager.set_status(record.run_id, RunStatus.interrupted)
        await state.stream_bridge.close()


async def test_draining_agent_runs_keep_read_and_cancel_handles(internal_dispatch):
    request, runs, record, _ = internal_dispatch
    manager = request.app.state.run_manager
    manager.begin_drain()
    target = {"thread_id": record.thread_id, "run_id": record.run_id}
    for dispatch in (
        partial(runs.start, thread_id=record.thread_id, input={"messages": [{"role": "user", "content": "new"}]}),
        partial(runs.resume, thread_id=record.thread_id, resume="continue"),
        partial(runs.send_input, **target, text="next", mode="queue", request_id="next"),
        partial(runs.dispatch_input, **target, input_id="next"),
    ):
        with pytest.raises(AgentRunError, match="gateway_draining") as rejected:
            await dispatch()
        assert rejected.value.status_code == 503
    assert (await runs.get(**target)).run_id == record.run_id
    await runs.cancel(**target)
    assert record.abort_event.is_set()
    await manager.set_status(record.run_id, RunStatus.interrupted)
    assert (await runs.wait(**target, timeout=1)).status == "interrupted"


async def test_draining_pauses_queued_input_without_dispatch(internal_dispatch):
    request, runs, record, _ = internal_dispatch
    state = request.app.state
    inputs = RunInputs(state.run_store, record.run_id, record.user_id)
    await inputs.submit("next", "next turn", "queue")
    state.run_manager.begin_drain()
    await state.run_manager.set_status(record.run_id, RunStatus.success)
    awaiting_reply = AsyncMock(return_value=False)
    await dispatch_queued_inputs(inputs, agent_runs=runs, thread_id=record.thread_id, awaiting_reply=awaiting_reply, run_mgr=state.run_manager)
    awaiting_reply.assert_not_awaited()
    assert (await inputs.read())["items"][0]["status"] == "not_applied"
    assert len(await state.run_store.list_by_thread(record.thread_id, user_id=record.user_id)) == 1


async def test_draining_coordination_stops_before_execution_writes(internal_dispatch):
    request, runs, record, _ = internal_dispatch
    state = request.app.state
    repo = AsyncMock()
    workers = CoordinationWorkers(repo, state.agent_runs_host)
    state.coordination_workers = workers
    state.run_manager.begin_drain()
    owner = record.user_id
    for dispatch in (
        partial(workers.dispatch, runs, owner, "task", "lead_agent"),
        partial(workers.create_and_dispatch, runs, owner, "lead_agent"),
        partial(workers.submit_input, owner, "task", request_id="next", content="continue"),
        partial(workers.resume_task, owner, "task", request_id="resume", value="yes", expected_execution_id="exec"),
        partial(workers._admit, runs, owner, "task", {}, "grant"),
        partial(workers._dispatch_wakeup, owner, "task", "event", {}, 1),
    ):
        with pytest.raises(AgentRunError, match="gateway_draining") as rejected:
            await dispatch()
        assert rejected.value.status_code == 503
    assert not repo.mock_calls
    repo.admission.return_value = ({"thread_id": record.thread_id, "assistant_id": "lead_agent"}, {"messages": [{"role": "user", "content": "work"}]}, None, {}, None)
    with pytest.raises(AgentRunError, match="gateway_draining") as rejected:
        await runs.start_coordination_worker(task_id="task", execution_id="exec", grant_id="grant")
    assert rejected.value.status_code == 503


async def test_draining_batch_and_wakeup_remain_retryable(internal_dispatch, monkeypatch):
    request, runs, record, thread = internal_dispatch
    state = request.app.state
    config = {"configurable": {"thread_id": record.thread_id}}
    graph = StateGraph(MessagesState).add_node("answer", lambda _: {"messages": []}).set_entry_point("answer").set_finish_point("answer").compile()
    accessor = CheckpointStateAccessor.bind(graph, InMemorySaver())
    await graph.ainvoke({"messages": []}, config)
    monkeypatch.setattr("app.gateway.routers.threads.build_thread_checkpoint_state_accessor", AsyncMock(return_value=(accessor, config)))
    state.subagent_batch_repo = SimpleNamespace(continuation_run_id=AsyncMock(return_value=None), get_batch=AsyncMock(return_value={"status": "completed"}))
    await state.run_manager.set_status(record.run_id, RunStatus.success)
    state.run_manager.begin_drain()
    grant = runs.capture_authority()
    incarnation = thread.get("incarnation")
    batch = {
        "id": "batch",
        "thread_id": record.thread_id,
        "user_id": record.user_id,
        "run_id": record.run_id,
        "continuation": {"prompt": "continue", "thread_incarnation": incarnation, "grant": grant},
        "execution_fence": {"namespace": BATCH_CONTINUATION_NAMESPACE, "resource_id": "batch", "holder_id": "worker", "epoch": 1},
    }
    with pytest.raises(AgentRunError, match="gateway_draining") as rejected:
        await BatchContinuations(request.app).dispatch(batch)
    assert rejected.value.status_code == 503
    delegated = await state.agent_runs_host.restore_delegated_authority(user_id=record.user_id, grant=grant, validator=AsyncMock(), plugin_namespace="native-coordination")
    with pytest.raises(AgentRunError, match="gateway_draining") as rejected:
        await delegated.start_coordination_wakeup(thread_id=record.thread_id, thread_incarnation=incarnation, task_id="task", event_key="event", attempt=1, input={"messages": []}, context={}, config={})
    assert rejected.value.status_code == 503


async def test_draining_requeues_scheduled_occurrence_and_rejects_manual_trigger(internal_dispatch):
    request, _, record, _ = internal_dispatch
    state = request.app.state
    state.run_manager.begin_drain()
    task = {"id": "task", "user_id": record.user_id, "thread_id": record.thread_id, "prompt": "summary", "schedule_type": "cron", "schedule_spec": {"cron": "0 9 * * *"}, "timezone": "UTC", "status": "enabled"}
    repo = SimpleNamespace(get=AsyncMock(return_value=task), update_after_launch=AsyncMock())
    occurrences = SimpleNamespace(
        get_active_run=AsyncMock(return_value=None),
        create=AsyncMock(),
        claim_queued_run=AsyncMock(return_value={"attempt_count": 1}),
        requeue_claimed_run=AsyncMock(return_value=True),
        fail_launching_run=AsyncMock(),
    )
    service = ScheduledTaskService(
        task_repo=repo,
        task_run_repo=occurrences,
        launch_run=partial(launch_scheduled_thread_run, app=request.app),
        poll_interval_seconds=5,
        lease_seconds=120,
        max_concurrent_runs=3,
        own_stop_available=False,
    )
    state.scheduled_task_repo = repo
    state.scheduled_task_service = service
    result = await service.dispatch_task(task, now=datetime.now(UTC), trigger="scheduled")
    assert result["outcome"] == "queued"
    occurrences.requeue_claimed_run.assert_awaited_once()
    assert occurrences.requeue_claimed_run.await_args.args == (result["task_run_id"],)
    occurrences.fail_launching_run.assert_not_awaited()
    request.app.include_router(scheduled_tasks.router)

    @request.app.middleware("http")
    async def authenticate(incoming, call_next):
        incoming.state.auth = request.state.auth
        incoming.state.user = request.state.user
        incoming.state.auth_source = request.state.auth_source
        return await call_next(incoming)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=request.app), base_url="http://test") as client:
        response = await client.post("/api/scheduled-tasks/task/trigger")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "gateway_draining"
    assert response.headers["retry-after"] == "5"
    occurrences.create.assert_awaited_once()


@pytest.mark.parametrize("drain_during", ["lookup", "create"])
async def test_manual_trigger_holds_admission_until_its_occurrence_settles(internal_dispatch, drain_during):
    request, _, record, _ = internal_dispatch
    state = request.app.state
    manager = state.run_manager
    await manager.set_status(record.run_id, RunStatus.success)
    task = {"id": "task", "user_id": record.user_id, "thread_id": record.thread_id, "prompt": "summary", "schedule_type": "cron", "schedule_spec": {"cron": "0 9 * * *"}, "timezone": "UTC", "status": "enabled"}
    entered, release = asyncio.Event(), asyncio.Event()

    def held(name):
        async def call(*_args, **_kwargs):
            if name == drain_during:
                entered.set()
                await release.wait()

        return AsyncMock(side_effect=call)

    repo = SimpleNamespace(get=AsyncMock(return_value=task))
    occurrences = SimpleNamespace(get_active_run=held("lookup"), create=held("create"), claim_queued_run=AsyncMock(return_value=None))
    state.scheduled_task_repo = repo
    state.scheduled_task_service = ScheduledTaskService(task_repo=repo, task_run_repo=occurrences, launch_run=AsyncMock(), poll_interval_seconds=5, lease_seconds=120, max_concurrent_runs=3, own_stop_available=False)
    lifecycle = GatewayLifecycle(manager)
    trigger = asyncio.create_task(unwrap(scheduled_tasks.trigger_scheduled_task)("task", request))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        lifecycle.begin_drain()
        result = await lifecycle.wait_drained(timeout=0)
        if drain_during == "lookup":
            assert result.outcome == DrainOutcome.DRAINED
            release.set()
            with pytest.raises(HTTPException) as rejected:
                await trigger
            assert rejected.value.status_code == 503
            assert rejected.value.detail["code"] == "gateway_draining"
            assert rejected.value.headers == {"Retry-After": "5"}
            occurrences.create.assert_not_called()
        else:
            assert result.outcome == DrainOutcome.RUNS_TIMED_OUT
            assert result.status.admitting_runs == 1
            release.set()
            assert (await trigger)["outcome"] == "queued"
        assert (await lifecycle.wait_drained(timeout=5)).outcome == DrainOutcome.DRAINED
    finally:
        release.set()
        await asyncio.gather(trigger, return_exceptions=True)


async def test_draining_mcp_notification_releases_for_retry(internal_dispatch):
    request, _, record, _ = internal_dispatch
    state = request.app.state
    state.run_manager.begin_drain()
    repo = AsyncMock()
    repo.begin_notification_launch.return_value = True
    service = McpTaskService(
        repository=repo,
        drivers=McpTaskDriverRegistry(),
        poll_interval_seconds=5,
        lease_seconds=120,
        max_concurrent_polls=3,
        launch_notification=partial(launch_mcp_task_notification_run, app=request.app),
        get_run=state.run_manager.get,
    )
    claimed = {"id": "notification", "user_id": record.user_id, "thread_id": record.thread_id, "run_id": record.run_id, "notification_status": "claimed", "dispatch_version": 1, "notification_lease_token": 1}
    await service._notify_one_claimed(claimed, now=datetime.now(UTC))
    repo.release_notification_lease.assert_awaited_once()
    retry = repo.release_notification_lease.await_args.kwargs
    assert "gateway_draining" in retry["error"]
    assert not retry["count_failure"]
    repo.dead_letter_notification.assert_not_awaited()
