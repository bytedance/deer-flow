"""Process-local Computer Use session manager, consent leases, and controller arbitration.

Invariants enforced by this module:
- Screen pixels, accessibility text, window titles, and upstream snapshot ids remain
  strictly in process-local session memory and never enter ``ToolMessage`` or ``ThreadState``.
- Controller arbitration never transitions directly from ``human`` to ``agent``; releasing
  human control always moves to ``idle`` and increments ``epoch`` so prior snapshots become stale.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from deerflow.computer.backend import ComputerBackend, Frame
from deerflow.computer.errors import ComputerError, ComputerErrorCode
from deerflow.mcp_scope import runtime_thread_incarnation
from deerflow.runtime.user_context import resolve_runtime_user_id

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ComputerSessionKey:
    user_id: str
    thread_id: str
    thread_incarnation: str


class ControllerState(StrEnum):
    IDLE = "idle"
    AGENT = "agent"
    HUMAN = "human"


class ComputerScope(StrEnum):
    FULL = "full"
    OBSERVE_ONLY = "observe_only"


@dataclass(frozen=True)
class ComputerLease:
    lease_id: str
    scope: ComputerScope
    issued_at: float
    expires_at: float


class SessionController:
    """Single-controller state machine (``idle | agent | human``) with epoch invalidation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: ControllerState = ControllerState.IDLE
        self._epoch: int = 0
        self._human_viewer_id: str | None = None

    @property
    def state(self) -> ControllerState:
        with self._lock:
            return self._state

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    @property
    def human_viewer_id(self) -> str | None:
        with self._lock:
            return self._human_viewer_id

    @contextmanager
    def acquire_agent(self) -> Iterator[None]:
        with self._lock:
            if self._state is not ControllerState.IDLE:
                raise ComputerError(ComputerErrorCode.CONTROLLER_BUSY, controller=self._state.value)
            self._state = ControllerState.AGENT
        try:
            yield
        finally:
            with self._lock:
                if self._state is ControllerState.AGENT:
                    self._state = ControllerState.IDLE

    def acquire_human(self, viewer_id: str) -> None:
        with self._lock:
            if self._state is ControllerState.HUMAN and self._human_viewer_id == viewer_id:
                return
            if self._state is not ControllerState.IDLE:
                raise ComputerError(ComputerErrorCode.CONTROLLER_BUSY, controller=self._state.value)
            self._state = ControllerState.HUMAN
            self._human_viewer_id = viewer_id

    def release_human(self, viewer_id: str) -> bool:
        with self._lock:
            if self._state is ControllerState.HUMAN and self._human_viewer_id == viewer_id:
                self._state = ControllerState.IDLE
                self._human_viewer_id = None
                self._epoch += 1
                return True
            return False

    def invalidate(self) -> None:
        with self._lock:
            self._epoch += 1


@dataclass(frozen=True, kw_only=True)
class StoredObservation:
    snapshot_id: str = field(default_factory=lambda: f"obs_{uuid4().hex[:16]}")
    tool_call_id: str
    kind: Literal["windows", "window"]
    text: str
    truncated: bool
    frame: Frame | None
    window_id: int | None
    backend_ref: str | None
    epoch: int
    created_at: float


@dataclass(frozen=True)
class InjectionView:
    texts: tuple[StoredObservation, ...]
    current_frame: StoredObservation | None
    previous_frame: StoredObservation | None


