"""An established subscriber must not idle forever after retained data is deleted."""

import asyncio
import json

import anyio
import httpx
import pytest
from _router_auth_helpers import make_authed_test_app
from test_stream_bridge import REDIS_TEST_URL, _DelayedBlockingReadRedis, _FakeRedis, requires_redis

from app.gateway.routers import thread_runs
from deerflow.runtime import (
    ORPHAN_RECOVERY_STOP_REASON,
    RunManager,
    RunRecord,
    RunStatus,
    StreamEvent,
    StreamGap,
)
from deerflow.runtime.stream_bridge.base import END_SENTINEL, HEARTBEAT_SENTINEL
from deerflow.runtime.stream_bridge.redis import RedisStreamBridge


class _ConnectedRequest:
    """A live client whose body was read: ``receive`` blocks until disconnect."""

    headers = {}

    async def is_disconnected(self):
        return False

    async def receive(self):
        await asyncio.Event().wait()


class _AfterFirstEntryBridge:
    """Proxy that awaits *hook* once, when the consumer asks for the second entry."""

    def __init__(self, bridge, hook):
        self._bridge = bridge
        self._hook = hook

    def __getattr__(self, name):
        return getattr(self._bridge, name)

    def subscribe(self, run_id, **kwargs):
        async def _entries():
            hooked = False
            async for entry in self._bridge.subscribe(run_id, **kwargs):
                yield entry
                if not hooked:
                    hooked = True
                    await self._hook()

        return _entries()


class _ProducerLeaseBridge:
    """Retained stream with a controlled cross-process producer state."""

    producer_lease_recovery_enabled = True

    def __init__(self, state="expired"):
        self.state = state
        self.expired_producer_cleanup_calls: list[str] = []

    async def stream_exists(self, run_id):
        return True

    async def producer_lease_state(self, run_id):
        return self.state

    async def cleanup_expired_producer(self, run_id):
        self.expired_producer_cleanup_calls.append(run_id)
        return self.state == "expired"

    async def subscribe(self, run_id, *, last_event_id=None):
        yield HEARTBEAT_SENTINEL
        yield HEARTBEAT_SENTINEL
        await asyncio.Event().wait()


class _TailAfterExpiredHeartbeatBridge(_ProducerLeaseBridge):
    def __init__(self):
        super().__init__("expired")
        self.tail_consumed = asyncio.Event()

    async def subscribe(self, run_id, *, last_event_id=None):
        yield HEARTBEAT_SENTINEL
        yield StreamEvent(id="2-0", event="values", data={"tail": True})
        self.tail_consumed.set()
        yield END_SENTINEL


class _ReactivatedProducerBridge(_ProducerLeaseBridge):
    async def cleanup_expired_producer(self, run_id):
        self.expired_producer_cleanup_calls.append(run_id)
        self.state = "active"
        return False


class _FailingProducerCleanupBridge(_ProducerLeaseBridge):
    async def cleanup_expired_producer(self, run_id):
        self.expired_producer_cleanup_calls.append(run_id)
        raise TimeoutError("producer cleanup unavailable")


class _MissingActiveProducerBridge(_ProducerLeaseBridge):
    def __init__(self):
        super().__init__("active")

    async def stream_exists(self, run_id):
        return False


class _MissingThenTailBridge(_TailAfterExpiredHeartbeatBridge):
    def __init__(self):
        super().__init__()
        self.exists_calls = 0

    async def stream_exists(self, run_id):
        self.exists_calls += 1
        return self.exists_calls > 1

    async def subscribe(self, run_id, *, last_event_id=None):
        yield StreamEvent(id="2-0", event="values", data={"tail": True})
        self.tail_consumed.set()
        yield END_SENTINEL


class _DelayedEmptyBlockingReadRedis:
    def __init__(self, redis) -> None:
        self._delegate = redis
        self.empty_read_captured = asyncio.Event()
        self.release_empty_read = asyncio.Event()
        self.fail_next_exists = False
        self.injected_exists_failures = 0
        self._delayed_once = False

    def __getattr__(self, name):
        return getattr(self._delegate, name)

    async def xread(self, streams, count=None, block=None):
        response = await self._delegate.xread(streams, count=count, block=block)
        if block is not None and not response and not self._delayed_once:
            self._delayed_once = True
            self.empty_read_captured.set()
            await self.release_empty_read.wait()
        return response

    async def exists(self, *args):
        if self.fail_next_exists:
            self.fail_next_exists = False
            self.injected_exists_failures += 1
            raise TimeoutError("injected reconnect EXISTS timeout")
        return await self._delegate.exists(*args)


@pytest.fixture
async def cleanup_bridge(request):
    real = request.param == "redis"
    bridge = RedisStreamBridge(
        redis_url=REDIS_TEST_URL if real else "redis://fake",
        key_prefix="test-cleanup-gap",
        heartbeat_interval=0.01,
        client=None if real else _FakeRedis(),
    )
    try:
        yield bridge
    finally:
        await bridge.cleanup("cleanup-gap")
        await bridge.close()


BACKENDS = ["fake", pytest.param("redis", marks=[pytest.mark.integration, requires_redis])]


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_bridge", BACKENDS, indirect=True)
@pytest.mark.parametrize("consumed", [1, 64, 65])
async def test_deleted_observed_stream_reports_gap(cleanup_bridge, consumed):
    bridge = cleanup_bridge
    for index in range(130):
        await bridge.publish("cleanup-gap", "messages", {"index": index})
    await bridge.publish_end("cleanup-gap")
    stream = bridge.subscribe("cleanup-gap")
    try:
        cursor = None
        for _ in range(consumed):
            cursor = await anext(stream)
        await bridge.cleanup("cleanup-gap")
        # The already-fetched batch may drain, but the absent next batch is a gap.
        with anyio.fail_after(2):
            while True:
                entry = await anext(stream)
                assert entry is not HEARTBEAT_SENTINEL
                assert entry is not END_SENTINEL
                if isinstance(entry, StreamGap):
                    break
                cursor = entry
        assert entry == StreamGap(cursor.id, None, None)
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    finally:
        await stream.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_bridge", BACKENDS, indirect=True)
async def test_unpublished_stream_still_waits_for_its_producer(cleanup_bridge):
    bridge = cleanup_bridge
    stream = bridge.subscribe("cleanup-gap")
    try:
        with anyio.fail_after(2):
            assert await anext(stream) is HEARTBEAT_SENTINEL
            await bridge.publish("cleanup-gap", "messages", {"index": 0})
            await bridge.publish_end("cleanup-gap")
            entries = [entry async for entry in stream]
        assert entries[0].data == {"index": 0}
        assert entries[-1] is END_SENTINEL
    finally:
        await stream.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_bridge", BACKENDS, indirect=True)
