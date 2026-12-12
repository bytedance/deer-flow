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
    view = manager.injection_view(key, ["obs_b"])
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
    manager = ComputerSessionManager(shutdown_wait_timeout_seconds=0.05)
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
    manager = ComputerSessionManager(clock=clock, close_wait_timeout_seconds=0.05)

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
@pytest.mark.parametrize(
    "replacement_target",
    ["https://desktop-a.internal:3211", "https://desktop-b.internal:3211"],
    ids=["same-target-renewal", "endpoint-replacement"],
)
async def test_cancelled_start_keeps_old_backend_close_tracked(replacement_target: str):
    manager = ComputerSessionManager(close_wait_timeout_seconds=0.01)
    key = _key(thread="t1")
    old_target = "https://desktop-a.internal:3211"
    close_started = asyncio.Event()
    close_gate = asyncio.Event()

    class _BlockingCloseBackend(FakeComputerBackend):
        @property
        def supports_in_place_renewal(self) -> bool:
            return False

        async def close(self) -> None:
            close_started.set()
            await close_gate.wait()
            await super().close()

    old_backend = _BlockingCloseBackend(name="remote_cua", target_id=old_target)
    await manager.start(
        key,
        backend_factory=lambda _lease: old_backend,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=60,
        target_id=old_target,
    )

    replacement = FakeComputerBackend(name="remote_cua", target_id=replacement_target)
    start_task = asyncio.create_task(
        manager.start(
            key,
            backend_factory=lambda _lease: replacement,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
            target_id=replacement_target,
        )
    )
    contender = FakeComputerBackend(name="remote_cua", target_id=old_target)
    try:
        await asyncio.wait_for(close_started.wait(), timeout=2.0)
        start_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start_task

        with pytest.raises(ComputerError) as exc_info:
            await manager.start(
                _key(thread="t2"),
                backend_factory=lambda _lease: contender,
                backend_name="remote_cua",
                scope=ComputerScope.FULL,
                ttl_seconds=60,
                idle_timeout_seconds=60,
                target_id=old_target,
            )
        assert exc_info.value.code is ComputerErrorCode.CAPACITY_EXHAUSTED
        assert contender.opened is False
        assert old_backend.closed is False
    finally:
        close_gate.set()
        if not start_task.done():
            start_task.cancel()
        await asyncio.gather(start_task, *list(manager._cleanup_tasks), return_exceptions=True)

    assert old_backend.closed is True
    assert manager._closing_targets == {}
    await manager.close_all()


@pytest.mark.asyncio
async def test_f3_close_thread_revokes_in_flight_replacement_during_old_close():
    manager = ComputerSessionManager(shutdown_wait_timeout_seconds=0.05)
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


@pytest.mark.asyncio
async def test_p1_3_reopen_after_expiry_waits_for_multi_tick_background_close():
    clock = _ManualClock(100.0)
    manager = ComputerSessionManager(clock=clock, close_wait_timeout_seconds=2.0)
    key = _key(thread="t-reopen")

    class _MultiTickCloseBackend(FakeComputerBackend):
        async def close(self) -> None:
            for _ in range(5):
                await asyncio.sleep(0)
            await asyncio.sleep(0.02)
            await super().close()

    # Case 1: require() pops the expired session first, then start() reopens on the same target.
    first = _MultiTickCloseBackend(name="remote_cua", target_id="http://box:3211")
    await manager.start(
        key,
        backend_factory=lambda _l: first,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=10,
        idle_timeout_seconds=60,
    )
    clock.advance(11)
    with pytest.raises(ComputerError) as exc_info:
        manager.require(key)
    assert exc_info.value.code is ComputerErrorCode.LEASE_EXPIRED
    assert first.closed is False

    second = _MultiTickCloseBackend(name="remote_cua", target_id="http://box:3211")
    session2, renewed2 = await manager.start(
        key,
        backend_factory=lambda _l: second,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=10,
        idle_timeout_seconds=60,
    )
    assert renewed2 is False
    assert session2.backend is second
    assert first.closed is True
    assert second.opened is True

    # Case 2: start() itself pops the expired session while close() takes multiple async ticks.
    clock.advance(11)
    third = FakeComputerBackend(name="remote_cua", target_id="http://box:3211")
    session3, renewed3 = await manager.start(
        key,
        backend_factory=lambda _l: third,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=60,
        target_id="http://box:3211",
    )
    assert renewed3 is False
    assert session3.backend is third
    assert second.closed is True
    assert third.opened is True
    await manager.close_all()


