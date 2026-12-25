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
    monkeypatch.setattr(runs, "start_run_reporting_reuse", AsyncMock(return_value=SimpleNamespace(record=record, created=True)))
    monkeypatch.setattr(runs, "wait_for_run_completion", AsyncMock(return_value=False))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/runs/wait", json={"assistant_id": "lead_agent", "input": {"messages": []}})
    response.raise_for_status()
    payload = response.json()

    assert payload["status"] == "error"
    assert isinstance(payload["error"], str) and payload["error"].strip()
    assert payload["__error__"]["message"] == payload["error"]