async def test_deleted_stream_after_initial_wakeup_reports_gap(cleanup_bridge):
    bridge = cleanup_bridge
    delayed = _DelayedBlockingReadRedis(bridge._redis)
    bridge._redis = delayed
    stream = bridge.subscribe("cleanup-gap", heartbeat_interval=1)
    pending = asyncio.create_task(anext(stream))
    try:
        with anyio.fail_after(2):
            await delayed.blocking_read_started.wait()
            await bridge.publish("cleanup-gap", "messages", {"index": 0})
            await delayed.wake_response_captured.wait()
            await bridge.cleanup("cleanup-gap")
            delayed.release_wake_response.set()
            assert await pending == StreamGap(None, None, None)
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await stream.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_bridge", BACKENDS, indirect=True)
async def test_gateway_emits_recovery_gap_after_stream_cleanup(cleanup_bridge):
    from app.gateway.services import sse_consumer

    bridge = cleanup_bridge
    manager = RunManager()
    record = await manager.create("cleanup-gap-thread")
    run_id = record.run_id
    try:
        await manager.set_status(run_id, RunStatus.success)
        for index in range(70):
            await bridge.publish(run_id, "messages", {"index": index})
        await bridge.publish_end(run_id)
        stream = sse_consumer(bridge, record, _ConnectedRequest(), manager, apply_on_disconnect=False)
        try:
            assert (await anext(stream)).startswith("event: messages\n")
            await bridge.cleanup(run_id)
            with anyio.fail_after(2):
                frames = [frame async for frame in stream]
            assert frames[-1].startswith("event: gap\n")
            data = json.loads(frames[-1].split("data: ", 1)[1])
            assert data["recovery"] == "reload_durable_state"
            assert data["latest_available_event_id"] is None
            assert not any(frame.startswith("event: end\n") for frame in frames)
            assert record.status == RunStatus.success
        finally:
            await stream.aclose()
    finally:
        await bridge.cleanup(run_id)
        await manager.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_bridge", ["fake"], indirect=True)
@pytest.mark.parametrize("endpoint", ["join", "stream"])
async def test_redis_run_reconnect_after_cleanup_reports_gap(cleanup_bridge, endpoint, monkeypatch):
    bridge = cleanup_bridge
    manager = RunManager()
    record = await manager.create("cleanup-gap-thread")
    run_id = record.run_id
    path = f"/api/threads/{record.thread_id}/runs/{run_id}/{endpoint}"
    try:
        # Seed the cursor synchronously so a heartbeat cannot arrive first.
        await bridge.publish(run_id, "updates", "first")
        subscription = bridge.subscribe(run_id)
        try:
            cursor = (await anext(subscription)).id
        finally:
            await subscription.aclose()
        await bridge.publish(run_id, "messages", "second")
        await manager.set_status(run_id, RunStatus.success)
        await bridge.publish_end(run_id)

        # A completed run can replay retained events or report missing history.
        # Waiting for a new event would hang the reconnect.
        xread = bridge._redis.xread

        async def read_retained(streams, count=None, block=None):
            assert block is None, f"/{endpoint} attempted a blocking XREAD on a completed run"
            return await xread(streams, count=count, block=block)

        monkeypatch.setattr(bridge._redis, "xread", read_retained)
        app = make_authed_test_app()
        app.include_router(thread_runs.router)
        app.state.run_manager = manager
        app.state.stream_bridge = bridge
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            headers = {"Last-Event-ID": cursor}
            with anyio.fail_after(10):
                retained = await client.get(path, headers=headers)
                assert retained.status_code == 200
                assert [line for line in retained.text.splitlines() if line.startswith("event: ")] == ["event: messages", "event: end"]
                assert 'event: messages\ndata: "second"' in retained.text

                await bridge.cleanup(run_id)
                for no_cursor in ({}, {"Last-Event-ID": "malformed"}):
                    fresh = await client.get(path, headers=no_cursor)
                    assert fresh.status_code == 200
                    assert fresh.text == "event: end\ndata: null\n\n"

                expired = await client.get(path, headers=headers)
                assert expired.status_code == 200
                assert [line for line in expired.text.splitlines() if line.startswith("event: ")] == ["event: gap"]
                data = next(line.removeprefix("data: ") for line in expired.text.splitlines() if line.startswith("data: "))
                assert json.loads(data) == {
                    "code": "stream_replay_gap",
                    "run_id": run_id,
                    "requested_event_id": cursor,
                    "earliest_available_event_id": None,
                    "latest_available_event_id": None,
                    "recovery": "reload_durable_state",
                }
    finally:
        await bridge.cleanup(run_id)
        await manager.shutdown()


class _CleanupAfterExistsBridge:
    """Proxy that deletes the stream right after the Gateway's first existence check."""

    def __init__(self, bridge):
        self._bridge = bridge
        self.exists_calls = 0

    def __getattr__(self, name):
        return getattr(self._bridge, name)

    async def stream_exists(self, run_id):
        self.exists_calls += 1
        exists = await self._bridge.stream_exists(run_id)
        if self.exists_calls == 1:
            await self._bridge.cleanup(run_id)
        return exists


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_bridge", BACKENDS, indirect=True)
@pytest.mark.parametrize("endpoint", ["join", "stream"])
@pytest.mark.parametrize("with_cursor", [True, False])
async def test_cleanup_between_existence_check_and_first_read(cleanup_bridge, endpoint, with_cursor):
    bridge = cleanup_bridge
    manager = RunManager()
    record = await manager.create("cleanup-gap-thread")
    run_id = record.run_id
    path = f"/api/threads/{record.thread_id}/runs/{run_id}/{endpoint}"
    try:
        await bridge.publish(run_id, "updates", "first")
        subscription = bridge.subscribe(run_id)
        try:
            cursor = (await anext(subscription)).id
        finally:
            await subscription.aclose()
        await bridge.publish(run_id, "messages", "second")
        await manager.set_status(run_id, RunStatus.success)
        await bridge.publish_end(run_id)

        racing = _CleanupAfterExistsBridge(bridge)
        app = make_authed_test_app()
        app.include_router(thread_runs.router)
        app.state.run_manager = manager
        app.state.stream_bridge = racing
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with anyio.fail_after(2):
                response = await client.get(path, headers={"Last-Event-ID": cursor} if with_cursor else {})
        assert response.status_code == 200
        assert racing.exists_calls >= 2
        events = [line for line in response.text.splitlines() if line.startswith("event: ")]
        if with_cursor:
            assert events == ["event: gap"]
            data = next(line.removeprefix("data: ") for line in response.text.splitlines() if line.startswith("data: "))
            assert json.loads(data)["requested_event_id"] == cursor
        else:
            assert events == ["event: end"]
    finally:
        await bridge.cleanup(run_id)
        await manager.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_bridge", BACKENDS, indirect=True)
