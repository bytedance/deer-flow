"""Tests for Computer Use session lifecycle, leases, concurrency, and controller arbitration."""

from __future__ import annotations

import asyncio

import pytest

from deerflow.computer.backend import Frame
from deerflow.computer.errors import ComputerError, ComputerErrorCode
from deerflow.computer.fake import FakeComputerBackend
from deerflow.computer.session import (
    ComputerScope,
    ComputerSessionKey,
    ComputerSessionManager,
    ControllerState,
    SessionController,
    StoredObservation,
)


class _ManualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _key(user: str = "u1", thread: str = "t1", inc: str = "inc1") -> ComputerSessionKey:
    return ComputerSessionKey(user_id=user, thread_id=thread, thread_incarnation=inc)


@pytest.mark.asyncio
async def test_ttl_and_idle_expiry_schedule_close_and_track_cleanup_tasks():
    clock = _ManualClock(100.0)
    manager = ComputerSessionManager(clock=clock)
    close_gate = asyncio.Event()
    close_started = asyncio.Event()

    class _SlowCloseBackend(FakeComputerBackend):
        async def close(self) -> None:
            close_started.set()
            await close_gate.wait()
            await super().close()

    backend = _SlowCloseBackend(name="remote_cua", target_id="http://box:3211")
    key = _key()
    await manager.start(
        key,
        backend_factory=lambda _lease: backend,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=30,
    )

    clock.advance(61)
    with pytest.raises(ComputerError) as exc_info:
        manager.require(key, idle_timeout_seconds=30)
    assert exc_info.value.code is ComputerErrorCode.LEASE_EXPIRED

    await close_started.wait()
    assert len(manager._cleanup_tasks) == 1
    close_gate.set()
    await asyncio.gather(*list(manager._cleanup_tasks))
    await asyncio.sleep(0)
    assert len(manager._cleanup_tasks) == 0
    assert backend.closed is True

    # Idle timeout expiry
    backend2 = FakeComputerBackend(name="remote_cua", target_id="http://box:3211")
    await manager.start(
        key,
        backend_factory=lambda _lease: backend2,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=600,
        idle_timeout_seconds=30,
    )
    clock.advance(31)
    with pytest.raises(ComputerError) as exc_info2:
        manager.require(key, idle_timeout_seconds=30)
    assert exc_info2.value.code is ComputerErrorCode.LEASE_EXPIRED
    await manager.close_all()
    assert backend2.closed is True


def test_expiry_without_running_loop_defers_close_to_next_async_entry():
    clock = _ManualClock(10.0)
    manager = ComputerSessionManager(clock=clock)
    backend = FakeComputerBackend(name="remote_cua", target_id="http://box:3211")
    key = _key()

    asyncio.run(
        manager.start(
            key,
            backend_factory=lambda _lease: backend,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=10,
            idle_timeout_seconds=60,
        )
    )

    clock.advance(15)
    assert manager.peek(key) is None
    assert backend.closed is False
    assert backend in manager._pending_close

    asyncio.run(manager.close(_key(thread="other")))
    assert backend.closed is True
    assert manager._pending_close == []


@pytest.mark.asyncio
async def test_renewal_preserves_backend_and_epoch_while_different_key_same_target_blocks():
    clock = _ManualClock(100.0)
    manager = ComputerSessionManager(clock=clock)
    created: list[FakeComputerBackend] = []

    def factory(_lease):
        b = FakeComputerBackend(name="remote_cua", target_id="http://box:3211")
        created.append(b)
        return b

    key_a = _key(thread="t1")
    session1, renewed1 = await manager.start(
        key_a,
        backend_factory=factory,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=60,
    )
    assert renewed1 is False
    session1.controller.invalidate()
    assert session1.controller.epoch == 1

    session2, renewed2 = await manager.start(
        key_a,
        backend_factory=factory,
        backend_name="remote_cua",
        scope=ComputerScope.OBSERVE_ONLY,
        ttl_seconds=120,
        idle_timeout_seconds=60,
    )
    assert renewed2 is True
    assert session2 is session1
    assert session2.controller.epoch == 1
    assert session2.lease.scope is ComputerScope.OBSERVE_ONLY
    assert len(created) == 1

    key_b = _key(thread="t2")
    with pytest.raises(ComputerError) as exc_info:
        await manager.start(
            key_b,
            backend_factory=factory,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
        )
    assert exc_info.value.code is ComputerErrorCode.CAPACITY_EXHAUSTED
    assert created[-1].opened is False


