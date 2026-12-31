"""Gateway A2A (Agent2Agent) protocol surface tests.

These exercise the JSON-RPC contract, Agent Card, permission/ownership
boundaries, task serialization from run records, cancellation mapping, and
streaming translation using real FastAPI routing with stubbed Gateway state.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware

from app.gateway.a2a import protocol, service
from app.gateway.authz import AuthContext, Permissions
from app.gateway.routers import a2a
from app.gateway.services import RunStart
from deerflow.runtime.runs.manager import CancelOutcome, RunRecord, RunStatus
from deerflow.runtime.runs.schemas import DisconnectMode
from deerflow.runtime.stream_bridge.base import END_SENTINEL, HEARTBEAT_SENTINEL, StreamEvent, StreamProducerLeaseState
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge

USER_ID = "user-1"
THREAD_ID = "thread-1"
RUN_ID = "run-1"
ALL_PERMISSIONS = [
    Permissions.THREADS_READ,
    Permissions.THREADS_WRITE,
    Permissions.THREADS_DELETE,
    Permissions.RUNS_CREATE,
    Permissions.RUNS_READ,
    Permissions.RUNS_CANCEL,
]


class _FakeThreadStore:
    def __init__(self, owners: dict[str, str | None] | None = None) -> None:
        self.owners = dict(owners or {})

    async def check_access(self, thread_id: str, user_id: str, *, require_existing: bool = False) -> bool:
        if thread_id not in self.owners:
            return not require_existing
        owner = self.owners[thread_id]
        return owner is None or owner == user_id

    async def get(self, thread_id: str):
        if thread_id not in self.owners:
            return None
        return {"thread_id": thread_id, "user_id": self.owners[thread_id]}


class _FakeRunManager:
    def __init__(self, records: dict[str, RunRecord] | None = None) -> None:
        self.records = dict(records or {})
        self.cancel_outcome = CancelOutcome.cancelled
        self.cancel_calls: list[tuple[str, str]] = []
        self.get_calls: list[tuple[str, str | None]] = []

    async def get(self, run_id: str, *, user_id: str | None = None):
        self.get_calls.append((run_id, user_id))
        return self.records.get(run_id)

    async def cancel_with_reason(self, run_id: str, *, action: str = "interrupt"):
        self.cancel_calls.append((run_id, action))
        if self.cancel_outcome == CancelOutcome.cancelled:
            record = self.records.get(run_id)
            if record is not None:
                record.status = RunStatus.interrupted
        return self.cancel_outcome


def _record(**overrides) -> RunRecord:
    values = {
        "run_id": RUN_ID,
        "thread_id": THREAD_ID,
        "assistant_id": "lead_agent",
        "status": RunStatus.success,
        "on_disconnect": DisconnectMode.continue_,
        "created_at": "2026-12-20T10:00:00+00:00",
        "updated_at": "2026-12-20T10:00:05+00:00",
        "last_ai_message": "Final answer.",
        "first_human_message": "Hello agent",
        "metadata": {"a2a_message_id": "msg-1"},
    }
    values.update(overrides)
    return RunRecord(**values)


class _StubAuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, *, user_id: str = USER_ID, permissions: list[str] | None = None) -> None:
        super().__init__(app)
        self._user = SimpleNamespace(id=user_id, system_role="user")
        self._permissions = list(ALL_PERMISSIONS if permissions is None else permissions)

    async def dispatch(self, request, call_next):
        request.state.user = self._user
        request.state.auth = AuthContext(user=self._user, permissions=list(self._permissions))
        return await call_next(request)


def _make_app(
    *,
    records: dict[str, RunRecord] | None = None,
    owners: dict[str, str | None] | None = None,
    permissions: list[str] | None = None,
    user_id: str = USER_ID,
) -> tuple[FastAPI, _FakeRunManager, MemoryStreamBridge]:
    app = FastAPI()
    app.add_middleware(_StubAuthMiddleware, user_id=user_id, permissions=permissions)
    app.include_router(a2a.router)
    run_manager = _FakeRunManager(records)
    bridge = MemoryStreamBridge(heartbeat_interval=0.05)
    app.state.run_manager = run_manager
    app.state.stream_bridge = bridge
    app.state.thread_store = _FakeThreadStore(owners if owners is not None else {THREAD_ID: USER_ID})
    return app, run_manager, bridge


def _rpc(method: str, params: dict | None = None, *, request_id: int = 1) -> dict:
    payload: dict = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        payload["params"] = params
    return payload


def _send_params(
    text: str = "Hello agent",
    *,
    context_id: str | None = THREAD_ID,
    message_id: str = "msg-1",
    part_kind: str = "kind",
    extra_config: dict | None = None,
    metadata: dict | None = None,
    message_extra: dict | None = None,
) -> dict:
    message: dict = {
        "role": "user",
        "messageId": message_id,
        "parts": [{part_kind: "text", "text": text}],
    }
    if context_id is not None:
        message["contextId"] = context_id
    if metadata is not None:
        message["metadata"] = metadata
    if message_extra:
        message.update(message_extra)
    params: dict = {"message": message}
    if extra_config is not None:
        params["configuration"] = extra_config
    return params


def _task_artifact_text(task: dict) -> str:
    return "".join(part["text"] for artifact in task.get("artifacts", []) for part in artifact["parts"])


def _parse_sse(body: str) -> list[dict]:
    events = []
    for frame in body.split("\n\n"):
        data_lines = [line[len("data: ") :] for line in frame.splitlines() if line.startswith("data: ")]
        if data_lines:
            events.append(json.loads("\n".join(data_lines)))
    return events


# ---------------------------------------------------------------------------
# Agent Card and mounting
# ---------------------------------------------------------------------------


def test_gateway_mounts_a2a_routes() -> None:
    from app.gateway.app import create_app

    routes = {(route.path, tuple(sorted(getattr(route, "methods", set()) - {"HEAD", "OPTIONS"}))) for route in create_app().routes}
    assert ("/.well-known/agent-card.json", ("GET",)) in routes
    assert ("/api/a2a/.well-known/agent-card.json", ("GET",)) in routes
    assert ("/api/a2a", ("POST",)) in routes


@pytest.mark.parametrize("path", protocol.A2A_AGENT_CARD_PATHS)
def test_agent_card_is_served_at_well_known_paths(path: str) -> None:
    app, _run_manager, _bridge = _make_app()
    with TestClient(app) as client:
        response = client.get(path)
    assert response.status_code == 200, response.text
    card = response.json()
    assert card["name"] == "DeerFlow"
    assert card["protocolVersion"] == protocol.A2A_PROTOCOL_VERSION
    assert card["url"] == "http://testserver/api/a2a"
    assert card["preferredTransport"] == "JSONRPC"
    assert card["capabilities"]["streaming"] is True
    assert card["capabilities"]["pushNotifications"] is False
    assert card["defaultInputModes"] == ["text/plain"]
    assert [skill["id"] for skill in card["skills"]] == ["lead_agent"]
    assert card["securitySchemes"]["bearerAuth"]["scheme"] == "bearer"
    assert card["security"] == [{"bearerAuth": []}]


def test_agent_card_is_public_but_jsonrpc_requires_auth() -> None:
    from app.gateway.auth_middleware import _is_public

    for path in protocol.A2A_AGENT_CARD_PATHS:
        assert _is_public(path, "GET") is True
        assert _is_public(path, "HEAD") is True
        assert _is_public(path, "POST") is False
    assert _is_public("/api/a2a", "POST") is False


# ---------------------------------------------------------------------------
# message/send
# ---------------------------------------------------------------------------


def test_message_send_creates_run_and_returns_completed_task(monkeypatch) -> None:
    record = _record(status=RunStatus.success, last_ai_message="Final answer.", final_checkpoint_id=None)
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})
    captured: dict = {}

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        captured.update(body=body, thread_id=thread_id, idempotency_key=idempotency_key)
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/send", _send_params("Hello agent")))

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["jsonrpc"] == "2.0"
    assert payload["id"] == 1
    task = payload["result"]
    assert task["kind"] == "task"
    assert task["id"] == RUN_ID
    assert task["contextId"] == THREAD_ID
    assert task["status"]["state"] == "completed"
    assert _task_artifact_text(task) == "Final answer."
    assert task["history"][0]["role"] == "user"
    assert task["history"][0]["parts"] == [{"kind": "text", "text": "Hello agent"}]
    assert task["metadata"]["deerflow"]["threadId"] == THREAD_ID

    body = captured["body"]
    assert captured["thread_id"] == THREAD_ID
    assert body.input == {"messages": [{"role": "user", "content": "Hello agent"}]}
    assert body.metadata == {"a2a_message_id": "msg-1"}
    assert body.on_disconnect == "continue"
    assert captured["idempotency_key"].startswith("a2a-run:")


def test_message_send_accepts_legacy_part_type_and_generates_context_id(monkeypatch) -> None:
    record = _record(thread_id="generated-thread", last_ai_message="ok")
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})
    captured: dict = {}

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        captured["thread_id"] = thread_id
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/send", _send_params(context_id=None, part_kind="type")))

    assert response.status_code == 200, response.text
    assert len(captured["thread_id"]) > 0
    assert response.json()["result"]["contextId"] == "generated-thread"


def test_message_send_without_context_id_retries_land_on_same_generated_thread(monkeypatch) -> None:
    record = _record()
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})
    captured: list[tuple[str, str]] = []

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        captured.append((thread_id, idempotency_key))
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    params = _send_params(context_id=None, message_id="first-msg")
    with TestClient(app) as client:
        first = client.post("/api/a2a", json=_rpc("message/send", params))
        retry = client.post("/api/a2a", json=_rpc("message/send", params))
        other = client.post("/api/a2a", json=_rpc("message/send", _send_params(context_id=None, message_id="other-msg")))

    assert first.status_code == retry.status_code == other.status_code == 200
    assert captured[0][0] == captured[1][0]
    assert captured[0][1] == captured[1][1]
    assert captured[0][0] != captured[2][0]
    assert captured[0][0] != THREAD_ID


def test_generated_context_id_is_scoped_to_owner_and_message() -> None:
    owner = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(id="user-1", system_role="user")))
    other = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(id="user-2", system_role="user")))
    first = protocol.ParsedMessage(text="hi", message_id="msg-1", context_id=None, task_id=None, metadata={})
    again = protocol.ParsedMessage(text="hi", message_id="msg-1", context_id=None, task_id=None, metadata={})
    second = protocol.ParsedMessage(text="hi", message_id="msg-2", context_id=None, task_id=None, metadata={})

    generated = service._resolve_thread_id(owner, first)
    assert generated == service._resolve_thread_id(owner, again)
    assert generated != service._resolve_thread_id(owner, second)
    assert generated != service._resolve_thread_id(other, first)
    explicit = protocol.ParsedMessage(text="hi", message_id="msg-1", context_id=THREAD_ID, task_id=None, metadata={})
    assert service._resolve_thread_id(owner, explicit) == THREAD_ID


def test_message_send_waits_for_active_run_and_returns_updated_task(monkeypatch) -> None:
    record = _record(status=RunStatus.running, last_ai_message=None, final_checkpoint_id=None, task=object())
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        return RunStart(record, created=True, reused=False)

    async def fake_wait(bridge, current_record, request, run_mgr, *, apply_on_disconnect):
        assert apply_on_disconnect is False
        current_record.status = RunStatus.success
        current_record.last_ai_message = "Waited answer."
        return True

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)
    monkeypatch.setattr(service, "wait_for_run_completion", fake_wait)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/send", _send_params()))

    assert response.status_code == 200, response.text
    task = response.json()["result"]
    assert task["status"]["state"] == "completed"
    assert _task_artifact_text(task) == "Waited answer."


def test_message_send_with_blocking_false_returns_task_before_waiting(monkeypatch) -> None:
    record = _record(status=RunStatus.running, last_ai_message=None, final_checkpoint_id=None, task=object())
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        return RunStart(record, created=True, reused=False)

    async def fake_wait(*args, **kwargs):
        raise AssertionError("blocking: false must not wait for completion")

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)
    monkeypatch.setattr(service, "_wait_for_task", fake_wait)

    params = _send_params()
    params["configuration"] = {"blocking": False}
    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/send", params))
        invalid_params = _send_params()
        invalid_params["configuration"] = {"blocking": "no"}
        invalid = client.post("/api/a2a", json=_rpc("message/send", invalid_params))

    assert response.status_code == 200, response.text
    task = response.json()["result"]
    assert task["id"] == RUN_ID
    assert task["status"]["state"] == "working"
    assert "artifacts" not in task
    assert invalid.json()["error"]["code"] == protocol.JSONRPC_INVALID_PARAMS


# ---------------------------------------------------------------------------
# tasks/get
# ---------------------------------------------------------------------------


def test_tasks_get_returns_task_and_scopes_owner(monkeypatch) -> None:
    record = _record(last_ai_message="Stored answer.", final_checkpoint_id=None)
    app, run_manager, _bridge = _make_app(records={RUN_ID: record})

    async def fake_wait_result(request, current):
        return {
            "messages": [
                {"type": "human", "content": "Hello agent"},
                {"type": "ai", "content": "Stored answer."},
            ]
        }

    monkeypatch.setattr(service, "read_wait_run_result", fake_wait_result)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID}))

    assert response.status_code == 200, response.text
    task = response.json()["result"]
    assert task["status"]["state"] == "completed"
    assert _task_artifact_text(task) == "Stored answer."
    assert run_manager.get_calls == [(RUN_ID, USER_ID)]


def test_tasks_get_hides_foreign_task_with_task_not_found() -> None:
    record = _record()
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record}, owners={THREAD_ID: "other-user"})

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID}))

    assert response.status_code == 200
    error = response.json()["error"]
    assert error["code"] == protocol.A2A_TASK_NOT_FOUND
    assert error["message"] == f"Task {RUN_ID} not found"


def test_tasks_get_missing_task_returns_task_not_found() -> None:
    app, _run_manager, _bridge = _make_app()
    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/get", {"id": "missing"}))
    assert response.json()["error"]["code"] == protocol.A2A_TASK_NOT_FOUND


def test_tasks_get_respects_history_length() -> None:
    record = _record(final_checkpoint_id=None)
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})
    with TestClient(app) as client:
        omitted = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID, "historyLength": 0}))
        included = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID}))

    assert "history" not in omitted.json()["result"]
    assert included.json()["result"]["history"][0]["messageId"] == "msg-1"


@pytest.mark.parametrize(
    "messages",
    [
        [{"type": "human", "content": "Original prompt"}],
        [{"role": "user", "content": "Original prompt"}],
    ],
)
def test_tasks_get_restores_the_original_prompt_from_stored_run_input(messages) -> None:
    long_prompt = "Summarize the logs: " + "p" * 2500 + " Keep the closing caveat."
    messages = [{**message, "content": long_prompt} for message in messages]
    record = _record(
        kwargs={"input": {"messages": messages}},
        first_human_message=long_prompt[:2000],
    )
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID}))

    assert response.status_code == 200, response.text
    history = response.json()["result"]["history"]
    assert history[0]["parts"] == [{"kind": "text", "text": long_prompt}]


def test_tasks_get_falls_back_to_first_human_message_for_older_records() -> None:
    record = _record(kwargs={}, first_human_message="Legacy summary prompt")
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID}))

    assert response.status_code == 200, response.text
    assert response.json()["result"]["history"][0]["parts"] == [{"kind": "text", "text": "Legacy summary prompt"}]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("<think>private reasoning</think>\nVisible answer.", "Visible answer."),
        ("Use <think>literal</think> in prose.", "Use <think>literal</think> in prose."),
        ("    <think>indented code</think>", "<think>indented code</think>"),
    ],
)
def test_tasks_get_applies_visible_answer_rules_to_checkpoint_text(monkeypatch, content, expected) -> None:
    record = _record(final_checkpoint_id="ckpt-1")
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})

    async def fake_wait_result(request, current):
        return {
            "messages": [
                {"type": "human", "content": "Hello agent"},
                {"type": "ai", "content": content},
            ]
        }

    monkeypatch.setattr(service, "read_wait_run_result", fake_wait_result)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID}))

    assert response.status_code == 200, response.text
    assert _task_artifact_text(response.json()["result"]) == expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ([{"type": "reasoning", "text": "Planning."}, {"type": "text", "text": "Done."}], "Done."),
        ([{"type": "reasoning", "text": "Planning."}, {"type": "output_text", "text": "Done."}], "Done."),
        (["Plain ", {"type": "thinking", "text": "Planning."}, "answer."], "Plain answer."),
        ([{"text": "Untyped legacy block"}], "Untyped legacy block"),
    ],
)
def test_tasks_get_ignores_structured_reasoning_blocks_in_checkpoint_text(monkeypatch, content, expected) -> None:
    record = _record(final_checkpoint_id="ckpt-1")
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})

    async def fake_wait_result(request, current):
        return {
            "messages": [
                {"type": "human", "content": "Hello agent"},
                {"type": "ai", "content": content},
            ]
        }

    monkeypatch.setattr(service, "read_wait_run_result", fake_wait_result)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID}))

    assert response.status_code == 200, response.text
    assert _task_artifact_text(response.json()["result"]) == expected
    assert "Planning." not in response.text


def test_message_send_ignores_structured_reasoning_blocks(monkeypatch) -> None:
    record = _record(status=RunStatus.success, final_checkpoint_id="ckpt-1", last_ai_message="Planning.Done.")
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        return RunStart(record, created=True, reused=False)

    async def fake_wait_result(request, current):
        return {
            "messages": [
                {"type": "human", "content": "Hello agent"},
                {"type": "ai", "content": [{"type": "reasoning", "text": "Planning."}, {"type": "text", "text": "Done."}]},
            ]
        }

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)
    monkeypatch.setattr(service, "read_wait_run_result", fake_wait_result)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/send", _send_params()))

    assert response.status_code == 200, response.text
    assert _task_artifact_text(response.json()["result"]) == "Done."
    assert "Planning." not in response.text


class _StubRunEventStore:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = sorted(rows, key=lambda row: row["seq"])
        self.calls: list[dict] = []

    async def list_messages_by_run(self, thread_id, run_id, *, limit=50, before_seq=None, after_seq=None, user_id=None):
        self.calls.append({"thread_id": thread_id, "run_id": run_id, "limit": limit, "before_seq": before_seq, "user_id": user_id})
        rows = [row for row in self.rows if row["run_id"] == run_id and (before_seq is None or row["seq"] < before_seq)]
        return rows[-limit:]


def test_tasks_get_recovers_full_durable_answer_after_run_record_eviction() -> None:
    full_answer = "<think>private</think>\n" + "A" * 2500
    rows = [{"run_id": RUN_ID, "seq": 1, "event_type": "llm.human.input", "content": {"type": "human", "content": "Hello agent"}, "metadata": {"caller": "lead_agent"}}]
    rows.append({"run_id": RUN_ID, "seq": 2, "event_type": "llm.ai.response", "content": {"type": "ai", "content": full_answer}, "metadata": {"caller": "lead_agent"}})
    # Enough trailing tool rows that the final durable message (title generation) spills
    # onto an earlier page and reaches the answer by paging backwards.
    rows.append({"run_id": RUN_ID, "seq": 3, "event_type": "llm.ai.response", "content": {"type": "ai", "content": "middleware noise"}, "metadata": {"caller": "middleware:title"}})
    for seq in range(4, 210):
        rows.append({"run_id": RUN_ID, "seq": seq, "event_type": "llm.tool.result", "content": {"type": "tool", "content": "tool output"}, "metadata": {}})

    record = _record(status=RunStatus.success, last_ai_message=full_answer.strip()[:2000], final_checkpoint_id=None)
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})
    event_store = _StubRunEventStore(rows)
    app.state.run_event_store = event_store

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID}))

    assert response.status_code == 200, response.text
    assert _task_artifact_text(response.json()["result"]) == "A" * 2500
    assert len(event_store.calls) == 2
    assert all(call["user_id"] == USER_ID and call["thread_id"] == THREAD_ID for call in event_store.calls)


def test_tasks_get_ignores_structured_reasoning_blocks_in_durable_answer() -> None:
    blocks = [{"type": "reasoning", "text": "Planning."}, {"type": "text", "text": "Done."}]
    rows = [
        {"run_id": RUN_ID, "seq": 1, "event_type": "llm.human.input", "content": {"type": "human", "content": "Hello agent"}, "metadata": {"caller": "lead_agent"}},
        {"run_id": RUN_ID, "seq": 2, "event_type": "llm.ai.response", "content": {"type": "ai", "content": blocks}, "metadata": {"caller": "lead_agent"}},
    ]
    record = _record(status=RunStatus.success, last_ai_message="Planning.Done.", final_checkpoint_id=None)
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})
    app.state.run_event_store = _StubRunEventStore(rows)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID}))

    assert response.status_code == 200, response.text
    assert _task_artifact_text(response.json()["result"]) == "Done."
    assert "Planning." not in response.text


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


def test_tasks_cancel_interrupts_active_run_and_returns_canceled_task() -> None:
    record = _record(status=RunStatus.running)
    app, run_manager, _bridge = _make_app(records={RUN_ID: record})

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/cancel", {"id": RUN_ID}))

    assert response.status_code == 200, response.text
    task = response.json()["result"]
    assert task["status"]["state"] == "canceled"
    assert task["status"]["message"]["parts"] == [{"kind": "text", "text": "Run canceled."}]
    assert run_manager.cancel_calls == [(RUN_ID, "interrupt")]


def test_tasks_cancel_completed_task_is_rejected() -> None:
    record = _record(status=RunStatus.success)
    app, run_manager, _bridge = _make_app(records={RUN_ID: record})

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/cancel", {"id": RUN_ID}))

    assert response.json()["error"]["code"] == protocol.A2A_TASK_NOT_CANCELABLE
    assert run_manager.cancel_calls == []


def test_tasks_cancel_is_idempotent_for_canceled_task() -> None:
    record = _record(status=RunStatus.interrupted)
    app, run_manager, _bridge = _make_app(records={RUN_ID: record})

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/cancel", {"id": RUN_ID}))

    assert response.json()["result"]["status"]["state"] == "canceled"
    assert run_manager.cancel_calls == []


# ---------------------------------------------------------------------------
# Permissions and protocol errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("message/send", _send_params()),
        ("tasks/get", {"id": RUN_ID}),
        ("tasks/cancel", {"id": RUN_ID}),
    ],
)
def test_methods_require_their_route_permission(monkeypatch, method, params) -> None:
    record = _record(status=RunStatus.running)
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record}, permissions=["threads:read"])
    started = AsyncMock()
    monkeypatch.setattr(service, "start_run_reporting_reuse", started)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc(method, params))

    assert response.status_code == 403, response.text
    error = response.json()["error"]
    assert error["code"] == protocol.A2A_SERVER_ERROR
    assert error["message"].startswith("Permission denied: runs:")
    started.assert_not_awaited()


@pytest.mark.parametrize(
    ("permissions", "method", "params", "expected", "status"),
    [
        (["runs:create"], "message/send", _send_params(), 200, 200),
        (["runs:read"], "tasks/get", {"id": RUN_ID}, 200, 200),
        (["runs:cancel"], "tasks/cancel", {"id": RUN_ID}, 200, 200),
    ],
)
def test_pat_like_scope_narrowing_grants_only_its_own_method(monkeypatch, permissions, method, params, expected, status) -> None:
    record = _record(status=RunStatus.running, final_checkpoint_id=None)
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record}, permissions=permissions)

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        record.status = RunStatus.success
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc(method, params))

    assert response.status_code == status, response.text
    assert "result" in response.json()


def test_pat_route_policy_allows_post_api_a2a_only() -> None:
    from app.gateway.auth.pat import is_pat_allowed_route

    assert is_pat_allowed_route("POST", "/api/a2a") is True
    assert is_pat_allowed_route("POST", "/api/a2a/") is True
    assert is_pat_allowed_route("GET", "/api/a2a") is False
    assert is_pat_allowed_route("DELETE", "/api/a2a") is False


def test_missing_auth_context_returns_jsonrpc_401() -> None:
    app = FastAPI()
    app.include_router(a2a.router)
    app.state.thread_store = _FakeThreadStore()
    app.state.run_manager = _FakeRunManager()
    app.state.stream_bridge = MemoryStreamBridge()

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID}))

    assert response.status_code == 401
    payload = response.json()
    assert payload["jsonrpc"] == "2.0"
    assert payload["error"]["code"] == protocol.JSONRPC_INTERNAL_ERROR


def test_malformed_json_returns_parse_error() -> None:
    app, _run_manager, _bridge = _make_app()
    with TestClient(app) as client:
        response = client.post("/api/a2a", content="{", headers={"content-type": "application/json"})
    assert response.status_code == 200
    assert response.json()["error"]["code"] == protocol.JSONRPC_PARSE_ERROR


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"jsonrpc": "1.0", "id": 1, "method": "tasks/get"},
        {"jsonrpc": "2.0", "id": 1},
        {"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": []},
    ],
)
def test_invalid_request_envelopes(payload) -> None:
    app, _run_manager, _bridge = _make_app()
    with TestClient(app) as client:
        response = client.post("/api/a2a", json=payload)
    assert response.status_code == 200
    assert response.json()["error"]["code"] in {protocol.JSONRPC_INVALID_REQUEST, protocol.JSONRPC_INVALID_PARAMS}


def test_unknown_method_returns_method_not_found() -> None:
    app, _run_manager, _bridge = _make_app()
    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/delete", {}))
    assert response.json()["error"]["code"] == protocol.JSONRPC_METHOD_NOT_FOUND


def test_pascal_case_and_legacy_method_names_both_dispatch(monkeypatch) -> None:
    record = _record(status=RunStatus.success, final_checkpoint_id=None)
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("SendMessage", _send_params()))

    assert response.status_code == 200
    assert response.json()["result"]["id"] == RUN_ID


@pytest.mark.parametrize(
    ("params", "code"),
    [
        (_send_params(text=""), protocol.JSONRPC_INVALID_PARAMS),
        ({"message": {"role": "agent", "messageId": "m1", "parts": [{"kind": "text", "text": "hi"}]}}, protocol.JSONRPC_INVALID_PARAMS),
        ({"message": {"role": "user", "parts": [{"kind": "text", "text": "hi"}]}}, protocol.JSONRPC_INVALID_PARAMS),
        ({"message": {"role": "user", "messageId": "m1", "parts": [{"kind": "file", "file": {"uri": "https://example.com/x"}}]}}, protocol.A2A_CONTENT_TYPE_NOT_SUPPORTED),
        ({"message": {"role": "user", "messageId": "m1", "parts": [{"kind": "data", "data": {}}]}}, protocol.A2A_CONTENT_TYPE_NOT_SUPPORTED),
        (_send_params(extra_config={"pushNotificationConfig": {"url": "https://example.com/hook"}}), protocol.A2A_PUSH_NOTIFICATION_NOT_SUPPORTED),
        (_send_params(extra_config={"acceptedOutputModes": ["application/json"]}), protocol.A2A_CONTENT_TYPE_NOT_SUPPORTED),
        (_send_params(extra_config={"historyLength": -1}), protocol.JSONRPC_INVALID_PARAMS),
        (_send_params(context_id="../escape"), protocol.JSONRPC_INVALID_PARAMS),
        (_send_params(message_extra={"taskId": "existing"}), protocol.A2A_UNSUPPORTED_OPERATION),
    ],
)
def test_send_message_validation_errors(params, code) -> None:
    app, _run_manager, _bridge = _make_app()
    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/send", params))
    assert response.status_code == 200, response.text
    assert response.json()["error"]["code"] == code


def test_send_message_accepts_assistant_id_metadata(monkeypatch) -> None:
    record = _record(final_checkpoint_id=None)
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})
    captured: dict = {}

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        captured["body"] = body
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/send", _send_params(metadata={"assistant_id": "research"})))

    assert response.status_code == 200, response.text
    assert captured["body"].assistant_id == "research"


def test_idempotency_key_is_scoped_to_owner_thread_and_message() -> None:
    request = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(id="user-1", system_role="user")))
    base = service._idempotency_key(request, "thread-a", "msg-1")
    assert base == service._idempotency_key(request, "thread-a", "msg-1")
    assert base != service._idempotency_key(request, "thread-b", "msg-1")
    assert base != service._idempotency_key(request, "thread-a", "msg-2")

    other = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(id="user-2", system_role="user")))
    assert base != service._idempotency_key(other, "thread-a", "msg-1")


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------


def test_message_stream_emits_task_artifact_chunks_and_final_status(monkeypatch) -> None:
    record = _record(status=RunStatus.pending, last_ai_message=None, final_checkpoint_id=None)
    app, _run_manager, bridge = _make_app(records={RUN_ID: record})
    captured: dict = {}

    async def producer() -> None:
        await asyncio.sleep(0.05)
        await bridge.publish(RUN_ID, "metadata", {"run_id": RUN_ID, "thread_id": THREAD_ID})
        await bridge.publish(
            RUN_ID,
            "messages",
            [{"type": "AIMessageChunk", "id": "m1", "content": "Hel"}, {"id": "m1"}],
        )
        await bridge.publish(
            RUN_ID,
            "messages",
            [{"type": "AIMessageChunk", "id": "m1", "content": "lo"}, {"id": "m1"}],
        )
        await bridge.publish(
            RUN_ID,
            "messages",
            [{"type": "human", "id": "hidden", "content": "hidden context"}, {"id": "hidden"}],
        )
        record.status = RunStatus.success
        record.last_ai_message = "Hello"
        await bridge.publish_end(RUN_ID)

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        captured["body"] = body
        asyncio.get_running_loop().create_task(producer())
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        with client.stream("POST", "/api/a2a", json=_rpc("message/stream", _send_params())) as response:
            assert response.status_code == 200, response.read().decode()
            assert response.headers["content-type"].startswith("text/event-stream")
            body = "".join(response.iter_text())

    assert captured["body"].stream_mode == ["messages-tuple"]
    events = _parse_sse(body)
    assert all(event["jsonrpc"] == "2.0" and event["id"] == 1 for event in events)
    results = [event["result"] for event in events]

    assert results[0]["kind"] == "task"
    assert results[0]["status"]["state"] == "submitted"
    assert results[1]["kind"] == "status-update"
    assert results[1]["status"]["state"] == "working"
    assert results[1]["final"] is False

    artifacts = [result for result in results if result["kind"] == "artifact-update"]
    assert ["".join(part["text"] for part in result["artifact"]["parts"]) for result in artifacts] == ["Hel", "lo"]
    assert [result["append"] for result in artifacts] == [False, True]
    assert all(result["lastChunk"] is False for result in artifacts)

    final = results[-1]
    assert final["kind"] == "status-update"
    assert final["status"]["state"] == "completed"
    assert final["final"] is True
    assert "hidden context" not in body


def test_message_stream_falls_back_to_full_artifact_when_no_chunks_arrive(monkeypatch) -> None:
    record = _record(status=RunStatus.pending, last_ai_message=None, final_checkpoint_id=None)
    app, _run_manager, bridge = _make_app(records={RUN_ID: record})

    async def producer() -> None:
        await asyncio.sleep(0.05)
        record.status = RunStatus.success
        record.last_ai_message = "Complete answer."
        await bridge.publish_end(RUN_ID)

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        asyncio.get_running_loop().create_task(producer())
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/stream", _send_params()))

    assert response.status_code == 200, response.text
    results = [event["result"] for event in _parse_sse(response.text)]
    artifacts = [result for result in results if result["kind"] == "artifact-update"]
    assert len(artifacts) == 1
    assert artifacts[0]["artifact"]["parts"][0]["text"] == "Complete answer."
    assert artifacts[0]["lastChunk"] is True
    assert results[-1]["status"]["state"] == "completed"
    assert results[-1]["final"] is True


def test_message_stream_continues_when_run_finishes_after_initial_task_snapshot(monkeypatch) -> None:
    record = _record(status=RunStatus.pending, last_ai_message=None, final_checkpoint_id=None)
    app, _run_manager, bridge = _make_app(records={RUN_ID: record})

    async def producer() -> None:
        await asyncio.sleep(0.05)
        await bridge.publish_end(RUN_ID)

    original_task_response = service._task_response
    first_snapshot = True

    async def fake_task_response(request, current, **kwargs):
        nonlocal first_snapshot
        task = await original_task_response(request, current, **kwargs)
        if first_snapshot:
            first_snapshot = False
            record.status = RunStatus.success
            record.last_ai_message = "Finished while connecting."
            asyncio.get_running_loop().create_task(producer())
        return task

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "_task_response", fake_task_response)
    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/stream", _send_params()))

    assert response.status_code == 200, response.text
    results = [event["result"] for event in _parse_sse(response.text)]
    assert results[0]["kind"] == "task"
    assert results[0]["status"]["state"] == "submitted"
    artifacts = [result for result in results if result["kind"] == "artifact-update"]
    assert len(artifacts) == 1
    assert artifacts[0]["artifact"]["parts"][0]["text"] == "Finished while connecting."
    assert artifacts[0]["lastChunk"] is True
    assert results[-1]["kind"] == "status-update"
    assert results[-1]["status"]["state"] == "completed"
    assert results[-1]["final"] is True


def test_message_stream_replaces_artifact_with_durable_answer_after_intermediate_messages(monkeypatch) -> None:
    record = _record(status=RunStatus.pending, last_ai_message=None, final_checkpoint_id=None)
    app, _run_manager, bridge = _make_app(records={RUN_ID: record})

    async def producer() -> None:
        await asyncio.sleep(0.05)
        await bridge.publish(
            RUN_ID,
            "messages",
            [{"type": "AIMessageChunk", "id": "m1", "content": "Looking up. "}, {"id": "m1"}],
        )
        await bridge.publish(
            RUN_ID,
            "messages",
            [{"type": "AIMessageChunk", "id": "m2", "content": "Done."}, {"id": "m2"}],
        )
        record.status = RunStatus.success
        record.last_ai_message = "Done."
        await bridge.publish_end(RUN_ID)

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        asyncio.get_running_loop().create_task(producer())
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/stream", _send_params()))

    results = [event["result"] for event in _parse_sse(response.text)]
    artifacts = [result for result in results if result["kind"] == "artifact-update"]
    assert [artifact["artifact"]["parts"][0]["text"] for artifact in artifacts] == ["Looking up.", "Done.", "Done."]
    assert [artifact["append"] for artifact in artifacts] == [False, True, False]
    assert [artifact["lastChunk"] for artifact in artifacts] == [False, False, True]
    assert results[-1]["status"]["state"] == "completed"


def test_message_stream_replaces_partial_artifact_with_durable_answer(monkeypatch) -> None:
    record = _record(status=RunStatus.pending, last_ai_message=None, final_checkpoint_id=None)
    app, _run_manager, bridge = _make_app(records={RUN_ID: record})

    async def producer() -> None:
        await asyncio.sleep(0.05)
        await bridge.publish(
            RUN_ID,
            "messages",
            [{"type": "AIMessageChunk", "id": "m1", "content": "Hel"}, {"id": "m1"}],
        )
        record.status = RunStatus.success
        record.last_ai_message = "Hello"
        await bridge.publish_end(RUN_ID)

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        asyncio.get_running_loop().create_task(producer())
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/stream", _send_params()))

    results = [event["result"] for event in _parse_sse(response.text)]
    artifacts = [result for result in results if result["kind"] == "artifact-update"]
    assert [artifact["artifact"]["parts"][0]["text"] for artifact in artifacts] == ["Hel", "Hello"]
    assert [artifact["append"] for artifact in artifacts] == [False, False]
    assert [artifact["lastChunk"] for artifact in artifacts] == [False, True]
    assert results[-1]["status"]["state"] == "completed"


def test_message_stream_filters_reasoning_tags_split_across_chunks(monkeypatch) -> None:
    record = _record(status=RunStatus.pending, last_ai_message=None, final_checkpoint_id=None)
    app, _run_manager, bridge = _make_app(records={RUN_ID: record})

    async def producer() -> None:
        await asyncio.sleep(0.05)
        await bridge.publish(RUN_ID, "messages", [{"type": "AIMessageChunk", "id": "m1", "content": "<thi"}, {"id": "m1"}])
        await bridge.publish(RUN_ID, "messages", [{"type": "AIMessageChunk", "id": "m1", "content": "nk>secret plan</think>Hel"}, {"id": "m1"}])
        await bridge.publish(RUN_ID, "messages", [{"type": "AIMessageChunk", "id": "m1", "content": "lo"}, {"id": "m1"}])
        record.status = RunStatus.success
        record.last_ai_message = "<think>secret plan</think>Hello"
        await bridge.publish_end(RUN_ID)

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        asyncio.get_running_loop().create_task(producer())
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/stream", _send_params()))

    assert response.status_code == 200, response.text
    assert "<thi" not in response.text and "secret plan" not in response.text
    results = [event["result"] for event in _parse_sse(response.text)]
    artifacts = [result for result in results if result["kind"] == "artifact-update"]
    assert [artifact["artifact"]["parts"][0]["text"] for artifact in artifacts] == ["Hel", "lo"]
    assert [artifact["append"] for artifact in artifacts] == [False, True]
    assert results[-1]["status"]["state"] == "completed"


def test_message_stream_preserves_literal_think_tags_in_answer(monkeypatch) -> None:
    record = _record(status=RunStatus.pending, last_ai_message=None, final_checkpoint_id=None)
    app, _run_manager, bridge = _make_app(records={RUN_ID: record})
    answer = "Use <think>literal</think> in prose."

    async def producer() -> None:
        await asyncio.sleep(0.05)
        await bridge.publish(RUN_ID, "messages", [{"type": "AIMessageChunk", "id": "m1", "content": "Use <thi"}, {"id": "m1"}])
        await bridge.publish(RUN_ID, "messages", [{"type": "AIMessageChunk", "id": "m1", "content": "nk>literal</think> in prose."}, {"id": "m1"}])
        record.status = RunStatus.success
        record.last_ai_message = answer
        await bridge.publish_end(RUN_ID)

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        asyncio.get_running_loop().create_task(producer())
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/stream", _send_params()))

    results = [event["result"] for event in _parse_sse(response.text)]
    artifacts = [result for result in results if result["kind"] == "artifact-update"]
    assert "".join(artifact["artifact"]["parts"][0]["text"] for artifact in artifacts) == answer
    assert results[-1]["status"]["state"] == "completed"


def test_message_stream_ignores_structured_reasoning_blocks(monkeypatch) -> None:
    record = _record(status=RunStatus.pending, last_ai_message=None, final_checkpoint_id=None)
    app, _run_manager, bridge = _make_app(records={RUN_ID: record})
    content = [{"type": "reasoning", "text": "Planning."}, {"type": "text", "text": "Done."}]

    async def producer() -> None:
        await asyncio.sleep(0.05)
        await bridge.publish(RUN_ID, "messages", [{"type": "AIMessageChunk", "id": "m1", "content": content}, {"id": "m1"}])
        record.status = RunStatus.success
        record.last_ai_message = "Done."
        await bridge.publish_end(RUN_ID)

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        asyncio.get_running_loop().create_task(producer())
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/stream", _send_params()))

    assert response.status_code == 200, response.text
    assert "Planning." not in response.text
    results = [event["result"] for event in _parse_sse(response.text)]
    artifacts = [result for result in results if result["kind"] == "artifact-update"]
    assert [artifact["artifact"]["parts"][0]["text"] for artifact in artifacts] == ["Done."]
    assert results[-1]["status"]["state"] == "completed"


class _ProducerLeaseBridge:
    producer_lease_recovery_enabled = True

    def __init__(self, record: RunRecord, *, state: StreamProducerLeaseState) -> None:
        self.record = record
        self.state = state
        self.expired_cleanup_calls: list[str] = []

    async def stream_exists(self, run_id: str) -> bool:
        return True

    async def producer_lease_state(self, run_id: str) -> StreamProducerLeaseState:
        return self.state

    async def cleanup_expired_producer(self, run_id: str) -> bool:
        self.expired_cleanup_calls.append(run_id)
        return self.state == StreamProducerLeaseState.expired

    async def subscribe(self, run_id: str, *, last_event_id=None):
        self.record.status = RunStatus.success
        self.record.last_ai_message = "Recovered answer."
        yield HEARTBEAT_SENTINEL
        yield HEARTBEAT_SENTINEL
        await asyncio.Event().wait()


class _ActiveProducerBridge(_ProducerLeaseBridge):
    def __init__(self, record: RunRecord) -> None:
        super().__init__(record, state=StreamProducerLeaseState.active)

    async def subscribe(self, run_id: str, *, last_event_id=None):
        self.record.status = RunStatus.success
        self.record.last_ai_message = "Late answer."
        yield HEARTBEAT_SENTINEL
        yield StreamEvent(id="1-0", event="messages", data=[{"type": "AIMessageChunk", "id": "m1", "content": "Late"}, {"id": "m1"}])
        yield END_SENTINEL


def test_message_stream_recovers_after_expired_producer_lease_without_end(monkeypatch) -> None:
    record = _record(status=RunStatus.pending, last_ai_message=None, final_checkpoint_id=None)
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})
    lease_bridge = _ProducerLeaseBridge(record, state=StreamProducerLeaseState.expired)
    app.state.stream_bridge = lease_bridge

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/stream", _send_params()))

    assert response.status_code == 200, response.text
    assert lease_bridge.expired_cleanup_calls == [RUN_ID]
    results = [event["result"] for event in _parse_sse(response.text)]
    artifacts = [result for result in results if result["kind"] == "artifact-update"]
    assert artifacts[-1]["artifact"]["parts"][0]["text"] == "Recovered answer."
    assert artifacts[-1]["lastChunk"] is True
    assert results[-1]["kind"] == "status-update"
    assert results[-1]["status"]["state"] == "completed"
    assert results[-1]["final"] is True


def test_message_stream_keeps_waiting_while_producer_lease_is_active(monkeypatch) -> None:
    record = _record(status=RunStatus.pending, last_ai_message=None, final_checkpoint_id=None)
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})
    lease_bridge = _ActiveProducerBridge(record)
    app.state.stream_bridge = lease_bridge

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/stream", _send_params()))

    assert response.status_code == 200, response.text
    assert lease_bridge.expired_cleanup_calls == []
    results = [event["result"] for event in _parse_sse(response.text)]
    artifacts = [result for result in results if result["kind"] == "artifact-update"]
    assert artifacts[0]["artifact"]["parts"][0]["text"] == "Late"
    assert results[-1]["status"]["state"] == "completed"


class _StoreOnlySnapshotRunManager(_FakeRunManager):
    """First read returns the peer's stale store-only snapshot; later reads see the durable record."""

    def __init__(self, snapshot: RunRecord, refreshed: RunRecord) -> None:
        super().__init__({refreshed.run_id: refreshed})
        self.snapshot = snapshot
        self.refreshed = refreshed

    async def get(self, run_id: str, *, user_id: str | None = None):
        self.get_calls.append((run_id, user_id))
        return self.snapshot if len(self.get_calls) == 1 else self.refreshed