async def test_wait_completes_after_cleanup_between_existence_check_and_first_read(cleanup_bridge):
    from app.gateway.services import wait_for_run_completion

    manager = RunManager()
    record = await manager.create("cleanup-gap-thread")
    racing = _CleanupAfterExistsBridge(cleanup_bridge)
    try:
        await cleanup_bridge.publish(record.run_id, "messages", "last update")
        await manager.set_status(record.run_id, RunStatus.success)
        await cleanup_bridge.publish_end(record.run_id)

        with anyio.fail_after(2):
            assert await wait_for_run_completion(racing, record, _ConnectedRequest(), manager, apply_on_disconnect=False)
        assert racing.exists_calls >= 2
        assert not await cleanup_bridge.stream_exists(record.run_id)
    finally:
        await cleanup_bridge.cleanup(record.run_id)
        await manager.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_bridge", BACKENDS, indirect=True)
async def test_wait_rechecks_store_only_run_after_cleanup_before_first_read(cleanup_bridge, monkeypatch):
    from app.gateway.services import wait_for_run_completion
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    owner = RunManager(store=store, worker_id="owner")
    peer = RunManager(store=store, worker_id="peer")
    record = await owner.create_or_reject("cleanup-thread", idempotency_key="retry")
    subscribe = cleanup_bridge.subscribe

    async def finish_before_first_read(run_id, **kwargs):
        await owner.set_status(run_id, RunStatus.success)
        await cleanup_bridge.publish_end(run_id)
        await cleanup_bridge.cleanup(run_id)
        async for entry in subscribe(run_id, **kwargs):
            yield entry

    try:
        await owner.set_status(record.run_id, RunStatus.running)
        await cleanup_bridge.publish(record.run_id, "messages", "last update")
        retry = await peer.create_or_reject("cleanup-thread", idempotency_key="retry")
        assert retry.run_id == record.run_id and retry.store_only and retry.status == RunStatus.running
        monkeypatch.setattr(cleanup_bridge, "subscribe", finish_before_first_read)

        with anyio.fail_after(2):
            assert await wait_for_run_completion(cleanup_bridge, retry, _ConnectedRequest(), peer, apply_on_disconnect=False)
        assert record.status == RunStatus.success
        assert not await cleanup_bridge.stream_exists(record.run_id)
    finally:
        await cleanup_bridge.cleanup(record.run_id)
        await peer.shutdown()
        await owner.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_bridge", BACKENDS, indirect=True)
@pytest.mark.parametrize(
    ("emit_gap_on_missing_stream", "with_cursor"),
    [(False, False), (True, False), (False, True)],
)
async def test_sse_rechecks_store_only_run_after_cleanup_before_first_read(
    cleanup_bridge,
    monkeypatch,
    emit_gap_on_missing_stream,
    with_cursor,
):
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    owner = RunManager(store=store, worker_id="owner")
    peer = RunManager(store=store, worker_id="peer")
    record = await owner.create_or_reject("cleanup-thread", idempotency_key="retry")
    subscribe = cleanup_bridge.subscribe
    stream = None

    async def finish_before_first_read(run_id, **kwargs):
        await owner.set_status(run_id, RunStatus.success)
        await cleanup_bridge.publish_end(run_id)
        await cleanup_bridge.cleanup(run_id)
        async for entry in subscribe(run_id, **kwargs):
            yield entry

    try:
        await owner.set_status(record.run_id, RunStatus.running)
        await cleanup_bridge.publish(record.run_id, "updates", "last update")
        cursor = None
        if with_cursor:
            helper = cleanup_bridge.subscribe(record.run_id)
            try:
                cursor = (await anext(helper)).id
            finally:
                await helper.aclose()
        retry = await peer.create_or_reject("cleanup-thread", idempotency_key="retry")
        assert retry.run_id == record.run_id and retry.store_only and retry.status == RunStatus.running
        monkeypatch.setattr(cleanup_bridge, "subscribe", finish_before_first_read)

        class _CursorRequest(_ConnectedRequest):
            headers = {"Last-Event-ID": cursor} if with_cursor else {}

        stream = sse_consumer(
            cleanup_bridge,
            retry,
            _CursorRequest(),
            peer,
            apply_on_disconnect=False,
            emit_gap_on_missing_stream=emit_gap_on_missing_stream,
        )
        with anyio.fail_after(2):
            frames = [frame async for frame in stream]
        if emit_gap_on_missing_stream or with_cursor:
            assert frames[-1].startswith("event: gap\n")
            data = json.loads(frames[-1].split("data: ", 1)[1])
            assert data == {
                "code": "stream_replay_gap",
                "run_id": record.run_id,
                "requested_event_id": cursor,
                "earliest_available_event_id": None,
                "latest_available_event_id": None,
                "recovery": "reload_durable_state",
            }
            assert not any(frame.startswith("event: end\n") for frame in frames)
        else:
            assert frames[-1] == "event: end\ndata: null\n\n"
            assert not any(frame.startswith("event: gap\n") for frame in frames)
        assert record.status == RunStatus.success
        assert not await cleanup_bridge.stream_exists(record.run_id)
    finally:
        if stream is not None:
            await stream.aclose()
        await cleanup_bridge.cleanup(record.run_id)
        await peer.shutdown()
        await owner.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("store_only", [False, True])
async def test_wait_completes_when_gap_has_no_retained_tail(store_only):
    from app.gateway.services import wait_for_run_completion
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore() if store_only else None
    manager = RunManager(store=store)
    if store_only:
        await store.put("cleanup-gap", thread_id="cleanup-thread", status="running")
        record = await manager.get("cleanup-gap")
    else:
        record = await manager.create("cleanup-thread")
        await manager.set_status(record.run_id, RunStatus.running)

    class DeletedStreamBridge:
        async def stream_exists(self, run_id):
            return False

        async def subscribe(self, run_id, *, last_event_id=None):
            await asyncio.sleep(0)
            if store_only:
                await store.update_status(run_id, "success")
            else:
                await manager.set_status(run_id, RunStatus.success)
            yield StreamGap("123-0", None, None)
            # A new subscription must not wait on the already-deleted stream.
            await asyncio.Event().wait()

    try:
        with anyio.fail_after(2):
            assert await wait_for_run_completion(DeletedStreamBridge(), record, _ConnectedRequest(), manager, apply_on_disconnect=False)
    finally:
        await manager.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_bridge", BACKENDS, indirect=True)
