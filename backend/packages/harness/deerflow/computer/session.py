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
from collections.abc import Callable, Collection, Coroutine, Iterator, Mapping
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

DEFAULT_CLOSE_WAIT_TIMEOUT_SECONDS = 4.0
DEFAULT_SHUTDOWN_WAIT_TIMEOUT_SECONDS = 3.5
_MIN_TIMER_RESCHEDULE_DELAY_SECONDS = 0.001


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
    _loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)
    _done_event: asyncio.Event | None = field(default=None, init=False, repr=False)
    _finished: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        try:
            self._loop = asyncio.get_running_loop()
            self._done_event = asyncio.Event()
        except RuntimeError:
            self._loop = None
            self._done_event = None

    @property
    def is_done(self) -> bool:
        return self._finished

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    def mark_done(self) -> None:
        if self._finished:
            return
        self._finished = True
        event = self._done_event
        loop = self._loop
        if event is None or loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            event.set()
        else:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass

    async def wait_done(self) -> None:
        if self._finished:
            return
        event = self._done_event
        loop = self._loop
        if event is None or loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            return
        if running is not loop:
            return
        await event.wait()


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
        idle_timeout_seconds: float,
        clock: Callable[[], float] = time.monotonic,
        on_activity: Callable[[ComputerSession], None] | None = None,
    ) -> None:
        self.key = key
        self.backend = backend
        self.lease = lease
        self.controller = controller
        self.last_used = last_used
        self.idle_timeout_seconds = idle_timeout_seconds
        self._clock = clock
        self._on_activity = on_activity
        self._viewer_lock = threading.Lock()
        self.viewer_id: str | None = None
        self.takeover_reason: str | None = None
        self.last_frame_size: tuple[int, int] | None = None
        self.window_list: StoredObservation | None = None
        self.window_snapshot: StoredObservation | None = None
        self.frames: deque[StoredObservation] = deque(maxlen=2)

    def expiry_deadline(self) -> float:
        return min(self.lease.expires_at, self.last_used + self.idle_timeout_seconds)

    def is_expired(self, now: float, *, idle_timeout_seconds: float | None = None) -> bool:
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
            if self._on_activity is not None:
                self._on_activity(self)
            else:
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

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        close_wait_timeout_seconds: float = DEFAULT_CLOSE_WAIT_TIMEOUT_SECONDS,
        shutdown_wait_timeout_seconds: float = DEFAULT_SHUTDOWN_WAIT_TIMEOUT_SECONDS,
    ) -> None:
        self._clock = clock
        self._close_wait_timeout_seconds = close_wait_timeout_seconds
        self._shutdown_wait_timeout_seconds = shutdown_wait_timeout_seconds
        self._lock = threading.Lock()
        self._sessions: dict[ComputerSessionKey, ComputerSession] = {}
        self._opening: dict[str, _InFlightOpen] = {}
        self._replacing: dict[ComputerSessionKey, _InFlightOpen] = {}
        self._closing_targets: dict[str, int] = {}
        self._closing_tasks: dict[str, set[asyncio.Task[None]]] = {}
        self._closing_task_keys: dict[asyncio.Task[None], ComputerSessionKey] = {}
        self._pending_close: list[ComputerBackend] = []
        self._cleanup_tasks: set[asyncio.Task[None]] = set()
        self._expiry_timers: dict[ComputerSessionKey, tuple[asyncio.AbstractEventLoop, asyncio.TimerHandle]] = {}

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

    @staticmethod
    def _cancel_timer_entry(entry: tuple[asyncio.AbstractEventLoop, asyncio.TimerHandle] | None) -> None:
        if entry is None:
            return
        loop, handle = entry
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop or loop.is_closed():
            handle.cancel()
            return
        try:
            loop.call_soon_threadsafe(handle.cancel)
        except RuntimeError:
            handle.cancel()

    def _cancel_expiry_timer_locked(self, key: ComputerSessionKey) -> None:
        entry = self._expiry_timers.pop(key, None)
        self._cancel_timer_entry(entry)

    def _schedule_expiry_timer_locked(
        self,
        key: ComputerSessionKey,
        session: ComputerSession,
        now: float,
        *,
        min_delay: float = 0.0,
    ) -> None:
        previous = self._expiry_timers.pop(key, None)
        prev_loop = previous[0] if previous is not None else None
        self._cancel_timer_entry(previous)

        delay = max(min_delay, session.expiry_deadline() - now)
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is not None and not running_loop.is_closed():
            handle = running_loop.call_later(delay, self._on_expiry_timer, key, session)
            self._expiry_timers[key] = (running_loop, handle)
            return

        if prev_loop is not None and not prev_loop.is_closed():
            try:
                prev_loop.call_soon_threadsafe(self._reschedule_expiry_timer_on_loop, key, session, prev_loop)
            except RuntimeError:
                pass

    def _reschedule_expiry_timer_on_loop(
        self,
        key: ComputerSessionKey,
        session: ComputerSession,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        if loop.is_closed():
            return
        with self._lock:
            if self._sessions.get(key) is not session or key in self._expiry_timers:
                return
            delay = max(0.0, session.expiry_deadline() - self._clock())
            handle = loop.call_later(delay, self._on_expiry_timer, key, session)
            self._expiry_timers[key] = (loop, handle)

    def _on_expiry_timer(self, key: ComputerSessionKey, session: ComputerSession) -> None:
        expired_session: ComputerSession | None = None
        with self._lock:
            active = self._sessions.get(key)
            if active is not session:
                return
            now = self._clock()
            if not session.is_expired(now):
                self._schedule_expiry_timer_locked(key, session, now, min_delay=_MIN_TIMER_RESCHEDULE_DELAY_SECONDS)
                return
            self._sessions.pop(key, None)
            self._cancel_expiry_timer_locked(key)
            self._mark_closing_locked(session.backend.target_id)
            expired_session = session

        if expired_session is not None:
            expired_session.clear_observations()
            expired_session.takeover_reason = None
            self._schedule_close(expired_session)

    def _on_session_activity(self, session: ComputerSession) -> None:
        with self._lock:
            if self._sessions.get(session.key) is not session:
                return
            now = self._clock()
            if session.is_expired(now):
                return
            session.last_used = now
            self._schedule_expiry_timer_locked(session.key, session, now)

    def _pop_expired_locked(self, now: float) -> list[ComputerSession]:
        expired_keys = [key for key, session in self._sessions.items() if session.is_expired(now)]
        expired = [self._sessions.pop(key) for key in expired_keys]
        for session in expired:
            self._cancel_expiry_timer_locked(session.key)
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

    def _register_closing_task(
        self,
        coro: Coroutine[object, object, None],
        *,
        target_id: str,
        key: ComputerSessionKey | None,
        track_in_cleanup: bool,
    ) -> asyncio.Task[None]:
        loop = asyncio.get_running_loop()
        task = loop.create_task(coro)
        with self._lock:
            self._closing_tasks.setdefault(target_id, set()).add(task)
            if key is not None:
                self._closing_task_keys[task] = key
            if track_in_cleanup:
                self._cleanup_tasks.add(task)

        def _discard(done_task: asyncio.Task[None]) -> None:
            with self._lock:
                bucket = self._closing_tasks.get(target_id)
                if bucket is not None:
                    bucket.discard(done_task)
                    if not bucket:
                        self._closing_tasks.pop(target_id, None)
                self._closing_task_keys.pop(done_task, None)
                self._cleanup_tasks.discard(done_task)

        task.add_done_callback(_discard)
        return task

    def _start_close_session_task(
        self,
        session: ComputerSession,
        *,
        release_closing_target: bool = True,
        track_in_cleanup: bool = False,
    ) -> asyncio.Task[None]:
        return self._register_closing_task(
            self._close_session_backend(session, release_closing_target=release_closing_target),
            target_id=session.backend.target_id,
            key=session.key,
            track_in_cleanup=track_in_cleanup,
        )

    def _start_close_raw_task(
        self,
        backend: ComputerBackend,
        *,
        key: ComputerSessionKey | None = None,
        release_closing_target: bool = True,
        track_in_cleanup: bool = False,
    ) -> asyncio.Task[None]:
        return self._register_closing_task(
            self._close_raw_backend(backend, release_closing_target=release_closing_target),
            target_id=backend.target_id,
            key=key,
            track_in_cleanup=track_in_cleanup,
        )

    def _collect_closing_tasks_locked(
        self,
        target_id: str,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> list[asyncio.Task[None]]:
        return [task for task in self._closing_tasks.get(target_id, ()) if not task.done() and (loop is None or task.get_loop() is loop)]

    def _collect_key_closing_tasks_locked(self, key: ComputerSessionKey) -> list[asyncio.Task[None]]:
        return [task for task, task_key in self._closing_task_keys.items() if task_key == key and not task.done()]

    def _collect_thread_closing_tasks_locked(self, *, user_id: str, thread_id: str) -> list[asyncio.Task[None]]:
        return [task for task, task_key in self._closing_task_keys.items() if task_key.user_id == user_id and task_key.thread_id == thread_id and not task.done()]

    def _collect_all_closing_tasks_locked(self) -> list[asyncio.Task[None]]:
        tasks: set[asyncio.Task[None]] = set(self._cleanup_tasks)
        for bucket in self._closing_tasks.values():
            tasks.update(bucket)
        return [task for task in tasks if not task.done()]

    async def _wait_for_tasks(self, tasks: Collection[asyncio.Task[None]], *, timeout: float) -> set[asyncio.Task[None]]:
        if timeout <= 0:
            return {task for task in tasks if not task.done()}
        running_loop = asyncio.get_running_loop()
        same_loop = {task for task in tasks if not task.done() and task.get_loop() is running_loop}
        if not same_loop:
            return set()
        _done, pending = await asyncio.wait(same_loop, timeout=timeout)
        return pending

    async def _await_shutdown(
        self,
        *,
        close_tasks: Collection[asyncio.Task[None]],
        ops: Collection[_InFlightOpen],
        collect_more: Callable[[], Collection[asyncio.Task[None]]] | None = None,
    ) -> None:
        running_loop = asyncio.get_running_loop()
        deadline = time.monotonic() + self._shutdown_wait_timeout_seconds
        waitables: set[asyncio.Task[object]] = {task for task in close_tasks if not task.done() and task.get_loop() is running_loop}
        op_waiters: set[asyncio.Task[object]] = set()
        for op in ops:
            if not op.is_done and op.loop is running_loop:
                waiter: asyncio.Task[object] = running_loop.create_task(op.wait_done())
                op_waiters.add(waiter)
                waitables.add(waiter)

        if waitables:
            try:
                _done, pending = await asyncio.wait(waitables, timeout=max(0.0, deadline - time.monotonic()))
            except BaseException:
                for waiter in op_waiters:
                    if not waiter.done():
                        waiter.cancel()
                if op_waiters:
                    await asyncio.gather(*op_waiters, return_exceptions=True)
                raise
            if pending:
                pending_waiters = pending & op_waiters
                for waiter in pending_waiters:
                    waiter.cancel()
                if pending_waiters:
                    await asyncio.gather(*pending_waiters, return_exceptions=True)
                logger.warning("Timed out waiting for %d computer session shutdown operation(s)", len(pending))
                return

        if collect_more is not None and ops:
            with self._lock:
                follow_up = {task for task in collect_more() if not task.done() and task.get_loop() is running_loop}
            if follow_up:
                _done, pending = await asyncio.wait(follow_up, timeout=max(0.0, deadline - time.monotonic()))
                if pending:
                    logger.warning("Timed out waiting for %d computer session shutdown operation(s)", len(pending))

    def _schedule_close(self, session: ComputerSession) -> None:
        session.clear_observations()
        session.takeover_reason = None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            with self._lock:
                self._pending_close.append(session.backend)
            return

        self._start_close_session_task(session, release_closing_target=True, track_in_cleanup=True)

    def _schedule_closes(self, sessions: list[ComputerSession]) -> None:
        for session in sessions:
            self._schedule_close(session)

    async def _drain_pending_close(self) -> None:
        with self._lock:
            pending = self._pending_close
            self._pending_close = []
        if not pending:
            return
        tasks = [self._start_close_raw_task(backend, release_closing_target=True, track_in_cleanup=True) for backend in pending]
        await self._wait_for_tasks(tasks, timeout=self._shutdown_wait_timeout_seconds)

    async def start(
        self,
        key: ComputerSessionKey,
        *,
        backend_factory: Callable[[ComputerLease], ComputerBackend],
        backend_name: str,
        scope: ComputerScope,
        ttl_seconds: float,
        idle_timeout_seconds: float,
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
                        self._schedule_expiry_timer_locked(key, existing, now)
                        renewed_session = existing
                    else:
                        reopen_existing = self._sessions.pop(key)
                        self._cancel_expiry_timer_locked(key)
                        self._mark_closing_locked(reopen_existing.backend.target_id)
                        reopen_op = _InFlightOpen(key=key, target_id=reopen_existing.backend.target_id)
                        self._opening[reopen_op.target_id] = reopen_op
                else:
                    replace_existing = self._sessions.pop(key)
                    self._cancel_expiry_timer_locked(key)
                    self._mark_closing_locked(replace_existing.backend.target_id)
                    replace_op = _InFlightOpen(key=key, target_id=replace_existing.backend.target_id)
                    self._replacing[key] = replace_op
        self._schedule_closes(expired)

        if renewed_session is not None:
            return renewed_session, True

        if reopen_existing is not None and reopen_op is not None:
            try:
                await asyncio.shield(self._start_close_session_task(reopen_existing, release_closing_target=True, track_in_cleanup=True))
            except BaseException:
                with self._lock:
                    if self._opening.get(reopen_op.target_id) is reopen_op:
                        self._opening.pop(reopen_op.target_id, None)
                reopen_op.mark_done()
                raise

            with self._lock:
                if reopen_op.revoked:
                    if self._opening.get(reopen_op.target_id) is reopen_op:
                        self._opening.pop(reopen_op.target_id, None)
                    reopen_op.mark_done()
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
                reopen_op.mark_done()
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
                await asyncio.shield(self._start_close_session_task(replace_existing, release_closing_target=True, track_in_cleanup=True))
            except BaseException:
                with self._lock:
                    if self._replacing.get(key) is replace_op:
                        self._replacing.pop(key, None)
                replace_op.mark_done()
                raise

            with self._lock:
                if replace_op.revoked:
                    if self._replacing.get(key) is replace_op:
                        self._replacing.pop(key, None)
                    replace_op.mark_done()
                    raise ComputerError(ComputerErrorCode.NO_SESSION)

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
                replace_op.mark_done()
            raise

        resolved_target = backend.target_id
        op: _InFlightOpen | None = None
        wait_deadline = time.monotonic() + self._close_wait_timeout_seconds
        running_loop = asyncio.get_running_loop()

        try:
            while True:
                with self._lock:
                    newly_expired = self._pop_expired_locked(self._clock())
                if newly_expired:
                    self._schedule_closes(newly_expired)
                await self._drain_pending_close()

                closing_to_wait: list[asyncio.Task[None]] = []
                capacity_exhausted = False
                revoked_during_replace = False
                has_pending_close = False
                more_expired: list[ComputerSession] = []

                with self._lock:
                    more_expired = self._pop_expired_locked(self._clock())
                    if replace_op is not None and replace_op.revoked:
                        if self._replacing.get(key) is replace_op:
                            self._replacing.pop(key, None)
                        revoked_during_replace = True
                    elif not more_expired:
                        target_sessions_busy = any(session.backend.target_id == resolved_target for session in self._sessions.values())
                        target_opening_busy = resolved_target in self._opening
                        target_closing_busy = resolved_target in self._closing_targets
                        key_in_use = key in self._sessions or (key in self._replacing and self._replacing.get(key) is not replace_op) or any(entry.key == key and not entry.revoked for entry in self._opening.values())
                        if not key_in_use and not target_sessions_busy and not target_opening_busy and target_closing_busy:
                            closing_to_wait = self._collect_closing_tasks_locked(resolved_target, loop=running_loop)
                            has_pending_close = bool(self._pending_close)
                            if not closing_to_wait and not has_pending_close:
                                capacity_exhausted = True
                        elif target_sessions_busy or target_opening_busy or target_closing_busy or key_in_use:
                            capacity_exhausted = True
                        else:
                            if replace_op is not None and self._replacing.get(key) is replace_op:
                                self._replacing.pop(key, None)
                            op = _InFlightOpen(key=key, target_id=resolved_target)
                            self._opening[resolved_target] = op
                            if replace_op is not None:
                                replace_op.mark_done()

                if more_expired:
                    self._schedule_closes(more_expired)
                    continue

                if revoked_during_replace:
                    if replace_op is not None:
                        replace_op.mark_done()
                    raise ComputerError(ComputerErrorCode.NO_SESSION)

                if op is not None:
                    break

                if closing_to_wait or has_pending_close:
                    remaining = wait_deadline - time.monotonic()
                    if remaining > 0:
                        if closing_to_wait:
                            await self._wait_for_tasks(closing_to_wait, timeout=remaining)
                        continue
                    capacity_exhausted = True

                if capacity_exhausted:
                    raise ComputerError(ComputerErrorCode.CAPACITY_EXHAUSTED)
        except BaseException:
            if replace_op is not None:
                with self._lock:
                    if self._replacing.get(key) is replace_op:
                        self._replacing.pop(key, None)
                replace_op.mark_done()
            raise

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
        idle_timeout_seconds: float,
        renewed: bool,
    ) -> tuple[ComputerSession, bool]:
        try:
            try:
                await backend.open()
            except BaseException:
                with self._lock:
                    if self._opening.get(op.target_id) is op:
                        self._opening.pop(op.target_id, None)
                    self._mark_closing_locked(backend.target_id)
                await asyncio.shield(self._start_close_raw_task(backend, key=key, release_closing_target=True, track_in_cleanup=True))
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
                on_activity=self._on_session_activity,
            )
            failure_code: ComputerErrorCode | None = None
            with self._lock:
                if self._opening.get(op.target_id) is op:
                    self._opening.pop(op.target_id, None)
                if op.revoked:
                    self._mark_closing_locked(backend.target_id)
                    failure_code = ComputerErrorCode.NO_SESSION
                elif session.is_expired(opened_at):
                    self._mark_closing_locked(backend.target_id)
                    failure_code = ComputerErrorCode.LEASE_EXPIRED
                else:
                    self._sessions[key] = session
                    self._schedule_expiry_timer_locked(key, session, opened_at)

            if failure_code is not None:
                await asyncio.shield(self._start_close_raw_task(backend, key=key, release_closing_target=True, track_in_cleanup=True))
                raise ComputerError(failure_code)
            return session, renewed
        finally:
            op.mark_done()

    def require(self, key: ComputerSessionKey, *, idle_timeout_seconds: float | None = None) -> ComputerSession:
        now = self._clock()
        expired: list[ComputerSession] = []
        target_expired = False
        with self._lock:
            target = self._sessions.get(key)
            if target is not None and target.is_expired(now, idle_timeout_seconds=idle_timeout_seconds):
                popped = self._sessions.pop(key)
                self._cancel_expiry_timer_locked(key)
                self._mark_closing_locked(popped.backend.target_id)
                expired.append(popped)
                target_expired = True
            expired.extend(self._pop_expired_locked(now))
            session = None if target_expired else self._sessions.get(key)
            if session is not None:
                session.last_used = now
                if idle_timeout_seconds is not None:
                    session.idle_timeout_seconds = idle_timeout_seconds
                self._schedule_expiry_timer_locked(key, session, now)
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
            self._schedule_expiry_timer_locked(key, active, now)
            return True

    def record_observation(
        self,
        key: ComputerSessionKey,
        session: ComputerSession,
        observation: StoredObservation,
    ) -> None:
        now = self._clock()
        expired: list[ComputerSession] = []
        error_code: ComputerErrorCode | None = None
        with self._lock:
            active = self._sessions.get(key)
            if active is not session:
                error_code = ComputerErrorCode.LEASE_EXPIRED if session.is_expired(now) else ComputerErrorCode.NO_SESSION
            elif active.is_expired(now):
                popped = self._sessions.pop(key)
                self._cancel_expiry_timer_locked(key)
                self._mark_closing_locked(popped.backend.target_id)
                expired.append(popped)
                error_code = ComputerErrorCode.LEASE_EXPIRED
            else:
                active.record(observation)
                active.last_used = now
                self._schedule_expiry_timer_locked(key, active, now)
        for expired_session in expired:
            expired_session.clear_observations()
            expired_session.takeover_reason = None
        self._schedule_closes(expired)
        if error_code is not None:
            raise ComputerError(error_code)

    def injection_view(self, key: ComputerSessionKey, snapshot_ids: Collection[str]) -> InjectionView | None:
        session = self.peek(key)
        if session is None or session.controller.state is ControllerState.HUMAN:
            return None
        expected_call_ids = snapshot_ids if isinstance(snapshot_ids, Mapping) else None
        id_set = set(snapshot_ids)
        if not id_set:
            return None
        epoch = session.controller.epoch
        window_list = session.window_list
        snapshot = session.window_snapshot
        candidates: list[StoredObservation] = []
        for slot in (window_list, snapshot):
            if slot is None or slot.epoch != epoch or slot.snapshot_id not in id_set:
                continue
            if expected_call_ids is not None and slot.tool_call_id != expected_call_ids[slot.snapshot_id]:
                continue
            candidates.append(slot)
        if not candidates:
            return None
        candidates.sort(key=lambda obs: obs.created_at)
        texts = tuple(candidates)

        current_frame: StoredObservation | None = None
        if snapshot is not None and snapshot in texts and snapshot.frame is not None:
            current_frame = snapshot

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
        in_flight_ops: list[_InFlightOpen] = []
        with self._lock:
            session = self._sessions.pop(key, None)
            self._cancel_expiry_timer_locked(key)
            if session is not None:
                self._mark_closing_locked(session.backend.target_id)
            for op in self._opening.values():
                if op.key == key:
                    if not op.revoked:
                        op.revoked = True
                        revoked_open = True
                    in_flight_ops.append(op)
            rep = self._replacing.get(key)
            if rep is not None:
                if not rep.revoked:
                    rep.revoked = True
                    revoked_open = True
                in_flight_ops.append(rep)
            closing_tasks = self._collect_key_closing_tasks_locked(key)
        if session is not None:
            closing_tasks.append(self._start_close_session_task(session, release_closing_target=True, track_in_cleanup=False))
        if closing_tasks or in_flight_ops:
            await self._await_shutdown(
                close_tasks=closing_tasks,
                ops=in_flight_ops,
                collect_more=lambda: self._collect_key_closing_tasks_locked(key),
            )
        if session is not None:
            return True
        return revoked_open

    async def close_thread(self, *, user_id: str, thread_id: str) -> int:
        await self._drain_pending_close()
        revoked_opens = 0
        in_flight_ops: list[_InFlightOpen] = []
        with self._lock:
            matching_keys = [key for key in self._sessions if key.user_id == user_id and key.thread_id == thread_id]
            sessions = [self._sessions.pop(key) for key in matching_keys]
            for key in matching_keys:
                self._cancel_expiry_timer_locked(key)
            for session in sessions:
                self._mark_closing_locked(session.backend.target_id)
            for op in self._opening.values():
                if op.key.user_id == user_id and op.key.thread_id == thread_id:
                    if not op.revoked:
                        op.revoked = True
                        revoked_opens += 1
                    in_flight_ops.append(op)
            for rep in self._replacing.values():
                if rep.key.user_id == user_id and rep.key.thread_id == thread_id:
                    if not rep.revoked:
                        rep.revoked = True
                        revoked_opens += 1
                    in_flight_ops.append(rep)
            closing_tasks = self._collect_thread_closing_tasks_locked(user_id=user_id, thread_id=thread_id)
        for session in sessions:
            closing_tasks.append(self._start_close_session_task(session, release_closing_target=True, track_in_cleanup=False))
        if closing_tasks or in_flight_ops:
            await self._await_shutdown(
                close_tasks=closing_tasks,
                ops=in_flight_ops,
                collect_more=lambda: self._collect_thread_closing_tasks_locked(user_id=user_id, thread_id=thread_id),
            )
        return len(sessions) + revoked_opens

    async def close_all(self) -> int:
        revoked_opens = 0
        in_flight_ops: list[_InFlightOpen] = []
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            timer_entries = list(self._expiry_timers.values())
            self._expiry_timers.clear()
            for entry in timer_entries:
                self._cancel_timer_entry(entry)
            for session in sessions:
                self._mark_closing_locked(session.backend.target_id)
            for op in self._opening.values():
                if not op.revoked:
                    op.revoked = True
                    revoked_opens += 1
                in_flight_ops.append(op)
            for rep in self._replacing.values():
                if not rep.revoked:
                    rep.revoked = True
                    revoked_opens += 1
                in_flight_ops.append(rep)
            pending = self._pending_close
            self._pending_close = []
            closing_tasks = self._collect_all_closing_tasks_locked()
        for session in sessions:
            closing_tasks.append(self._start_close_session_task(session, release_closing_target=True, track_in_cleanup=False))
        for backend in pending:
            closing_tasks.append(self._start_close_raw_task(backend, release_closing_target=True, track_in_cleanup=False))
        if closing_tasks or in_flight_ops:
            await self._await_shutdown(
                close_tasks=closing_tasks,
                ops=in_flight_ops,
                collect_more=self._collect_all_closing_tasks_locked,
            )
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