@pytest.mark.asyncio
async def test_active_expiry_timer_closes_abandoned_session_on_ttl_and_idle():
    manager = ComputerSessionManager()

    def _make_signaling_backend(target_id: str, closed_event: asyncio.Event) -> FakeComputerBackend:
        class _SignalingCloseBackend(FakeComputerBackend):
            async def close(self) -> None:
                await super().close()
                closed_event.set()

        return _SignalingCloseBackend(name="remote_cua", target_id=target_id)

    # Case 1: TTL expiry with no viewer and no subsequent tool calls.
    ttl_closed = asyncio.Event()
    ttl_backend = _make_signaling_backend("http://ttl-box:3211", ttl_closed)
    ttl_key = _key(thread="t-ttl-abandoned")
    ttl_session, _ = await manager.start(
        ttl_key,
        backend_factory=lambda _l: ttl_backend,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=0.04,
        idle_timeout_seconds=10.0,
    )
    ttl_session.takeover_reason = "Waiting for user"
    ttl_session.record(
        StoredObservation(
            snapshot_id="obs_ttl",
            tool_call_id="tc_ttl",
            kind="window",
            text="abandoned screen",
            truncated=False,
            frame=Frame(data=b"PNG", mime_type="image/png", width=10, height=10),
            window_id=1,
            backend_ref="ref-1",
            epoch=0,
            created_at=1.0,
        )
    )

    await asyncio.wait_for(ttl_closed.wait(), timeout=2.0)
    await asyncio.sleep(0)
    assert ttl_backend.closed is True
    assert ttl_session.window_snapshot is None
    assert ttl_session.window_list is None
    assert list(ttl_session.frames) == []
    assert ttl_session.takeover_reason is None
    assert ttl_key not in manager._sessions
    assert ttl_key not in manager._expiry_timers
    assert manager._closing_targets == {}

    # Case 2: Idle expiry with longer TTL and no subsequent tool calls.
    idle_closed = asyncio.Event()
    idle_backend = _make_signaling_backend("http://idle-box:3211", idle_closed)
    idle_key = _key(thread="t-idle-abandoned")
    await manager.start(
        idle_key,
        backend_factory=lambda _l: idle_backend,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=10.0,
        idle_timeout_seconds=0.04,
    )

    await asyncio.wait_for(idle_closed.wait(), timeout=2.0)
    await asyncio.sleep(0)
    assert idle_backend.closed is True
    assert idle_key not in manager._sessions
    assert idle_key not in manager._expiry_timers
    await manager.close_all()