@pytest.mark.parametrize("store_only", [False, True])
async def test_wait_survives_cleanup_with_real_bridge(cleanup_bridge, store_only):
    from app.gateway.services import wait_for_run_completion
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore() if store_only else None
    manager = RunManager(store=store)
    if store_only:
        await store.put("cleanup-gap", thread_id="cleanup-thread", status="running")
        record = await manager.get("cleanup-gap")
    else:
        record = await manager.create("cleanup-thread")
        await manager.set_status(record.run_id, RunStatus.running)
    bridge = cleanup_bridge
    run_id = record.run_id

    cleanups: list[str] = []

    async def cleanup_after_first_message():
        cleanups.append(run_id)
        if store_only:
            await store.update_status(run_id, "success")
        else:
            await manager.set_status(run_id, RunStatus.success)
        await bridge.cleanup(run_id)

    try:
        for index in range(70):
            await bridge.publish(run_id, "messages", {"index": index})
        await bridge.publish_end(run_id)
        with anyio.fail_after(2):
            assert await wait_for_run_completion(_AfterFirstEntryBridge(bridge, cleanup_after_first_message), record, _ConnectedRequest(), manager, apply_on_disconnect=False)
        assert cleanups == [run_id]
    finally:
        await bridge.cleanup(run_id)
        await manager.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_bridge", BACKENDS, indirect=True)
@pytest.mark.parametrize("first", ["sse", "wait"])
async def test_expired_producer_recovery_survives_other_readers(cleanup_bridge, first):
    from app.gateway.services import sse_consumer, wait_for_run_completion
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    bridge = cleanup_bridge
    bridge.producer_lease_recovery_enabled = True
    run_id = "cleanup-gap"
    store = MemoryRunStore()
    await store.put(run_id, thread_id="cleanup-thread", status="success")
    manager = RunManager(store=store)
    record = await manager.get(run_id)

    def subscribe():
        return sse_consumer(bridge, record, _ConnectedRequest(), manager, apply_on_disconnect=False)

    async def wait():
        return await wait_for_run_completion(bridge, record, _ConnectedRequest(), manager, apply_on_disconnect=False)

    slow = subscribe()
    try:
        await bridge.start_producer_lease(run_id)
        await bridge.publish(run_id, "values", {"tail": True})
        # Simulate a crash after the durable commit and before END.
        await bridge.finish_producer_lease(run_id)
        with anyio.fail_after(2):
            tail = await anext(slow)
            assert tail.startswith("event: values\n")
            end = "event: end\ndata: null\n\n"
            if first == "wait":
                assert await wait()
            else:
                frames = [frame async for frame in subscribe()]
                assert frames == [tail, ": heartbeat\n\n", end]

            # Resume only after the first reader has cleaned the expired lease.
            assert await anext(slow) == end
            assert [frame async for frame in subscribe()] == [tail, end]
            assert await wait()
    finally:
        await slow.aclose()
        await manager.shutdown()


@pytest.mark.anyio
async def test_sse_terminalizes_retained_stream_after_producer_lease_expires():
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put("expired-producer", thread_id="cleanup-thread", status="success")
    manager = RunManager(store=store)
    record = await manager.get("expired-producer")
    bridge = _ProducerLeaseBridge()
    stream = sse_consumer(
        bridge,
        record,
        _ConnectedRequest(),
        manager,
        apply_on_disconnect=False,
    )
    try:
        with anyio.fail_after(0.5):
            frames = [frame async for frame in stream]
        assert frames[0] == ": heartbeat\n\n"
        assert frames[1].startswith("event: end\n")
        assert bridge.expired_producer_cleanup_calls == ["expired-producer"]
    finally:
        await stream.aclose()
        await manager.shutdown()


@pytest.mark.anyio
async def test_wait_terminalizes_retained_stream_after_producer_lease_expires():
    from app.gateway.services import wait_for_run_completion
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put("expired-producer", thread_id="cleanup-thread", status="success")
    manager = RunManager(store=store)
    record = await manager.get("expired-producer")
    bridge = _ProducerLeaseBridge()
    try:
        with anyio.fail_after(0.5):
            assert await wait_for_run_completion(
                bridge,
                record,
                _ConnectedRequest(),
                manager,
                apply_on_disconnect=False,
            )
        assert bridge.expired_producer_cleanup_calls == ["expired-producer"]
    finally:
        await manager.shutdown()


@pytest.mark.anyio
async def test_sse_does_not_terminalize_when_producer_reactivates_before_cleanup():
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put("reactivated-producer", thread_id="cleanup-thread", status="success")
    manager = RunManager(store=store)
    record = await manager.get("reactivated-producer")
    bridge = _ReactivatedProducerBridge()
    stream = sse_consumer(
        bridge,
        record,
        _ConnectedRequest(),
        manager,
        apply_on_disconnect=False,
    )
    try:
        with anyio.fail_after(0.5):
            assert await anext(stream) == ": heartbeat\n\n"
            assert await anext(stream) == ": heartbeat\n\n"
        assert bridge.expired_producer_cleanup_calls == ["reactivated-producer"]
    finally:
        await stream.aclose()
        await manager.shutdown()


@pytest.mark.anyio
async def test_sse_does_not_terminalize_when_producer_cleanup_fails():
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put("cleanup-failed", thread_id="cleanup-thread", status="success")
    manager = RunManager(store=store)
    record = await manager.get("cleanup-failed")
    bridge = _FailingProducerCleanupBridge()
    stream = sse_consumer(
        bridge,
        record,
        _ConnectedRequest(),
        manager,
        apply_on_disconnect=False,
    )
    try:
        with anyio.fail_after(0.5):
            assert await anext(stream) == ": heartbeat\n\n"
            assert await anext(stream) == ": heartbeat\n\n"
        assert bridge.expired_producer_cleanup_calls == ["cleanup-failed"]
    finally:
        await stream.aclose()
        await manager.shutdown()