class ComputerSession:
    """In-memory desktop session bound to one thread incarnation and consent lease."""

    def __init__(
        self,
        *,
        key: ComputerSessionKey,
        backend: ComputerBackend,
        lease: ComputerLease,
        controller: SessionController,
        last_used: float,
        idle_timeout_seconds: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.key = key
        self.backend = backend
        self.lease = lease
        self.controller = controller
        self.last_used = last_used
        self.idle_timeout_seconds = idle_timeout_seconds
        self._clock = clock
        self._viewer_lock = threading.Lock()
        self.viewer_id: str | None = None
        self.takeover_reason: str | None = None
        self.last_frame_size: tuple[int, int] | None = None
        self.window_list: StoredObservation | None = None
        self.window_snapshot: StoredObservation | None = None
        self.frames: deque[StoredObservation] = deque(maxlen=2)

    def is_expired(self, now: float, *, idle_timeout_seconds: int | None = None) -> bool:
        idle_limit = self.idle_timeout_seconds if idle_timeout_seconds is None else idle_timeout_seconds
        return now >= self.lease.expires_at or (now - self.last_used) >= idle_limit

    def record(self, observation: StoredObservation) -> None:
        if observation.kind == "windows":
            self.window_list = observation
            return
        self.window_snapshot = observation
        if observation.frame is not None:
            self.frames.append(observation)

    def clear_observations(self) -> None:
        self.window_list = None
        self.window_snapshot = None
        self.frames.clear()

    @contextmanager
    def agent_turn(self) -> Iterator[None]:
        with self.controller.acquire_agent():
            self.last_used = self._clock()
            yield

    def attach_viewer(self, viewer_id: str) -> None:
        with self._viewer_lock:
            if self.viewer_id is not None and self.viewer_id != viewer_id:
                raise ComputerError(ComputerErrorCode.CONTROLLER_BUSY, controller=self.controller.state.value)
            self.viewer_id = viewer_id

    def detach_viewer(self, viewer_id: str) -> None:
        with self._viewer_lock:
            if self.viewer_id == viewer_id:
                self.viewer_id = None


def session_key_from_context(runtime_or_request: object) -> ComputerSessionKey:
    """Resolve a validated server-owned session key from a tool runtime or model request."""
    runtime = runtime_or_request
    if not hasattr(runtime, "context") and hasattr(runtime, "runtime"):
        runtime = getattr(runtime, "runtime")
    context = getattr(runtime, "context", None)
    if not isinstance(context, Mapping):
        raise ComputerError(ComputerErrorCode.THREAD_CONTEXT_MISSING)
    thread_id = context.get("thread_id")
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise ComputerError(ComputerErrorCode.THREAD_CONTEXT_MISSING)
    try:
        incarnation = runtime_thread_incarnation(runtime)
    except RuntimeError as exc:
        raise ComputerError(ComputerErrorCode.THREAD_CONTEXT_MISSING) from exc
    if not isinstance(incarnation, str) or not incarnation:
        raise ComputerError(ComputerErrorCode.THREAD_CONTEXT_MISSING)
    user_id = resolve_runtime_user_id(runtime)
    return ComputerSessionKey(user_id=user_id, thread_id=thread_id, thread_incarnation=incarnation)


class ComputerSessionManager:
    """Process-local registry of active Computer Use sessions."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[ComputerSessionKey, ComputerSession] = {}
        self._opening_targets: set[str] = set()
        self._pending_close: list[ComputerBackend] = []
        self._cleanup_tasks: set[asyncio.Task[None]] = set()

    def _pop_expired_locked(self, now: float) -> list[ComputerSession]:
        expired_keys = [key for key, session in self._sessions.items() if session.is_expired(now)]
        return [self._sessions.pop(key) for key in expired_keys]

    async def _close_session_backend(self, session: ComputerSession) -> None:
        try:
            await session.backend.close()
        except Exception:
            logger.warning("Failed to close computer backend %s", session.backend.name, exc_info=True)
        finally:
            session.clear_observations()
            session.takeover_reason = None

    async def _close_raw_backend(self, backend: ComputerBackend) -> None:
        try:
            await backend.close()
        except Exception:
            logger.warning("Failed to close computer backend %s", backend.name, exc_info=True)

    def _schedule_close(self, session: ComputerSession) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            session.clear_observations()
            session.takeover_reason = None
            with self._lock:
                self._pending_close.append(session.backend)
            return

        task = loop.create_task(self._close_session_backend(session))
        with self._lock:
            self._cleanup_tasks.add(task)

        def _discard(done_task: asyncio.Task[None]) -> None:
            with self._lock:
                self._cleanup_tasks.discard(done_task)

        task.add_done_callback(_discard)

    def _schedule_closes(self, sessions: list[ComputerSession]) -> None:
        for session in sessions:
            self._schedule_close(session)

    async def _drain_pending_close(self) -> None:
        with self._lock:
            pending = self._pending_close
            self._pending_close = []
        if pending:
            await asyncio.gather(*(self._close_raw_backend(backend) for backend in pending), return_exceptions=True)

    async def start(
        self,
        key: ComputerSessionKey,
        *,
        backend_factory: Callable[[ComputerLease], ComputerBackend],
        backend_name: str,
        scope: ComputerScope,
        ttl_seconds: int,
        idle_timeout_seconds: int,
    ) -> tuple[ComputerSession, bool]:
        await self._drain_pending_close()
        now = self._clock()
        need_close_existing = False
        expired: list[ComputerSession] = []
        with self._lock:
            expired = self._pop_expired_locked(now)
            existing = self._sessions.get(key)
            if existing is not None:
                if existing.backend.name == backend_name:
                    existing.lease = ComputerLease(
                        lease_id=uuid4().hex,
                        scope=scope,
                        issued_at=now,
                        expires_at=now + ttl_seconds,
                    )
                    existing.last_used = now
                    existing.idle_timeout_seconds = idle_timeout_seconds
                    self._schedule_closes(expired)
                    return existing, True
                need_close_existing = True
        self._schedule_closes(expired)

        if need_close_existing:
            await self.close(key)

        now = self._clock()
        lease = ComputerLease(
            lease_id=uuid4().hex,
            scope=scope,
            issued_at=now,
            expires_at=now + ttl_seconds,
        )
        backend = backend_factory(lease)
        target_id = backend.target_id

        with self._lock:
            expired = self._pop_expired_locked(now)
            target_in_use = target_id in self._opening_targets or any(session.backend.target_id == target_id for session in self._sessions.values())
            if target_in_use or key in self._sessions:
                self._schedule_closes(expired)
                raise ComputerError(ComputerErrorCode.CAPACITY_EXHAUSTED)
            self._opening_targets.add(target_id)
        self._schedule_closes(expired)

        try:
            await backend.open()
        except BaseException:
            with self._lock:
                self._opening_targets.discard(target_id)
            await self._close_raw_backend(backend)
            raise

        opened_at = self._clock()
        session = ComputerSession(
            key=key,
            backend=backend,
            lease=lease,
            controller=SessionController(),
            last_used=opened_at,
            idle_timeout_seconds=idle_timeout_seconds,
            clock=self._clock,
        )
        with self._lock:
            self._opening_targets.discard(target_id)
            self._sessions[key] = session
        return session, False

    def require(self, key: ComputerSessionKey, *, idle_timeout_seconds: int) -> ComputerSession:
        now = self._clock()
        expired: list[ComputerSession] = []
        target_expired = False
        with self._lock:
            target = self._sessions.get(key)
            if target is not None and target.is_expired(now, idle_timeout_seconds=idle_timeout_seconds):
                expired.append(self._sessions.pop(key))
                target_expired = True
            expired.extend(self._pop_expired_locked(now))
            session = None if target_expired else self._sessions.get(key)
            if session is not None:
                session.last_used = now
                session.idle_timeout_seconds = idle_timeout_seconds
        self._schedule_closes(expired)
        if target_expired:
            raise ComputerError(ComputerErrorCode.LEASE_EXPIRED)
        if session is None:
            raise ComputerError(ComputerErrorCode.NO_SESSION)
        return session

    def peek(self, key: ComputerSessionKey) -> ComputerSession | None:
        now = self._clock()
        with self._lock:
            expired = self._pop_expired_locked(now)
            session = self._sessions.get(key)
        self._schedule_closes(expired)
        return session

    def injection_view(self, key: ComputerSessionKey, tool_call_ids: Collection[str]) -> InjectionView | None:
        session = self.peek(key)
        if session is None or session.controller.state is ControllerState.HUMAN:
            return None
        id_set = set(tool_call_ids)
        if not id_set:
            return None
        epoch = session.controller.epoch
        candidates: list[StoredObservation] = []
        for slot in (session.window_list, session.window_snapshot):
            if slot is not None and slot.epoch == epoch and slot.tool_call_id in id_set:
                candidates.append(slot)
        if not candidates:
            return None
        candidates.sort(key=lambda obs: obs.created_at)
        texts = tuple(candidates)

        current_frame: StoredObservation | None = None
        if session.window_snapshot is not None and session.window_snapshot in texts and session.window_snapshot.frame is not None:
            current_frame = session.window_snapshot

        previous_frame: StoredObservation | None = None
        if current_frame is not None:
            frame_list = list(session.frames)
            try:
                current_index = frame_list.index(current_frame)
                preceding = frame_list[:current_index]
            except ValueError:
                preceding = frame_list
            matching = [obs for obs in preceding if obs.epoch == epoch and obs.frame is not None]
            if matching:
                previous_frame = matching[-1]

        return InjectionView(texts=texts, current_frame=current_frame, previous_frame=previous_frame)

    def clear_takeover(self, key: ComputerSessionKey) -> None:
        session = self.peek(key)
        if session is not None:
            session.takeover_reason = None

    async def close(self, key: ComputerSessionKey) -> bool:
        await self._drain_pending_close()
        with self._lock:
            session = self._sessions.pop(key, None)
        if session is None:
            return False
        await self._close_session_backend(session)
        return True

    async def close_thread(self, *, user_id: str, thread_id: str) -> int:
        await self._drain_pending_close()
        with self._lock:
            matching_keys = [key for key in self._sessions if key.user_id == user_id and key.thread_id == thread_id]
            sessions = [self._sessions.pop(key) for key in matching_keys]
        if sessions:
            await asyncio.gather(*(self._close_session_backend(session) for session in sessions), return_exceptions=True)
        return len(sessions)

    async def close_all(self) -> int:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            pending = self._pending_close
            self._pending_close = []
            tasks = list(self._cleanup_tasks)
        coros = [self._close_session_backend(session) for session in sessions]
        coros.extend(self._close_raw_backend(backend) for backend in pending)
        if coros or tasks:
            await asyncio.gather(*coros, *tasks, return_exceptions=True)
        return len(sessions)


_manager: ComputerSessionManager | None = None
_manager_lock = threading.Lock()


def get_computer_session_manager() -> ComputerSessionManager:
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                _manager = ComputerSessionManager()
    return _manager


def reset_computer_session_manager() -> None:
    """Test hook: drop the process-local manager without closing sessions."""
    global _manager
    with _manager_lock:
        _manager = None