@pytest.mark.asyncio
async def test_concurrent_starts_on_same_target_reject_second_and_open_failure_cleans_up():
    manager = ComputerSessionManager()
    open_entered = asyncio.Event()
    open_release = asyncio.Event()

    class _BlockingOpenBackend(FakeComputerBackend):
        async def open(self) -> None:
            open_entered.set()
            await open_release.wait()
            await super().open()

    first_backend = _BlockingOpenBackend(name="remote_cua", target_id="http://box:3211")
    second_backend = FakeComputerBackend(name="remote_cua", target_id="http://box:3211")

    task1 = asyncio.create_task(
        manager.start(
            _key(thread="t1"),
            backend_factory=lambda _lease: first_backend,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
        )
    )
    await open_entered.wait()

    with pytest.raises(ComputerError) as exc_info:
        await manager.start(
            _key(thread="t2"),
            backend_factory=lambda _lease: second_backend,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
        )
    assert exc_info.value.code is ComputerErrorCode.CAPACITY_EXHAUSTED
    assert second_backend.opened is False

    open_release.set()
    await task1
    await manager.close_all()

    # Open failure leaves no session and no stuck _opening_targets entry
    failing = FakeComputerBackend(
        name="remote_cua",
        target_id="http://box:3211",
        fail_open=ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE),
    )
    with pytest.raises(ComputerError) as exc_fail:
        await manager.start(
            _key(thread="t3"),
            backend_factory=lambda _lease: failing,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
        )
    assert exc_fail.value.code is ComputerErrorCode.BACKEND_UNAVAILABLE
    assert failing.closed is True
    assert manager._opening_targets == set()
    assert manager.peek(_key(thread="t3")) is None


@pytest.mark.asyncio
async def test_close_thread_close_all_and_swallowed_close_error():
    manager = ComputerSessionManager()

    class _ExplodingCloseBackend(FakeComputerBackend):
        async def close(self) -> None:
            self.closed = True
            raise RuntimeError("boom")

    b1 = _ExplodingCloseBackend(name="remote_cua", target_id="target-1")
    b2 = FakeComputerBackend(name="remote_cua", target_id="target-2")
    b3 = FakeComputerBackend(name="remote_cua", target_id="target-3")

    await manager.start(_key(user="u1", thread="t1", inc="i1"), backend_factory=lambda _l: b1, backend_name="remote_cua", scope=ComputerScope.FULL, ttl_seconds=60, idle_timeout_seconds=60)
    await manager.start(_key(user="u1", thread="t1", inc="i2"), backend_factory=lambda _l: b2, backend_name="remote_cua", scope=ComputerScope.FULL, ttl_seconds=60, idle_timeout_seconds=60)
    await manager.start(_key(user="u2", thread="t1", inc="i1"), backend_factory=lambda _l: b3, backend_name="remote_cua", scope=ComputerScope.FULL, ttl_seconds=60, idle_timeout_seconds=60)

    closed_count = await manager.close_thread(user_id="u1", thread_id="t1")
    assert closed_count == 2
    assert b1.closed is True
    assert b2.closed is True
    assert b3.closed is False

    remaining = await manager.close_all()
    assert remaining == 1
    assert b3.closed is True