@pytest.mark.anyio
async def test_sse_orphan_recovery_waits_for_active_stream_producer():
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put(
        "orphan-active-producer",
        thread_id="cleanup-thread",
        status="error",
        stop_reason=ORPHAN_RECOVERY_STOP_REASON,
    )
    manager = RunManager(store=store)
    record = await manager.get("orphan-active-producer")
    bridge = _ProducerLeaseBridge("active")
    stream = sse_consumer(
        bridge,
        record,
        _ConnectedRequest(),
        manager,
        apply_on_disconnect=False,
    )
    try:
        with anyio.fail_after(0.5):
            assert await anext(stream) == ": heartbeat\n\n"
    finally:
        await stream.aclose()
        await manager.shutdown()


@pytest.mark.anyio
async def test_sse_drains_tail_published_after_expired_heartbeat():
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put("expired-tail", thread_id="cleanup-thread", status="success")
    manager = RunManager(store=store)
    record = await manager.get("expired-tail")
    bridge = _TailAfterExpiredHeartbeatBridge()
    stream = sse_consumer(
        bridge,
        record,
        _ConnectedRequest(),
        manager,
        apply_on_disconnect=False,
    )
    try:
        with anyio.fail_after(0.5):
            frames = [frame async for frame in stream]
        assert frames[0] == ": heartbeat\n\n"
        assert frames[1].startswith("event: values\n")
        assert frames[2].startswith("event: end\n")
        assert bridge.tail_consumed.is_set()
    finally:
        await stream.aclose()
        await manager.shutdown()


@pytest.mark.anyio
async def test_wait_drains_tail_published_after_expired_heartbeat():
    from app.gateway.services import wait_for_run_completion
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put("expired-tail", thread_id="cleanup-thread", status="success")
    manager = RunManager(store=store)
    record = await manager.get("expired-tail")
    bridge = _TailAfterExpiredHeartbeatBridge()
    try:
        with anyio.fail_after(0.5):
            assert await wait_for_run_completion(
                bridge,
                record,
                _ConnectedRequest(),
                manager,
                apply_on_disconnect=False,
            )
        assert bridge.tail_consumed.is_set()
    finally:
        await manager.shutdown()


@pytest.mark.anyio
async def test_missing_stream_does_not_terminalize_an_active_producer():
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put("active-missing", thread_id="cleanup-thread", status="success")
    manager = RunManager(store=store)
    record = await manager.get("active-missing")
    stream = sse_consumer(
        _MissingActiveProducerBridge(),
        record,
        _ConnectedRequest(),
        manager,
        apply_on_disconnect=False,
    )
    try:
        with anyio.fail_after(0.5):
            assert await anext(stream) == ": heartbeat\n\n"
    finally:
        await stream.aclose()
        await manager.shutdown()


@pytest.mark.anyio
async def test_missing_stream_rechecks_after_expiry_and_drains_new_tail():
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put("missing-then-tail", thread_id="cleanup-thread", status="success")
    manager = RunManager(store=store)
    record = await manager.get("missing-then-tail")
    bridge = _MissingThenTailBridge()
    stream = sse_consumer(
        bridge,
        record,
        _ConnectedRequest(),
        manager,
        apply_on_disconnect=False,
    )
    try:
        with anyio.fail_after(0.5):
            frames = [frame async for frame in stream]
        assert bridge.exists_calls == 2
        assert frames[0].startswith("event: values\n")
        assert frames[1].startswith("event: end\n")
        assert bridge.tail_consumed.is_set()
    finally:
        await stream.aclose()
        await manager.shutdown()


@pytest.mark.anyio
async def test_wait_rechecks_missing_stream_after_expiry_and_drains_new_tail():
    from app.gateway.services import wait_for_run_completion
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put("missing-then-tail", thread_id="cleanup-thread", status="success")
    manager = RunManager(store=store)
    record = await manager.get("missing-then-tail")
    bridge = _MissingThenTailBridge()
    try:
        with anyio.fail_after(0.5):
            assert await wait_for_run_completion(
                bridge,
                record,
                _ConnectedRequest(),
                manager,
                apply_on_disconnect=False,
            )
        assert bridge.exists_calls == 2
        assert bridge.tail_consumed.is_set()
    finally:
        await manager.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("producer_state", ["active", "untracked"])
async def test_sse_keeps_waiting_for_nonexpired_terminal_producer(producer_state):
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    await store.put("live-producer", thread_id="cleanup-thread", status="success")
    manager = RunManager(store=store)
    record = await manager.get("live-producer")
    stream = sse_consumer(
        _ProducerLeaseBridge(producer_state),
        record,
        _ConnectedRequest(),
        manager,
        apply_on_disconnect=False,
    )
    try:
        with anyio.fail_after(0.5):
            assert await anext(stream) == ": heartbeat\n\n"
    finally:
        await stream.aclose()
        await manager.shutdown()


@pytest.mark.anyio
async def test_sse_keeps_waiting_for_uncommitted_local_terminal_status():
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    manager = RunManager(store=store)
    record = await manager.create_or_reject("cleanup-thread")
    await manager.try_start(record.run_id)
    await manager.set_status(record.run_id, RunStatus.success, persist=False)
    assert record.terminal_status_persisted is False
    stream = sse_consumer(
        _ProducerLeaseBridge(),
        record,
        _ConnectedRequest(),
        manager,
        apply_on_disconnect=False,
    )
    try:
        with anyio.fail_after(0.5):
            assert await anext(stream) == ": heartbeat\n\n"
    finally:
        await stream.aclose()
        await manager.shutdown(timeout=0)


@pytest.mark.anyio
@pytest.mark.parametrize("terminal_with_retained_tail", [False, True])
async def test_empty_gap_does_not_complete_running_or_retained_run(terminal_with_retained_tail):
    from app.gateway.services import wait_for_run_completion

    manager = RunManager()
    record = await manager.create("cleanup-control")
    await manager.set_status(record.run_id, RunStatus.success if terminal_with_retained_tail else RunStatus.running)
    resumed = asyncio.Event()
    allow_end = asyncio.Event()

    class GapThenEndBridge:
        subscriptions = 0

        async def stream_exists(self, run_id):
            # Initial probe must not skip the subscription.
            return True if self.subscriptions == 0 else terminal_with_retained_tail

        async def subscribe(self, run_id, *, last_event_id=None):
            self.subscriptions += 1
            if self.subscriptions == 1:
                yield StreamGap("123-0", None, None)
                return
            resumed.set()
            await allow_end.wait()
            yield END_SENTINEL

    task = asyncio.create_task(wait_for_run_completion(GapThenEndBridge(), record, _ConnectedRequest(), manager, apply_on_disconnect=False))
    try:
        with anyio.fail_after(2):
            await resumed.wait()
            assert not task.done()
            allow_end.set()
            assert await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await manager.shutdown()