@pytest.mark.asyncio
async def test_active_expiry_timer_reschedules_on_touch_and_lease_renewal():
    manager = ComputerSessionManager()

    def _make_signaling_backend(target_id: str, closed_event: asyncio.Event) -> FakeComputerBackend:
        class _SignalingCloseBackend(FakeComputerBackend):
            async def close(self) -> None:
                await super().close()
                closed_event.set()

        return _SignalingCloseBackend(name="remote_cua", target_id=target_id)

    # Case 1: touch() pushes out idle expiry past the original deadline.
    touch_closed = asyncio.Event()
    touch_backend = _make_signaling_backend("http://touch-timer:3211", touch_closed)
    touch_key = _key(thread="t-touch-timer")
    touch_session, _ = await manager.start(
        touch_key,
        backend_factory=lambda _l: touch_backend,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=5.0,
        idle_timeout_seconds=0.1,
    )
    await asyncio.sleep(0.05)
    assert manager.touch(touch_key, touch_session) is True

    # Past original 0.1s deadline (~0.11s elapsed), still within refreshed ~0.15s deadline.
    await asyncio.sleep(0.06)
    assert touch_backend.closed is False
    assert manager.peek(touch_key) is touch_session

    await asyncio.wait_for(touch_closed.wait(), timeout=2.0)
    assert touch_backend.closed is True
    assert touch_key not in manager._sessions

    # Case 2: in-place lease renewal via start() pushes out TTL past the original deadline.
    renew_closed = asyncio.Event()
    renew_backend = _make_signaling_backend("http://renew-timer:3211", renew_closed)
    renew_key = _key(thread="t-renew-timer")
    renew_session, _ = await manager.start(
        renew_key,
        backend_factory=lambda _l: renew_backend,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=0.1,
        idle_timeout_seconds=5.0,
    )
    await asyncio.sleep(0.05)
    renewed_session, renewed = await manager.start(
        renew_key,
        backend_factory=lambda _l: FakeComputerBackend(name="remote_cua", target_id="http://renew-timer:3211"),
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=0.12,
        idle_timeout_seconds=5.0,
    )
    assert renewed is True
    assert renewed_session is renew_session

    # Past original 0.1s TTL (~0.11s elapsed), still within renewed ~0.17s TTL.
    await asyncio.sleep(0.06)
    assert renew_backend.closed is False
    assert manager.peek(renew_key) is renew_session

    await asyncio.wait_for(renew_closed.wait(), timeout=2.0)
    assert renew_backend.closed is True
    assert renew_key not in manager._sessions
    await manager.close_all()


