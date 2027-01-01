"""Failed waits must expose the current error instead of historical answers."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from _router_auth_helpers import make_authed_test_app
from langgraph_sdk.client import LangGraphClient
from support.run_start import reporting_reuse

from app.gateway import services
from app.gateway.routers import thread_runs
from deerflow.runtime import DisconnectMode, RunRecord, RunStatus
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge


@pytest_asyncio.fixture
async def wait_client(monkeypatch):
    bridge = MemoryStreamBridge()
    record = RunRecord(
        run_id="current-run",
        final_checkpoint_id="own-checkpoint",
        thread_id="thread-1",
        assistant_id=None,
        status=RunStatus.success,
        on_disconnect=DisconnectMode.continue_,
    )
    snapshot = SimpleNamespace(
        config={"configurable": {"checkpoint_id": "own-checkpoint"}},
        metadata={"step": 1},
        values={"messages": [{"type": "ai", "content": "Historical answer."}]},
    )
    accessor = SimpleNamespace(aget=AsyncMock(return_value=snapshot))

    async def start_run(*args, **kwargs):
        # Keep a local task so the real wait helper consumes the bridge's END.
        record.task = asyncio.create_task(asyncio.sleep(0))
        await bridge.publish_end(record.run_id)
        return record

    monkeypatch.setattr(thread_runs, "start_run", start_run)

    monkeypatch.setattr(thread_runs, "start_run_reporting_reuse", reporting_reuse(start_run))
    monkeypatch.setattr(services, "abuild_checkpoint_state_accessor", AsyncMock(return_value=(accessor, {})))
    app = make_authed_test_app()
    app.include_router(thread_runs.router)
    app.state.stream_bridge = bridge
    app.state.run_manager = SimpleNamespace(get=AsyncMock(return_value=record))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test/api") as http:
        yield SimpleNamespace(client=LangGraphClient(http), http=http, record=record, snapshot=snapshot, accessor=accessor)
    if record.task is not None:
        await record.task


@pytest.mark.asyncio
@pytest.mark.parametrize("reused", [False, True], ids=["created", "reused"])
@pytest.mark.parametrize("has_checkpoint", [False, True], ids=["no-checkpoint", "old-checkpoint"])
async def test_failed_wait_raises_through_real_sdk_without_reading_thread_head(wait_client, reused, has_checkpoint):
    state = wait_client
    state.record.status = RunStatus.error
    state.record.error = "Current model initialization failed."
    state.record.idempotency_reused = reused
    if not has_checkpoint:
        state.snapshot.config = {}

    response = await state.client.runs.wait("thread-1", "lead_agent", input={"messages": []}, raise_error=False)
    assert "messages" not in response
    assert response["status"] == "error"
    assert response["error"] == state.record.error
    assert response["__error__"]["message"] == state.record.error

    # The stock SDK raises only for its __error__ envelope, not flat
    # status/error responses. Drive it through the actual FastAPI wait route.
    with pytest.raises(Exception, match="Current model initialization failed"):
        await state.client.runs.wait("thread-1", "lead_agent", input={"messages": []})
    state.accessor.aget.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reused", [False, True], ids=["created", "reused"])
async def test_successful_wait_preserves_checkpoint_and_reused_status_contract(wait_client, reused):
    state = wait_client
    state.record.idempotency_reused = reused
    state.snapshot.values = {"messages": [{"type": "ai", "content": "Current answer."}]}
    response = await state.client.runs.wait("thread-1", "lead_agent", input={"messages": []})
    if reused:
        assert response == {"status": "success", "error": None}
        state.accessor.aget.assert_not_awaited()
    else:
        assert response["messages"][0]["content"] == "Current answer."
        state.accessor.aget.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("reused", [False, True], ids=["created", "reused"])
@pytest.mark.parametrize("output", [{"output_status": "ready", "structured_response": {"result": "done"}}, {"output_status": "invalid"}, {"output_status": "needs_input"}])
async def test_structured_wait_and_detail_return_only_acknowledged_run_output(wait_client, monkeypatch, reused, output):
    record = wait_client.record
    record.user_id = "owner"
    monkeypatch.setattr(thread_runs, "get_current_user", AsyncMock(return_value=record.user_id))
    record.idempotency_reused = reused
    record.idempotency_request = {"kind": "input", "schema_sha256": "a" * 64}
    if output["output_status"] == "needs_input":
        record.status = RunStatus.waiting_for_input
    url = f"/threads/{record.thread_id}/runs/{record.run_id}"
    record.terminal_status_persisted = False
    pending = (await wait_client.http.get(url)).raise_for_status().json()
    assert pending["status"] == "running" and "output_status" not in pending
    assert await services.read_wait_run_result(None, record) == {"status": "running", "error": None}
    wait_client.accessor.aget.assert_not_awaited()

    record.final_output = output
    record.terminal_status_persisted = True
    wait_client.snapshot.values.update(output_status="ready", structured_response={"stale": True})
    detail = (await wait_client.http.get(url)).raise_for_status().json()
    response = await wait_client.client.runs.wait("thread-1", "lead_agent", input={"messages": []}, context={"final_response_schema": {"type": "object"}})
    for payload in (detail, response):
        assert {key: payload[key] for key in ("output_status", "structured_response") if key in payload} == output
    assert "output_status" not in thread_runs._record_to_response(record).model_dump()
    if reused:
        assert response["status"] == record.status.value
        wait_client.accessor.aget.assert_not_awaited()
    else:
        assert response["messages"][0]["content"] == "Historical answer."
        wait_client.accessor.aget.assert_awaited_once()
    record.user_id = "other"
    assert (await wait_client.http.get(url)).status_code == 404


@pytest.mark.asyncio
async def test_structured_wait_requires_read_access_before_starting(wait_client, monkeypatch):
    monkeypatch.setattr(thread_runs, "get_auth_context", lambda request: SimpleNamespace(has_permission=lambda resource, action: action == "create"))
    result = await wait_client.http.post("/threads/thread-1/runs/wait", json={"context": {"final_response_schema": {"type": "object"}}})
    assert result.status_code == 403
    assert wait_client.record.task is None


@pytest.mark.asyncio
async def test_wait_returns_status_when_pinned_checkpoint_has_been_pruned(wait_client):
    # A missing historical snapshot echoes the requested config with no metadata.
    wait_client.snapshot.metadata = None
    wait_client.snapshot.values = {}
    response = await wait_client.client.runs.wait("thread-1", "lead_agent", input={"messages": []})
    assert response == {"status": "success", "error": None}
    wait_client.accessor.aget.assert_awaited_once()


_STEP_LIMIT_ERROR = "The run stopped at its step limit (recursion_limit=6) before finishing. Send a message to continue."


@pytest.mark.asyncio
async def test_polling_uses_safe_fallbacks_for_legacy_or_unrelated_errors(wait_client):
    record = wait_client.record
    record.error = "private provider details"
    url = f"/threads/{record.thread_id}/runs/{record.run_id}"
    assert "error" not in (await wait_client.http.get(url)).raise_for_status().json()
    record.status = RunStatus.error
    error = (await wait_client.http.get(url)).raise_for_status().json()["error"]
    assert error and record.error not in error
    record.stop_reason = "recursion_capped"
    record.kwargs = {"config": {"recursion_limit": 99999}}
    for detail in (None, "private provider details", _STEP_LIMIT_ERROR + " private provider details"):
        record.error = detail
        error = (await wait_client.http.get(url)).raise_for_status().json()["error"]
        assert "step limit" in error and "99999" not in error and "private" not in error


@pytest.mark.asyncio
async def test_step_limit_wait_error_keeps_the_stream_frame_name(wait_client):
    state = wait_client
    state.record.status = RunStatus.error
    state.record.error = _STEP_LIMIT_ERROR
    state.record.stop_reason = "recursion_capped"

    response = await state.client.runs.wait("thread-1", "lead_agent", input={"messages": []}, raise_error=False)
    assert response["__error__"] == {"error": "GraphRecursionError", "message": _STEP_LIMIT_ERROR}
    # IM channels read the name from the SDK's exception text.
    with pytest.raises(Exception, match=r"^GraphRecursionError: The run stopped at its step limit"):
        await state.client.runs.wait("thread-1", "lead_agent", input={"messages": []})


@pytest.mark.asyncio
async def test_store_backed_wait_reads_the_durable_stop_reason():
    record = RunRecord(run_id="run-1", thread_id="thread-1", assistant_id=None, status=RunStatus.running, on_disconnect=DisconnectMode.continue_, store_only=True)
    store = SimpleNamespace(get=AsyncMock(return_value={"status": "error", "error": _STEP_LIMIT_ERROR, "stop_reason": "recursion_capped"}))

    refreshed = await thread_runs._refresh_store_backed_run(SimpleNamespace(_store=store), record)

    assert thread_runs.serialize_wait_run_status(refreshed)["__error__"] == {"error": "GraphRecursionError", "message": _STEP_LIMIT_ERROR}


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_error", [None, "", "   "], ids=["none", "empty", "blank"])
async def test_wait_step_limit_without_stored_message_returns_step_limit_error(wait_client, stored_error):
    state = wait_client
    state.record.status = RunStatus.error
    state.record.stop_reason = "recursion_capped"
    state.record.error = stored_error

    response = await state.client.runs.wait("thread-1", "lead_agent", input={"messages": []}, raise_error=False)
    assert response["status"] == "error"
    assert isinstance(response["error"], str) and "step limit" in response["error"]
    assert response["__error__"] == {"error": "GraphRecursionError", "message": response["error"]}
    with pytest.raises(Exception, match="step limit"):
        await state.client.runs.wait("thread-1", "lead_agent", input={"messages": []})


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_error", [None, "", "   "], ids=["none", "empty", "blank"])
async def test_wait_generic_failure_without_stored_message_returns_nonempty_error(wait_client, stored_error):
    state = wait_client
    state.record.status = RunStatus.error
    state.record.stop_reason = None
    state.record.error = stored_error

    response = await state.client.runs.wait("thread-1", "lead_agent", input={"messages": []}, raise_error=False)
    assert response["status"] == "error"
    assert response["error"] == "Run failed."
    assert response["__error__"] == {"error": "RunError", "message": "Run failed."}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [("recursion_capped", services.STEP_LIMIT_FALLBACK_MESSAGE), (None, services.RUN_FAILED_FALLBACK_MESSAGE)],
    ids=["step-limit", "generic"],
)
async def test_wait_and_polling_share_fallback_messages(wait_client, stop_reason, expected):
    state = wait_client
    state.record.status = RunStatus.error
    state.record.stop_reason = stop_reason
    state.record.error = None

    payload = thread_runs.serialize_wait_run_status(state.record)

    assert payload["error"] == expected
    assert thread_runs._public_run_error(state.record) == expected


@pytest.mark.asyncio
async def test_store_backed_wait_without_stored_step_limit_message_returns_step_limit_error():
    record = RunRecord(run_id="run-1", thread_id="thread-1", assistant_id=None, status=RunStatus.running, on_disconnect=DisconnectMode.continue_, store_only=True)
    store = SimpleNamespace(get=AsyncMock(return_value={"status": "error", "error": None, "stop_reason": "recursion_capped"}))

    refreshed = await thread_runs._refresh_store_backed_run(SimpleNamespace(_store=store), record)
    payload = thread_runs.serialize_wait_run_status(refreshed)

    assert isinstance(payload["error"], str) and "step limit" in payload["error"]
    assert payload["__error__"] == {"error": "GraphRecursionError", "message": payload["error"]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored_error", "stop_reason"),
    [(None, "recursion_capped"), ("", None)],
    ids=["legacy-step-limit", "empty-generic-error"],
)
async def test_stateless_wait_early_return_serializes_error_consistently(monkeypatch, stored_error, stop_reason):
    from app.gateway.routers import runs

    record = SimpleNamespace(
        run_id="stateless-run-1",
        thread_id="thread-1",
        task=object(),
        store_only=False,
        status=RunStatus.error,
        error=stored_error,
        stop_reason=stop_reason,
    )
    app = make_authed_test_app()
    app.include_router(runs.router)
    app.state.stream_bridge = SimpleNamespace(supports_cross_process=True)
    app.state.run_manager = SimpleNamespace()
    monkeypatch.setattr(runs, "start_run_reporting_reuse", AsyncMock(return_value=SimpleNamespace(record=record, created=True, reused=False)))
    monkeypatch.setattr(runs, "wait_for_run_completion", AsyncMock(return_value=False))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/runs/wait", json={"assistant_id": "lead_agent", "input": {"messages": []}})
    response.raise_for_status()
    payload = response.json()

    assert payload["status"] == "error"
    assert isinstance(payload["error"], str) and payload["error"].strip()
    assert payload["__error__"]["message"] == payload["error"]


@pytest.mark.asyncio
async def test_stateless_wait_blocks_for_cross_worker_run_and_returns_refreshed_status(monkeypatch):
    from app.gateway.routers import runs
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put("peer-run", thread_id="thread-1", user_id="user-1", status="running")
    peer_manager = RunManager(store=store)
    record = await peer_manager.get("peer-run")
    assert record is not None and record.store_only and record.task is None

    bridge = MemoryStreamBridge()
    bridge.supports_cross_process = True
    app = make_authed_test_app()
    app.include_router(runs.router)
    app.state.stream_bridge = bridge
    app.state.run_manager = peer_manager

    wait_entered = asyncio.Event()
    real_wait = runs.wait_for_run_completion

    async def tracked_wait(*args, **kwargs):
        wait_entered.set()
        return await real_wait(*args, **kwargs)

    monkeypatch.setattr(runs, "start_run_reporting_reuse", AsyncMock(return_value=services.RunStart(record, created=False, reused=True)))
    monkeypatch.setattr(runs, "wait_for_run_completion", tracked_wait)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        request_task = asyncio.create_task(
            client.post(
                "/api/runs/wait",
                json={"assistant_id": "lead_agent", "input": {"messages": []}, "config": {"configurable": {"thread_id": "thread-1"}}},
            )
        )
        entered_task = asyncio.create_task(wait_entered.wait())
        try:
            await asyncio.wait_for(asyncio.wait({request_task, entered_task}, return_when=asyncio.FIRST_COMPLETED), timeout=5)
            assert not request_task.done(), "stateless /wait returned before the cross-worker run finished"
        finally:
            entered_task.cancel()
            await asyncio.gather(entered_task, return_exceptions=True)
            if not request_task.done():
                await store.update_status("peer-run", "error", error="Peer worker failed")
                await bridge.publish_end("peer-run")
            response = await asyncio.wait_for(request_task, timeout=5)

    response.raise_for_status()
    payload = response.json()
    assert payload["status"] == "error"
    assert payload["error"] == "Peer worker failed"
    assert payload["__error__"] == {"error": "RunError", "message": "Peer worker failed"}


@pytest.mark.asyncio
async def test_stateless_wait_unobservable_store_backed_run_returns_refreshed_status(monkeypatch):
    from app.gateway.routers import runs
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put("peer-run", thread_id="thread-1", user_id="user-1", status="running")
    peer_manager = RunManager(store=store)
    record = await peer_manager.get("peer-run")
    assert record is not None and record.store_only
    await store.update_status("peer-run", "error", error="Persisted peer failure")

    bridge = MemoryStreamBridge()
    app = make_authed_test_app()
    app.include_router(runs.router)
    app.state.stream_bridge = bridge
    app.state.run_manager = peer_manager
    monkeypatch.setattr(runs, "start_run_reporting_reuse", AsyncMock(return_value=services.RunStart(record, created=False, reused=True)))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/runs/wait",
            json={"assistant_id": "lead_agent", "input": {"messages": []}, "config": {"configurable": {"thread_id": "thread-1"}}},
        )

    response.raise_for_status()
    payload = response.json()
    assert payload["status"] == "error"
    assert payload["error"] == "Persisted peer failure"
    assert payload["__error__"]["message"] == "Persisted peer failure"


@pytest.mark.asyncio
async def test_stateless_wait_reused_completed_run_returns_status_not_checkpoint_values(monkeypatch):
    from app.gateway.routers import runs

    record = RunRecord(
        run_id="reused-run",
        thread_id="thread-1",
        assistant_id="lead_agent",
        status=RunStatus.success,
        on_disconnect=DisconnectMode.continue_,
        final_checkpoint_id="run-checkpoint",
    )
    snapshot = SimpleNamespace(
        config={"configurable": {"checkpoint_id": "run-checkpoint"}},
        values={"messages": [{"type": "ai", "content": "Later run's answer"}]},
    )
    accessor = SimpleNamespace(aget=AsyncMock(return_value=snapshot))
    app = make_authed_test_app()
    app.include_router(runs.router)
    app.state.stream_bridge = MemoryStreamBridge()
    app.state.run_manager = SimpleNamespace()
    monkeypatch.setattr(runs, "start_run_reporting_reuse", AsyncMock(return_value=services.RunStart(record, created=False, reused=True)))
    monkeypatch.setattr(services, "abuild_checkpoint_state_accessor", AsyncMock(return_value=(accessor, {})))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/runs/wait",
            json={"assistant_id": "lead_agent", "input": {"messages": []}, "config": {"configurable": {"thread_id": "thread-1"}}},
        )

    response.raise_for_status()
    assert response.json() == {"status": "success", "error": None}
    accessor.aget.assert_not_awaited()