@pytest.mark.asyncio
async def test_redis_bridge_rejects_new_work_after_close_with_borrowed_client():
    class BorrowedRedis:
        def __init__(self):
            self.calls = []

        async def xadd(self, *args, **kwargs):
            self.calls.append(("xadd", args, kwargs))
            return "1-0"

    client = BorrowedRedis()
    bridge = RedisStreamBridge(redis_url="redis://unused", client=client)
    await bridge.close()
    await bridge.close()

    with pytest.raises(RuntimeError, match="closing"):
        await bridge.publish("closed-redis-bridge", "late-event", {})
    with pytest.raises(RuntimeError, match="closing"):
        await bridge.publish_end("closed-redis-bridge")
    with pytest.raises(RuntimeError, match="closing"):
        await anext(bridge.subscribe("new-redis-run"))
    assert client.calls == []


@pytest.mark.asyncio
async def test_redis_bridge_rechecks_close_after_initial_cursor_lookup():
    class BorrowedRedis:
        def __init__(self):
            self.lookup_started = asyncio.Event()
            self.release_lookup = asyncio.Event()

        async def xrevrange(self, *args, **kwargs):
            self.lookup_started.set()
            await self.release_lookup.wait()
            return []

    client = BorrowedRedis()
    bridge = RedisStreamBridge(redis_url="redis://unused", client=client)
    subscription = bridge.subscribe("closing-redis-run", last_event_id="not-a-stream-id")
    pending = asyncio.create_task(anext(subscription))
    try:
        await asyncio.wait_for(client.lookup_started.wait(), timeout=10)
        await bridge.close()
    finally:
        client.release_lookup.set()

    with pytest.raises(RuntimeError, match="closing"):
        await asyncio.wait_for(pending, timeout=1)


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_bridge", BACKENDS, indirect=True)
@pytest.mark.parametrize("observer", ["join", "stream", "wait", "heartbeat"])
async def test_fenced_worker_observes_peer_recovery_after_cleanup(cleanup_bridge, observer):
    from app.gateway.services import sse_consumer, wait_for_run_completion
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    owner = RunManager(store=store, worker_id="old")
    peer = RunManager(store=store, worker_id="peer")
    record = await owner.create_or_reject("cleanup-thread")
    run_id = record.run_id
    stream = None
    try:
        await owner.set_status(run_id, RunStatus.running)
        await cleanup_bridge.publish(run_id, "values", {"step": 1})
        subscription = cleanup_bridge.subscribe(run_id)
        try:
            cursor = (await anext(subscription)).id
        finally:
            await subscription.aclose()

        assert await owner._mark_ownership_lost(record, reason="lost lease")
        if observer == "heartbeat":
            # The stream is already gone but recovery has not committed yet.
            # A reconnect must wait for the durable row before reporting a gap.
            await cleanup_bridge.cleanup(run_id)
            request = _ConnectedRequest()
            request.headers = {"Last-Event-ID": cursor}
            stream = sse_consumer(cleanup_bridge, record, request, owner, apply_on_disconnect=False)
            with anyio.fail_after(3):
                assert await anext(stream) == ": heartbeat\n\n"

        recovered = await peer.reconcile_orphaned_inflight_runs(
            error="peer recovered",
            stop_reason=ORPHAN_RECOVERY_STOP_REASON,
        )
        assert [run.run_id for run in recovered] == [run_id]
        if observer != "heartbeat":
            await cleanup_bridge.publish_end(run_id)
            await cleanup_bridge.cleanup(run_id)
        if observer == "wait":
            get_store_record = owner.get_store_record
            store_reads = 0

            async def fail_second_store_read(*args, **kwargs):
                nonlocal store_reads
                store_reads += 1
                if store_reads == 2:
                    raise TimeoutError("injected wait response refresh timeout")
                return await get_store_record(*args, **kwargs)

            owner.get_store_record = fail_second_store_read

        with anyio.fail_after(3):
            if observer == "heartbeat":
                assert (await anext(stream)).startswith("event: gap\n")
            elif observer == "wait":
                completed = await wait_for_run_completion(
                    cleanup_bridge,
                    record,
                    _ConnectedRequest(),
                    owner,
                    apply_on_disconnect=False,
                )
                assert completed
                if isinstance(completed, RunRecord):
                    result = completed
                else:
                    result = await thread_runs._refresh_store_backed_run(owner, record)
                assert store_reads == (1 if isinstance(completed, RunRecord) else 2)
                assert result is not record
                assert result.error == "peer recovered"
                assert result.stop_reason == ORPHAN_RECOVERY_STOP_REASON
                payload = thread_runs.serialize_wait_run_status(result)
                assert payload["status"] == "error"
                assert payload["error"] == "peer recovered"
                assert payload["__error__"] == {"error": "RunError", "message": "peer recovered"}
            else:
                app = make_authed_test_app()
                app.include_router(thread_runs.router)
                app.state.run_manager = owner
                app.state.stream_bridge = cleanup_bridge
                path = f"/api/threads/{record.thread_id}/runs/{run_id}/{observer}"
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    response = await client.get(path, headers={"Last-Event-ID": cursor})
                assert response.status_code == 200
                assert [line for line in response.text.splitlines() if line.startswith("event: ")] == ["event: gap"]
                assert json.loads(next(line[6:] for line in response.text.splitlines() if line.startswith("data: ")))["requested_event_id"] == cursor

        assert await owner.get(run_id) is record
        assert record.ownership_lost and not record.terminal_status_persisted
        assert record.error == "lost lease"
    finally:
        if stream is not None:
            await stream.aclose()
        await cleanup_bridge.cleanup(run_id)
        await owner.shutdown()
        await peer.shutdown()