@pytest.mark.asyncio
async def test_p2_14_close_thread_and_close_all_await_in_flight_open_replace_and_closes():
    clock = _ManualClock(500.0)
    manager = ComputerSessionManager(clock=clock, shutdown_wait_timeout_seconds=2.0)

    # Part 1: close_thread() waits for in-flight open + its revocation close before returning.
    open_entered = asyncio.Event()
    open_release = asyncio.Event()
    close_entered = asyncio.Event()
    close_release = asyncio.Event()

    class _GatedOpenCloseBackend(FakeComputerBackend):
        async def open(self) -> None:
            open_entered.set()
            await open_release.wait()
            await super().open()

        async def close(self) -> None:
            close_entered.set()
            await close_release.wait()
            await super().close()

    key_open = _key(user="u1", thread="t-open", inc="i1")
    b_open = _GatedOpenCloseBackend(name="remote_cua", target_id="http://open-gate:3211")
    start_task = asyncio.create_task(
        manager.start(
            key_open,
            backend_factory=lambda _l: b_open,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
        )
    )
    await open_entered.wait()

    close_thread_task = asyncio.create_task(manager.close_thread(user_id="u1", thread_id="t-open"))
    await asyncio.sleep(0.02)
    assert close_thread_task.done() is False

    open_release.set()
    await close_entered.wait()
    assert close_thread_task.done() is False

    close_release.set()
    closed_count = await asyncio.wait_for(close_thread_task, timeout=2.0)
    assert closed_count == 1
    assert b_open.closed is True
    with pytest.raises(ComputerError) as exc_open:
        await start_task
    assert exc_open.value.code is ComputerErrorCode.NO_SESSION
    assert manager._opening == {}
    assert manager._closing_targets == {}

    # Part 2: close_all() waits concurrently for in-flight open, in-flight replacement, and background expiry close.
    rep_close_entered = asyncio.Event()
    rep_close_release = asyncio.Event()
    exp_close_entered = asyncio.Event()
    exp_close_release = asyncio.Event()
    open2_entered = asyncio.Event()
    open2_release = asyncio.Event()

    class _GatedCloseOnlyBackend(FakeComputerBackend):
        def __init__(self, *, entered: asyncio.Event, release: asyncio.Event, **kwargs) -> None:
            super().__init__(**kwargs)
            self._entered = entered
            self._release = release

        async def close(self) -> None:
            self._entered.set()
            await self._release.wait()
            await super().close()

    class _GatedOpenOnlyBackend(FakeComputerBackend):
        async def open(self) -> None:
            open2_entered.set()
            await open2_release.wait()
            await super().open()

    # (a) Start + expire a session to create an in-flight background close task.
    b_exp = _GatedCloseOnlyBackend(entered=exp_close_entered, release=exp_close_release, name="remote_cua", target_id="http://exp:3211")
    key_exp = _key(user="u2", thread="t-exp", inc="i1")
    await manager.start(
        key_exp,
        backend_factory=lambda _l: b_exp,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=10,
        idle_timeout_seconds=60,
    )
    clock.advance(15)
    assert manager.peek(key_exp) is None
    await exp_close_entered.wait()

    # (b) Start + begin replacing a session to create an in-flight _replacing op.
    b_rep_old = _GatedCloseOnlyBackend(entered=rep_close_entered, release=rep_close_release, name="remote_cua", target_id="http://rep-a:3211")
    b_rep_new = FakeComputerBackend(name="remote_cua", target_id="http://rep-b:3211")
    key_rep = _key(user="u2", thread="t-rep", inc="i1")
    await manager.start(
        key_rep,
        backend_factory=lambda _l: b_rep_old,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=600,
        idle_timeout_seconds=600,
        target_id="http://rep-a:3211",
    )
    replace_task = asyncio.create_task(
        manager.start(
            key_rep,
            backend_factory=lambda _l: b_rep_new,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=600,
            idle_timeout_seconds=600,
            target_id="http://rep-b:3211",
        )
    )
    await rep_close_entered.wait()

    # (c) Start a blocked open to create an in-flight _opening op.
    b_open2 = _GatedOpenOnlyBackend(name="remote_cua", target_id="http://open2:3211")
    key_open2 = _key(user="u2", thread="t-open2", inc="i1")
    open2_task = asyncio.create_task(
        manager.start(
            key_open2,
            backend_factory=lambda _l: b_open2,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=600,
            idle_timeout_seconds=600,
        )
    )
    await open2_entered.wait()

    close_all_task = asyncio.create_task(manager.close_all())
    await asyncio.sleep(0.02)
    assert close_all_task.done() is False

    exp_close_release.set()
    rep_close_release.set()
    open2_release.set()

    total_closed = await asyncio.wait_for(close_all_task, timeout=2.0)
    assert total_closed == 2
    assert b_exp.closed is True
    assert b_rep_old.closed is True
    assert b_rep_new.opened is False
    assert b_open2.closed is True

    with pytest.raises(ComputerError) as exc_rep:
        await replace_task
    assert exc_rep.value.code is ComputerErrorCode.NO_SESSION
    with pytest.raises(ComputerError) as exc_open2:
        await open2_task
    assert exc_open2.value.code is ComputerErrorCode.NO_SESSION

    await asyncio.sleep(0)
    assert manager._sessions == {}
    assert manager._opening == {}
    assert manager._replacing == {}
    assert manager._closing_targets == {}
    assert manager._closing_tasks == {}
    assert manager._expiry_timers == {}


@pytest.mark.asyncio
async def test_injection_view_binds_window_snapshot_once_against_concurrent_clear(monkeypatch):
    manager = ComputerSessionManager()
    key = _key(thread="t-race")
    session, _ = await manager.start(
        key,
        backend_factory=lambda _l: FakeComputerBackend(name="remote_cua", target_id="http://race:3211"),
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=60,
    )
    obs = StoredObservation(
        snapshot_id="obs_race",
        tool_call_id="tc_race",
        kind="window",
        text="visible window",
        truncated=False,
        frame=Frame(data=b"FRAME", mime_type="image/png", width=20, height=20),
        window_id=1,
        backend_ref="s1",
        epoch=0,
        created_at=1.0,
    )
    session.record(obs)

    # Simulate clear_observations() clearing window_snapshot immediately after the first attribute read.
    class _ClearingSessionProxy:
        def __init__(self, inner) -> None:
            self._inner = inner
            self.snapshot_reads = 0

        @property
        def controller(self):
            return self._inner.controller

        @property
        def window_list(self):
            return self._inner.window_list

        @property
        def window_snapshot(self):
            self.snapshot_reads += 1
            if self.snapshot_reads == 1:
                return self._inner.window_snapshot
            self._inner.clear_observations()
            return None

        @property
        def frames(self):
            return self._inner.frames

    proxy = _ClearingSessionProxy(session)
    monkeypatch.setattr(manager, "peek", lambda _key: proxy)

    view = manager.injection_view(key, ["obs_race"])
    assert view is not None
    assert proxy.snapshot_reads == 1
    assert view.texts == (obs,)
    assert view.current_frame == obs
    assert view.previous_frame is None
    await manager.close_all()


