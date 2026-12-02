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


@dataclass
class _InFlightOpen:
    key: ComputerSessionKey
    target_id: str
    revoked: bool = False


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
        self._opening: dict[str, _InFlightOpen] = {}
        self._replacing: dict[ComputerSessionKey, _InFlightOpen] = {}
        self._closing_targets: dict[str, int] = {}
        self._pending_close: list[ComputerBackend] = []
        self._cleanup_tasks: set[asyncio.Task[None]] = set()

    @property
    def _opening_targets(self) -> set[str]:
        with self._lock:
            return set(self._opening)

    def _mark_closing_locked(self, target_id: str) -> None:
        self._closing_targets[target_id] = self._closing_targets.get(target_id, 0) + 1

    def _unmark_closing(self, target_id: str) -> None:
        with self._lock:
            remaining = self._closing_targets.get(target_id, 0) - 1
            if remaining <= 0:
                self._closing_targets.pop(target_id, None)
            else:
                self._closing_targets[target_id] = remaining

    def _pop_expired_locked(self, now: float) -> list[ComputerSession]:
        expired_keys = [key for key, session in self._sessions.items() if session.is_expired(now)]
        expired = [self._sessions.pop(key) for key in expired_keys]
        for session in expired:
            self._mark_closing_locked(session.backend.target_id)
        return expired

    async def _close_session_backend(
        self,
        session: ComputerSession,
        *,
        release_closing_target: bool = True,
    ) -> None:
        try:
            await session.backend.close()
        except Exception:
            logger.warning("Failed to close computer backend %s", session.backend.name, exc_info=True)
        finally:
            session.clear_observations()
            session.takeover_reason = None
            if release_closing_target:
                self._unmark_closing(session.backend.target_id)

    async def _close_raw_backend(
        self,
        backend: ComputerBackend,
        *,
        release_closing_target: bool = True,
    ) -> None:
        try:
            await backend.close()
        except Exception:
            logger.warning("Failed to close computer backend %s", backend.name, exc_info=True)
        finally:
            if release_closing_target:
                self._unmark_closing(backend.target_id)

    def _schedule_close(self, session: ComputerSession) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            session.clear_observations()
            session.takeover_reason = None
            with self._lock:
                self._pending_close.append(session.backend)
            return

        task = loop.create_task(self._close_session_backend(session, release_closing_target=True))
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
            await asyncio.gather(*(self._close_raw_backend(backend, release_closing_target=True) for backend in pending), return_exceptions=True)

    async def start(
        self,
        key: ComputerSessionKey,
        *,
        backend_factory: Callable[[ComputerLease], ComputerBackend],
        backend_name: str,
        scope: ComputerScope,
        ttl_seconds: int,
        idle_timeout_seconds: int,
        target_id: str | None = None,
    ) -> tuple[ComputerSession, bool]:
        await self._drain_pending_close()
        now = self._clock()
        expired: list[ComputerSession] = []
        renewed_session: ComputerSession | None = None
        reopen_existing: ComputerSession | None = None
        reopen_op: _InFlightOpen | None = None
        replace_existing: ComputerSession | None = None
        replace_op: _InFlightOpen | None = None

        with self._lock:
            expired = self._pop_expired_locked(now)
            existing = self._sessions.get(key)
            if existing is not None:
                same_endpoint = existing.backend.name == backend_name and (target_id is None or existing.backend.target_id == target_id)
                if same_endpoint:
                    if existing.backend.supports_in_place_renewal:
                        existing.lease = ComputerLease(
                            lease_id=uuid4().hex,
                            scope=scope,
                            issued_at=now,
                            expires_at=now + ttl_seconds,
                        )
                        existing.last_used = now
                        existing.idle_timeout_seconds = idle_timeout_seconds
                        renewed_session = existing
                    else:
                        reopen_existing = self._sessions.pop(key)
                        reopen_op = _InFlightOpen(key=key, target_id=reopen_existing.backend.target_id)
                        self._opening[reopen_op.target_id] = reopen_op
                else:
                    replace_existing = self._sessions.pop(key)
                    self._mark_closing_locked(replace_existing.backend.target_id)
                    replace_op = _InFlightOpen(key=key, target_id=replace_existing.backend.target_id)
                    self._replacing[key] = replace_op
        self._schedule_closes(expired)

        if renewed_session is not None:
            return renewed_session, True

        if reopen_existing is not None and reopen_op is not None:
            try:
                await self._close_session_backend(reopen_existing, release_closing_target=False)
            except BaseException:
                with self._lock:
                    if self._opening.get(reopen_op.target_id) is reopen_op:
                        self._opening.pop(reopen_op.target_id, None)
                raise

            with self._lock:
                if reopen_op.revoked:
                    if self._opening.get(reopen_op.target_id) is reopen_op:
                        self._opening.pop(reopen_op.target_id, None)
                    raise ComputerError(ComputerErrorCode.NO_SESSION)

            reopen_now = self._clock()
            reopen_lease = ComputerLease(
                lease_id=uuid4().hex,
                scope=scope,
                issued_at=reopen_now,
                expires_at=reopen_now + ttl_seconds,
            )
            try:
                reopen_backend = backend_factory(reopen_lease)
            except BaseException:
                with self._lock:
                    if self._opening.get(reopen_op.target_id) is reopen_op:
                        self._opening.pop(reopen_op.target_id, None)
                raise

            return await self._finish_open(
                key=key,
                op=reopen_op,
                backend=reopen_backend,
                lease=reopen_lease,
                idle_timeout_seconds=idle_timeout_seconds,
                renewed=True,
            )

        if replace_existing is not None and replace_op is not None:
            try:
                await self._close_session_backend(replace_existing, release_closing_target=True)
            except BaseException:
                with self._lock:
                    if self._replacing.get(key) is replace_op:
                        self._replacing.pop(key, None)
                raise

            with self._lock:
                if replace_op.revoked:
                    if self._replacing.get(key) is replace_op:
                        self._replacing.pop(key, None)
                    raise ComputerError(ComputerErrorCode.NO_SESSION)
        elif expired:
            await asyncio.sleep(0)

        now = self._clock()
        lease = ComputerLease(
            lease_id=uuid4().hex,
            scope=scope,
            issued_at=now,
            expires_at=now + ttl_seconds,
        )
        try:
            backend = backend_factory(lease)
        except BaseException:
            if replace_op is not None:
                with self._lock:
                    if self._replacing.get(key) is replace_op:
                        self._replacing.pop(key, None)
            raise

        resolved_target = backend.target_id
        capacity_exhausted = False
        revoked_during_replace = False
        op: _InFlightOpen | None = None

        with self._lock:
            expired = self._pop_expired_locked(now)
            if replace_op is not None:
                if self._replacing.get(key) is replace_op:
                    self._replacing.pop(key, None)
                if replace_op.revoked:
                    revoked_during_replace = True
            if not revoked_during_replace:
                target_in_use = resolved_target in self._opening or resolved_target in self._closing_targets or any(session.backend.target_id == resolved_target for session in self._sessions.values())
                key_in_use = key in self._sessions or key in self._replacing or any(entry.key == key and not entry.revoked for entry in self._opening.values())
                if target_in_use or key_in_use:
                    capacity_exhausted = True
                else:
                    op = _InFlightOpen(key=key, target_id=resolved_target)
                    self._opening[resolved_target] = op
        self._schedule_closes(expired)

        if revoked_during_replace:
            raise ComputerError(ComputerErrorCode.NO_SESSION)

        if capacity_exhausted or op is None:
            raise ComputerError(ComputerErrorCode.CAPACITY_EXHAUSTED)

        return await self._finish_open(
            key=key,
            op=op,
            backend=backend,
            lease=lease,
            idle_timeout_seconds=idle_timeout_seconds,
            renewed=False,
        )

    async def _finish_open(
        self,
        *,
        key: ComputerSessionKey,
        op: _InFlightOpen,
        backend: ComputerBackend,
        lease: ComputerLease,
        idle_timeout_seconds: int,
        renewed: bool,
    ) -> tuple[ComputerSession, bool]:
        try:
            await backend.open()
        except BaseException:
            with self._lock:
                if self._opening.get(op.target_id) is op:
                    self._opening.pop(op.target_id, None)
                self._mark_closing_locked(backend.target_id)
            await self._close_raw_backend(backend, release_closing_target=True)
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
            if self._opening.get(op.target_id) is op:
                self._opening.pop(op.target_id, None)
            if op.revoked:
                self._mark_closing_locked(backend.target_id)
                was_revoked = True
            else:
                self._sessions[key] = session
                was_revoked = False

        if was_revoked:
            await self._close_raw_backend(backend, release_closing_target=True)
            raise ComputerError(ComputerErrorCode.NO_SESSION)
        return session, renewed

    def require(self, key: ComputerSessionKey, *, idle_timeout_seconds: int | None = None) -> ComputerSession:
        now = self._clock()
        expired: list[ComputerSession] = []
        target_expired = False
        with self._lock:
            target = self._sessions.get(key)
            if target is not None and target.is_expired(now, idle_timeout_seconds=idle_timeout_seconds):
                popped = self._sessions.pop(key)
                self._mark_closing_locked(popped.backend.target_id)
                expired.append(popped)
                target_expired = True
            expired.extend(self._pop_expired_locked(now))
            session = None if target_expired else self._sessions.get(key)
            if session is not None:
                session.last_used = now
                if idle_timeout_seconds is not None:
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

    def touch(self, key: ComputerSessionKey, session: ComputerSession | None = None) -> bool:
        now = self._clock()
        with self._lock:
            active = self._sessions.get(key)
            if active is None or (session is not None and active is not session) or active.is_expired(now):
                return False
            active.last_used = now
            return True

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

    def request_takeover(self, key: ComputerSessionKey, reason: str) -> ComputerSession:
        session = self.require(key)
        session.takeover_reason = reason
        session.controller.invalidate()
        return session

    async def close(self, key: ComputerSessionKey) -> bool:
        await self._drain_pending_close()
        revoked_open = False
        with self._lock:
            session = self._sessions.pop(key, None)
            if session is not None:
                self._mark_closing_locked(session.backend.target_id)
            for op in self._opening.values():
                if op.key == key and not op.revoked:
                    op.revoked = True
                    revoked_open = True
            rep = self._replacing.get(key)
            if rep is not None and not rep.revoked:
                rep.revoked = True
                revoked_open = True
        if session is not None:
            await self._close_session_backend(session, release_closing_target=True)
            return True
        return revoked_open

    async def close_thread(self, *, user_id: str, thread_id: str) -> int:
        await self._drain_pending_close()
        revoked_opens = 0
        with self._lock:
            matching_keys = [key for key in self._sessions if key.user_id == user_id and key.thread_id == thread_id]
            sessions = [self._sessions.pop(key) for key in matching_keys]
            for session in sessions:
                self._mark_closing_locked(session.backend.target_id)
            for op in self._opening.values():
                if op.key.user_id == user_id and op.key.thread_id == thread_id and not op.revoked:
                    op.revoked = True
                    revoked_opens += 1
            for rep in self._replacing.values():
                if rep.key.user_id == user_id and rep.key.thread_id == thread_id and not rep.revoked:
                    rep.revoked = True
                    revoked_opens += 1
        if sessions:
            await asyncio.gather(*(self._close_session_backend(session, release_closing_target=True) for session in sessions), return_exceptions=True)
        return len(sessions) + revoked_opens

    async def close_all(self) -> int:
        revoked_opens = 0
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            for session in sessions:
                self._mark_closing_locked(session.backend.target_id)
            for op in self._opening.values():
                if not op.revoked:
                    op.revoked = True
                    revoked_opens += 1
            for rep in self._replacing.values():
                if not rep.revoked:
                    rep.revoked = True
                    revoked_opens += 1
            pending = self._pending_close
            self._pending_close = []
            tasks = list(self._cleanup_tasks)
        coros = [self._close_session_backend(session, release_closing_target=True) for session in sessions]
        coros.extend(self._close_raw_backend(backend, release_closing_target=True) for backend in pending)
        if coros or tasks:
            await asyncio.gather(*coros, *tasks, return_exceptions=True)
        return len(sessions) + revoked_opens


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