class _PeerStreamGoneBridge:
    """Cross-process bridge whose peer finished and removed the stream before the first read."""

    supports_cross_process = True

    async def stream_exists(self, run_id: str) -> bool:
        return False

    async def subscribe(self, run_id: str, *, last_event_id=None):
        while True:
            yield HEARTBEAT_SENTINEL
            await asyncio.sleep(0.01)


@pytest.mark.anyio
async def test_tasks_resubscribe_recovers_when_peer_stream_is_gone_before_first_entry() -> None:
    import anyio
    import httpx

    snapshot = _record(status=RunStatus.running, last_ai_message=None, final_checkpoint_id=None, store_only=True)
    refreshed = _record(status=RunStatus.success, last_ai_message="Recovered answer.", final_checkpoint_id=None)
    app, _run_manager, _bridge = _make_app()
    run_manager = _StoreOnlySnapshotRunManager(snapshot, refreshed)
    app.state.run_manager = run_manager
    app.state.stream_bridge = _PeerStreamGoneBridge()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        with anyio.fail_after(2):
            response = await client.post("/api/a2a", json=_rpc("tasks/resubscribe", {"id": RUN_ID}))

    assert response.status_code == 200, response.text
    results = [event["result"] for event in _parse_sse(response.text)]
    assert results[0]["kind"] == "task"
    assert results[0]["status"]["state"] == "working"
    assert "artifacts" not in results[0]
    artifacts = [result for result in results if result["kind"] == "artifact-update"]
    assert [artifact["artifact"]["parts"][0]["text"] for artifact in artifacts] == ["Recovered answer."]
    assert results[-1]["kind"] == "status-update"
    assert results[-1]["status"]["state"] == "completed"
    assert results[-1]["final"] is True
    assert len(run_manager.get_calls) >= 2