@pytest.mark.asyncio
async def test_start_rejects_lease_expired_during_open_and_closes_backend():
    clock = _ManualClock(100.0)
    manager = ComputerSessionManager(clock=clock)
    key = _key(thread="t-slow-open-expired")

    class _SlowOpenBackend(FakeComputerBackend):
        def __init__(self, advance_seconds: float, **kwargs) -> None:
            super().__init__(**kwargs)
            self._advance_seconds = advance_seconds

        async def open(self) -> None:
            clock.advance(self._advance_seconds)
            await super().open()

    expired_backend = _SlowOpenBackend(61.0, name="remote_cua", target_id="http://slow-open:3211")
    with pytest.raises(ComputerError) as exc_info:
        await manager.start(
            key,
            backend_factory=lambda _l: expired_backend,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
        )
    assert exc_info.value.code is ComputerErrorCode.LEASE_EXPIRED
    assert expired_backend.closed is True
    assert manager.peek(key) is None
    assert manager._opening == {}
    assert manager._closing_targets == {}

    # Target must be free again for a fresh session with a partial open delay.
    healthy_backend = _SlowOpenBackend(15.0, name="remote_cua", target_id="http://slow-open:3211")
    session, renewed = await manager.start(
        key,
        backend_factory=lambda _l: healthy_backend,
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=60,
    )
    assert renewed is False
    assert session.last_used == 176.0
    assert session.lease.expires_at - session.last_used == 45.0
    await manager.close_all()


@pytest.mark.asyncio
async def test_record_observation_rejects_detached_and_expired_sessions():
    clock = _ManualClock(100.0)
    manager = ComputerSessionManager(clock=clock)
    key = _key(thread="t-record-obs")
    session, _ = await manager.start(
        key,
        backend_factory=lambda _l: FakeComputerBackend(name="remote_cua", target_id="http://record:3211"),
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=60,
    )
    obs_expired = StoredObservation(
        snapshot_id="obs_expired",
        tool_call_id="tc_exp",
        kind="window",
        text="stale screen",
        truncated=False,
        frame=Frame(data=b"PNG", mime_type="image/png"),
        window_id=1,
        backend_ref="s1",
        epoch=0,
        created_at=165.0,
    )
    clock.advance(65.0)
    with pytest.raises(ComputerError) as exc_info:
        manager.record_observation(key, session, obs_expired)
    assert exc_info.value.code is ComputerErrorCode.LEASE_EXPIRED
    assert session.window_snapshot is None
    assert list(session.frames) == []
    await manager.close_all()

    session2, _ = await manager.start(
        key,
        backend_factory=lambda _l: FakeComputerBackend(name="remote_cua", target_id="http://record:3211"),
        backend_name="remote_cua",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=60,
    )
    await manager.close(key)
    obs_closed = StoredObservation(
        snapshot_id="obs_closed",
        tool_call_id="tc_closed",
        kind="window",
        text="closed screen",
        truncated=False,
        frame=Frame(data=b"PNG2", mime_type="image/png"),
        window_id=1,
        backend_ref="s2",
        epoch=0,
        created_at=170.0,
    )
    with pytest.raises(ComputerError) as exc_info:
        manager.record_observation(key, session2, obs_closed)
    assert exc_info.value.code is ComputerErrorCode.NO_SESSION
    assert session2.window_snapshot is None
    assert list(session2.frames) == []