def test_controller_state_machine_and_viewer_exclusivity():
    controller = SessionController()
    assert controller.state is ControllerState.IDLE
    assert controller.epoch == 0

    with controller.acquire_agent():
        assert controller.state is ControllerState.AGENT
        with pytest.raises(ComputerError) as busy_agent:
            with controller.acquire_agent():
                pass
        assert busy_agent.value.code is ComputerErrorCode.CONTROLLER_BUSY
        assert busy_agent.value.controller == "agent"
        with pytest.raises(ComputerError) as busy_human:
            controller.acquire_human("v1")
        assert busy_human.value.code is ComputerErrorCode.CONTROLLER_BUSY
        assert busy_human.value.controller == "agent"

    assert controller.state is ControllerState.IDLE

    controller.acquire_human("v1")
    assert controller.state is ControllerState.HUMAN
    # Idempotent for same viewer
    controller.acquire_human("v1")
    # Second viewer rejected
    with pytest.raises(ComputerError) as second_viewer:
        controller.acquire_human("v2")
    assert second_viewer.value.code is ComputerErrorCode.CONTROLLER_BUSY
    assert second_viewer.value.controller == "human"

    # Agent cannot take over directly from human
    with pytest.raises(ComputerError) as agent_blocked:
        with controller.acquire_agent():
            pass
    assert agent_blocked.value.code is ComputerErrorCode.CONTROLLER_BUSY
    assert agent_blocked.value.controller == "human"

    # Wrong viewer cannot release
    assert controller.release_human("v2") is False
    assert controller.state is ControllerState.HUMAN
    assert controller.epoch == 0

    # Releasing transitions to idle and increments epoch
    assert controller.release_human("v1") is True
    assert controller.state is ControllerState.IDLE
    assert controller.epoch == 1


@pytest.mark.asyncio
async def test_observation_frame_ring_survives_window_list():
    clock = _ManualClock(50.0)
    manager = ComputerSessionManager(clock=clock)
    key = _key()
    session, _ = await manager.start(
        key,
        backend_factory=lambda _l: FakeComputerBackend(name="remote_cua", target_id="t"),
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=60,
    )

    obs_a = StoredObservation(
        snapshot_id="obs_a",
        tool_call_id="tc_a",
        kind="window",
        text="window A",
        truncated=False,
        frame=Frame(data=b"FRAME_A", mime_type="image/png", width=10, height=10),
        window_id=1,
        backend_ref="s1",
        epoch=0,
        created_at=1.0,
    )
    obs_list = StoredObservation(
        snapshot_id="obs_list",
        tool_call_id="tc_list",
        kind="windows",
        text="window_id=1",
        truncated=False,
        frame=None,
        window_id=None,
        backend_ref=None,
        epoch=0,
        created_at=2.0,
    )
    obs_b = StoredObservation(
        snapshot_id="obs_b",
        tool_call_id="tc_b",
        kind="window",
        text="window B",
        truncated=False,
        frame=Frame(data=b"FRAME_B", mime_type="image/png", width=10, height=10),
        window_id=1,
        backend_ref="s2",
        epoch=0,
        created_at=3.0,
    )

    session.record(obs_a)
    session.record(obs_list)
    session.record(obs_b)

    assert list(session.frames) == [obs_a, obs_b]
    view = manager.injection_view(key, ["tc_b"])
    assert view is not None
    assert view.current_frame == obs_b
    assert view.previous_frame == obs_a


@pytest.mark.asyncio
async def test_b1_renewal_with_other_expired_session_does_not_deadlock():
    clock = _ManualClock(100.0)
    manager = ComputerSessionManager(clock=clock)
    b_short = FakeComputerBackend(name="remote_cua", target_id="http://box-a:3211")
    b_long = FakeComputerBackend(name="remote_cua", target_id="http://box-b:3211")

    await manager.start(
        _key(thread="t-short"),
        backend_factory=lambda _l: b_short,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=10,
        idle_timeout_seconds=60,
    )
    await manager.start(
        _key(thread="t-long"),
        backend_factory=lambda _l: b_long,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=600,
        idle_timeout_seconds=600,
    )

    clock.advance(20)
    session, renewed = await asyncio.wait_for(
        manager.start(
            _key(thread="t-long"),
            backend_factory=lambda _l: FakeComputerBackend(name="remote_cua", target_id="http://box-b:3211"),
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=600,
            idle_timeout_seconds=600,
            target_id="http://box-b:3211",
        ),
        timeout=2.0,
    )
    assert renewed is True
    assert session.backend is b_long
    await asyncio.gather(*list(manager._cleanup_tasks))
    assert b_short.closed is True