@pytest.mark.anyio
async def test_fenced_worker_established_subscriber_preserves_replay_gap_after_peer_cleanup():
    """An established subscriber must see a replay gap, not `end`, if peer cleanup deletes unread events."""
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    class _DelayedEmptyBlockingReadRedis:
        def __init__(self, redis) -> None:
            self._delegate = redis
            self.empty_read_captured = asyncio.Event()
            self.release_empty_read = asyncio.Event()
            self._delayed_once = False

        def __getattr__(self, name):
            return getattr(self._delegate, name)

        async def xread(self, streams, count=None, block=None):
            response = await self._delegate.xread(streams, count=count, block=block)
            if block is not None and not response and not self._delayed_once:
                self._delayed_once = True
                self.empty_read_captured.set()
                await self.release_empty_read.wait()
            return response

    store = MemoryRunStore()
    owner = RunManager(store=store, worker_id="old")
    peer = RunManager(store=store, worker_id="peer")
    raw_redis = _FakeRedis()
    delayed_redis = _DelayedEmptyBlockingReadRedis(raw_redis)
    subscriber_bridge = RedisStreamBridge(
        redis_url="redis://fake",
        key_prefix="test-established-gap",
        heartbeat_interval=0.01,
        client=delayed_redis,
    )
    peer_bridge = RedisStreamBridge(
        redis_url="redis://fake",
        key_prefix="test-established-gap",
        heartbeat_interval=0.01,
        client=raw_redis,
    )
    record = await owner.create_or_reject("cleanup-thread")
    run_id = record.run_id
    stream = None
    next_frame_task = None
    try:
        await owner.set_status(run_id, RunStatus.running)
        await peer_bridge.publish(run_id, "values", {"step": 1})
        stream = sse_consumer(
            subscriber_bridge,
            record,
            _ConnectedRequest(),
            owner,
            apply_on_disconnect=False,
        )
        with anyio.fail_after(2):
            first_frame = await anext(stream)
            assert first_frame.startswith("event: values\n")
            cursor = next(line.removeprefix("id: ") for line in first_frame.splitlines() if line.startswith("id: "))

            # Park the subscriber inside its empty blocking Redis read after event 1-0.
            next_frame_task = asyncio.create_task(anext(stream))
            await delayed_redis.empty_read_captured.wait()

            # Publish an unread tail event, fence the former owner, let the peer
            # reconcile the orphan, and delete the stream before releasing the read.
            assert await owner._mark_ownership_lost(record, reason="lost lease")
            await peer_bridge.publish(run_id, "values", {"step": 2})
            recovered = await peer.reconcile_orphaned_inflight_runs(
                error="peer recovered",
                stop_reason=ORPHAN_RECOVERY_STOP_REASON,
            )
            assert [run.run_id for run in recovered] == [run_id]
            await peer_bridge.cleanup(run_id)

            delayed_redis.release_empty_read.set()
            frames = [await next_frame_task]
            frames.extend([frame async for frame in stream])

        assert not any(frame.startswith("event: end\n") for frame in frames), frames
        assert frames[-1].startswith("event: gap\n"), frames
        data = json.loads(next(line.removeprefix("data: ") for line in frames[-1].splitlines() if line.startswith("data: ")))
        assert data["code"] == "stream_replay_gap"
        assert data["requested_event_id"] == cursor
        assert data["recovery"] == "reload_durable_state"
        assert await owner.get(run_id) is record
        assert record.ownership_lost and not record.terminal_status_persisted
    finally:
        delayed_redis.release_empty_read.set()
        if next_frame_task is not None and not next_frame_task.done():
            next_frame_task.cancel()
            await asyncio.gather(next_frame_task, return_exceptions=True)
        if stream is not None:
            await stream.aclose()
        await peer_bridge.cleanup(run_id)
        await subscriber_bridge.close()
        await peer_bridge.close()
        await owner.shutdown()
        await peer.shutdown()


@pytest.mark.anyio
async def test_established_subscriber_rechecks_stream_after_untracked_orphan_lease():
    """Cleanup between EXISTS and the lease lookup must not turn lost history into END."""
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    class _CleanupDuringExistsRedis:
        def __init__(self, redis) -> None:
            self._delegate = redis
            self.exists_captured = asyncio.Event()
            self.release_exists = asyncio.Event()
            self.exists_calls = 0

        def __getattr__(self, name):
            return getattr(self._delegate, name)

        async def exists(self, *args):
            exists = await self._delegate.exists(*args)
            self.exists_calls += 1
            if exists and self.exists_calls == 1:
                self.exists_captured.set()
                await self.release_exists.wait()
            return exists

    store = MemoryRunStore()
    owner = RunManager(store=store, worker_id="old")
    peer = RunManager(store=store, worker_id="peer")
    raw_redis = _FakeRedis()
    delayed_redis = _CleanupDuringExistsRedis(raw_redis)
    subscriber_bridge = RedisStreamBridge(
        redis_url="redis://fake",
        key_prefix="test-established-orphan-gap",
        heartbeat_interval=0.01,
        client=delayed_redis,
        producer_lease_recovery_enabled=True,
    )
    peer_bridge = RedisStreamBridge(
        redis_url="redis://fake",
        key_prefix="test-established-orphan-gap",
        heartbeat_interval=0.01,
        client=raw_redis,
        producer_lease_recovery_enabled=True,
    )
    record = await owner.create_or_reject("cleanup-thread")
    run_id = record.run_id
    stream = None
    next_frame_task = None
    try:
        await owner.set_status(run_id, RunStatus.running)
        await peer_bridge.publish(run_id, "values", {"step": 1})
        stream = sse_consumer(
            subscriber_bridge,
            record,
            _ConnectedRequest(),
            owner,
            apply_on_disconnect=False,
        )
        with anyio.fail_after(3):
            assert (await anext(stream)).startswith("event: values\n")
            assert await owner._mark_ownership_lost(record, reason="lost lease")
            recovered = await peer.reconcile_orphaned_inflight_runs(
                error="peer recovered",
                stop_reason=ORPHAN_RECOVERY_STOP_REASON,
            )
            assert [run.run_id for run in recovered] == [run_id]

            next_frame_task = asyncio.create_task(anext(stream))
            await delayed_redis.exists_captured.wait()
            # The stream existed at the probe, but recovery cleanup deletes both
            # it and the producer markers before the subsequent lease lookup.
            await peer_bridge.cleanup(run_id)
            delayed_redis.release_exists.set()
            frames = [await next_frame_task]
            frames.extend([frame async for frame in stream])

        assert not any(frame.startswith("event: end\n") for frame in frames), frames
        assert frames[-1].startswith("event: gap\n"), frames
        data = json.loads(next(line.removeprefix("data: ") for line in frames[-1].splitlines() if line.startswith("data: ")))
        assert data["code"] == "stream_replay_gap"
        assert data["recovery"] == "reload_durable_state"
        assert delayed_redis.exists_calls == 2
        assert await owner.get(run_id) is record
        assert record.ownership_lost and not record.terminal_status_persisted
    finally:
        delayed_redis.release_exists.set()
        if next_frame_task is not None and not next_frame_task.done():
            next_frame_task.cancel()
            await asyncio.gather(next_frame_task, return_exceptions=True)
        if stream is not None:
            await stream.aclose()
        await peer_bridge.cleanup(run_id)
        await subscriber_bridge.close()
        await peer_bridge.close()
        await owner.shutdown()
        await peer.shutdown()