@pytest.mark.asyncio
async def test_cancelled_start_during_failed_open_keeps_backend_close_tracked():
    manager = ComputerSessionManager(close_wait_timeout_seconds=0.01)
    key = _key(thread="t-failed-open-cancel")
    target_id = "https://desktop-failed-open.internal:3211"
    close_started = asyncio.Event()
    close_gate = asyncio.Event()
    close_cancelled = False

    class _FailingOpenBlockingCloseBackend(FakeComputerBackend):
        async def open(self) -> None:
            raise RuntimeError("open boom")

        async def close(self) -> None:
            nonlocal close_cancelled
            close_started.set()
            try:
                await close_gate.wait()
            except asyncio.CancelledError:
                close_cancelled = True
                raise
            await super().close()

    backend = _FailingOpenBlockingCloseBackend(name="remote_cua", target_id=target_id)
    start_task = asyncio.create_task(
        manager.start(
            key,
            backend_factory=lambda _lease: backend,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
            target_id=target_id,
        )
    )
    contender = FakeComputerBackend(name="remote_cua", target_id=target_id)
    try:
        await asyncio.wait_for(close_started.wait(), timeout=2.0)
        start_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start_task

        assert close_cancelled is False
        assert backend.closed is False
        assert len(manager._cleanup_tasks) == 1

        with pytest.raises(ComputerError) as exc_info:
            await manager.start(
                _key(thread="t-failed-open-contender"),
                backend_factory=lambda _lease: contender,
                backend_name="remote_cua",
                scope=ComputerScope.FULL,
                ttl_seconds=60,
                idle_timeout_seconds=60,
                target_id=target_id,
            )
        assert exc_info.value.code is ComputerErrorCode.CAPACITY_EXHAUSTED
        assert contender.opened is False
    finally:
        close_gate.set()
        if not start_task.done():
            start_task.cancel()
        await asyncio.wait_for(
            asyncio.gather(start_task, *list(manager._cleanup_tasks), return_exceptions=True),
            timeout=2.0,
        )

    assert close_cancelled is False
    assert backend.closed is True
    assert manager._closing_targets == {}
    await manager.close_all()


@pytest.mark.asyncio
async def test_cancelled_start_during_expired_open_keeps_backend_close_tracked():
    clock = _ManualClock(100.0)
    manager = ComputerSessionManager(clock=clock, close_wait_timeout_seconds=0.01)
    key = _key(thread="t-expired-open-cancel")
    target_id = "https://desktop-expired-open.internal:3211"
    close_started = asyncio.Event()
    close_gate = asyncio.Event()
    close_cancelled = False

    class _ExpiredOpenBlockingCloseBackend(FakeComputerBackend):
        async def open(self) -> None:
            clock.advance(61.0)
            await super().open()

        async def close(self) -> None:
            nonlocal close_cancelled
            close_started.set()
            try:
                await close_gate.wait()
            except asyncio.CancelledError:
                close_cancelled = True
                raise
            await super().close()

    backend = _ExpiredOpenBlockingCloseBackend(name="remote_cua", target_id=target_id)
    start_task = asyncio.create_task(
        manager.start(
            key,
            backend_factory=lambda _lease: backend,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
            target_id=target_id,
        )
    )
    contender = FakeComputerBackend(name="remote_cua", target_id=target_id)
    try:
        await asyncio.wait_for(close_started.wait(), timeout=2.0)
        start_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start_task

        assert close_cancelled is False
        assert backend.closed is False
        assert len(manager._cleanup_tasks) == 1

        with pytest.raises(ComputerError) as exc_info:
            await manager.start(
                _key(thread="t-expired-open-contender"),
                backend_factory=lambda _lease: contender,
                backend_name="remote_cua",
                scope=ComputerScope.FULL,
                ttl_seconds=60,
                idle_timeout_seconds=60,
                target_id=target_id,
            )
        assert exc_info.value.code is ComputerErrorCode.CAPACITY_EXHAUSTED
        assert contender.opened is False
    finally:
        close_gate.set()
        if not start_task.done():
            start_task.cancel()
        await asyncio.wait_for(
            asyncio.gather(start_task, *list(manager._cleanup_tasks), return_exceptions=True),
            timeout=2.0,
        )

    assert close_cancelled is False
    assert backend.closed is True
    assert manager._closing_targets == {}
    await manager.close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("close_mode", ["close", "close_thread"])