@pytest.mark.asyncio
async def test_b1_capacity_rejection_with_other_expired_session_does_not_deadlock():
    clock = _ManualClock(100.0)
    manager = ComputerSessionManager(clock=clock)
    b_short = FakeComputerBackend(name="remote_cua", target_id="http://box-a:3211")
    b_busy = FakeComputerBackend(name="remote_cua", target_id="http://box-b:3211")

    await manager.start(
        _key(thread="t-short"),
        backend_factory=lambda _l: b_short,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=10,
        idle_timeout_seconds=60,
    )
    await manager.start(
        _key(thread="t-busy"),
        backend_factory=lambda _l: b_busy,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=600,
        idle_timeout_seconds=600,
    )

    clock.advance(20)
    with pytest.raises(ComputerError) as exc_info:
        await asyncio.wait_for(
            manager.start(
                _key(thread="t-contender"),
                backend_factory=lambda _l: FakeComputerBackend(name="remote_cua", target_id="http://box-b:3211"),
                backend_name="remote_cua",
                scope=ComputerScope.FULL,
                ttl_seconds=60,
                idle_timeout_seconds=60,
            ),
            timeout=2.0,
        )
    assert exc_info.value.code is ComputerErrorCode.CAPACITY_EXHAUSTED
    await asyncio.gather(*list(manager._cleanup_tasks))
    assert b_short.closed is True


@pytest.mark.asyncio
async def test_b2_close_thread_during_blocked_open_revokes_and_never_publishes():
    manager = ComputerSessionManager()
    open_entered = asyncio.Event()
    open_release = asyncio.Event()

    class _BlockedOpenBackend(FakeComputerBackend):
        async def open(self) -> None:
            open_entered.set()
            await open_release.wait()
            await super().open()

    backend = _BlockedOpenBackend(name="remote_cua", target_id="http://box:3211")
    key = _key(user="u1", thread="t-revoked", inc="i1")

    start_task = asyncio.create_task(
        manager.start(
            key,
            backend_factory=lambda _l: backend,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
        )
    )
    await open_entered.wait()

    closed_count = await manager.close_thread(user_id="u1", thread_id="t-revoked")
    assert closed_count == 1

    open_release.set()
    with pytest.raises(ComputerError) as exc_info:
        await start_task
    assert exc_info.value.code is ComputerErrorCode.NO_SESSION
    assert backend.closed is True
    assert manager.peek(key) is None
    assert manager._opening_targets == set()
    assert manager._closing_targets == {}


@pytest.mark.asyncio
async def test_b2_closing_target_blocks_concurrent_start_until_close_completes():
    clock = _ManualClock(100.0)
    manager = ComputerSessionManager(clock=clock)

    def _make_blocking_close_backend(started: asyncio.Event, gate: asyncio.Event) -> FakeComputerBackend:
        class _BlockingCloseBackend(FakeComputerBackend):
            async def close(self) -> None:
                started.set()
                await gate.wait()
                await super().close()

        return _BlockingCloseBackend(name="remote_cua", target_id="http://box:3211")

    # Case 1: explicit close() in flight blocks another thread on the same target
    close_started = asyncio.Event()
    close_gate = asyncio.Event()
    b1 = _make_blocking_close_backend(close_started, close_gate)
    await manager.start(
        _key(thread="t1"),
        backend_factory=lambda _l: b1,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=60,
    )
    close_task = asyncio.create_task(manager.close(_key(thread="t1")))
    await close_started.wait()

    contender = FakeComputerBackend(name="remote_cua", target_id="http://box:3211")
    with pytest.raises(ComputerError) as exc_busy:
        await manager.start(
            _key(thread="t2"),
            backend_factory=lambda _l: contender,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
        )
    assert exc_busy.value.code is ComputerErrorCode.CAPACITY_EXHAUSTED
    assert contender.opened is False

    close_gate.set()
    await close_task

    # Once close completes, the target is free again
    exp_started = asyncio.Event()
    exp_gate = asyncio.Event()
    b2 = _make_blocking_close_backend(exp_started, exp_gate)
    await manager.start(
        _key(thread="t2"),
        backend_factory=lambda _l: b2,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=10,
        idle_timeout_seconds=60,
    )

    # Case 2: expiry-triggered background close in flight blocks another thread
    clock.advance(20)
    assert manager.peek(_key(thread="t2")) is None
    await exp_started.wait()

    contender2 = FakeComputerBackend(name="remote_cua", target_id="http://box:3211")
    with pytest.raises(ComputerError) as exc_busy2:
        await manager.start(
            _key(thread="t3"),
            backend_factory=lambda _l: contender2,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
        )
    assert exc_busy2.value.code is ComputerErrorCode.CAPACITY_EXHAUSTED
    assert contender2.opened is False

    exp_gate.set()
    await asyncio.gather(*list(manager._cleanup_tasks))

    b3 = FakeComputerBackend(name="remote_cua", target_id="http://box:3211")
    session3, renewed3 = await manager.start(
        _key(thread="t3"),
        backend_factory=lambda _l: b3,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=60,
    )
    assert renewed3 is False
    assert session3.backend is b3
    await manager.close_all()


