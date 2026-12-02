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