async def test_close_waits_for_shielded_revoked_open_teardown_after_start_cancel(close_mode: str, monkeypatch: pytest.MonkeyPatch):
    manager = ComputerSessionManager(close_wait_timeout_seconds=0.01, shutdown_wait_timeout_seconds=2.0)
    key = _key(user="u1", thread=f"t-revoked-open-cancel-{close_mode}")
    target_id = f"https://desktop-revoked-open-{close_mode}.internal:3211"
    open_started = asyncio.Event()
    open_gate = asyncio.Event()
    close_started = asyncio.Event()
    close_gate = asyncio.Event()
    shutdown_waiting_on_op = asyncio.Event()
    follow_up_collected = asyncio.Event()
    close_cancelled = False

    class _GatedOpenAndCloseBackend(FakeComputerBackend):
        async def open(self) -> None:
            open_started.set()
            await open_gate.wait()
            await super().open()

        async def close(self) -> None:
            nonlocal close_cancelled
            close_started.set()
            try:
                await close_gate.wait()
            except asyncio.CancelledError:
                close_cancelled = True
                raise
            await super().close()

    backend = _GatedOpenAndCloseBackend(name="remote_cua", target_id=target_id)
    start_task = asyncio.create_task(
        manager.start(
            key,
            backend_factory=lambda _lease: backend,
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=60,
            idle_timeout_seconds=60,
            target_id=target_id,
        )
    )
    close_task: asyncio.Task[object] | None = None
    try:
        await asyncio.wait_for(open_started.wait(), timeout=2.0)
        op = manager._opening[target_id]
        orig_wait_done = op.wait_done

        async def _observed_wait_done() -> None:
            shutdown_waiting_on_op.set()
            await orig_wait_done()

        monkeypatch.setattr(op, "wait_done", _observed_wait_done)

        collect_attr = "_collect_key_closing_tasks_locked" if close_mode == "close" else "_collect_thread_closing_tasks_locked"
        orig_collect = getattr(manager, collect_attr)

        def _observed_collect(*args, **kwargs):
            tasks = orig_collect(*args, **kwargs)
            if op.is_done:
                follow_up_collected.set()
            return tasks

        monkeypatch.setattr(manager, collect_attr, _observed_collect)

        if close_mode == "close":
            close_task = asyncio.create_task(manager.close(key))
        else:
            close_task = asyncio.create_task(manager.close_thread(user_id=key.user_id, thread_id=key.thread_id))

        await asyncio.wait_for(shutdown_waiting_on_op.wait(), timeout=2.0)
        assert op.revoked is True

        open_gate.set()
        await asyncio.wait_for(close_started.wait(), timeout=2.0)

        # Cancel start() while it is closing the revoked backend.
        start_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start_task

        # Wait for shutdown to observe op.mark_done() and collect the follow-up close task;
        # close/close_thread must still remain blocked while close_gate holds backend.close().
        await asyncio.wait_for(follow_up_collected.wait(), timeout=2.0)
        assert close_cancelled is False
        assert backend.closed is False
        assert close_task.done() is False

        close_gate.set()
        closed = await asyncio.wait_for(close_task, timeout=2.0)
        assert closed == (True if close_mode == "close" else 1)
    finally:
        open_gate.set()
        close_gate.set()
        if not start_task.done():
            start_task.cancel()
        if close_task is not None and not close_task.done():
            close_task.cancel()
        await asyncio.wait_for(
            asyncio.gather(
                start_task,
                *([close_task] if close_task is not None else []),
                *list(manager._cleanup_tasks),
                return_exceptions=True,
            ),
            timeout=2.0,
        )

    assert close_cancelled is False
    assert backend.closed is True
    assert manager._closing_targets == {}
    await manager.close_all()