def test_tasks_resubscribe_streams_existing_active_task(monkeypatch) -> None:
    record = _record(status=RunStatus.running, last_ai_message=None, final_checkpoint_id=None)
    app, _run_manager, bridge = _make_app(records={RUN_ID: record})

    async def producer() -> None:
        await asyncio.sleep(0.05)
        await bridge.publish(
            RUN_ID,
            "messages",
            [{"type": "AIMessageChunk", "id": "m1", "content": "Resumed"}, {"id": "m1"}],
        )
        record.status = RunStatus.success
        record.last_ai_message = "Resumed"
        await bridge.publish_end(RUN_ID)

    async def fake_producer():
        asyncio.get_running_loop().create_task(producer())

    # Resubscribe does not start a run; schedule the bridge producer as soon as
    # the subscription endpoint enters the generator.
    original_stream = service._stream_task_events

    async def wrapped_stream(*args, **kwargs):
        await fake_producer()
        async for frame in original_stream(*args, **kwargs):
            yield frame

    monkeypatch.setattr(service, "_stream_task_events", wrapped_stream)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/resubscribe", {"id": RUN_ID}))

    assert response.status_code == 200, response.text
    results = [event["result"] for event in _parse_sse(response.text)]
    assert results[0]["kind"] == "task"
    assert any(result["kind"] == "artifact-update" for result in results)
    assert results[-1]["status"]["state"] == "completed"


