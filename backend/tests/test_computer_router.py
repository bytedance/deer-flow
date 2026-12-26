"""Tests for Computer Use HTTP session status/revocation and WebSocket live stream."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import struct
import threading
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from _router_auth_helpers import make_authed_test_app
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain.agents import create_agent
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import Field
from starlette.websockets import WebSocketDisconnect

from app.gateway import stream_auth
from app.gateway.authz import Permissions
from app.gateway.routers import computer as computer_router
from deerflow.approvals.middleware import ToolApprovalMiddleware
from deerflow.community.cua.driver_calls import REQUIRED_DRIVER_TOOLS
from deerflow.community.cua.remote_backend import CuaRemoteBackend
from deerflow.community.cua.tools import build_computer_tools
from deerflow.computer import ComputerSessionKey, get_computer_session_manager, reset_computer_session_manager
from deerflow.computer.backend import Frame
from deerflow.computer.fake import FakeComputerBackend
from deerflow.computer.middleware import (
    COMPUTER_OBSERVATION_MARKER_KEY,
    ComputerObservationMiddleware,
    ComputerTakeoverMiddleware,
)
from deerflow.computer.session import ComputerScope, ComputerSessionManager, ControllerState
from deerflow.config.app_config import AppConfig
from deerflow.config.authorization_config import AuthorizationConfig
from deerflow.config.computer_use_config import ComputerRemoteConfig, ComputerStreamConfig, ComputerUseConfig
from deerflow.config.hitl_approval_config import HitlApprovalConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.guardrails.middleware import GuardrailMiddleware
from deerflow.guardrails.provider import GuardrailDecision, GuardrailRequest
from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.journal import RunJournal


@pytest.fixture(autouse=True)
def _isolate_computer_router(monkeypatch):
    reset_computer_session_manager()
    monkeypatch.setattr("app.gateway.authz._get_route_authorization_config", lambda: AuthorizationConfig(enabled=False))
    yield
    reset_computer_session_manager()


def _user(user_id: str = "computer-user") -> SimpleNamespace:
    return SimpleNamespace(id=user_id, system_role="admin")


def _ws_app(thread_store=...) -> FastAPI:
    app = FastAPI()
    app.include_router(computer_router.router)
    if thread_store is not ...:
        app.state.thread_store = thread_store
    return app


def _expect_ws_close(app: FastAPI, code: int, *, headers: dict[str, str] | None = None) -> None:
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/api/threads/thread-1/computer/stream", headers=headers or {}):
                pass
    assert exc_info.value.code == code


def _enabled_stream_cfg(interval_ms: int = 200) -> ComputerUseConfig:
    return ComputerUseConfig(
        enabled=True,
        stream=ComputerStreamConfig(enabled=True, frame_interval_ms=interval_ms),
    )


def _start_session(
    *,
    user_id: str = "computer-user",
    thread_id: str = "thread-1",
    incarnation: str = "inc-1",
    backend: FakeComputerBackend | None = None,
    takeover_reason: str | None = None,
):
    fake = backend or FakeComputerBackend(
        name="remote_cua",
        target_id="http://desktop.internal:3211",
        human_input=True,
        stream=True,
    )
    key = ComputerSessionKey(user_id=user_id, thread_id=thread_id, thread_incarnation=incarnation)
    session, _ = asyncio.run(
        get_computer_session_manager().start(
            key,
            backend_factory=lambda _lease: fake,
            backend_name=fake.name,
            scope=ComputerScope.FULL,
            ttl_seconds=600,
            idle_timeout_seconds=600,
        )
    )
    session.takeover_reason = takeover_reason
    return session, fake, key


def _owned_store(user_id: str = "computer-user", incarnation: str | None = "inc-1"):
    store = MagicMock()
    store.get = AsyncMock(return_value={"thread_id": "thread-1", "user_id": user_id, "incarnation": incarnation})
    return store


def test_stream_closes_4401_when_unauthenticated():
    app = _ws_app()
    with patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=None)):
        _expect_ws_close(app, 4401)


def test_stream_closes_4403_for_cross_origin_upgrade():
    app = _ws_app()
    with patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())):
        _expect_ws_close(app, 4403, headers={"origin": "https://evil.example.com"})


def test_stream_closes_4501_when_permission_resolution_fails(caplog):
    app = _ws_app(_owned_store())
    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(side_effect=RuntimeError("boom"))),
    ):
        with caplog.at_level("WARNING"):
            _expect_ws_close(app, 4501)
    assert "Failed to resolve WebSocket stream permissions" in caplog.text


def test_stream_closes_4403_when_missing_write_permission():
    app = _ws_app(_owned_store())
    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_READ})),
    ):
        _expect_ws_close(app, 4403)


def test_stream_closes_4404_when_thread_store_missing():
    app = _ws_app()
    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
    ):
        _expect_ws_close(app, 4404)


@pytest.mark.parametrize("record", [None, {"user_id": None, "incarnation": "inc-1"}, {"user_id": "other-user", "incarnation": "inc-1"}])
def test_stream_closes_4404_for_missing_or_unowned_thread(record):
    store = MagicMock()
    store.get = AsyncMock(return_value=record)
    app = _ws_app(store)
    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
    ):
        _expect_ws_close(app, 4404)
    store.get.assert_awaited_once_with("thread-1", user_id="computer-user")


def test_stream_closes_4404_when_stream_config_disabled():
    app = _ws_app(_owned_store())
    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=None),
    ):
        _expect_ws_close(app, 4404)


@pytest.mark.parametrize("incarnation", [None, ""])
def test_stream_closes_4404_when_incarnation_missing(incarnation):
    app = _ws_app(_owned_store(incarnation=incarnation))
    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg()),
    ):
        _expect_ws_close(app, 4404)


def test_stream_closes_4404_when_no_active_session():
    app = _ws_app(_owned_store())
    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg()),
    ):
        _expect_ws_close(app, 4404)


def test_stream_closes_4404_for_local_driver_without_stream_capability():
    local_backend = FakeComputerBackend(name="local_cua_driver", target_id="local", human_input=False, stream=False)
    _start_session(backend=local_backend)
    app = _ws_app(_owned_store())
    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg()),
    ):
        _expect_ws_close(app, 4404)


def test_stream_closes_4409_for_second_viewer():
    session, _fake, _key = _start_session()
    session.attach_viewer("existing-viewer")
    app = _ws_app(_owned_store())
    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg()),
    ):
        _expect_ws_close(app, 4409)


def test_stream_hello_frames_takeover_input_and_disconnect_release():
    png = Frame(data=b"\x89PNG\r\n\x1a\nPAYLOAD", mime_type="image/png", width=200, height=100)
    fake = FakeComputerBackend(name="remote_cua", target_id="http://box:3211", frames=[png, png, png, png])
    session, _, _ = _start_session(backend=fake, takeover_reason="Complete MFA")
    app = _ws_app(_owned_store())

    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg(interval_ms=200)),
    ):
        with TestClient(app) as client:
            with client.websocket_connect("/api/threads/thread-1/computer/stream") as ws:
                hello = json.loads(ws.receive_text())
                assert hello["type"] == "hello"
                assert hello["backend"] == "remote_cua"
                assert hello["controller"] == "idle"
                assert hello["human_input"] is True
                assert hello["takeover_requested"] is True
                assert hello["takeover_reason"] == "Complete MFA"

                fmt = json.loads(ws.receive_text())
                assert fmt == {"type": "frame_format", "mime": "image/png"}
                frame_bytes = ws.receive_bytes()
                assert frame_bytes == png.data

                # Input before takeover is rejected with NOT_CONTROLLER
                ws.send_text(json.dumps({"type": "click", "nx": 0.5, "ny": 0.5}))
                rejected = _recv_json_type(ws, "input_rejected")
                assert rejected["reason"] == "NOT_CONTROLLER"

                # Takeover grants control and clears takeover_reason
                ws.send_text(json.dumps({"type": "takeover"}))
                control_human = _recv_json_type(ws, "control")
                assert control_human == {"type": "control", "controller": "human", "you": True}
                assert session.takeover_reason is None

                # Valid input while holding control dispatches to backend
                ws.send_text(json.dumps({"type": "click", "nx": 0.5, "ny": 0.25, "button": "left", "count": 1}))
                ws.send_text(json.dumps({"type": "text", "text": "hello"}))
                # Release and then take over again so disconnect exercises release_human
                ws.send_text(json.dumps({"type": "release"}))
                control_idle = _recv_json_type(ws, "control")
                assert control_idle == {"type": "control", "controller": "idle", "you": False}
                epoch_after_release = session.controller.epoch
                assert epoch_after_release == 1

                ws.send_text(json.dumps({"type": "takeover"}))
                control_human2 = _recv_json_type(ws, "control")
                assert control_human2 == {"type": "control", "controller": "human", "you": True}

    # Disconnecting while holding human control releases back to idle and bumps epoch
    assert session.controller.state is ControllerState.IDLE
    assert session.controller.epoch == 2
    assert session.viewer_id is None
    dispatched = [payload for name, payload in fake.calls if name == "dispatch_human_input"]
    assert any(ev.kind == "click" and ev.x == 100.0 and ev.y == 25.0 for ev in dispatched)
    assert any(ev.kind == "text" and ev.text == "hello" for ev in dispatched)


def test_stream_deduplicates_takeover_requested_and_cleared_and_closes_4410_on_session_end():
    session, _fake, key = _start_session()
    app = _ws_app(_owned_store())
    seen_events: list[dict] = []

    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg(interval_ms=200)),
    ):
        with TestClient(app) as client:
            with client.websocket_connect("/api/threads/thread-1/computer/stream") as ws:
                hello = json.loads(ws.receive_text())
                assert hello["takeover_requested"] is False
                # Consume initial frame_format + binary frame
                assert json.loads(ws.receive_text())["type"] == "frame_format"
                ws.receive_bytes()

                session.takeover_reason = "Solve CAPTCHA"
                req_msg = _recv_json_type(ws, "takeover_requested")
                assert req_msg == {"type": "takeover_requested", "reason": "Solve CAPTCHA"}
                seen_events.append(req_msg)

                # Wait for another frame without changing takeover_reason -> no duplicate takeover_requested
                got_frame = False
                for _ in range(5):
                    msg = ws.receive()
                    if "bytes" in msg and msg["bytes"] is not None:
                        got_frame = True
                        break
                    if "text" in msg and msg["text"] is not None:
                        payload = json.loads(msg["text"])
                        assert payload["type"] != "takeover_requested"
                assert got_frame

                # Clear takeover_reason -> single takeover_cleared
                session.takeover_reason = None
                cleared_msg = _recv_json_type(ws, "takeover_cleared")
                assert cleared_msg == {"type": "takeover_cleared"}

                # Remove session from manager -> closed + 4410
                asyncio.run(get_computer_session_manager().close(key))
                closed_msg = _recv_json_type(ws, "closed")
                assert closed_msg == {"type": "closed", "reason": "SESSION_ENDED"}
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    ws.receive_text()
                assert exc_info.value.code == 4410


def test_http_get_and_delete_computer_session_and_null_owner_rejected():
    owner = _user("owner-1")
    store = MagicMock()
    store.check_access = AsyncMock(return_value=True)
    store.get = AsyncMock(return_value={"thread_id": "thread-1", "user_id": "owner-1", "incarnation": "inc-1"})

    app = make_authed_test_app(user_factory=lambda: owner, bind_current_user=True)
    app.state.thread_store = store
    app.include_router(computer_router.router)

    with patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg()):
        with TestClient(app) as client:
            # No active session yet
            inactive = client.get("/api/threads/thread-1/computer/session")
            assert inactive.status_code == 200
            assert inactive.json()["active"] is False

            session, fake, _key = _start_session(user_id="owner-1", thread_id="thread-1", incarnation="inc-1", takeover_reason="Sign in")
            active = client.get("/api/threads/thread-1/computer/session")
            assert active.status_code == 200
            body = active.json()
            assert body["active"] is True
            assert body["backend"] == "remote_cua"
            assert body["scope"] == "full"
            assert body["controller"] == "idle"
            assert body["stream_available"] is True
            assert body["takeover_requested"] is True
            assert body["takeover_reason"] == "Sign in"

            revoked = client.delete("/api/threads/thread-1/computer/session")
            assert revoked.status_code == 200
            assert revoked.json() == {"closed": True}
            assert fake.closed is True

            after_delete = client.get("/api/threads/thread-1/computer/session")
            assert after_delete.status_code == 200
            assert after_delete.json()["active"] is False

            # NULL-owner legacy thread is rejected with 404
            store.get = AsyncMock(return_value={"thread_id": "thread-1", "user_id": None, "incarnation": "inc-1"})
            assert client.get("/api/threads/thread-1/computer/session").status_code == 404
            assert client.delete("/api/threads/thread-1/computer/session").status_code == 404


def _recv_json_type(ws, expected_type: str, *, max_messages: int = 12) -> dict:
    for _ in range(max_messages):
        raw = ws.receive()
        text = raw.get("text")
        if text is None:
            continue
        payload = json.loads(text)
        if payload.get("type") == expected_type:
            return payload
    raise AssertionError(f"Did not receive message of type {expected_type!r}")


def test_stream_closes_4410_without_late_frame_or_human_input_when_lease_expires_mid_capture():
    now = [1000.0]
    manager = ComputerSessionManager(clock=lambda: now[0])

    # Case 1: TTL expires while first capture_frame() is blocked -> late frame is never sent.
    capture_started = threading.Event()
    capture_loop: list[asyncio.AbstractEventLoop] = []
    capture_release: list[asyncio.Event] = []
    late_frame = Frame(data=b"\x89PNG\r\n\x1a\nLATE_FRAME", mime_type="image/png", width=100, height=100)

    class _BlockingFirstCaptureBackend(FakeComputerBackend):
        async def capture_frame(self) -> Frame:
            self.calls.append(("capture_frame", None))
            ev = asyncio.Event()
            capture_loop.append(asyncio.get_running_loop())
            capture_release.append(ev)
            capture_started.set()
            await ev.wait()
            return late_frame

    fake1 = _BlockingFirstCaptureBackend(name="remote_cua", target_id="http://box:3211")
    key1 = ComputerSessionKey(user_id="computer-user", thread_id="thread-1", thread_incarnation="inc-1")
    asyncio.run(
        manager.start(
            key1,
            backend_factory=lambda _lease: fake1,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=600,
        )
    )

    app = _ws_app(_owned_store())
    with (
        patch.object(computer_router, "get_computer_session_manager", return_value=manager),
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg(interval_ms=200)),
    ):
        with TestClient(app) as client:
            with client.websocket_connect("/api/threads/thread-1/computer/stream") as ws:
                hello = json.loads(ws.receive_text())
                assert hello["type"] == "hello"
                assert capture_started.wait(timeout=2.0)

                # Expire the lease while capture_frame() is in flight, then let it return.
                now[0] += 61.0
                capture_loop[0].call_soon_threadsafe(capture_release[0].set)

                raw = ws.receive()
                assert raw.get("bytes") is None
                assert json.loads(raw["text"]) == {"type": "closed", "reason": "SESSION_ENDED"}
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    ws.receive_text()
                assert exc_info.value.code == 4410

    asyncio.run(manager.close_all())

    # Case 2: TTL expires while second capture_frame() is blocked -> client input is never dispatched.
    second_started = threading.Event()
    second_loop: list[asyncio.AbstractEventLoop] = []
    second_release: list[asyncio.Event] = []
    initial_frame = Frame(data=b"\x89PNG\r\n\x1a\nINITIAL", mime_type="image/png", width=200, height=100)

    class _BlockingSecondCaptureBackend(FakeComputerBackend):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._count = 0

        async def capture_frame(self) -> Frame:
            self.calls.append(("capture_frame", None))
            self._count += 1
            if self._count == 1:
                return initial_frame
            ev = asyncio.Event()
            second_loop.append(asyncio.get_running_loop())
            second_release.append(ev)
            second_started.set()
            await ev.wait()
            return late_frame

    fake2 = _BlockingSecondCaptureBackend(name="remote_cua", target_id="http://box2:3211")
    key2 = ComputerSessionKey(user_id="computer-user", thread_id="thread-1", thread_incarnation="inc-1")
    session2, _ = asyncio.run(
        manager.start(
            key2,
            backend_factory=lambda _lease: fake2,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=600,
        )
    )

    with (
        patch.object(computer_router, "get_computer_session_manager", return_value=manager),
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg(interval_ms=200)),
    ):
        with TestClient(app) as client:
            with client.websocket_connect("/api/threads/thread-1/computer/stream") as ws:
                assert json.loads(ws.receive_text())["type"] == "hello"
                assert json.loads(ws.receive_text())["type"] == "frame_format"
                assert ws.receive_bytes() == initial_frame.data

                ws.send_text(json.dumps({"type": "takeover"}))
                assert _recv_json_type(ws, "control") == {"type": "control", "controller": "human", "you": True}
                assert second_started.wait(timeout=2.0)

                # Expire the lease while capture_frame() #2 is blocked and send human input.
                now[0] += 61.0
                ws.send_text(json.dumps({"type": "click", "nx": 0.5, "ny": 0.5}))

                closed_msg = _recv_json_type(ws, "closed")
                assert closed_msg == {"type": "closed", "reason": "SESSION_ENDED"}
                with pytest.raises(WebSocketDisconnect) as exc_info2:
                    ws.receive_text()
                assert exc_info2.value.code == 4410

    if second_loop and second_release:
        try:
            second_loop[0].call_soon_threadsafe(second_release[0].set)
        except RuntimeError:
            pass

    assert not any(name == "dispatch_human_input" for name, _ in fake2.calls)
    assert session2.controller.state is ControllerState.IDLE
    assert session2.viewer_id is None


def test_stream_ignores_binary_and_non_string_type_client_messages():
    _session, _fake, _key = _start_session()
    app = _ws_app(_owned_store())

    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg(interval_ms=200)),
    ):
        with TestClient(app) as client:
            with client.websocket_connect("/api/threads/thread-1/computer/stream") as ws:
                assert json.loads(ws.receive_text())["type"] == "hello"
                # Send binary frame and non-string type fields — stream must stay alive.
                ws.send_bytes(b"\x00\x01\x02")
                ws.send_text(json.dumps({"type": 123}))
                ws.send_text(json.dumps({"type": ["takeover"]}))
                ws.send_text(json.dumps({"type": "takeover"}))
                control = _recv_json_type(ws, "control")
                assert control == {"type": "control", "controller": "human", "you": True}


def test_stream_rejects_oversized_coordinate_without_disconnect():
    event, reason = computer_router._build_human_input_event({"type": "click", "nx": 10**400, "ny": 0.5}, (200, 100))
    assert event is None
    assert reason == "INVALID"

    initial_frame = Frame(data=b"\x89PNG\r\n\x1a\nFRAME", mime_type="image/png", width=200, height=100)
    fake = FakeComputerBackend(name="remote_cua", target_id="http://box-input:3211", frames=[initial_frame])
    _start_session(backend=fake)
    app = _ws_app(_owned_store())

    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg(interval_ms=200)),
    ):
        with TestClient(app) as client:
            with client.websocket_connect("/api/threads/thread-1/computer/stream") as ws:
                assert json.loads(ws.receive_text())["type"] == "hello"
                assert json.loads(ws.receive_text())["type"] == "frame_format"
                assert ws.receive_bytes() == initial_frame.data

                ws.send_text(json.dumps({"type": "takeover"}))
                assert _recv_json_type(ws, "control") == {"type": "control", "controller": "human", "you": True}

                ws.send_text(json.dumps({"type": "click", "nx": 10**400, "ny": 0.5}))
                assert _recv_json_type(ws, "input_rejected") == {"type": "input_rejected", "reason": "INVALID"}

                ws.send_text(json.dumps({"type": "click", "nx": 0.5, "ny": 0.5}))
                ws.send_text(json.dumps({"type": "click", "nx": 2, "ny": 0.5}))
                assert _recv_json_type(ws, "input_rejected") == {"type": "input_rejected", "reason": "INVALID"}

    clicks = [event for name, event in fake.calls if name == "dispatch_human_input" and event.kind == "click"]
    assert [(event.x, event.y) for event in clicks] == [(100.0, 50.0)]


def test_stream_does_not_send_binary_frame_when_lease_expires_during_frame_format():
    now = [1000.0]
    manager = ComputerSessionManager(clock=lambda: now[0])
    frame = Frame(data=b"\x89PNG\r\n\x1a\nMUST_NOT_SEND", mime_type="image/png", width=100, height=100)
    fake = FakeComputerBackend(name="remote_cua", target_id="http://box-fmt:3211", frames=[frame])
    key = ComputerSessionKey(user_id="computer-user", thread_id="thread-1", thread_incarnation="inc-1")
    asyncio.run(
        manager.start(
            key,
            backend_factory=lambda _lease: fake,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=600,
        )
    )

    inner_app = _ws_app(_owned_store())

    async def _expire_on_frame_format_app(scope, receive, send):
        async def _wrapped_send(message):
            await send(message)
            if message.get("type") == "websocket.send" and isinstance(message.get("text"), str):
                payload = json.loads(message["text"])
                if payload.get("type") == "frame_format":
                    now[0] += 61.0

        await inner_app(scope, receive, _wrapped_send)

    with (
        patch.object(computer_router, "get_computer_session_manager", return_value=manager),
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg(interval_ms=200)),
    ):
        with TestClient(_expire_on_frame_format_app) as client:
            with client.websocket_connect("/api/threads/thread-1/computer/stream") as ws:
                assert json.loads(ws.receive_text())["type"] == "hello"
                assert json.loads(ws.receive_text())["type"] == "frame_format"

                next_packet = ws.receive()
                assert next_packet.get("bytes") is None
                assert json.loads(next_packet["text"]) == {"type": "closed", "reason": "SESSION_ENDED"}
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    ws.receive_text()
                assert exc_info.value.code == 4410

    asyncio.run(manager.close_all())


def test_stream_human_input_touches_session_to_prevent_idle_expiry():
    now = [1000.0]
    manager = ComputerSessionManager(clock=lambda: now[0])
    input_dispatched = threading.Event()
    initial_frame = Frame(data=b"\x89PNG\r\n\x1a\nFRAME", mime_type="image/png", width=200, height=100)

    class _SignalingInputBackend(FakeComputerBackend):
        async def dispatch_human_input(self, event) -> None:
            await super().dispatch_human_input(event)
            input_dispatched.set()

    fake = _SignalingInputBackend(name="remote_cua", target_id="http://box-touch:3211", frames=[initial_frame])
    key = ComputerSessionKey(user_id="computer-user", thread_id="thread-1", thread_incarnation="inc-1")
    session, _ = asyncio.run(
        manager.start(
            key,
            backend_factory=lambda _lease: fake,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=600,
            idle_timeout_seconds=30,
        )
    )

    app = _ws_app(_owned_store())
    with (
        patch.object(computer_router, "get_computer_session_manager", return_value=manager),
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg(interval_ms=500)),
    ):
        with TestClient(app) as client:
            with client.websocket_connect("/api/threads/thread-1/computer/stream") as ws:
                assert json.loads(ws.receive_text())["type"] == "hello"
                assert json.loads(ws.receive_text())["type"] == "frame_format"
                assert ws.receive_bytes() == initial_frame.data

                ws.send_text(json.dumps({"type": "takeover"}))
                assert _recv_json_type(ws, "control") == {"type": "control", "controller": "human", "you": True}

                # Advance to 1020.0 (before 1030.0 idle timeout) and send human input to touch last_used.
                now[0] = 1020.0
                ws.send_text(json.dumps({"type": "key", "key": "Enter", "modifiers": []}))
                assert input_dispatched.wait(timeout=2.0)

                # Wait briefly for manager.touch(key, session) right after dispatch_human_input.
                for _ in range(50):
                    if session.last_used == 1020.0:
                        break
                    threading.Event().wait(0.01)
                assert session.last_used == 1020.0

                # Advance past original 1030.0 idle deadline, still within refreshed 1050.0 deadline.
                now[0] = 1040.0
                assert manager.peek(key) is session
                ws.send_text(json.dumps({"type": "release"}))
                assert _recv_json_type(ws, "control") == {"type": "control", "controller": "idle", "you": False}

    asyncio.run(manager.close_all())


def test_stream_slow_human_input_does_not_block_disconnect_cleanup():
    dispatch_started = threading.Event()
    dispatch_cancelled = threading.Event()
    initial_frame = Frame(data=b"\x89PNG\r\n\x1a\nFRAME", mime_type="image/png", width=200, height=100)

    class _HangingInputBackend(FakeComputerBackend):
        async def dispatch_human_input(self, event) -> None:
            self.calls.append(("dispatch_human_input", event))
            dispatch_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                dispatch_cancelled.set()
                raise

    fake = _HangingInputBackend(name="remote_cua", target_id="http://box-hang:3211", frames=[initial_frame])
    session, _, _ = _start_session(backend=fake)
    app = _ws_app(_owned_store())

    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg(interval_ms=200)),
    ):
        with TestClient(app) as client:
            with client.websocket_connect("/api/threads/thread-1/computer/stream") as ws:
                assert json.loads(ws.receive_text())["type"] == "hello"
                assert json.loads(ws.receive_text())["type"] == "frame_format"
                assert ws.receive_bytes() == initial_frame.data

                ws.send_text(json.dumps({"type": "takeover"}))
                assert _recv_json_type(ws, "control") == {"type": "control", "controller": "human", "you": True}

                ws.send_text(json.dumps({"type": "click", "nx": 0.5, "ny": 0.5}))
                assert dispatch_started.wait(timeout=2.0)
                # Closing the socket while dispatch_human_input is hanging must finish promptly.

            assert dispatch_cancelled.wait(timeout=2.0)
            assert session.controller.state is ControllerState.IDLE
            assert session.viewer_id is None

            # A second viewer must be able to reconnect immediately without 4409.
            with client.websocket_connect("/api/threads/thread-1/computer/stream") as ws2:
                hello2 = json.loads(ws2.receive_text())
                assert hello2["type"] == "hello"
                assert hello2["controller"] == "idle"


@pytest.mark.parametrize(
    "modifiers",
    [
        ["ctrl", "ctrl"],
        ["cmd", "shift", "cmd"],
        ["cmd", "ctrl", "alt", "shift", "cmd"],
        ["cmd", "ctrl", "alt", "shift", "extra"],
    ],
)
def test_build_human_input_event_rejects_duplicate_or_oversized_modifiers(modifiers):
    event, reason = computer_router._build_human_input_event({"type": "key", "key": "a", "modifiers": modifiers}, (100, 100))
    assert event is None
    assert reason == "INVALID"


def test_build_human_input_event_accepts_unique_valid_modifiers():
    event, reason = computer_router._build_human_input_event({"type": "key", "key": "a", "modifiers": ["ctrl", "shift"]}, (100, 100))
    assert reason is None
    assert event is not None
    assert event.modifiers == ("ctrl", "shift")


def test_stream_rejects_takeover_and_input_when_human_input_disabled():
    frame = Frame(data=b"\x89PNG\r\n\x1a\nFRAME", mime_type="image/png", width=200, height=100)
    fake = FakeComputerBackend(name="remote_cua", target_id="http://box-ro:3211", human_input=False, stream=True, frames=[frame])
    session, _, _ = _start_session(backend=fake, takeover_reason="Manual step")
    app = _ws_app(_owned_store())

    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg(interval_ms=200)),
    ):
        with TestClient(app) as client:
            with client.websocket_connect("/api/threads/thread-1/computer/stream") as ws:
                hello = json.loads(ws.receive_text())
                assert hello["human_input"] is False
                assert json.loads(ws.receive_text())["type"] == "frame_format"
                assert ws.receive_bytes() == frame.data

                ws.send_text(json.dumps({"type": "takeover"}))
                assert _recv_json_type(ws, "input_rejected") == {"type": "input_rejected", "reason": "UNSUPPORTED"}
                assert session.controller.state is ControllerState.IDLE
                assert session.takeover_reason == "Manual step"

                for payload in (
                    {"type": "click", "nx": 0.5, "ny": 0.5},
                    {"type": "scroll", "nx": 0.5, "ny": 0.5, "direction": "down", "amount": 3},
                    {"type": "key", "key": "Enter", "modifiers": []},
                    {"type": "text", "text": "hello"},
                ):
                    ws.send_text(json.dumps(payload))
                    assert _recv_json_type(ws, "input_rejected") == {"type": "input_rejected", "reason": "UNSUPPORTED"}

    assert not any(name == "dispatch_human_input" for name, _ in fake.calls)


def test_stream_capability_false_is_consistent_across_http_session_and_ws():
    owner = _user("owner-1")
    store = MagicMock()
    store.check_access = AsyncMock(return_value=True)
    store.get = AsyncMock(return_value={"thread_id": "thread-1", "user_id": "owner-1", "incarnation": "inc-1"})

    app = make_authed_test_app(user_factory=lambda: owner, bind_current_user=True)
    app.state.thread_store = store
    app.include_router(computer_router.router)

    local_backend = FakeComputerBackend(name="local_cua_driver", target_id="local", human_input=False, stream=False)
    _start_session(user_id="owner-1", thread_id="thread-1", incarnation="inc-1", backend=local_backend)

    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=owner)),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg()),
    ):
        with TestClient(app) as client:
            resp = client.get("/api/threads/thread-1/computer/session")
            assert resp.status_code == 200
            assert resp.json()["active"] is True
            assert resp.json()["stream_available"] is False

            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect("/api/threads/thread-1/computer/stream"):
                    pass
            assert exc_info.value.code == 4404


@pytest.mark.asyncio
async def test_stream_drains_exceptions_from_all_completed_tasks():
    import gc

    loop = asyncio.get_running_loop()
    unhandled: list[dict] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))

    fake = FakeComputerBackend(name="remote_cua", target_id="http://desktop.internal:3211", human_input=True, stream=True)
    key = ComputerSessionKey(user_id="computer-user", thread_id="thread-1", thread_incarnation="inc-1")
    session, _ = await get_computer_session_manager().start(
        key,
        backend_factory=lambda _lease: fake,
        backend_name=fake.name,
        scope=ComputerScope.FULL,
        ttl_seconds=600,
        idle_timeout_seconds=600,
    )
    store = _owned_store()
    ws = MagicMock()
    ws.app = SimpleNamespace(state=SimpleNamespace(thread_store=store))
    ws.accept = AsyncMock()
    ws.send_text = AsyncMock()
    ws.send_bytes = AsyncMock()
    ws.close = AsyncMock()
    ws.receive = AsyncMock(side_effect=RuntimeError("reader-boom"))

    async def _failing_wait(tasks, *, return_when):
        task_list = list(tasks)
        for task in task_list:
            task.cancel()
        await asyncio.gather(*task_list, return_exceptions=True)

        async def _boom(label: str) -> None:
            raise RuntimeError(label)

        failed_a = asyncio.create_task(_boom("boom-a"))
        failed_b = asyncio.create_task(_boom("boom-b"))
        await asyncio.gather(failed_a, failed_b, return_exceptions=True)
        return {failed_a, failed_b}, set()

    try:
        with (
            patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=_user())),
            patch.object(stream_auth, "_ws_origin_allowed", return_value=True),
            patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
            patch.object(computer_router, "_computer_stream_config", return_value=_enabled_stream_cfg()),
            patch.object(computer_router.asyncio, "wait", side_effect=_failing_wait),
        ):
            await computer_router.computer_stream(ws, "thread-1")
        gc.collect()
        await asyncio.sleep(0)
        assert unhandled == []
        assert session.viewer_id is None
    finally:
        loop.set_exception_handler(previous_handler)


def _make_png_bytes(width: int, height: int, marker: bytes) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00" + marker


class _MockCuaSpacesd:
    """In-process JSON-RPC /mcp server double for CuaRemoteBackend end-to-end tests."""

    def __init__(self, *, expected_token: str) -> None:
        self.expected_token = expected_token
        self.health_checks = 0
        self.rpc_calls: list[dict[str, Any]] = []
        self.delete_calls: list[dict[str, Any]] = []
        self.closed_labels: set[str] = set()
        self.window_snapshot_counter = 0
        self.frame_png = _make_png_bytes(200, 100, b"DESKTOP_STREAM_FRAME")
        self.window_png = _make_png_bytes(320, 180, b"PRIVATE_WINDOW_PIXELS")
        self.window_tree_marker = "private-field-value-42"
        self.window_title_secret = "Sensitive Portal Title"
        self.human_text_dispatched = threading.Event()

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != f"Bearer {self.expected_token}":
            return httpx.Response(401)

        if request.method == "GET" and request.url.path == "/health":
            self.health_checks += 1
            return httpx.Response(200, json={"status": "ok"})

        if request.method == "DELETE" and request.url.path == "/mcp":
            label = request.headers.get("x-cua-agent-session")
            had_mcp_session_id = "mcp-session-id" in request.headers
            self.delete_calls.append(
                {
                    "label": label,
                    "had_mcp_session_id": had_mcp_session_id,
                }
            )
            if label:
                self.closed_labels.add(label)
            return httpx.Response(200)

        if request.method != "POST" or request.url.path != "/mcp":
            return httpx.Response(404)

        label = request.headers.get("x-cua-agent-session", "")
        mcp_session_id = request.headers.get("mcp-session-id")
        body = json.loads(request.content)
        method = body.get("method")
        req_id = body.get("id")
        params = body.get("params") or {}

        tool_name = params.get("name") if method == "tools/call" else None
        tool_args = params.get("arguments") if method == "tools/call" else None
        self.rpc_calls.append(
            {
                "method": method,
                "label": label,
                "mcp_session_id": mcp_session_id,
                "tool": tool_name,
                "arguments": tool_args,
            }
        )

        if method == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": f"mcp-{label}"},
                json={"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26"}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            tools = [{"name": name} for name in sorted(REQUIRED_DRIVER_TOOLS | {"get_desktop_state"})]
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}})
        if method != "tools/call":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unsupported"}})

        if label in self.closed_labels:
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "structuredContent": {"code": "session_ended"}},
                },
            )

        if tool_name == "list_windows":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [],
                        "structuredContent": {
                            "windows": [
                                {
                                    "window_id": 101,
                                    "pid": 4242,
                                    "app_name": "Browser",
                                    "title": self.window_title_secret,
                                    "is_on_screen": True,
                                }
                            ]
                        },
                    },
                },
            )

        if tool_name == "get_window_state":
            self.window_snapshot_counter += 1
            upstream_snap = f"upstream-snap-{self.window_snapshot_counter}"
            content_blocks: list[dict[str, Any]] = []
            if isinstance(tool_args, dict) and tool_args.get("include_screenshot"):
                content_blocks.append(
                    {
                        "type": "image",
                        "mimeType": "image/png",
                        "data": base64.b64encode(self.window_png).decode("ascii"),
                    }
                )
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": content_blocks,
                        "structuredContent": {
                            "snapshot_id": upstream_snap,
                            "tree_markdown": f'[0] button "Submit"\n[1] textbox "Email" value="{self.window_tree_marker}"',
                            "returned_element_count": 2,
                            "truncated": False,
                            "screenshot_width": 320,
                            "screenshot_height": 180,
                        },
                    },
                },
            )

        if tool_name == "get_desktop_state":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "image",
                                "mimeType": "image/png",
                                "data": base64.b64encode(self.frame_png).decode("ascii"),
                            }
                        ],
                        "structuredContent": {
                            "screenshot_width": 200,
                            "screenshot_height": 100,
                        },
                    },
                },
            )

        if tool_name in {"click", "type_text", "press_key", "scroll", "drag"}:
            if label.endswith("-v") and tool_name == "type_text" and isinstance(tool_args, dict) and tool_args.get("text") == "246810":
                self.human_text_dispatched.set()
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": "ok"}],
                        "structuredContent": {"effect": "confirmed"},
                    },
                },
            )

        return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown tool"}})


class _ScriptedVisionModel(BaseChatModel):
    """Minimal vision-capable chat model double recording every augmented model request."""

    step_fn: Callable[[list[BaseMessage]], AIMessage]
    seen_requests: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "openai-chat"

    def bind_tools(self, tools, **kwargs):
        _ = (tools, kwargs)
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        _ = (stop, run_manager, kwargs)
        snapshot = list(messages)
        self.seen_requests.append(snapshot)
        return ChatResult(generations=[ChatGeneration(message=self.step_fn(snapshot))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def test_remote_cua_e2e_approval_observe_takeover_and_close_blocks_inputs(monkeypatch):
    monkeypatch.delenv("GATEWAY_WORKERS", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("DEER_FLOW_MULTI_INSTANCE", raising=False)

    owner = _user("owner-e2e")
    thread_id = "thread-e2e"
    incarnation = "inc-e2e"
    remote_token = "tok"
    spacesd = _MockCuaSpacesd(expected_token=remote_token)
    transport = httpx.MockTransport(spacesd.handle)

    original_remote_init = CuaRemoteBackend.__init__

    def _init_with_mock_transport(self, *args, **kwargs):
        if kwargs.get("transport") is None:
            kwargs["transport"] = transport
        original_remote_init(self, *args, **kwargs)

    monkeypatch.setattr(CuaRemoteBackend, "__init__", _init_with_mock_transport)

    app_cfg = AppConfig(
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        hitl_approval=HitlApprovalConfig(
            enabled=True,
            default_mode="ask",
            always_ask_tools=["computer_session_start"],
            allow_tools=[
                "computer_setup_status",
                "computer_observe",
                "computer_click",
                "computer_type",
                "computer_key",
                "computer_scroll",
                "computer_drag",
                "computer_request_takeover",
                "computer_session_close",
            ],
        ),
        computer_use=ComputerUseConfig(
            enabled=True,
            backend="remote_cua",
            remote=ComputerRemoteConfig(
                base_url="https://cua-spacesd.internal:3211",
                token=remote_token,
                timeout_seconds=5.0,
            ),
            stream=ComputerStreamConfig(enabled=True, frame_interval_ms=200),
        ),
    )
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: app_cfg)

    tools = build_computer_tools(app_cfg, accepts_images=True, groups=["computer"])
    tools_by_name = {tool_obj.name: tool_obj for tool_obj in tools}
    assert {"computer_session_start", "computer_observe", "computer_click", "computer_type", "computer_request_takeover"}.issubset(tools_by_name)

    store = MagicMock()
    store.check_access = AsyncMock(return_value=True)
    store.get = AsyncMock(return_value={"thread_id": thread_id, "user_id": owner.id, "incarnation": incarnation})

    app = make_authed_test_app(user_factory=lambda: owner, bind_current_user=True)
    app.state.thread_store = store
    app.include_router(computer_router.router)

    captured_snapshots: dict[str, str] = {}
    observed_model_payloads: list[list[BaseMessage]] = []
    script_steps: list[Callable[[list[BaseMessage]], AIMessage]] = []

    def _latest_tool_json(messages: list[BaseMessage], tool_name: str) -> dict[str, Any]:
        for msg in reversed(messages):
            if isinstance(msg, ToolMessage) and msg.name == tool_name:
                return json.loads(str(msg.content))
        raise AssertionError(f"Missing ToolMessage for {tool_name}")

    def _step_router(messages: list[BaseMessage]) -> AIMessage:
        assert script_steps, "Model called more times than scripted"
        handler = script_steps.pop(0)
        return handler(messages)

    model = _ScriptedVisionModel(step_fn=_step_router)
    checkpointer = InMemorySaver()
    agent = create_agent(
        model=model,
        tools=tools,
        middleware=[
            ToolApprovalMiddleware(app_cfg.hitl_approval, app_config=app_cfg),
            ComputerObservationMiddleware(supports_vision=True, max_frames=2),
            ComputerTakeoverMiddleware(takeover_tool_registered=True),
        ],
        checkpointer=checkpointer,
        context_schema=dict,
    )

    context = {"user_id": owner.id, "thread_id": thread_id, THREAD_INCARNATION_CONTEXT_KEY: incarnation}
    run_config = {"configurable": {"thread_id": thread_id}}

    async def _ainvoke(payload: Any) -> dict[str, Any]:
        return await agent.ainvoke(payload, config=run_config, context=context)

    async def _aget_state():
        return await agent.aget_state(run_config)

    with (
        patch.object(stream_auth, "_authenticate_ws", AsyncMock(return_value=owner)),
        patch.object(stream_auth, "resolve_route_permissions", AsyncMock(return_value={Permissions.THREADS_WRITE})),
        TestClient(app) as client,
    ):
        assert client.portal is not None

        # Phase 1: computer_session_start(scope="full") requires HITL approval before opening remote lease.
        script_steps.extend(
            [
                lambda _msgs: AIMessage(
                    id="ai-start",
                    content="",
                    tool_calls=[{"id": "tc-start", "name": "computer_session_start", "args": {"scope": "full"}}],
                ),
                lambda _msgs: AIMessage(id="ai-start-done", content="Desktop session ready."),
            ]
        )
        paused = client.portal.call(_ainvoke, {"messages": [HumanMessage(content="Start desktop control")]})
        interrupts = paused.get("__interrupt__")
        assert interrupts
        approval_action = interrupts[0].value["actions"][0]
        assert approval_action["tool_name"] == "computer_session_start"
        assert approval_action["args"] == {"scope": "full"}
        assert spacesd.health_checks == 0
        assert client.get(f"/api/threads/{thread_id}/computer/session").json()["active"] is False

        started = client.portal.call(
            _ainvoke,
            Command(
                resume={
                    "responses": [
                        {
                            "tool_call_id": approval_action["tool_call_id"],
                            "request_id": approval_action["request_id"],
                            "option_id": "approve",
                        }
                    ]
                }
            ),
        )
        assert not started.get("__interrupt__")
        start_result = _latest_tool_json(started["messages"], "computer_session_start")
        assert start_result["status"] == "started"
        assert start_result["backend"] == "remote_cua"
        assert start_result["scope"] == "full"
        assert start_result["human_takeover"] is True
        assert spacesd.health_checks == 1

        status_resp = client.get(f"/api/threads/{thread_id}/computer/session")
        assert status_resp.status_code == 200
        status_body = status_resp.json()
        assert status_body["active"] is True
        assert status_body["backend"] == "remote_cua"
        assert status_body["scope"] == "full"
        assert status_body["controller"] == "idle"
        assert status_body["stream_available"] is True
        assert status_body["takeover_requested"] is False

        key = ComputerSessionKey(user_id=owner.id, thread_id=thread_id, thread_incarnation=incarnation)
        session = get_computer_session_manager().peek(key)
        assert session is not None
        assert session.controller.epoch == 0

        # Phase 2: Observe + act with transient vision injection (zero checkpoint leakage) + live WS PNG stream.
        def _after_window_observe(msgs: list[BaseMessage]) -> AIMessage:
            observed_model_payloads.append(msgs)
            snap_id = _latest_tool_json(msgs, "computer_observe")["snapshot_id"]
            captured_snapshots["first"] = snap_id
            return AIMessage(
                id="ai-click-1",
                content="",
                tool_calls=[{"id": "tc-click-1", "name": "computer_click", "args": {"snapshot_id": snap_id, "element_index": 0}}],
            )

        def _after_first_click(msgs: list[BaseMessage]) -> AIMessage:
            observed_model_payloads.append(msgs)
            return AIMessage(
                id="ai-type-1",
                content="",
                tool_calls=[
                    {
                        "id": "tc-type-1",
                        "name": "computer_type",
                        "args": {"snapshot_id": captured_snapshots["first"], "element_index": 1, "text": "alice@example.com"},
                    }
                ],
            )

        script_steps.extend(
            [
                lambda _msgs: AIMessage(
                    id="ai-list-windows",
                    content="",
                    tool_calls=[{"id": "tc-obs-win", "name": "computer_observe", "args": {}}],
                ),
                lambda _msgs: AIMessage(
                    id="ai-obs-101",
                    content="",
                    tool_calls=[{"id": "tc-obs-101", "name": "computer_observe", "args": {"window_id": 101, "include_screenshot": True}}],
                ),
                _after_window_observe,
                _after_first_click,
                lambda _msgs: AIMessage(id="ai-phase2-done", content="Initial edits applied."),
            ]
        )

        phase2_out = client.portal.call(_ainvoke, {"messages": [HumanMessage(content="Inspect window 101 and fill email")]})
        assert phase2_out["messages"][-1].content == "Initial edits applied."
        assert _latest_tool_json(phase2_out["messages"], "computer_click") == {
            "status": "ok",
            "effect": "confirmed",
            "snapshot_id": captured_snapshots["first"],
        }
        assert _latest_tool_json(phase2_out["messages"], "computer_type") == {
            "status": "ok",
            "effect": "confirmed",
            "snapshot_id": captured_snapshots["first"],
        }

        window_obs_request = observed_model_payloads[0]
        injected = window_obs_request[-1]
        assert isinstance(injected, HumanMessage)
        assert injected.additional_kwargs.get("hide_from_ui") is True
        assert injected.additional_kwargs.get(COMPUTER_OBSERVATION_MARKER_KEY) is True
        expected_window_b64 = base64.b64encode(spacesd.window_png).decode("ascii")
        assert any(isinstance(block, dict) and block.get("type") == "text" and spacesd.window_tree_marker in str(block.get("text")) for block in injected.content)
        assert any(isinstance(block, dict) and block.get("type") == "image_url" and block.get("image_url", {}).get("url") == f"data:image/png;base64,{expected_window_b64}" for block in injected.content)
        assert not any(isinstance(msg, HumanMessage) and msg.additional_kwargs.get(COMPUTER_OBSERVATION_MARKER_KEY) is True for msg in observed_model_payloads[1])

        persisted_state = client.portal.call(_aget_state)
        persisted_dump = json.dumps([msg.model_dump(mode="json") for msg in persisted_state.values["messages"]])
        assert spacesd.window_tree_marker not in persisted_dump
        assert spacesd.window_title_secret not in persisted_dump
        assert expected_window_b64 not in persisted_dump
        assert "upstream-snap-1" not in persisted_dump
        assert COMPUTER_OBSERVATION_MARKER_KEY not in persisted_dump

        with client.websocket_connect(f"/api/threads/{thread_id}/computer/stream") as ws:
            hello = json.loads(ws.receive_text())
            assert hello["type"] == "hello"
            assert hello["backend"] == "remote_cua"
            assert hello["controller"] == "idle"
            assert hello["human_input"] is True
            assert hello["takeover_requested"] is False

            frame_fmt = json.loads(ws.receive_text())
            assert frame_fmt == {"type": "frame_format", "mime": "image/png"}
            assert ws.receive_bytes() == spacesd.frame_png
            assert any(call["tool"] == "get_desktop_state" and call["label"].endswith("-v") for call in spacesd.rpc_calls)

            # Phase 3: Takeover pause -> WS takeover + human input + concurrent agent block -> release -> resume & re-observe.
            script_steps.extend(
                [
                    lambda _msgs: AIMessage(
                        id="ai-takeover",
                        content="",
                        tool_calls=[{"id": "tc-takeover", "name": "computer_request_takeover", "args": {"reason": "Complete MFA login"}}],
                    ),
                ]
            )
            takeover_out = client.portal.call(_ainvoke, {"messages": [HumanMessage(content="Continue to MFA")]})
            assert not takeover_out.get("__interrupt__")
            takeover_msg = takeover_out["messages"][-1]
            assert isinstance(takeover_msg, ToolMessage)
            human_input_req = takeover_msg.artifact["human_input"]
            assert human_input_req["kind"] == "human_input_request"
            assert human_input_req["source"] == "computer_takeover"
            assert human_input_req["question"] == "Complete MFA login"
            assert session.controller.epoch == 1

            takeover_status = client.get(f"/api/threads/{thread_id}/computer/session").json()
            assert takeover_status["takeover_requested"] is True
            assert takeover_status["takeover_reason"] == "Complete MFA login"

            assert _recv_json_type(ws, "takeover_requested") == {
                "type": "takeover_requested",
                "reason": "Complete MFA login",
            }

            ws.send_text(json.dumps({"type": "takeover"}))
            assert _recv_json_type(ws, "control") == {"type": "control", "controller": "human", "you": True}
            assert session.controller.state is ControllerState.HUMAN

            ws.send_text(json.dumps({"type": "click", "nx": 0.5, "ny": 0.5, "button": "left", "count": 1}))
            ws.send_text(json.dumps({"type": "text", "text": "246810"}))
            assert spacesd.human_text_dispatched.wait(timeout=5.0)

            viewer_clicks = [call for call in spacesd.rpc_calls if call["label"].endswith("-v") and call["tool"] == "click"]
            viewer_types = [call for call in spacesd.rpc_calls if call["label"].endswith("-v") and call["tool"] == "type_text"]
            assert viewer_clicks and viewer_clicks[-1]["arguments"] == {
                "scope": "desktop",
                "x": 100.0,
                "y": 50.0,
                "button": "left",
                "count": 1,
            }
            assert viewer_types and viewer_types[-1]["arguments"] == {"scope": "desktop", "text": "246810"}

            # Concurrent agent action while human holds control is blocked.
            tool_runtime = SimpleNamespace(context=context)
            click_tool = tools_by_name["computer_click"]
            busy_raw = client.portal.call(
                click_tool.coroutine,
                tool_runtime,
                captured_snapshots["first"],
                0,
            )
            busy_payload = json.loads(busy_raw)
            assert busy_payload["code"] == "CONTROLLER_BUSY"
            assert busy_payload["controller"] == "human"

            ws.send_text(json.dumps({"type": "release"}))
            assert _recv_json_type(ws, "control") == {"type": "control", "controller": "idle", "you": False}
            assert session.controller.state is ControllerState.IDLE
            assert session.controller.epoch == 2

            # Pre-takeover snapshot is now stale until the agent re-observes.
            stale_raw = client.portal.call(
                click_tool.coroutine,
                tool_runtime,
                captured_snapshots["first"],
                0,
            )
            assert json.loads(stale_raw)["code"] == "STALE_SNAPSHOT"

            def _after_post_takeover_observe(msgs: list[BaseMessage]) -> AIMessage:
                snap_id = _latest_tool_json(msgs, "computer_observe")["snapshot_id"]
                captured_snapshots["second"] = snap_id
                return AIMessage(
                    id="ai-click-2",
                    content="",
                    tool_calls=[{"id": "tc-click-2", "name": "computer_click", "args": {"snapshot_id": snap_id, "element_index": 0}}],
                )

            script_steps.extend(
                [
                    lambda _msgs: AIMessage(
                        id="ai-obs-post-takeover",
                        content="",
                        tool_calls=[{"id": "tc-obs-2", "name": "computer_observe", "args": {"window_id": 101, "include_screenshot": True}}],
                    ),
                    _after_post_takeover_observe,
                    lambda _msgs: AIMessage(id="ai-phase3-done", content="Post-takeover action succeeded."),
                ]
            )
            resumed_after_takeover = client.portal.call(
                _ainvoke,
                {
                    "messages": [
                        HumanMessage(
                            content="I finished the manual step; continue.",
                            additional_kwargs={
                                "human_input_response": {
                                    "request_id": human_input_req["request_id"],
                                    "option_id": "done",
                                }
                            },
                        )
                    ]
                },
            )
            assert resumed_after_takeover["messages"][-1].content == "Post-takeover action succeeded."
            assert captured_snapshots["second"] != captured_snapshots["first"]
            assert _latest_tool_json(resumed_after_takeover["messages"], "computer_click") == {
                "status": "ok",
                "effect": "confirmed",
                "snapshot_id": captured_snapshots["second"],
            }
            agent_clicks = [call for call in spacesd.rpc_calls if not call["label"].endswith("-v") and call["tool"] == "click"]
            assert [call["arguments"]["element_token"] for call in agent_clicks] == ["upstream-snap-1:0", "upstream-snap-2:0"]

            # Phase 4: DELETE /computer/session closes WS with 4410, cleans up remote labels, and rejects further inputs.
            close_resp = client.delete(f"/api/threads/{thread_id}/computer/session")
            assert close_resp.status_code == 200
            assert close_resp.json() == {"closed": True}

            assert _recv_json_type(ws, "closed") == {"type": "closed", "reason": "SESSION_ENDED"}
            with pytest.raises(WebSocketDisconnect) as close_exc:
                ws.receive_text()
            assert close_exc.value.code == 4410
            ws.send_text(json.dumps({"type": "text", "text": "late-human-input"}))

        deleted_labels = {entry["label"] for entry in spacesd.delete_calls}
        assert len(deleted_labels) == 2
        assert any(label and not label.endswith("-v") for label in deleted_labels)
        assert any(label and label.endswith("-v") for label in deleted_labels)
        assert all(entry["had_mcp_session_id"] is False for entry in spacesd.delete_calls)
        assert not any(call["tool"] == "type_text" and isinstance(call["arguments"], dict) and call["arguments"].get("text") == "late-human-input" for call in spacesd.rpc_calls)

        rpc_count_after_close = len(spacesd.rpc_calls)
        assert client.get(f"/api/threads/{thread_id}/computer/session").json()["active"] is False

        with pytest.raises(WebSocketDisconnect) as reconnect_exc:
            with client.websocket_connect(f"/api/threads/{thread_id}/computer/stream"):
                pass
        assert reconnect_exc.value.code == 4404

        script_steps.extend(
            [
                lambda _msgs: AIMessage(
                    id="ai-click-after-close",
                    content="",
                    tool_calls=[
                        {"id": "tc-click-closed", "name": "computer_click", "args": {"snapshot_id": captured_snapshots["second"], "element_index": 0}},
                    ],
                ),
                lambda _msgs: AIMessage(
                    id="ai-type-after-close",
                    content="",
                    tool_calls=[
                        {
                            "id": "tc-type-closed",
                            "name": "computer_type",
                            "args": {"snapshot_id": captured_snapshots["second"], "element_index": 1, "text": "after-close"},
                        }
                    ],
                ),
                lambda _msgs: AIMessage(id="ai-closed-ack", content="Session already closed."),
            ]
        )
        after_close_out = client.portal.call(_ainvoke, {"messages": [HumanMessage(content="Click and type again")]})
        assert after_close_out["messages"][-1].content == "Session already closed."
        assert _latest_tool_json(after_close_out["messages"], "computer_click")["code"] == "NO_SESSION"
        assert _latest_tool_json(after_close_out["messages"], "computer_type")["code"] == "NO_SESSION"
        assert len(spacesd.rpc_calls) == rpc_count_after_close


class _RecordingGuardrail:
    """Allow-all guardrail provider that records the exact tool input it is shown."""

    name = "recording"

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []

    def evaluate(self, request: GuardrailRequest) -> GuardrailDecision:
        self.requests.append((request.tool_name, json.dumps(request.tool_input, sort_keys=True)))
        return GuardrailDecision(allow=True)

    async def aevaluate(self, request: GuardrailRequest) -> GuardrailDecision:
        return self.evaluate(request)


class _TraceRecorder(BaseCallbackHandler):
    """Records every payload a LangChain tracer (LangSmith, Langfuse) would receive."""

    def __init__(self) -> None:
        self.payloads: list[str] = []

    def _record(self, *values: Any, **kwargs: Any) -> None:
        self.payloads.append(repr((values, kwargs)))

    def on_chain_start(self, serialized, inputs, **kwargs):
        self._record(inputs, kwargs.get("metadata"))

    def on_chain_end(self, outputs, **kwargs):
        self._record(outputs)

    def on_chat_model_start(self, serialized, messages, **kwargs):
        self._record(messages)

    def on_llm_end(self, response, **kwargs):
        self._record(response)

    def on_tool_start(self, serialized, input_str, **kwargs):
        self._record(input_str, kwargs.get("inputs"))

    def on_tool_end(self, output, **kwargs):
        self._record(output)

    def on_tool_error(self, error, **kwargs):
        self._record(error)

    def on_chain_error(self, error, **kwargs):
        self._record(error)


@pytest.mark.asyncio
async def test_remote_cua_type_secret_value_never_leaves_the_tool_boundary(monkeypatch, caplog):
    """computer_type_secret types through the real remote type path while every persisted or observed surface sees only the reference."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.delenv("GATEWAY_WORKERS", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("DEER_FLOW_MULTI_INSTANCE", raising=False)
    secret_value = "e2e-" + "remote-secret-value-5d1c"
    monkeypatch.setenv("CRM_DESKTOP_PASSWORD_E2E", secret_value)

    remote_token = "tok"
    spacesd = _MockCuaSpacesd(expected_token=remote_token)
    transport = httpx.MockTransport(spacesd.handle)
    original_remote_init = CuaRemoteBackend.__init__

    def _init_with_mock_transport(self, *args, **kwargs):
        if kwargs.get("transport") is None:
            kwargs["transport"] = transport
        original_remote_init(self, *args, **kwargs)

    monkeypatch.setattr(CuaRemoteBackend, "__init__", _init_with_mock_transport)

    app_cfg = AppConfig(
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        hitl_approval=HitlApprovalConfig(
            enabled=True,
            default_mode="ask",
            always_ask_tools=["computer_session_start", "computer_type_secret"],
            allow_tools=["computer_observe"],
        ),
        computer_use=ComputerUseConfig(
            enabled=True,
            backend="remote_cua",
            remote=ComputerRemoteConfig(base_url="https://cua-spacesd.internal:3211", token=remote_token, timeout_seconds=5.0),
            secrets={"crm_password": "CRM_DESKTOP_PASSWORD_E2E"},
        ),
    )
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: app_cfg)
    tools = build_computer_tools(app_cfg, accepts_images=True, groups=["computer"])
    assert "computer_type_secret" in {tool_obj.name for tool_obj in tools}

    thread_id = "thread-secret"
    script_steps: list[Callable[[list[BaseMessage]], AIMessage]] = []
    model = _ScriptedVisionModel(step_fn=lambda msgs: script_steps.pop(0)(msgs))
    guardrail = _RecordingGuardrail()
    tracer = _TraceRecorder()
    event_store = MemoryRunEventStore()
    journal = RunJournal("run-secret", thread_id, event_store)
    checkpointer = InMemorySaver()
    agent = create_agent(
        model=model,
        tools=tools,
        middleware=[
            ToolApprovalMiddleware(app_cfg.hitl_approval, app_config=app_cfg),
            GuardrailMiddleware(guardrail),
            ComputerObservationMiddleware(supports_vision=True, max_frames=2),
            ComputerTakeoverMiddleware(takeover_tool_registered=True),
        ],
        checkpointer=checkpointer,
        context_schema=dict,
    )
    context = {"user_id": "owner-secret", "thread_id": thread_id, THREAD_INCARNATION_CONTEXT_KEY: "inc-secret"}
    run_config = {"configurable": {"thread_id": thread_id}, "callbacks": [tracer, journal]}

    def _latest_tool(messages: list[BaseMessage], tool_name: str) -> ToolMessage:
        return next(msg for msg in reversed(messages) if isinstance(msg, ToolMessage) and msg.name == tool_name)

    def _approve(action: dict[str, Any]) -> Command:
        return Command(resume={"responses": [{"tool_call_id": action["tool_call_id"], "request_id": action["request_id"], "option_id": "approve"}]})

    snapshot: dict[str, str] = {}
    model_requests_after_typing: list[list[BaseMessage]] = []

    def _type_secret(msgs: list[BaseMessage]) -> AIMessage:
        snapshot["id"] = json.loads(str(_latest_tool(msgs, "computer_observe").content))["snapshot_id"]
        args = {"snapshot_id": snapshot["id"], "secret_ref": "crm_password", "element_index": 1}
        return AIMessage(id="ai-type-secret", content="", tool_calls=[{"id": "tc-secret", "name": "computer_type_secret", "args": args}])

    def _observe_after_typing(msgs: list[BaseMessage]) -> AIMessage:
        # The field now echoes the typed value in its accessibility text.
        spacesd.window_tree_marker = secret_value
        return AIMessage(id="ai-obs-2", content="", tool_calls=[{"id": "tc-obs-2", "name": "computer_observe", "args": {"window_id": 101}}])

    def _finish(msgs: list[BaseMessage]) -> AIMessage:
        model_requests_after_typing.append(msgs)
        return AIMessage(id="ai-done", content="Signed in.")

    script_steps.extend(
        [
            lambda _m: AIMessage(id="ai-start", content="", tool_calls=[{"id": "tc-start", "name": "computer_session_start", "args": {"scope": "full"}}]),
            lambda _m: AIMessage(id="ai-obs-1", content="", tool_calls=[{"id": "tc-obs-1", "name": "computer_observe", "args": {"window_id": 101}}]),
            _type_secret,
        ]
    )
    paused = await agent.ainvoke({"messages": [HumanMessage(content="Sign in to the CRM")]}, config=run_config, context=context)
    start_action = paused["__interrupt__"][0].value["actions"][0]
    assert start_action["tool_name"] == "computer_session_start"

    paused_secret = await agent.ainvoke(_approve(start_action), config=run_config, context=context)
    secret_interrupt = paused_secret["__interrupt__"][0].value
    secret_action = secret_interrupt["actions"][0]
    assert secret_action["tool_name"] == "computer_type_secret"
    assert secret_action["args"] == {"snapshot_id": snapshot["id"], "secret_ref": "crm_password", "element_index": 1}
    assert secret_value not in json.dumps(secret_interrupt, default=str)
    assert not [call for call in spacesd.rpc_calls if call["tool"] == "type_text"]

    script_steps.extend([_observe_after_typing, _finish])
    done = await agent.ainvoke(_approve(secret_action), config=run_config, context=context)
    assert done["messages"][-1].content == "Signed in."
    await journal.close()

    # The value reached the desktop through the backend's existing type_text path.
    type_calls = [call for call in spacesd.rpc_calls if call["tool"] == "type_text"]
    assert len(type_calls) == 1
    assert type_calls[0]["arguments"]["text"] == secret_value
    assert type_calls[0]["arguments"]["element_token"] == "upstream-snap-1:1"

    secret_tool_message = _latest_tool(done["messages"], "computer_type_secret")
    assert json.loads(str(secret_tool_message.content)) == {"status": "ok", "effect": "confirmed", "snapshot_id": snapshot["id"]}

    # The follow-up observation the model saw was redacted before injection.
    (final_request,) = model_requests_after_typing
    injected = final_request[-1]
    assert isinstance(injected, HumanMessage) and injected.additional_kwargs.get(COMPUTER_OBSERVATION_MARKER_KEY) is True
    assert "[redacted secret]" in json.dumps(injected.content)

    surfaces = {
        "model requests": repr(model.seen_requests),
        "guardrail input": repr(guardrail.requests),
        "state messages": json.dumps([msg.model_dump(mode="json") for msg in (await agent.aget_state(run_config)).values["messages"]]),
        "checkpoints": repr([item async for item in checkpointer.alist(run_config)]),
        "run journal": json.dumps(await event_store.list_events(thread_id, "run-secret"), default=str),
        "traces": "\n".join(tracer.payloads),
        "logs": caplog.text,
    }
    assert ("computer_type_secret", json.dumps(secret_action["args"], sort_keys=True)) in guardrail.requests
    assert "computer_type_secret" in surfaces["run journal"]
    assert "crm_password" in surfaces["traces"]
    for surface, content in surfaces.items():
        assert secret_value not in content, surface
