"""Thread-scoped Computer Use session status, revocation, and live stream routes."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app.gateway.authz import Permissions, require_permission, resolve_route_permissions
from app.gateway.stream_auth import (
    authenticate_ws as _authenticate_ws,
)
from app.gateway.stream_auth import (
    owned_thread_record as _owned_thread_record,
)
from app.gateway.stream_auth import (
    ws_origin_allowed as _ws_origin_allowed,
)
from deerflow.computer import ComputerError, ComputerSessionKey, get_computer_session_manager
from deerflow.computer.backend import HumanInputEvent
from deerflow.computer.policy import registration_blockers
from deerflow.computer.session import ComputerSession, ControllerState
from deerflow.config.computer_use_config import ComputerUseConfig
from deerflow.runtime.user_context import reset_current_user, set_current_user
from deerflow.utils.file_io import await_drained
from deerflow.utils.thread_id import ThreadId

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["computer"])

_VALID_BUTTONS = frozenset({"left", "right", "middle"})
_VALID_DIRECTIONS = frozenset({"up", "down", "left", "right"})
_VALID_MODIFIERS = frozenset({"cmd", "ctrl", "alt", "shift"})
_MAX_PENDING_HUMAN_INPUTS = 64


class ComputerSessionStatusResponse(BaseModel):
    active: bool = False
    backend: str | None = None
    scope: str | None = None
    controller: str | None = None
    lease_expires_in_seconds: int | None = None
    stream_available: bool = False
    takeover_requested: bool = False
    takeover_reason: str | None = None


class ComputerSessionCloseResponse(BaseModel):
    closed: bool


def _computer_stream_config() -> ComputerUseConfig | None:
    """Return the active ComputerUseConfig when live streaming is permitted, else None."""
    from deerflow.config import get_app_config

    with contextlib.suppress(Exception):
        config = get_app_config()
        cfg = getattr(config, "computer_use", None)
        if isinstance(cfg, ComputerUseConfig) and cfg.enabled is True and cfg.stream.enabled is True and not registration_blockers(config):
            return cfg
    return None


def _lease_expires_in_seconds(session: ComputerSession) -> int:
    return max(0, int(session.lease.expires_at - session._clock()))


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _build_human_input_event(message: dict[str, Any], frame_size: tuple[int, int] | None) -> tuple[HumanInputEvent | None, str | None]:
    msg_type = message.get("type")
    if msg_type == "click":
        if frame_size is None:
            return None, "NO_FRAME"
        nx = message.get("nx")
        ny = message.get("ny")
        button = message.get("button", "left")
        count = message.get("count", 1)
        if (
            not _is_finite_number(nx)
            or not _is_finite_number(ny)
            or not (0.0 <= float(nx) <= 1.0)
            or not (0.0 <= float(ny) <= 1.0)
            or not isinstance(button, str)
            or button not in _VALID_BUTTONS
            or not _is_strict_int(count)
            or not (1 <= count <= 3)
        ):
            return None, "INVALID"
        width, height = frame_size
        return (
            HumanInputEvent(
                kind="click",
                x=float(nx) * width,
                y=float(ny) * height,
                button=button,
                count=count,
            ),
            None,
        )
    if msg_type == "scroll":
        if frame_size is None:
            return None, "NO_FRAME"
        nx = message.get("nx")
        ny = message.get("ny")
        direction = message.get("direction")
        amount = message.get("amount", 3)
        if (
            not _is_finite_number(nx)
            or not _is_finite_number(ny)
            or not (0.0 <= float(nx) <= 1.0)
            or not (0.0 <= float(ny) <= 1.0)
            or not isinstance(direction, str)
            or direction not in _VALID_DIRECTIONS
            or not _is_strict_int(amount)
            or not (1 <= amount <= 20)
        ):
            return None, "INVALID"
        width, height = frame_size
        return (
            HumanInputEvent(
                kind="scroll",
                x=float(nx) * width,
                y=float(ny) * height,
                direction=direction,
                amount=amount,
            ),
            None,
        )
    if msg_type == "key":
        key = message.get("key")
        modifiers = message.get("modifiers", [])
        if (
            not isinstance(key, str)
            or not (1 <= len(key) <= 32)
            or not isinstance(modifiers, list)
            or len(modifiers) > len(_VALID_MODIFIERS)
            or any(not isinstance(mod, str) or mod not in _VALID_MODIFIERS for mod in modifiers)
            or len(set(modifiers)) != len(modifiers)
        ):
            return None, "INVALID"
        return HumanInputEvent(kind="key", key=key, modifiers=tuple(modifiers)), None
    if msg_type == "text":
        text = message.get("text")
        if not isinstance(text, str) or not (1 <= len(text) <= 2000):
            return None, "INVALID"
        return HumanInputEvent(kind="text", text=text), None
    return None, None


@router.get(
    "/threads/{thread_id}/computer/session",
    response_model=ComputerSessionStatusResponse,
    summary="Get Computer Use Session Status",
    description="Return the active Computer Use sidecar session metadata for this thread.",
)
@require_permission("threads", "read", owner_check=True, require_existing=True)
async def get_computer_session(thread_id: ThreadId, request: Request) -> ComputerSessionStatusResponse:
    user_id = str(request.state.auth.user.id)
    thread_store = getattr(request.app.state, "thread_store", None)
    if thread_store is None:
        raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")
    record = await _owned_thread_record(thread_store, thread_id, user_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")

    incarnation = record.get("incarnation")
    if not isinstance(incarnation, str) or not incarnation:
        return ComputerSessionStatusResponse()

    key = ComputerSessionKey(user_id=user_id, thread_id=thread_id, thread_incarnation=incarnation)
    session = get_computer_session_manager().peek(key)
    if session is None:
        return ComputerSessionStatusResponse()

    stream_cfg = await asyncio.to_thread(_computer_stream_config)
    stream_available = bool(session.backend.capabilities.stream and stream_cfg is not None)
    return ComputerSessionStatusResponse(
        active=True,
        backend=session.backend.name,
        scope=session.lease.scope.value,
        controller=session.controller.state.value,
        lease_expires_in_seconds=_lease_expires_in_seconds(session),
        stream_available=stream_available,
        takeover_requested=bool(session.takeover_reason),
        takeover_reason=session.takeover_reason,
    )


@router.delete(
    "/threads/{thread_id}/computer/session",
    response_model=ComputerSessionCloseResponse,
    summary="Close Computer Use Session",
    description="Immediately revoke and close any active Computer Use session for this thread.",
)
@require_permission("threads", "write", owner_check=True, require_existing=True)
async def close_computer_session(thread_id: ThreadId, request: Request) -> ComputerSessionCloseResponse:
    user_id = str(request.state.auth.user.id)
    thread_store = getattr(request.app.state, "thread_store", None)
    if thread_store is None:
        raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")
    if await _owned_thread_record(thread_store, thread_id, user_id) is None:
        raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")

    closed = await get_computer_session_manager().close_thread(user_id=user_id, thread_id=thread_id) > 0
    return ComputerSessionCloseResponse(closed=closed)


@router.websocket("/threads/{thread_id}/computer/stream")
async def computer_stream(websocket: WebSocket, thread_id: ThreadId) -> None:
    """Live desktop stream and single-controller human takeover WebSocket."""
    user = await _authenticate_ws(websocket)
    if user is None:
        await websocket.close(code=4401)
        return

    if not _ws_origin_allowed(websocket):
        await websocket.close(code=4403)
        return

    try:
        permissions = await resolve_route_permissions(user, is_internal=False)
    except Exception:
        logger.warning("Failed to resolve computer stream permissions", exc_info=True)
        await websocket.close(code=4501)
        return
    if Permissions.THREADS_WRITE not in permissions:
        await websocket.close(code=4403)
        return

    thread_store = getattr(websocket.app.state, "thread_store", None)
    if thread_store is None:
        await websocket.close(code=4404)
        return

    user_id = str(user.id)
    record = await _owned_thread_record(thread_store, thread_id, user_id)
    if record is None:
        await websocket.close(code=4404)
        return

    stream_cfg = await asyncio.to_thread(_computer_stream_config)
    if stream_cfg is None:
        await websocket.close(code=4404)
        return

    incarnation = record.get("incarnation")
    if not isinstance(incarnation, str) or not incarnation:
        await websocket.close(code=4404)
        return

    manager = get_computer_session_manager()
    key = ComputerSessionKey(user_id=user_id, thread_id=thread_id, thread_incarnation=incarnation)
    session = manager.peek(key)
    if session is None:
        await websocket.close(code=4404)
        return

    if not session.backend.capabilities.stream:
        await websocket.close(code=4404)
        return

    viewer_id = uuid4().hex
    try:
        session.attach_viewer(viewer_id)
    except ComputerError:
        await websocket.close(code=4409)
        return

    send_lock = asyncio.Lock()
    closed_sent = False
    token = None
    pump_task: asyncio.Task[None] | None = None
    reader_task: asyncio.Task[None] | None = None
    input_task: asyncio.Task[None] | None = None
    cancellation: asyncio.CancelledError | None = None
    input_queue: asyncio.Queue[tuple[str, dict[str, Any] | None]] = asyncio.Queue(maxsize=_MAX_PENDING_HUMAN_INPUTS + 4)

    async def _close_locked() -> None:
        nonlocal closed_sent
        if not closed_sent:
            closed_sent = True
            with contextlib.suppress(Exception):
                await websocket.send_text(json.dumps({"type": "closed", "reason": "SESSION_ENDED"}))
            with contextlib.suppress(Exception):
                await websocket.close(code=4410)

    async def _ensure_session_alive() -> bool:
        if manager.peek(key) is session:
            return True
        async with send_lock:
            await _close_locked()
        return False

    async def _send_json(payload: dict[str, Any], *, require_alive: bool = True) -> bool:
        async with send_lock:
            if closed_sent:
                return False
            if require_alive and manager.peek(key) is not session:
                await _close_locked()
                return False
            await websocket.send_text(json.dumps(payload))
            return True

    async def _send_bytes(data: bytes) -> bool:
        async with send_lock:
            if closed_sent:
                return False
            if manager.peek(key) is not session:
                await _close_locked()
                return False
            await websocket.send_bytes(data)
            return True

    try:
        await websocket.accept()
        token = set_current_user(user)

        sent_reason: str | None = session.takeover_reason
        last_control: tuple[str, bool] = (
            session.controller.state.value,
            session.controller.human_viewer_id == viewer_id,
        )
        last_mime: str | None = None

        if not await _send_json(
            {
                "type": "hello",
                "backend": session.backend.name,
                "controller": session.controller.state.value,
                "human_input": bool(session.backend.capabilities.human_input),
                "lease_expires_in_seconds": _lease_expires_in_seconds(session),
                "takeover_requested": bool(sent_reason),
                "takeover_reason": sent_reason,
            }
        ):
            return

        async def _send_control_state() -> bool:
            nonlocal last_control
            current = (
                session.controller.state.value,
                session.controller.human_viewer_id == viewer_id,
            )
            last_control = current
            return await _send_json({"type": "control", "controller": current[0], "you": current[1]})

        async def _pump_frames() -> None:
            nonlocal sent_reason, last_control, last_mime
            while True:
                if not await _ensure_session_alive():
                    return

                current_reason = session.takeover_reason
                if current_reason != sent_reason:
                    if current_reason:
                        if not await _send_json({"type": "takeover_requested", "reason": current_reason}):
                            return
                    else:
                        if not await _send_json({"type": "takeover_cleared"}):
                            return
                    sent_reason = current_reason

                current_control = (
                    session.controller.state.value,
                    session.controller.human_viewer_id == viewer_id,
                )
                if current_control != last_control:
                    last_control = current_control
                    if not await _send_json({"type": "control", "controller": current_control[0], "you": current_control[1]}):
                        return

                if not await _ensure_session_alive():
                    return

                try:
                    frame = await session.backend.capture_frame()
                except ComputerError:
                    frame = None

                if not await _ensure_session_alive():
                    return

                if frame is not None:
                    if frame.width is not None and frame.height is not None and frame.width > 0 and frame.height > 0:
                        session.last_frame_size = (frame.width, frame.height)
                    if frame.mime_type != last_mime:
                        last_mime = frame.mime_type
                        if not await _send_json({"type": "frame_format", "mime": frame.mime_type}):
                            return
                    if not await _send_bytes(frame.data):
                        return

                interval_ms = stream_cfg.stream.frame_interval_ms
                if session.controller.state is ControllerState.HUMAN:
                    interval_ms = min(interval_ms, 250)
                await asyncio.sleep(interval_ms / 1000.0)

        async def _read_inputs() -> None:
            while True:
                packet = await websocket.receive()
                if packet.get("type") == "websocket.disconnect":
                    raise WebSocketDisconnect(code=packet.get("code", 1000))
                raw = packet.get("text")
                if not isinstance(raw, str):
                    continue
                try:
                    message = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(message, dict):
                    continue
                msg_type = message.get("type")
                if not isinstance(msg_type, str):
                    continue
                if msg_type not in {"takeover", "release", "click", "scroll", "key", "text"}:
                    continue

                if msg_type in {"takeover", "click", "scroll", "key", "text"} and not session.backend.capabilities.human_input:
                    if not await _ensure_session_alive():
                        return
                    if not await _send_json({"type": "input_rejected", "reason": "UNSUPPORTED"}):
                        return
                    continue

                if msg_type in {"click", "scroll", "key", "text"} and input_queue.qsize() >= _MAX_PENDING_HUMAN_INPUTS:
                    if not await _ensure_session_alive():
                        return
                    if not await _send_json({"type": "input_rejected", "reason": "CONTROLLER_BUSY"}):
                        return
                    continue

                try:
                    input_queue.put_nowait((msg_type, message))
                except asyncio.QueueFull:
                    if not await _ensure_session_alive():
                        return
                    if not await _send_json({"type": "input_rejected", "reason": "CONTROLLER_BUSY"}):
                        return

        async def _process_inputs() -> None:
            while True:
                msg_type, message = await input_queue.get()
                if not await _ensure_session_alive():
                    return

                if msg_type == "takeover":
                    if not session.backend.capabilities.human_input:
                        if not await _send_json({"type": "input_rejected", "reason": "UNSUPPORTED"}):
                            return
                        continue
                    try:
                        session.controller.acquire_human(viewer_id)
                    except ComputerError:
                        if not await _send_json({"type": "input_rejected", "reason": "CONTROLLER_BUSY"}):
                            return
                        continue
                    session.takeover_reason = None
                    if not await _send_control_state():
                        return
                    continue
                if msg_type == "release":
                    session.controller.release_human(viewer_id)
                    if not await _send_control_state():
                        return
                    continue

                if not session.backend.capabilities.human_input:
                    if not await _send_json({"type": "input_rejected", "reason": "UNSUPPORTED"}):
                        return
                    continue

                if session.controller.state is not ControllerState.HUMAN or session.controller.human_viewer_id != viewer_id:
                    if not await _send_json({"type": "input_rejected", "reason": "NOT_CONTROLLER"}):
                        return
                    continue

                event, reject_reason = _build_human_input_event(message or {}, session.last_frame_size)
                if reject_reason is not None or event is None:
                    if not await _send_json({"type": "input_rejected", "reason": reject_reason or "INVALID"}):
                        return
                    continue

                if not await _ensure_session_alive():
                    return

                try:
                    await session.backend.dispatch_human_input(event)
                except ComputerError:
                    if not await _send_json({"type": "input_rejected", "reason": "BACKEND_ERROR"}):
                        return
                else:
                    manager.touch(key, session)

        pump_task = asyncio.create_task(_pump_frames())
        reader_task = asyncio.create_task(_read_inputs())
        input_task = asyncio.create_task(_process_inputs())
        done, _pending = await asyncio.wait({pump_task, reader_task, input_task}, return_when=asyncio.FIRST_COMPLETED)
        first_exc: BaseException | None = None
        for finished in done:
            if finished.cancelled():
                continue
            exc = finished.exception()
            if exc is not None and not isinstance(exc, WebSocketDisconnect) and first_exc is None:
                first_exc = exc
        if first_exc is not None:
            raise first_exc
    except WebSocketDisconnect:
        pass
    except asyncio.CancelledError as exc:
        cancellation = exc
    except Exception as exc:
        logger.warning("computer stream error: thread_id=%s err_type=%s", thread_id, type(exc).__name__)
    finally:
        pending = [task for task in (pump_task, reader_task, input_task) if task is not None and not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            try:
                await await_drained(asyncio.gather(*pending, return_exceptions=True))
            except asyncio.CancelledError as exc:
                if cancellation is None:
                    cancellation = exc
        session.controller.release_human(viewer_id)
        session.detach_viewer(viewer_id)
        if token is not None:
            reset_current_user(token)
        if cancellation is not None:
            raise cancellation