@pytest.mark.asyncio
async def test_b2_target_id_change_reopens_instead_of_in_place_renewal():
    manager = ComputerSessionManager()
    key = _key(thread="t1")
    b1 = FakeComputerBackend(name="remote_cua", target_id="https://desktop-a.internal:3211")
    b2 = FakeComputerBackend(name="remote_cua", target_id="https://desktop-b.internal:3211")

    s1, renewed1 = await manager.start(
        key,
        backend_factory=lambda _l: b1,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=60,
        target_id="https://desktop-a.internal:3211",
    )
    assert renewed1 is False
    assert s1.backend is b1

    s2, renewed2 = await manager.start(
        key,
        backend_factory=lambda _l: b2,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=120,
        idle_timeout_seconds=60,
        target_id="https://desktop-b.internal:3211",
    )
    assert renewed2 is False
    assert s2.backend is b2
    assert b1.closed is True
    assert b2.opened is True
    await manager.close_all()


@pytest.mark.asyncio
async def test_f3_close_thread_revokes_in_flight_replacement_during_old_close():
    manager = ComputerSessionManager()
    key = _key(user="u1", thread="t1", inc="inc1")
    close_started = asyncio.Event()
    close_gate = asyncio.Event()

    class _BlockingCloseBackend(FakeComputerBackend):
        async def close(self) -> None:
            close_started.set()
            await close_gate.wait()
            await super().close()

    old_backend = _BlockingCloseBackend(name="remote_cua", target_id="https://desktop-a.internal:3211")
    new_backend = FakeComputerBackend(name="remote_cua", target_id="https://desktop-b.internal:3211")

    await manager.start(
        key,
        backend_factory=lambda _l: old_backend,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=60,
        target_id="https://desktop-a.internal:3211",
    )

    replace_task = asyncio.create_task(
        manager.start(
            key,
            backend_factory=lambda _l: new_backend,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
            target_id="https://desktop-b.internal:3211",
        )
    )
    await close_started.wait()

    revoked_count = await manager.close_thread(user_id="u1", thread_id="t1")
    assert revoked_count == 1

    close_gate.set()
    with pytest.raises(ComputerError) as exc_info:
        await replace_task
    assert exc_info.value.code is ComputerErrorCode.NO_SESSION
    assert old_backend.closed is True
    assert new_backend.opened is False
    assert manager.peek(key) is None
    assert manager._replacing == {}
    assert manager._opening_targets == set()


@pytest.mark.asyncio
async def test_f2_touch_refreshes_last_used_and_rejects_expired_or_mismatched():
    clock = _ManualClock(1000.0)
    manager = ComputerSessionManager(clock=clock)
    key = _key(thread="t-touch")
    backend = FakeComputerBackend(name="remote_cua", target_id="https://desktop-touch.internal:3211")

    session, _ = await manager.start(
        key,
        backend_factory=lambda _l: backend,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=600,
        idle_timeout_seconds=30,
    )
    other_session = object()

    clock.advance(20.0)
    assert manager.touch(key, other_session) is False  # type: ignore[arg-type]
    assert session.last_used == 1000.0

    assert manager.touch(key, session) is True
    assert session.last_used == 1020.0

    # Past original idle expiry (1030.0) but within refreshed expiry (1050.0)
    clock.advance(20.0)
    assert manager.peek(key) is session

    # Past refreshed idle expiry (1050.0)
    clock.advance(35.0)
    assert manager.touch(key, session) is False
    await manager.close_all()