@pytest.mark.anyio
async def test_fenced_worker_reconnect_drains_retained_tail_after_peer_recovery():
    """Durable orphan recovery must not skip an unread tail that Redis still retains."""
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    delayed_redis = _DelayedEmptyBlockingReadRedis(_FakeRedis())
    bridge = RedisStreamBridge(
        redis_url="redis://fake",
        key_prefix="test-recovered-retained-tail",
        heartbeat_interval=0.01,
        client=delayed_redis,
    )
    store = MemoryRunStore()
    owner = RunManager(store=store, worker_id="old")
    peer = RunManager(store=store, worker_id="peer")
    record = await owner.create_or_reject("cleanup-thread")
    run_id = record.run_id
    stream = None
    try:
        await owner.set_status(run_id, RunStatus.running)
        await bridge.publish(run_id, "values", {"step": 1})
        helper = bridge.subscribe(run_id)
        try:
            cursor = (await anext(helper)).id
        finally:
            await helper.aclose()

        assert await owner._mark_ownership_lost(record, reason="lost lease")
        request = _ConnectedRequest()
        request.headers = {"Last-Event-ID": cursor}
        stream = sse_consumer(bridge, record, request, owner, apply_on_disconnect=False)
        with anyio.fail_after(3):
            next_frame_task = asyncio.create_task(anext(stream))
            await delayed_redis.empty_read_captured.wait()
            await bridge.publish(run_id, "values", {"step": 2})
            recovered = await peer.reconcile_orphaned_inflight_runs(
                error="peer recovered",
                stop_reason=ORPHAN_RECOVERY_STOP_REASON,
            )
            assert [run.run_id for run in recovered] == [run_id]
            await bridge.publish_end(run_id)
            delayed_redis.release_empty_read.set()
            frames = [await next_frame_task]
            frames.extend([frame async for frame in stream])

        assert [json.loads(line.removeprefix("data: "))["step"] for frame in frames if frame.startswith("event: values\n") for line in frame.splitlines() if line.startswith("data: ")] == [2]
        assert frames[-1].startswith("event: end\n"), frames
        assert not any(frame.startswith("event: gap\n") for frame in frames), frames
        assert await owner.get(run_id) is record
        assert record.error == "lost lease"
    finally:
        delayed_redis.release_empty_read.set()
        if stream is not None:
            await stream.aclose()
        await bridge.cleanup(run_id)
        await bridge.close()
        await owner.shutdown()
        await peer.shutdown()


@pytest.mark.anyio
async def test_fenced_worker_reconnect_retries_inconclusive_stream_probe():
    """A failed reconnect EXISTS is not proof that the retained stream is still present."""
    from app.gateway.services import sse_consumer
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    redis = _DelayedEmptyBlockingReadRedis(_FakeRedis())
    bridge = RedisStreamBridge(
        redis_url="redis://fake",
        key_prefix="test-inconclusive-reconnect-probe",
        heartbeat_interval=0.01,
        client=redis,
    )
    store = MemoryRunStore()
    owner = RunManager(store=store, worker_id="old")
    peer = RunManager(store=store, worker_id="peer")
    record = await owner.create_or_reject("cleanup-thread")
    run_id = record.run_id
    stream = None
    try:
        await owner.set_status(run_id, RunStatus.running)
        await bridge.publish(run_id, "values", {"step": 1})
        helper = bridge.subscribe(run_id)
        try:
            cursor = (await anext(helper)).id
        finally:
            await helper.aclose()

        assert await owner._mark_ownership_lost(record, reason="lost lease")
        request = _ConnectedRequest()
        request.headers = {"Last-Event-ID": cursor}
        stream = sse_consumer(bridge, record, request, owner, apply_on_disconnect=False)
        with anyio.fail_after(3):
            next_frame_task = asyncio.create_task(anext(stream))
            await redis.empty_read_captured.wait()
            recovered = await peer.reconcile_orphaned_inflight_runs(
                error="peer recovered",
                stop_reason=ORPHAN_RECOVERY_STOP_REASON,
            )
            assert [run.run_id for run in recovered] == [run_id]
            await bridge.publish_end(run_id)
            await bridge.cleanup(run_id)
            redis.fail_next_exists = True
            redis.release_empty_read.set()
            frames = [await next_frame_task]
            frames.extend([frame async for frame in stream])

        assert redis.injected_exists_failures == 1
        assert [line for frame in frames for line in frame.splitlines() if line.startswith("event: ")] == ["event: gap"]
        assert json.loads(next(line.removeprefix("data: ") for line in frames[-1].splitlines() if line.startswith("data: ")))["requested_event_id"] == cursor
    finally:
        if stream is not None:
            await stream.aclose()
        await bridge.cleanup(run_id)
        await bridge.close()
        await owner.shutdown()
        await peer.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("mismatch_field", ["thread_id", "run_incarnation"])
async def test_fenced_worker_wait_refresh_rejects_mismatched_snapshot(mismatch_field):
    """Refreshing a fenced local record must reject snapshots from another thread or run incarnation."""
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    store = MemoryRunStore()
    owner = RunManager(store=store, worker_id="old")
    record = await owner.create_or_reject("cleanup-thread")
    try:
        await owner.set_status(record.run_id, RunStatus.running)
        assert await owner._mark_ownership_lost(record, reason="lost lease")
        await store.update_status(
            record.run_id,
            "error",
            error="peer recovered",
            stop_reason=ORPHAN_RECOVERY_STOP_REASON,
        )
        record.run_incarnation = "incarnation-original"
        stored = store._runs[record.run_id]
        stored["run_incarnation"] = "incarnation-original"
        matched = await thread_runs._refresh_store_backed_run(owner, record)
        assert matched is not record
        assert matched.error == "peer recovered"
        assert matched.stop_reason == ORPHAN_RECOVERY_STOP_REASON

        if mismatch_field == "thread_id":
            stored["thread_id"] = "other-thread"
        else:
            stored["run_incarnation"] = "incarnation-other"

        result = await thread_runs._refresh_store_backed_run(owner, record)
        assert result is record
        assert result.error == "lost lease"
    finally:
        await owner.shutdown()