def test_streaming_task_in_terminal_state_returns_single_task_event(monkeypatch) -> None:
    record = _record(status=RunStatus.success, last_ai_message="Done.", final_checkpoint_id=None)
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})

    async def fake_start(body, thread_id, request, *, idempotency_key=None, **kwargs):
        return RunStart(record, created=True, reused=False)

    monkeypatch.setattr(service, "start_run_reporting_reuse", fake_start)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("message/stream", _send_params()))

    results = [event["result"] for event in _parse_sse(response.text)]
    assert len(results) == 1
    assert results[0]["kind"] == "task"
    assert results[0]["status"]["state"] == "completed"
    assert _task_artifact_text(results[0]) == "Done."


def test_waiting_for_input_maps_to_input_required_with_question(monkeypatch) -> None:
    record = _record(status=RunStatus.waiting_for_input, final_checkpoint_id="ckpt-1")
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})

    async def fake_wait_result(request, current):
        return {
            "messages": [
                {"type": "human", "content": "Hello agent"},
                {
                    "type": "tool",
                    "name": "ask_clarification",
                    "content": "Which environment?",
                    "artifact": {"human_input": {"kind": "human_input_request", "question": "Which environment?", "source": "ask_clarification"}},
                },
            ]
        }

    monkeypatch.setattr(service, "read_wait_run_result", fake_wait_result)

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID}))

    task = response.json()["result"]
    assert task["status"]["state"] == "input-required"
    assert task["status"]["message"]["parts"] == [{"kind": "text", "text": "Which environment?"}]
    assert "artifacts" not in task


def test_failed_run_maps_to_failed_status_message(monkeypatch) -> None:
    record = _record(status=RunStatus.error, error="Model failed.", final_checkpoint_id=None)
    app, _run_manager, _bridge = _make_app(records={RUN_ID: record})

    with TestClient(app) as client:
        response = client.post("/api/a2a", json=_rpc("tasks/get", {"id": RUN_ID}))

    task = response.json()["result"]
    assert task["status"]["state"] == "failed"
    assert task["status"]["message"]["parts"] == [{"kind": "text", "text": "Model failed."}]
    assert "artifacts" not in task
