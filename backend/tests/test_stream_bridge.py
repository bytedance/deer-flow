"""Tests for StreamBridge implementations."""

import asyncio
import json
import os
import re
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from pydantic import ValidationError
from redis.exceptions import NoScriptError

from deerflow.config.stream_bridge_config import (
    MAX_HEARTBEAT_INTERVAL_SECONDS,
    MAX_RECOVERED_STREAM_CLEANUP_DELAY_SECONDS,
    StreamBridgeConfig,
    set_stream_bridge_config,
)
from deerflow.runtime import END_SENTINEL, HEARTBEAT_SENTINEL, MemoryStreamBridge, StreamGap, StreamProducerLeaseState, make_stream_bridge

# RedisStreamBridge is no longer re-exported from deerflow.runtime (redis is an
# optional extra; see the NOTE in runtime/stream_bridge/__init__.py). Import it
# directly from the submodule.
from deerflow.runtime.stream_bridge.redis import (
    _COMPARE_XADD_SCRIPT,
    _READ_RETAINED_BOUNDS_SCRIPT,
    _RECOVER_EXPIRED_PRODUCER_SCRIPT,
    _XADD_IF_NO_ACTIVE_PRODUCER_SCRIPT,
    RedisStreamBridge,
)

_INVALID_NUMERIC_REDIS_CURSORS = [
    pytest.param("9" * 5000 + "-0", id="oversized-milliseconds"),
    pytest.param("1-" + "9" * 5000, id="oversized-sequence"),
    pytest.param("18446744073709551616-0", id="milliseconds-overflow"),
    pytest.param("1-18446744073709551616", id="sequence-overflow"),
    pytest.param("١-٠", id="non-ascii-digits"),
]


def _stream_id_gt(left: str, right: str) -> bool:
    left_ms, left_separator, left_seq = left.partition("-")
    right_ms, right_separator, right_seq = right.partition("-")
    return (int(left_ms), int(left_seq) if left_separator else 0) > (int(right_ms), int(right_seq) if right_separator else 0)


class _FakeRedis:
    def __init__(self) -> None:
        self.streams = defaultdict(list)
        self.conditions = defaultdict(asyncio.Condition)
        self.counters = defaultdict(int)
        self.deleted = []
        self.expirations = []
        self.values = {}
        self.closed = False
        self.ping_calls = 0
        self.ping_error: Exception | None = None
        self.bounds_cached = False
        self.bounds_commands = []
        self.round_trips = 0
        self._eval_lock = asyncio.Lock()

    async def ping(self):
        self.ping_calls += 1
        if self.ping_error is not None:
            raise self.ping_error
        return True

    async def xadd(self, name, fields, maxlen=None, approximate=True):
        self.counters[name] += 1
        event_id = f"{self.counters[name]}-0"
        async with self.conditions[name]:
            self.streams[name].append((event_id, dict(fields)))
            if maxlen is not None and len(self.streams[name]) > maxlen:
                del self.streams[name][: len(self.streams[name]) - maxlen]
            self.conditions[name].notify_all()
        return event_id

    async def xread(self, streams, count=None, block=None):
        [(name, last_id)] = list(streams.items())
        timeout = None if block is None else block / 1000
        while True:
            async with self.conditions[name]:
                entries = [(event_id, fields) for event_id, fields in self.streams.get(name, []) if _stream_id_gt(event_id, last_id)]
                if entries:
                    return [(name, entries[:count] if count is not None else entries)]
                if timeout is None:
                    return []
                try:
                    await asyncio.wait_for(self.conditions[name].wait(), timeout=timeout)
                except TimeoutError:
                    return []

    async def xrevrange(self, name, max="+", min="-", count=None):
        entries = list(reversed(self.streams.get(name, [])))
        return entries[:count] if count is not None else entries

    async def xrange(self, name, min="-", max="+", count=None):
        entries = list(self.streams.get(name, []))
        return entries[:count] if count is not None else entries

    async def set(self, name, value, *, ex=None, nx=False, xx=False):
        exists = name in self.values
        if nx and exists:
            return False
        if xx and not exists:
            return False
        self.values[name] = value
        if ex is not None:
            self.expirations.append((name, ex))
        return True

    async def get(self, name):
        return self.values.get(name)

    async def mget(self, *names):
        return [self.values.get(name) for name in names]

    def _tail_is_end(self, stream_key):
        entries = self.streams.get(stream_key, [])
        return bool(entries and entries[-1][1].get("kind") == "end")

    def _has_end_marker(self, stream_key):
        return any(fields.get("kind") == "end" for _event_id, fields in self.streams.get(stream_key, []))

    def _end_already_present(self, stream_key, legacy_scan_enabled):
        return self._tail_is_end(stream_key) or (int(legacy_scan_enabled) and self._has_end_marker(stream_key))

    async def eval(self, script, numkeys, *args):
        # Redis executes a Lua script atomically. Keep the fake's assertion
        # surface faithful even though individual emulated commands yield.
        self.round_trips += 1
        async with self._eval_lock:
            return await self._eval(script, numkeys, *args)

    async def _eval(self, script, numkeys, *args):
        keys = args[:numkeys]
        values = args[numkeys:]
        if script == _RECOVER_EXPIRED_PRODUCER_SCRIPT:
            tracking_key, active_key, stream_key = keys
            (legacy_scan_enabled,) = values
            if active_key in self.values:
                return 0
            if tracking_key not in self.values:
                return 2
            if stream_key in self.streams and not self._end_already_present(stream_key, legacy_scan_enabled):
                await self.xadd(stream_key, {"kind": "end", "event": "", "data": ""})
            self.values.pop(tracking_key, None)
            self.deleted.append(tracking_key)
            return 1
        if numkeys == 3 and not values:
            stream_key, tracking_key, active_key = keys
            if active_key in self.values:
                return 0
            return await self.delete(stream_key, tracking_key)
        if numkeys == 3 and len(values) == 1:
            stream_key, tracking_key, active_key = keys
            (token,) = values
            tracked = self.values.get(tracking_key)
            active = self.values.get(active_key)
            if tracked is not None and tracked != token or active is not None and active != token:
                return 0
            await self.delete(stream_key, tracking_key, active_key)
            return 1
        if numkeys == 2 and len(values) == 6:
            active_key, stream_key = keys
            maxlen, stream_ttl, kind, event, data, legacy_scan_enabled = values
            if active_key in self.values:
                return 0
            if kind == "end" and stream_key not in self.streams:
                return 2
            if kind == "end":
                if self._end_already_present(stream_key, legacy_scan_enabled):
                    return 1
            elif self._tail_is_end(stream_key):
                return 1
            event_id = await self.xadd(
                stream_key,
                {"kind": kind, "event": event, "data": data},
                maxlen=int(maxlen),
                approximate=False,
            )
            if int(stream_ttl) > 0:
                await self.expire(stream_key, int(stream_ttl))
            return event_id
        if numkeys == 1:
            (name,) = keys
            (token,) = values
            if self.values.get(name) != token:
                return 0
            self.values.pop(name, None)
            self.deleted.append(name)
            return 1
        if numkeys == 2:
            active_key, tracking_key = keys
            token, active_ttl, tracking_ttl = values
            if self.values.get(active_key) != token or self.values.get(tracking_key) != token:
                return 0
            await self.expire(active_key, int(active_ttl))
            if int(tracking_ttl) > 0:
                await self.expire(tracking_key, int(tracking_ttl))
            return 1
        if numkeys == 3:
            active_key, tracking_key, stream_key = keys
            token, maxlen, stream_ttl, kind, event, data, legacy_scan_enabled = values
            if self.values.get(active_key) != token or self.values.get(tracking_key) != token:
                return 0
            if kind == "end":
                if self._end_already_present(stream_key, legacy_scan_enabled):
                    return 1
            elif self._tail_is_end(stream_key):
                return 1
            event_id = await self.xadd(
                stream_key,
                {"kind": kind, "event": event, "data": data},
                maxlen=int(maxlen),
                approximate=False,
            )
            if int(stream_ttl) > 0:
                await self.expire(stream_key, int(stream_ttl))
            return event_id
        raise AssertionError(f"unexpected eval key count: {numkeys}")

    async def delete(self, *names):
        deleted = 0
        for name in names:
            self.deleted.append(name)
            deleted += int(name in self.streams or name in self.values)
            self.streams.pop(name, None)
            self.values.pop(name, None)
        return deleted

    async def exists(self, name):
        return 1 if name in self.streams or name in self.values else 0

    async def expire(self, name, seconds):
        self.expirations.append((name, seconds))
        return name in self.streams or name in self.values

    def pipeline(self, *, transaction=True):
        return _FakeRedisPipeline(self)

    async def aclose(self):
        self.closed = True


class _DelayedBlockingReadRedis:
    """Hold the first blocking XREAD response while the stream is trimmed."""

    def __init__(self, redis) -> None:
        self._delegate = redis
        self.blocking_read_started = asyncio.Event()
        self.wake_response_captured = asyncio.Event()
        self.release_wake_response = asyncio.Event()

    def __getattr__(self, name):
        return getattr(self._delegate, name)

    async def xread(self, streams, count=None, block=None):
        if block is None:
            return await self._delegate.xread(streams, count=count, block=block)

        self.blocking_read_started.set()
        response = await self._delegate.xread(streams, count=count, block=block)
        if response:
            self.wake_response_captured.set()
            await self.release_wake_response.wait()
        return response


class _LostAckRedis:
    """Delegate to Redis but drop one successful EVAL response."""

    def __init__(self, redis) -> None:
        self._delegate = redis
        self.drop_next_successful_eval = False

    def __getattr__(self, name):
        return getattr(self._delegate, name)

    async def eval(self, script, numkeys, *args):
        result = await self._delegate.eval(script, numkeys, *args)
        if self.drop_next_successful_eval and result:
            self.drop_next_successful_eval = False
            raise TimeoutError("simulated lost Redis EVAL acknowledgement")
        return result


class _FakeRedisPipeline:
    def __init__(self, redis: _FakeRedis) -> None:
        self.redis = redis
        self.ops = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    def xadd(self, name, fields, maxlen=None, approximate=True):
        self.ops.append(("xadd", name, fields, maxlen, approximate))
        return self

    def expire(self, name, seconds):
        self.ops.append(("expire", name, seconds))
        return self

    def evalsha(self, sha, numkeys, name, cursor, count):
        assert numkeys == 1
        self.ops.append(("bounds", "evalsha", name, cursor, count))
        return self

    def xread(self, streams, count=None, block=None):
        self.ops.append(("xread", streams, count, block))
        return self

    def eval(self, script, numkeys, *args):
        if script == _READ_RETAINED_BOUNDS_SCRIPT:
            assert numkeys == 1
            self.ops.append(("bounds", "eval", *args))
        else:
            self.ops.append(("eval", script, numkeys, args))
        return self

    async def execute(self, raise_on_error=True):
        self.redis.round_trips += 1
        results = []
        for op in self.ops:
            if op[0] == "xadd":
                _, name, fields, maxlen, approximate = op
                results.append(await self.redis.xadd(name, fields, maxlen=maxlen, approximate=approximate))
            elif op[0] == "expire":
                _, name, seconds = op
                results.append(await self.redis.expire(name, seconds))
            elif op[0] == "bounds":
                _, command, name, cursor, count = op
                self.redis.bounds_commands.append(command)
                if command == "evalsha" and not self.redis.bounds_cached:
                    raise NoScriptError("script evicted")
                self.redis.bounds_cached = True
                entries = self.redis.streams.get(name, [])
                if not entries:
                    results.append([])
                elif len(entries) <= count and not _stream_id_gt(cursor, entries[-1][0]):
                    results.append([len(entries), int(self.redis._tail_is_end(name))])
                else:
                    results.append([entries[0][0], entries[-1][0], int(self.redis._tail_is_end(name))])
            elif op[0] == "xread":
                _, streams, count, block = op
                results.append(await self.redis.xread(streams, count=count, block=block))
            elif op[0] == "eval":
                _, script, numkeys, args = op
                try:
                    async with self.redis._eval_lock:
                        results.append(await self.redis._eval(script, numkeys, *args))
                except Exception as exc:
                    if raise_on_error:
                        raise
                    results.append(exc)
        return results


# ---------------------------------------------------------------------------
# Unit tests for MemoryStreamBridge
# ---------------------------------------------------------------------------


@pytest.fixture
def bridge() -> MemoryStreamBridge:
    return MemoryStreamBridge(queue_maxsize=256)


@pytest.mark.anyio
async def test_publish_subscribe(bridge: MemoryStreamBridge):
    """Three events followed by end should be received in order."""
    run_id = "run-1"

    await bridge.publish(run_id, "metadata", {"run_id": run_id})
    await bridge.publish(run_id, "values", {"messages": []})
    await bridge.publish(run_id, "updates", {"step": 1})
    await bridge.publish_end(run_id)

    received = []
    async for entry in bridge.subscribe(run_id, heartbeat_interval=1.0):
        received.append(entry)
        if entry is END_SENTINEL:
            break

    assert len(received) == 4
    assert received[0].event == "metadata"
    assert received[1].event == "values"
    assert received[2].event == "updates"
    assert received[3] is END_SENTINEL


@pytest.mark.anyio
async def test_heartbeat(bridge: MemoryStreamBridge):
    """When no events arrive within the heartbeat interval, yield a heartbeat."""
    run_id = "run-heartbeat"
    bridge._get_or_create_stream(run_id)  # ensure stream exists

    received = []

    async def consumer():
        async for entry in bridge.subscribe(run_id, heartbeat_interval=0.1):
            received.append(entry)
            if entry is HEARTBEAT_SENTINEL:
                break

    await asyncio.wait_for(consumer(), timeout=2.0)
    assert len(received) == 1
    assert received[0] is HEARTBEAT_SENTINEL


@pytest.mark.anyio
async def test_memory_bridge_uses_configured_default_heartbeat():
    """A subscriber may omit its override and inherit the bridge setting."""
    bridge = MemoryStreamBridge(queue_maxsize=256, heartbeat_interval=0.01)
    run_id = "run-configured-heartbeat"
    bridge._get_or_create_stream(run_id)

    entry = await asyncio.wait_for(anext(bridge.subscribe(run_id)), timeout=1.0)

    assert entry is HEARTBEAT_SENTINEL
    assert bridge.heartbeat_interval == 0.01


@pytest.mark.anyio
async def test_cleanup(bridge: MemoryStreamBridge):
    """After cleanup, the run's stream/event log is removed."""
    run_id = "run-cleanup"
    await bridge.publish(run_id, "test", {})
    assert run_id in bridge._streams

    await bridge.cleanup(run_id)
    assert run_id not in bridge._streams
    assert run_id not in bridge._counters


@pytest.mark.anyio
async def test_stream_exists_reports_cleanup(bridge: MemoryStreamBridge):
    """Callers can detect when the in-process event log has been cleaned up.

    Before cleanup a completed run's retained history still exists; after
    cleanup ``stream_exists`` reports False so a reconnecting subscriber does
    not hang waiting on a stream whose data is already gone.
    """
    run_id = "run-post-cleanup"
    await bridge.publish(run_id, "event-1", {"n": 1})
    await bridge.publish_end(run_id)

    assert await bridge.stream_exists(run_id) is True
    await bridge.cleanup(run_id)
    assert await bridge.stream_exists(run_id) is False


@pytest.mark.anyio
async def test_history_is_bounded():
    """Retained history should be bounded by queue_maxsize."""
    bridge = MemoryStreamBridge(queue_maxsize=1)
    run_id = "run-bp"

    await bridge.publish(run_id, "first", {})
    await bridge.publish(run_id, "second", {})
    await bridge.publish_end(run_id)

    received = []
    async for entry in bridge.subscribe(run_id, heartbeat_interval=1.0):
        received.append(entry)
        if entry is END_SENTINEL:
            break

    assert len(received) == 2
    assert received[0].event == "second"
    assert received[1] is END_SENTINEL


@pytest.mark.anyio
async def test_multiple_runs(bridge: MemoryStreamBridge):
    """Two different run_ids should not interfere with each other."""
    await bridge.publish("run-a", "event-a", {"a": 1})
    await bridge.publish("run-b", "event-b", {"b": 2})
    await bridge.publish_end("run-a")
    await bridge.publish_end("run-b")

    events_a = []
    async for entry in bridge.subscribe("run-a", heartbeat_interval=1.0):
        events_a.append(entry)
        if entry is END_SENTINEL:
            break

    events_b = []
    async for entry in bridge.subscribe("run-b", heartbeat_interval=1.0):
        events_b.append(entry)
        if entry is END_SENTINEL:
            break

    assert len(events_a) == 2
    assert events_a[0].event == "event-a"
    assert events_a[0].data == {"a": 1}

    assert len(events_b) == 2
    assert events_b[0].event == "event-b"
    assert events_b[0].data == {"b": 2}


@pytest.mark.anyio
async def test_event_id_format(bridge: MemoryStreamBridge):
    """Event IDs should use timestamp-sequence format."""
    run_id = "run-id-format"
    await bridge.publish(run_id, "test", {"key": "value"})
    await bridge.publish_end(run_id)

    received = []
    async for entry in bridge.subscribe(run_id, heartbeat_interval=1.0):
        received.append(entry)
        if entry is END_SENTINEL:
            break

    event = received[0]
    assert re.match(r"^\d+-\d+$", event.id), f"Expected timestamp-seq format, got {event.id}"


@pytest.mark.anyio
async def test_memory_event_ids_remain_ordered_when_wall_clock_moves_backwards(bridge, monkeypatch):
    timestamps = iter([100, 99, 101])
    monkeypatch.setattr("deerflow.runtime.stream_bridge.memory.time", SimpleNamespace(time=lambda: next(timestamps)))
    run_id = "run-clock-rollback"
    for step in range(3):
        await bridge.publish(run_id, "updates", {"step": step})
    await bridge.publish_end(run_id)

    events = [entry async for entry in bridge.subscribe(run_id) if entry is not END_SENTINEL]
    assert [entry.data for entry in events] == [{"step": 0}, {"step": 1}, {"step": 2}]
    assert all(_stream_id_gt(current.id, previous.id) for previous, current in zip(events, events[1:], strict=False))
    replay = [entry async for entry in bridge.subscribe(run_id, last_event_id=events[1].id) if entry is not END_SENTINEL]
    assert replay == [events[2]]


@pytest.mark.anyio
async def test_subscribe_replays_after_last_event_id(bridge: MemoryStreamBridge):
    """Reconnect should replay buffered events after the provided Last-Event-ID."""
    run_id = "run-replay"
    await bridge.publish(run_id, "metadata", {"run_id": run_id})
    await bridge.publish(run_id, "values", {"step": 1})
    await bridge.publish(run_id, "updates", {"step": 2})
    await bridge.publish_end(run_id)

    first_pass = []
    async for entry in bridge.subscribe(run_id, heartbeat_interval=1.0):
        first_pass.append(entry)
        if entry is END_SENTINEL:
            break

    received = []
    async for entry in bridge.subscribe(
        run_id,
        last_event_id=first_pass[0].id,
        heartbeat_interval=1.0,
    ):
        received.append(entry)
        if entry is END_SENTINEL:
            break

    assert [entry.event for entry in received[:-1]] == ["values", "updates"]
    assert received[-1] is END_SENTINEL


@pytest.mark.anyio
async def test_evicted_last_event_id_yields_gap_before_partial_replay():
    """A valid cursor older than retained history must not silently partial-replay."""
    bridge = MemoryStreamBridge(queue_maxsize=2)
    run_id = "run-evicted-cursor"
    await bridge.publish(run_id, "e1", {"step": 1})
    await bridge.publish(run_id, "e2", {"step": 2})

    stream = bridge._streams[run_id]
    e1_id = stream.events[0].id
    await bridge.publish(run_id, "e3", {"step": 3})  # trims e1
    await bridge.publish(run_id, "e4", {"step": 4})  # trims the unread e2
    await bridge.publish_end(run_id)

    received = []
    async for entry in bridge.subscribe(
        run_id,
        last_event_id=e1_id,
        heartbeat_interval=1.0,
    ):
        received.append(entry)

    assert received == [
        StreamGap(
            requested_event_id=e1_id,
            earliest_available_event_id=stream.events[0].id,
            latest_available_event_id=stream.events[-1].id,
        )
    ]


@pytest.mark.anyio
async def test_slow_subscriber_yields_gap_after_buffer_trim():
    """A live subscriber that falls behind must not silently jump forward."""
    bridge = MemoryStreamBridge(queue_maxsize=2)
    run_id = "run-slow-subscriber"
    await bridge.publish(run_id, "e1", {"step": 1})
    await bridge.publish(run_id, "e2", {"step": 2})

    subscriber = bridge.subscribe(run_id, heartbeat_interval=1.0)
    first = await anext(subscriber)
    assert first.event == "e1"

    await bridge.publish(run_id, "e3", {"step": 3})
    await bridge.publish(run_id, "e4", {"step": 4})

    stream = bridge._streams[run_id]
    assert await anext(subscriber) == StreamGap(
        requested_event_id=first.id,
        earliest_available_event_id=stream.events[0].id,
        latest_available_event_id=stream.events[-1].id,
    )
    with pytest.raises(StopAsyncIteration):
        await anext(subscriber)


# ---------------------------------------------------------------------------
# Stream termination tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_publish_end_terminates_even_when_history_is_full():
    """publish_end() should terminate subscribers without mutating retained history."""
    bridge = MemoryStreamBridge(queue_maxsize=2)
    run_id = "run-end-history-full"

    await bridge.publish(run_id, "event-1", {"n": 1})
    await bridge.publish(run_id, "event-2", {"n": 2})
    stream = bridge._streams[run_id]
    assert [entry.event for entry in stream.events] == ["event-1", "event-2"]

    await bridge.publish_end(run_id)
    assert [entry.event for entry in stream.events] == ["event-1", "event-2"]

    events = []
    async for entry in bridge.subscribe(run_id, heartbeat_interval=0.1):
        events.append(entry)
        if entry is END_SENTINEL:
            break

    assert [entry.event for entry in events[:-1]] == ["event-1", "event-2"]
    assert events[-1] is END_SENTINEL


@pytest.mark.anyio
async def test_publish_end_without_history_yields_end_immediately():
    """Subscribers should still receive END when a run completes without events."""
    bridge = MemoryStreamBridge(queue_maxsize=2)
    run_id = "run-end-empty"
    await bridge.publish_end(run_id)

    events = []
    async for entry in bridge.subscribe(run_id, heartbeat_interval=0.1):
        events.append(entry)
        if entry is END_SENTINEL:
            break

    assert len(events) == 1
    assert events[0] is END_SENTINEL


@pytest.mark.anyio
async def test_publish_end_preserves_history_when_space_available():
    """When history has spare capacity, publish_end should preserve prior events."""
    bridge = MemoryStreamBridge(queue_maxsize=10)
    run_id = "run-no-evict"

    await bridge.publish(run_id, "event-1", {"n": 1})
    await bridge.publish(run_id, "event-2", {"n": 2})
    await bridge.publish_end(run_id)

    events = []
    async for entry in bridge.subscribe(run_id, heartbeat_interval=0.1):
        events.append(entry)
        if entry is END_SENTINEL:
            break

    # All events plus END should be present
    assert len(events) == 3
    assert events[0].event == "event-1"
    assert events[1].event == "event-2"
    assert events[2] is END_SENTINEL


@pytest.mark.anyio
async def test_concurrent_slow_consumers_receive_gap():
    """Concurrent consumers must all receive a gap when producers outrun retention.

    Each producer fills a four-entry bridge without yielding, so subscribers
    that started at offset zero cannot observe the first six events.
    """
    bridge = MemoryStreamBridge(queue_maxsize=4)
    num_runs = 4

    async def producer(run_id: str):
        for i in range(10):  # More events than queue capacity
            await bridge.publish(run_id, f"event-{i}", {"i": i})
        await bridge.publish_end(run_id)

    async def consumer(run_id: str) -> list:
        events = []
        async for entry in bridge.subscribe(run_id, heartbeat_interval=0.1):
            events.append(entry)
            if entry is END_SENTINEL:
                return events
        return events  # pragma: no cover

    run_ids = [f"concurrent-{i}" for i in range(num_runs)]
    results: dict[str, list] = {}

    async def consume_into(run_id: str) -> None:
        results[run_id] = await consumer(run_id)

    with anyio.fail_after(10):
        async with anyio.create_task_group() as task_group:
            for run_id in run_ids:
                task_group.start_soon(consume_into, run_id)
            await anyio.sleep(0)
            for run_id in run_ids:
                task_group.start_soon(producer, run_id)

    for run_id in run_ids:
        events = results[run_id]
        assert len(events) == 1
        assert isinstance(events[0], StreamGap), f"Run {run_id} did not receive a gap"
        assert events[0].requested_event_id is None


# ---------------------------------------------------------------------------
# Unit tests for RedisStreamBridge
# ---------------------------------------------------------------------------


@pytest.fixture
def redis_bridge() -> RedisStreamBridge:
    return RedisStreamBridge(redis_url="redis://fake", queue_maxsize=2, client=_FakeRedis())


# ---------------------------------------------------------------------------
# Readiness ping
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_memory_bridge_ping_has_no_external_backend():
    """The in-process bridge has nothing external to probe and never reports unreachable."""
    bridge = MemoryStreamBridge()

    assert bridge.supports_cross_process is False
    assert await bridge.ping() is True


@pytest.mark.anyio
async def test_redis_bridge_ping_reports_reachable_backend():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=2, client=fake)

    assert bridge.supports_cross_process is True
    assert await bridge.ping() is True
    assert fake.ping_calls == 1


@pytest.mark.anyio
async def test_redis_bridge_ping_reports_unreachable_backend_on_redis_error():
    """A Redis-side failure is a readiness answer (False), not an exception for the probe to unpack."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    fake = _FakeRedis()
    fake.ping_error = RedisConnectionError("connection refused")
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=2, client=fake)

    assert await bridge.ping() is False


@pytest.mark.anyio
async def test_redis_publish_subscribe(redis_bridge: RedisStreamBridge):
    """Redis bridge should deliver events in order and terminate on end."""
    run_id = "redis-run-1"

    await redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
    await redis_bridge.publish(run_id, "values", {"messages": []})
    await redis_bridge.publish_end(run_id)

    received = []
    async for entry in redis_bridge.subscribe(run_id, heartbeat_interval=1.0):
        received.append(entry)
        if entry is END_SENTINEL:
            break

    assert [entry.event for entry in received[:-1]] == ["metadata", "values"]
    assert received[0].data == {"run_id": run_id}
    assert received[-1] is END_SENTINEL


@pytest.mark.anyio
async def test_redis_replay_reuses_bounds_script_and_recovers_after_eviction(redis_bridge: RedisStreamBridge):
    fake = redis_bridge._redis
    await redis_bridge.publish("run", "values", {"step": 1})
    await redis_bridge.publish("run", "values", {"step": 2})
    await redis_bridge.publish_end("run")

    async def check_replay() -> None:
        replay = [item async for item in redis_bridge.subscribe("run", last_event_id="1-0")]
        assert [entry.data for entry in replay[:-1]] == [{"step": 2}]
        assert replay[-1] is END_SENTINEL

    await check_replay()
    await check_replay()
    assert fake.bounds_commands == ["eval", "evalsha"]

    fake.bounds_cached = False
    await check_replay()
    assert [item async for item in redis_bridge.subscribe("run", last_event_id="3-0")] == [END_SENTINEL]
    assert fake.bounds_commands[2:] == ["evalsha", "eval", "evalsha"]


@pytest.mark.anyio
async def test_redis_publish_end_is_idempotent(redis_bridge: RedisStreamBridge):
    """Concurrent and repeated END publication must append at most one marker."""
    fake = redis_bridge._redis
    run_id = "redis-run-idempotent-end"
    key = redis_bridge._stream_key(run_id)

    await redis_bridge.start_producer_lease(run_id)
    try:
        await redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
        await asyncio.gather(*(redis_bridge.publish_end(run_id) for _ in range(8)))
        await redis_bridge.publish_end(run_id)

        entries = fake.streams[key]
        assert [fields["kind"] for _event_id, fields in entries] == ["event", "end"]

        received = [entry async for entry in redis_bridge.subscribe(run_id, heartbeat_interval=1.0)]
        assert [entry.event for entry in received[:-1]] == ["metadata"]
        assert received[-1] is END_SENTINEL
    finally:
        await redis_bridge.finish_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_publish_end_recognizes_legacy_end_before_late_events(redis_bridge: RedisStreamBridge):
    """An END written by the old buggy writer still prevents a duplicate END."""
    fake = redis_bridge._redis
    run_id = "redis-run-legacy-end-not-tail"
    key = redis_bridge._stream_key(run_id)
    fake.streams[key] = [
        ("1-0", {"kind": "event", "event": "metadata", "data": "{}"}),
        ("2-0", {"kind": "end"}),
        ("3-0", {"kind": "event", "event": "late", "data": "{}"}),
    ]

    await redis_bridge.publish_end(run_id)

    assert [fields["kind"] for _event_id, fields in fake.streams[key]].count("end") == 1


@pytest.mark.anyio
@pytest.mark.parametrize("owned", [False, True], ids=["recovery", "owner"])
async def test_redis_legacy_midstream_end_allows_data_but_deduplicates_end(owned: bool):
    """Data checks only the tail; END retries still inspect the retained window."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=8, client=fake)
    run_id = "redis-run-legacy-data-after-end"
    key = bridge._stream_key(run_id)
    if owned:
        await bridge.start_producer_lease(run_id)
    try:
        await fake.xadd(key, {"kind": "end"})
        await fake.xadd(key, {"kind": "event", "event": "legacy-late", "data": "{}"})
        before = list(fake.streams[key])

        await bridge.publish(run_id, "current-data", {"step": 2})

        entries = list(fake.streams[key])
        assert entries[:2] == before
        assert len(entries) == 3
        assert entries[-1][1]["event"] == "current-data"
        await bridge.publish_end(run_id)
        assert fake.streams[key] == entries
    finally:
        if owned:
            await bridge.finish_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_owned_end_recreates_missing_buffer_with_live_lease():
    """Only unowned recovery END is a no-op on a missing buffer."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-owned-missing-buffer"
    key = bridge._stream_key(run_id)
    await bridge.start_producer_lease(run_id)
    try:
        await bridge.publish(run_id, "metadata", {})
        await fake.delete(key)

        await bridge.publish_end(run_id)

        assert [fields["kind"] for _event_id, fields in fake.streams[key]] == ["end"]
    finally:
        await bridge.finish_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_publish_after_end_is_rejected_without_appending(redis_bridge: RedisStreamBridge):
    """Once END is retained, later event publication cannot corrupt terminal order."""
    fake = redis_bridge._redis
    run_id = "redis-run-publish-after-end"
    key = redis_bridge._stream_key(run_id)

    await redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
    await redis_bridge.publish_end(run_id)
    before = list(fake.streams[key])

    with pytest.raises(RuntimeError, match="already ended"):
        await redis_bridge.publish(run_id, "late", {"step": 2})

    assert fake.streams[key] == before


@pytest.mark.anyio
async def test_redis_event_end_race_never_appends_after_end(redis_bridge: RedisStreamBridge):
    """The atomic terminal check keeps END last even when an event races it."""
    fake = redis_bridge._redis
    run_id = "redis-run-event-end-race"
    key = redis_bridge._stream_key(run_id)

    await redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
    event_result, end_result = await asyncio.gather(
        redis_bridge.publish(run_id, "racing-event", {"step": 2}),
        redis_bridge.publish_end(run_id),
        return_exceptions=True,
    )

    assert end_result is None
    assert event_result is None or "already ended" in str(event_result)
    kinds = [fields["kind"] for _event_id, fields in fake.streams[key]]
    assert kinds.count("end") == 1
    assert kinds[-1] == "end"


@pytest.mark.anyio
async def test_redis_recovery_end_after_cleanup_does_not_resurrect_stream(redis_bridge: RedisStreamBridge):
    """A delayed recovery END is a no-op when cleanup already removed the stream."""
    fake = redis_bridge._redis
    run_id = "redis-run-cleaned-end-retry"
    key = redis_bridge._stream_key(run_id)

    await redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
    await redis_bridge.publish_end(run_id)
    await redis_bridge.cleanup(run_id)
    assert key not in fake.streams

    await redis_bridge.publish_end(run_id)

    assert key not in fake.streams


@pytest.mark.anyio
async def test_redis_replays_after_last_event_id(redis_bridge: RedisStreamBridge):
    """Redis XREAD should resume after Last-Event-ID."""
    run_id = "redis-run-replay"

    await redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
    await redis_bridge.publish(run_id, "values", {"step": 1})
    await redis_bridge.publish_end(run_id)

    first_pass = []
    async for entry in redis_bridge.subscribe(run_id, heartbeat_interval=1.0):
        first_pass.append(entry)
        if entry is END_SENTINEL:
            break

    received = []
    async for entry in redis_bridge.subscribe(run_id, last_event_id=first_pass[0].id, heartbeat_interval=1.0):
        received.append(entry)
        if entry is END_SENTINEL:
            break

    assert [entry.event for entry in received[:-1]] == ["values"]
    assert received[-1] is END_SENTINEL


@pytest.mark.anyio
async def test_redis_evicted_last_event_id_yields_gap_before_partial_replay(
    redis_bridge: RedisStreamBridge,
):
    """Redis must distinguish a trimmed cursor from a complete replay."""
    run_id = "redis-run-evicted-cursor"
    await redis_bridge.publish(run_id, "e1", {"step": 1})
    key = redis_bridge._stream_key(run_id)
    e1_id = redis_bridge._redis.streams[key][0][0]
    await redis_bridge.publish(run_id, "e2", {"step": 2})
    await redis_bridge.publish(run_id, "e3", {"step": 3})

    retained_ids = [event_id for event_id, _fields in redis_bridge._redis.streams[key]]
    received = [
        entry
        async for entry in redis_bridge.subscribe(
            run_id,
            last_event_id=e1_id,
            heartbeat_interval=1.0,
        )
    ]

    assert received == [
        StreamGap(
            requested_event_id=e1_id,
            earliest_available_event_id=retained_ids[0],
            latest_available_event_id=retained_ids[-1],
        )
    ]


@pytest.mark.anyio
async def test_redis_slow_subscriber_yields_gap_after_buffer_trim(
    redis_bridge: RedisStreamBridge,
):
    """A live Redis subscriber must detect trimming after its last batch."""
    run_id = "redis-run-slow-subscriber"
    await redis_bridge.publish(run_id, "e1", {"step": 1})
    subscriber = redis_bridge.subscribe(run_id, heartbeat_interval=1.0)
    first = await anext(subscriber)
    assert first.event == "e1"

    await redis_bridge.publish(run_id, "e2", {"step": 2})
    await redis_bridge.publish(run_id, "e3", {"step": 3})
    await redis_bridge.publish(run_id, "e4", {"step": 4})
    key = redis_bridge._stream_key(run_id)
    retained_ids = [event_id for event_id, _fields in redis_bridge._redis.streams[key]]

    assert await anext(subscriber) == StreamGap(
        requested_event_id=first.id,
        earliest_available_event_id=retained_ids[0],
        latest_available_event_id=retained_ids[-1],
    )
    with pytest.raises(StopAsyncIteration):
        await anext(subscriber)


@pytest.mark.anyio
async def test_redis_initial_subscriber_yields_gap_when_first_wake_falls_behind():
    """An established no-cursor wait must not silently replay a trimmed tail."""
    fake = _FakeRedis()
    delayed = _DelayedBlockingReadRedis(fake)
    bridge = RedisStreamBridge(
        redis_url="redis://fake",
        queue_maxsize=2,
        client=delayed,
    )
    run_id = "redis-run-initial-subscriber-gap"
    subscriber = bridge.subscribe(run_id, heartbeat_interval=1.0)
    first_item = asyncio.create_task(anext(subscriber))

    with anyio.fail_after(2):
        await delayed.blocking_read_started.wait()
        await bridge.publish(run_id, "e1", {"step": 1})
        await delayed.wake_response_captured.wait()
        await bridge.publish(run_id, "e2", {"step": 2})
        await bridge.publish(run_id, "e3", {"step": 3})
        await bridge.publish(run_id, "e4", {"step": 4})
        delayed.release_wake_response.set()
        gap = await first_item

    key = bridge._stream_key(run_id)
    retained_ids = [event_id for event_id, _fields in fake.streams[key]]
    assert gap == StreamGap(
        requested_event_id=None,
        earliest_available_event_id=retained_ids[0],
        latest_available_event_id=retained_ids[-1],
    )
    with pytest.raises(StopAsyncIteration):
        await anext(subscriber)


@pytest.mark.anyio
@pytest.mark.parametrize("cursor_format", ["{ms}-0", "{ms}", "0{ms}-00"])
async def test_redis_recovery_cursor_at_end_yields_end_immediately(
    redis_bridge: RedisStreamBridge,
    cursor_format: str,
):
    """The latest gap cursor may be the internal end marker."""
    run_id = "redis-run-end-cursor"
    await redis_bridge.publish(run_id, "event", {})
    await redis_bridge.publish_end(run_id)
    key = redis_bridge._stream_key(run_id)
    end_id = redis_bridge._redis.streams[key][-1][0]

    milliseconds, sequence = end_id.split("-")
    assert sequence == "0"
    cursor = cursor_format.format(ms=milliseconds)
    subscriber = redis_bridge.subscribe(run_id, last_event_id=cursor, heartbeat_interval=0.01)
    assert await anext(subscriber) is END_SENTINEL
    with pytest.raises(StopAsyncIteration):
        await anext(subscriber)


@pytest.mark.anyio
async def test_redis_invalid_last_event_id_tails_live_events(redis_bridge: RedisStreamBridge):
    """Malformed reconnect ids should not replay retained Redis events."""
    run_id = "redis-run-invalid-last-event-id"

    await redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
    received = []

    async def publish_later() -> None:
        await anyio.sleep(0.05)
        await redis_bridge.publish(run_id, "values", {"step": 1})
        await redis_bridge.publish_end(run_id)

    with anyio.fail_after(2):
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(publish_later)
            async for entry in redis_bridge.subscribe(run_id, last_event_id="-1", heartbeat_interval=0.01):
                if entry is HEARTBEAT_SENTINEL:
                    continue
                received.append(entry)
                if entry is END_SENTINEL:
                    break

    assert [entry.event for entry in received[:-1]] == ["values"]
    assert received[-1] is END_SENTINEL


@pytest.mark.anyio
async def test_redis_invalid_last_event_id_tails_empty_stream(redis_bridge: RedisStreamBridge):
    """Malformed reconnect ids should still wait for the first Redis event."""
    run_id = "redis-run-invalid-empty"
    received = []

    async def publish_later() -> None:
        await anyio.sleep(0.05)
        await redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
        await redis_bridge.publish_end(run_id)

    with anyio.fail_after(2):
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(publish_later)
            async for entry in redis_bridge.subscribe(run_id, last_event_id="-1", heartbeat_interval=0.01):
                if entry is HEARTBEAT_SENTINEL:
                    continue
                received.append(entry)
                if entry is END_SENTINEL:
                    break

    assert [entry.event for entry in received[:-1]] == ["metadata"]
    assert received[-1] is END_SENTINEL


@pytest.mark.anyio
@pytest.mark.parametrize("last_event_id", [pytest.param("-1", id="sentinel"), *_INVALID_NUMERIC_REDIS_CURSORS])
async def test_redis_invalid_last_event_id_on_terminal_run_replays_end(redis_bridge: RedisStreamBridge, last_event_id: str):
    """Malformed reconnect ids on terminal streams should drain END instead of hanging."""
    run_id = "redis-run-invalid-terminal"

    await redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
    await redis_bridge.publish_end(run_id)

    received = []
    with anyio.fail_after(2):
        async for entry in redis_bridge.subscribe(run_id, last_event_id=last_event_id, heartbeat_interval=1.0):
            received.append(entry)
            if entry is END_SENTINEL:
                break

    assert [entry.event for entry in received[:-1]] == ["metadata"]
    assert received[-1] is END_SENTINEL


@pytest.mark.anyio
async def test_redis_heartbeat(redis_bridge: RedisStreamBridge):
    """Redis bridge should yield heartbeats when XREAD times out on an existing stream."""
    run_id = "redis-run-heartbeat"
    await redis_bridge.publish(run_id, "init", {})

    received = []
    async for entry in redis_bridge.subscribe(run_id, heartbeat_interval=0.01):
        received.append(entry)
        if entry is HEARTBEAT_SENTINEL:
            break

    assert len(received) == 2
    assert received[0].event == "init"
    assert received[1] is HEARTBEAT_SENTINEL


@pytest.mark.anyio
async def test_redis_publish_end_preserves_data_history_capacity(redis_bridge: RedisStreamBridge):
    """The internal end marker should not evict the configured data history."""
    run_id = "redis-run-end-capacity"

    await redis_bridge.publish(run_id, "event-1", {"n": 1})
    await redis_bridge.publish(run_id, "event-2", {"n": 2})
    await redis_bridge.publish_end(run_id)

    received = []
    async for entry in redis_bridge.subscribe(run_id, heartbeat_interval=1.0):
        received.append(entry)
        if entry is END_SENTINEL:
            break

    assert [entry.event for entry in received[:-1]] == ["event-1", "event-2"]
    assert received[-1] is END_SENTINEL


@pytest.mark.anyio
async def test_redis_cleanup_deletes_stream(redis_bridge: RedisStreamBridge):
    fake = redis_bridge._redis
    run_id = "redis-run-cleanup"

    await redis_bridge.publish(run_id, "event", {})
    await redis_bridge.cleanup(run_id)

    assert fake.deleted == [
        "deerflow:stream_bridge:redis-run-cleanup",
        "deerflow:stream_bridge:redis-run-cleanup:producer-tracked",
    ]


@pytest.mark.anyio
async def test_redis_producer_lease_distinguishes_active_expired_and_untracked():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-producer-state"

    assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.untracked

    await bridge.start_producer_lease(run_id)
    assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.active

    await bridge.finish_producer_lease(run_id)
    assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.expired

    await bridge.cleanup(run_id)
    assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.untracked


@pytest.mark.anyio
async def test_redis_recovery_cleanup_deletes_only_expired_tracking_marker():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(
        redis_url="redis://fake",
        stream_ttl_seconds=0,
        client=fake,
    )
    run_id = "redis-run-expired-tracking-cleanup"

    await bridge.start_producer_lease(run_id)
    assert await bridge.cleanup_expired_producer(run_id) is False
    assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.active

    await bridge.finish_producer_lease(run_id)
    assert await bridge.cleanup_expired_producer(run_id) is True
    assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.untracked
    assert not await bridge.stream_exists(run_id)
    await bridge.cleanup(run_id)


@pytest.mark.anyio
async def test_redis_recovery_cleanup_rejects_active_registration_window():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-active-registration-window"

    await bridge.start_producer_lease(run_id)
    fake.values.pop(bridge._producer_tracking_key(run_id))
    try:
        assert await bridge.cleanup_expired_producer(run_id) is False
        assert bridge._producer_active_key(run_id) in fake.values
    finally:
        await bridge.abort_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_lost_producer_lease_cancels_the_owning_task(monkeypatch):
    import deerflow.runtime.stream_bridge.redis as redis_bridge_module

    monkeypatch.setattr(
        redis_bridge_module,
        "_PRODUCER_LEASE_RENEW_INTERVAL_SECONDS",
        0.01,
    )
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-producer-lost"
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def producer():
        await bridge.start_producer_lease(run_id)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise
        finally:
            await bridge.finish_producer_lease(run_id)

    owner = asyncio.create_task(producer())
    await asyncio.wait_for(started.wait(), timeout=10)
    fake.values.pop(bridge._producer_active_key(run_id))

    try:
        await asyncio.wait_for(cancelled.wait(), timeout=10)
        with pytest.raises(RuntimeError, match="producer lease was lost"):
            await bridge.publish(run_id, "late", {})
        with pytest.raises(RuntimeError, match="producer lease was lost"):
            await bridge.publish_end(run_id)
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError, match="producer lease expired"):
            await asyncio.wait_for(owner, timeout=1)


@pytest.mark.anyio
async def test_redis_tracking_marker_outlives_short_stream_ttl():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(
        redis_url="redis://fake",
        stream_ttl_seconds=1,
        client=fake,
    )
    run_id = "redis-run-short-stream-ttl"

    await bridge.start_producer_lease(run_id)
    try:
        assert (
            bridge._producer_tracking_key(run_id),
            120,
        ) in fake.expirations
        assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.active
    finally:
        await bridge.finish_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_finish_does_not_delete_a_successor_token():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-successor-token"
    active_key = bridge._producer_active_key(run_id)

    await bridge.start_producer_lease(run_id)
    fake.values[active_key] = "successor-token"
    await bridge.finish_producer_lease(run_id)

    assert fake.values[active_key] == "successor-token"


@pytest.mark.anyio
async def test_redis_lost_owner_does_not_get_idempotent_end_success():
    """Lease validation precedes retained-END detection for a stale owner."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-lost-owner-existing-end"
    active_key = bridge._producer_active_key(run_id)
    key = bridge._stream_key(run_id)
    replacement_owner = asyncio.create_task(asyncio.Event().wait())

    await bridge.start_producer_lease(run_id)
    bridge.transfer_producer_lease(run_id, replacement_owner)
    await bridge.publish_end(run_id)
    fake.values[active_key] = "successor-token"
    try:
        with pytest.raises(RuntimeError, match="producer lease was lost"):
            await bridge.publish_end(run_id)
        assert [fields["kind"] for _event_id, fields in fake.streams[key]].count("end") == 1
    finally:
        await bridge.finish_producer_lease(run_id)
        replacement_owner.cancel()
        await asyncio.gather(replacement_owner, return_exceptions=True)


@pytest.mark.anyio
async def test_redis_publish_is_atomically_fenced_by_producer_token():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-publish-token"
    active_key = bridge._producer_active_key(run_id)
    replacement_owner = asyncio.create_task(asyncio.Event().wait())

    await bridge.start_producer_lease(run_id)
    bridge.transfer_producer_lease(run_id, replacement_owner)
    fake.values[active_key] = "successor-token"
    try:
        with pytest.raises(RuntimeError, match="producer lease was lost"):
            await bridge.publish(run_id, "late", {"value": 1})
        assert bridge._stream_key(run_id) not in fake.streams
        with pytest.raises(asyncio.CancelledError):
            await replacement_owner
    finally:
        await bridge.finish_producer_lease(run_id)
        replacement_owner.cancel()
        await asyncio.gather(replacement_owner, return_exceptions=True)


@pytest.mark.anyio
async def test_redis_producer_lease_releases_when_owner_never_starts():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-owner-never-started"

    await bridge.start_producer_lease(run_id)
    owner = asyncio.create_task(asyncio.sleep(3600))
    bridge.transfer_producer_lease(run_id, owner)
    owner.cancel()
    await asyncio.gather(owner, return_exceptions=True)
    for _ in range(10):
        lease = bridge._producer_leases.get(run_id)
        if lease is not None and lease.stopped and lease.renewal_task is None and await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.expired:
            break
        await asyncio.sleep(0)

    lease = bridge._producer_leases[run_id]
    assert lease.stopped is True
    assert lease.renewal_task is None
    assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.expired
    await bridge.cleanup(run_id)
    assert run_id not in bridge._producer_leases


@pytest.mark.anyio
async def test_redis_old_owner_exit_cannot_release_transferred_lease():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-transferred-owner"
    old_owner = asyncio.create_task(asyncio.sleep(3600))
    current_owner = asyncio.create_task(asyncio.sleep(3600))

    await bridge.start_producer_lease(run_id)
    bridge.transfer_producer_lease(run_id, old_owner)
    bridge.transfer_producer_lease(run_id, current_owner)
    old_owner.cancel()
    await asyncio.gather(old_owner, return_exceptions=True)
    for _ in range(5):
        await asyncio.sleep(0)

    try:
        assert bridge._producer_leases[run_id].owner_task is current_owner
        assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.active
    finally:
        current_owner.cancel()
        await asyncio.gather(current_owner, return_exceptions=True)
        await bridge.finish_producer_lease(run_id)


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["abort", "close"])
async def test_redis_explicit_stop_waits_for_owner_cleanup(operation):
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = f"redis-run-owner-cleanup-{operation}"
    owner = asyncio.create_task(asyncio.sleep(3600))
    release_started = asyncio.Event()
    allow_release = asyncio.Event()
    original_delete = bridge._delete_if_token

    async def block_active_release(name, token):
        if name == bridge._producer_active_key(run_id):
            release_started.set()
            await allow_release.wait()
        return await original_delete(name, token)

    await bridge.start_producer_lease(run_id)
    bridge.transfer_producer_lease(run_id, owner)
    bridge._delete_if_token = block_active_release
    owner.cancel()
    await asyncio.gather(owner, return_exceptions=True)
    await asyncio.wait_for(release_started.wait(), timeout=10)

    if operation == "abort":
        explicit_stop = asyncio.create_task(bridge.abort_producer_lease(run_id))
    else:
        explicit_stop = asyncio.create_task(bridge.close())
    await asyncio.sleep(0)
    assert not explicit_stop.done()

    allow_release.set()
    await asyncio.wait_for(explicit_stop, timeout=1)
    expected = StreamProducerLeaseState.untracked if operation == "abort" else StreamProducerLeaseState.expired
    assert await bridge.producer_lease_state(run_id) == expected
    assert run_id not in bridge._producer_leases


@pytest.mark.anyio
async def test_redis_unowned_end_cannot_bypass_an_active_remote_producer():
    fake = _FakeRedis()
    owner = RedisStreamBridge(
        redis_url="redis://fake",
        producer_lease_recovery_enabled=True,
        client=fake,
    )
    recovering_peer = RedisStreamBridge(
        redis_url="redis://fake",
        producer_lease_recovery_enabled=True,
        client=fake,
    )
    run_id = "redis-run-active-remote-producer"

    await owner.start_producer_lease(run_id)
    try:
        with pytest.raises(RuntimeError, match="active producer"):
            await recovering_peer.publish_end(run_id)
        assert owner._stream_key(run_id) not in fake.streams
    finally:
        await owner.abort_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_abort_discards_unadmitted_tracking_marker():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-unadmitted"

    await bridge.start_producer_lease(run_id)
    await bridge.abort_producer_lease(run_id)

    assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.untracked


@pytest.mark.anyio
async def test_redis_abort_retries_transient_release_failure():
    from redis.exceptions import RedisError

    fake = _FakeRedis()
    bridge = RedisStreamBridge(
        redis_url="redis://fake",
        stream_ttl_seconds=0,
        client=fake,
    )
    run_id = "redis-run-abort-failure"

    await bridge.start_producer_lease(run_id)
    assert all(name != bridge._producer_tracking_key(run_id) for name, _seconds in fake.expirations)

    original_delete = bridge._delete_if_token
    failed_once = False

    async def fail_delete_once(name, token):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise RedisError("delete temporarily unavailable")
        return await original_delete(name, token)

    bridge._delete_if_token = fail_delete_once
    await bridge.abort_producer_lease(run_id)

    assert run_id not in bridge._producer_leases
    assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.untracked


@pytest.mark.anyio
async def test_redis_close_retries_failed_abort_cleanup():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-abort-close-retry"
    await bridge.start_producer_lease(run_id)
    bridge._rollback_producer_lease = AsyncMock(
        side_effect=[False, True],
    )

    await bridge.abort_producer_lease(run_id)
    assert bridge._producer_leases[run_id].discard_tracking_requested is True

    await bridge.close()

    assert bridge._rollback_producer_lease.await_count == 2
    assert run_id not in bridge._producer_leases


@pytest.mark.anyio
async def test_redis_delayed_cleanup_preserves_successor_stream_and_lease():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-cleanup-successor"
    stream_key = bridge._stream_key(run_id)
    tracking_key = bridge._producer_tracking_key(run_id)
    active_key = bridge._producer_active_key(run_id)

    await bridge.start_producer_lease(run_id)
    await bridge.publish(run_id, "values", {"owner": "old"})
    await bridge.finish_producer_lease(run_id)
    fake.values[tracking_key] = "successor-token"
    fake.values[active_key] = "successor-token"
    await fake.xadd(
        stream_key,
        {"kind": "event", "event": "values", "data": '{"owner":"successor"}'},
    )

    await bridge.cleanup(run_id)

    assert fake.values[tracking_key] == "successor-token"
    assert fake.values[active_key] == "successor-token"
    assert fake.streams[stream_key]


@pytest.mark.anyio
async def test_redis_unowned_cleanup_preserves_active_successor():
    fake = _FakeRedis()
    owner = RedisStreamBridge(redis_url="redis://fake", client=fake)
    recovering_peer = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-unowned-cleanup-successor"
    stream_key = owner._stream_key(run_id)
    tracking_key = owner._producer_tracking_key(run_id)
    active_key = owner._producer_active_key(run_id)

    await owner.start_producer_lease(run_id)
    await owner.publish(run_id, "values", {"owner": "successor"})

    try:
        await recovering_peer.cleanup(run_id)
        assert fake.values[tracking_key] == fake.values[active_key]
        assert fake.streams[stream_key]
    finally:
        await owner.abort_producer_lease(run_id)
        await owner.cleanup(run_id)


@pytest.mark.anyio
async def test_redis_producer_starts_for_unrelated_runs_do_not_serialize():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    original_set = fake.set

    async def delayed_set(name, value, **kwargs):
        if name == bridge._producer_active_key("run-a"):
            first_started.set()
            await release_first.wait()
        return await original_set(name, value, **kwargs)

    fake.set = delayed_set
    first = asyncio.create_task(bridge.start_producer_lease("run-a"))
    second = None
    try:
        await asyncio.wait_for(first_started.wait(), timeout=10)
        second = asyncio.create_task(bridge.start_producer_lease("run-b"))
        assert await asyncio.wait_for(asyncio.shield(second), timeout=0.2)
        assert not first.done()
    finally:
        release_first.set()
        await asyncio.wait_for(first, timeout=1)
        if second is not None:
            await asyncio.gather(second, return_exceptions=True)
        await bridge.finish_producer_lease("run-a")
        await bridge.finish_producer_lease("run-b")


@pytest.mark.anyio
async def test_redis_producer_start_failure_rolls_back_before_falling_back():
    from redis.exceptions import RedisError

    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-producer-start-failure"
    original_set = fake.set

    async def fail_tracking_write(name, value, **kwargs):
        created = await original_set(name, value, **kwargs)
        if name == bridge._producer_tracking_key(run_id):
            raise RedisError("tracking write acknowledgement unavailable")
        return created

    fake.set = fail_tracking_write

    assert await bridge.start_producer_lease(run_id) is False
    assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.untracked
    assert run_id not in bridge._producer_leases


@pytest.mark.anyio
async def test_redis_ambiguous_producer_start_fails_closed():
    from redis.exceptions import RedisError

    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-producer-start-ambiguous"
    original_set = fake.set

    async def fail_tracking_write(name, value, **kwargs):
        created = await original_set(name, value, **kwargs)
        if name == bridge._producer_tracking_key(run_id):
            raise RedisError("tracking write acknowledgement unavailable")
        return created

    async def fail_readback(*names):
        raise RedisError("rollback read unavailable")

    fake.set = fail_tracking_write
    fake.mget = fail_readback
    # Several failed read-backs still fit in this shorter rollback deadline.
    bridge._rollback_producer_lease = partial(bridge._rollback_producer_lease, timeout=0.2)

    with pytest.raises(
        RuntimeError,
        match="Could not safely establish stream producer lease",
    ):
        await bridge.start_producer_lease(run_id)
    assert run_id not in bridge._producer_leases


@pytest.mark.anyio
async def test_redis_producer_start_rollback_drains_repeated_cancellation():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(
        redis_url="redis://fake",
        stream_ttl_seconds=0,
        client=fake,
    )
    run_id = "redis-run-repeated-start-cancellation"
    tracking_written = asyncio.Event()
    rollback_started = asyncio.Event()
    allow_rollback = asyncio.Event()
    original_set = fake.set
    original_delete = bridge._delete_if_token

    async def block_after_tracking_write(name, value, **kwargs):
        created = await original_set(name, value, **kwargs)
        if name == bridge._producer_tracking_key(run_id):
            tracking_written.set()
            await asyncio.Event().wait()
        return created

    async def block_rollback(name, token):
        rollback_started.set()
        await allow_rollback.wait()
        return await original_delete(name, token)

    fake.set = block_after_tracking_write
    bridge._delete_if_token = block_rollback
    task = asyncio.create_task(bridge.start_producer_lease(run_id))
    try:
        await asyncio.wait_for(tracking_written.wait(), timeout=10)
        task.cancel()
        await asyncio.wait_for(rollback_started.wait(), timeout=10)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()

        allow_rollback.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
        assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.untracked
    finally:
        allow_rollback.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await fake.delete(
            bridge._producer_active_key(run_id),
            bridge._producer_tracking_key(run_id),
        )


@pytest.mark.anyio
async def test_redis_close_releases_producer_leases_concurrently():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_ids = ("close-run-a", "close-run-b", "close-run-c")
    for run_id in run_ids:
        await bridge.start_producer_lease(run_id)

    releases_started = 0
    all_releases_started = asyncio.Event()
    allow_releases = asyncio.Event()
    original_delete = bridge._delete_if_token

    async def block_active_release(name, token):
        nonlocal releases_started
        if name.endswith(":producer-active"):
            releases_started += 1
            if releases_started == len(run_ids):
                all_releases_started.set()
            await allow_releases.wait()
        return await original_delete(name, token)

    bridge._delete_if_token = block_active_release
    close_task = asyncio.create_task(bridge.close())
    try:
        await asyncio.wait_for(all_releases_started.wait(), timeout=10)
    finally:
        allow_releases.set()
        await asyncio.wait_for(close_task, timeout=1)


@pytest.mark.anyio
async def test_redis_close_waits_for_inflight_producer_start():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-close-during-start"
    tracking_write_started = asyncio.Event()
    allow_tracking_write = asyncio.Event()
    original_set = fake.set

    async def block_tracking_write(name, value, **kwargs):
        if name == bridge._producer_tracking_key(run_id):
            tracking_write_started.set()
            await allow_tracking_write.wait()
        return await original_set(name, value, **kwargs)

    fake.set = block_tracking_write
    start_task = asyncio.create_task(bridge.start_producer_lease(run_id))
    close_task = None
    try:
        await asyncio.wait_for(tracking_write_started.wait(), timeout=10)
        close_task = asyncio.create_task(bridge.close())
        await asyncio.sleep(0)
        assert not close_task.done()

        allow_tracking_write.set()
        assert await asyncio.wait_for(start_task, timeout=1)
        await asyncio.wait_for(close_task, timeout=1)
        assert run_id not in bridge._producer_leases
        assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.expired
    finally:
        allow_tracking_write.set()
        if not start_task.done():
            start_task.cancel()
        await asyncio.gather(start_task, return_exceptions=True)
        if close_task is not None and not close_task.done():
            await bridge.close()
            await asyncio.gather(close_task, return_exceptions=True)


@pytest.mark.anyio
async def test_redis_close_honors_abort_intent_declared_while_stopping():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(
        redis_url="redis://fake",
        stream_ttl_seconds=0,
        client=fake,
    )
    run_id = "redis-run-close-abort-intent"
    active_release_started = asyncio.Event()
    allow_active_release = asyncio.Event()
    original_delete = bridge._delete_if_token

    async def block_active_release(name, token):
        if name == bridge._producer_active_key(run_id):
            active_release_started.set()
            await allow_active_release.wait()
        return await original_delete(name, token)

    await bridge.start_producer_lease(run_id)
    bridge._delete_if_token = block_active_release
    close_task = asyncio.create_task(bridge.close())
    abort_task = None
    try:
        await asyncio.wait_for(active_release_started.wait(), timeout=10)
        abort_task = asyncio.create_task(bridge.abort_producer_lease(run_id))
        await asyncio.sleep(0)
        assert bridge._producer_leases[run_id].discard_tracking_requested is True

        allow_active_release.set()
        await asyncio.wait_for(close_task, timeout=1)
        await asyncio.wait_for(abort_task, timeout=1)
        assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.untracked
    finally:
        allow_active_release.set()
        await asyncio.gather(close_task, return_exceptions=True)
        if abort_task is not None:
            await asyncio.gather(abort_task, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("retry_via", "delete_before_cancel"),
    [
        pytest.param("finish", False, id="before-delete-finish"),
        pytest.param("close", False, id="before-delete-close"),
        pytest.param("finish", True, id="after-delete-finish"),
    ],
)
async def test_redis_cancelled_finish_fences_producer_and_retries_release(retry_via: str, delete_before_cancel: bool):
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = f"redis-run-cancel-finish-{retry_via}"
    assert await bridge.start_producer_lease(run_id)

    active_key = bridge._producer_active_key(run_id)
    release_paused = asyncio.Event()
    allow_release = asyncio.Event()
    original_eval = fake.eval
    delete_attempts = 0

    async def pause_first_active_delete(script, numkeys, *args):
        nonlocal delete_attempts
        if numkeys == 1 and args[0] == active_key:
            delete_attempts += 1
            if delete_attempts == 1:
                result = await original_eval(script, numkeys, *args) if delete_before_cancel else None
                release_paused.set()
                await allow_release.wait()
                if delete_before_cancel:
                    return result
        return await original_eval(script, numkeys, *args)

    fake.eval = pause_first_active_delete
    finish_task = asyncio.create_task(bridge.finish_producer_lease(run_id))
    try:
        await asyncio.wait_for(release_paused.wait(), timeout=10)
        finish_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await finish_task

        if delete_before_cancel:
            assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.expired
            with pytest.raises(RuntimeError, match="already has a local stream producer"):
                await bridge.start_producer_lease(run_id)
        else:
            assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.active
        with pytest.raises(RuntimeError, match="lease was already stopped"):
            await bridge.publish(run_id, "late-event", {})
        with pytest.raises(RuntimeError, match="lease was already stopped"):
            await bridge.publish_end(run_id)
        assert not await bridge.stream_exists(run_id)

        if retry_via == "finish":
            await bridge.finish_producer_lease(run_id)
        else:
            await bridge.close()

        assert delete_attempts == 2
        assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.expired
    finally:
        allow_release.set()
        if not finish_task.done():
            finish_task.cancel()
        await asyncio.gather(finish_task, return_exceptions=True)
        await bridge.close()


@pytest.mark.anyio
async def test_redis_cancelled_owner_finish_releases_active_key_via_owner_cleanup():
    """When an owner task is cancelled mid-finish_producer_lease, owner_done still releases Redis active key."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "redis-run-cancel-owner-finish"

    first_delete_started = asyncio.Event()
    block_first_delete = asyncio.Event()
    second_delete_done = asyncio.Event()
    original_delete = bridge._delete_if_token
    delete_calls = 0

    async def intercept_active_delete(name, token):
        nonlocal delete_calls
        if name == bridge._producer_active_key(run_id):
            delete_calls += 1
            if delete_calls == 1:
                first_delete_started.set()
                await block_first_delete.wait()
            result = await original_delete(name, token)
            second_delete_done.set()
            return result
        return await original_delete(name, token)

    bridge._delete_if_token = intercept_active_delete

    async def producer_owner() -> None:
        await bridge.start_producer_lease(run_id)
        await bridge.finish_producer_lease(run_id)

    owner_task = asyncio.create_task(producer_owner())
    try:
        await asyncio.wait_for(first_delete_started.wait(), timeout=10)
        owner_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner_task

        await asyncio.wait_for(second_delete_done.wait(), timeout=10)
        await bridge.close()
        assert await bridge.producer_lease_state(run_id) == StreamProducerLeaseState.expired
        assert not bridge._owner_cleanup_tasks
    finally:
        block_first_delete.set()
        if not owner_task.done():
            owner_task.cancel()
        await asyncio.gather(owner_task, return_exceptions=True)
        await bridge.close()


@pytest.mark.anyio
async def test_redis_close_drains_owner_cleanup_before_closing_client():
    """close() must retain and drain owner_done cleanup tasks before calling aclose() on owned Redis client."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    bridge._owns_client = True
    run_id = "redis-run-close-drains-owner-cleanup"

    lease_started = asyncio.Event()
    allow_owner_exit = asyncio.Event()
    close_delete_started = asyncio.Event()
    allow_close_delete = asyncio.Event()
    aclose_called = asyncio.Event()
    cleanup_task_box: list[asyncio.Task] = []
    cleanup_done_before_aclose: list[bool] = []
    original_delete = bridge._delete_if_token

    async def block_close_delete(name, token):
        if name == bridge._producer_active_key(run_id):
            close_delete_started.set()
            await allow_close_delete.wait()
        return await original_delete(name, token)

    async def record_aclose():
        cleanup_done_before_aclose.append(bool(cleanup_task_box) and cleanup_task_box[0].done())
        aclose_called.set()

    bridge._delete_if_token = block_close_delete
    fake.aclose = record_aclose

    async def producer_owner() -> None:
        await bridge.start_producer_lease(run_id)
        lease_started.set()
        await allow_owner_exit.wait()

    owner_task = asyncio.create_task(producer_owner())
    close_task: asyncio.Task | None = None
    try:
        await asyncio.wait_for(lease_started.wait(), timeout=10)
        close_task = asyncio.create_task(bridge.close())
        await asyncio.wait_for(close_delete_started.wait(), timeout=10)

        # Let the owner task exit while close() holds the lease lock in _delete_if_token,
        # triggering owner_done to schedule a cleanup task for the same run.
        allow_owner_exit.set()
        await asyncio.wait_for(owner_task, timeout=2.0)

        expected_name = f"redis-stream-producer-owner-cleanup:{run_id}"
        cleanup_task = next(task for task in asyncio.all_tasks() if task.get_name() == expected_name)
        cleanup_task_box.append(cleanup_task)
        cleanup_tracked = cleanup_task in getattr(bridge, "_owner_cleanup_tasks", ())

        allow_close_delete.set()
        await asyncio.wait_for(close_task, timeout=2.0)

        assert aclose_called.is_set()
        assert cleanup_done_before_aclose == [True]
        assert cleanup_tracked is True
        assert cleanup_task.done()
        assert not bridge._owner_cleanup_tasks
    finally:
        allow_owner_exit.set()
        allow_close_delete.set()
        if not owner_task.done():
            owner_task.cancel()
        await asyncio.gather(owner_task, return_exceptions=True)
        if close_task is not None and not close_task.done():
            close_task.cancel()
            await asyncio.gather(close_task, return_exceptions=True)


@pytest.mark.anyio
async def test_redis_publish_refreshes_stream_ttl():
    """Redis stream TTL should be rolling on publish and publish_end."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(
        redis_url="redis://fake",
        queue_maxsize=2,
        stream_ttl_seconds=42,
        client=fake,
    )
    run_id = "redis-run-ttl"
    key = "deerflow:stream_bridge:redis-run-ttl"

    await bridge.publish(run_id, "event-1", {"n": 1})
    await bridge.publish(run_id, "event-2", {"n": 2})
    await bridge.publish_end(run_id)

    assert fake.expirations == [(key, 42), (key, 42), (key, 42)]


@pytest.mark.anyio
async def test_redis_stream_ttl_can_be_disabled():
    """A zero TTL disables the Redis leak safety net for installations that need it."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(
        redis_url="redis://fake",
        queue_maxsize=2,
        stream_ttl_seconds=0,
        client=fake,
    )

    await bridge.publish("redis-run-no-ttl", "event", {})
    await bridge.publish_end("redis-run-no-ttl")

    assert fake.expirations == []


@pytest.mark.anyio
@pytest.mark.parametrize("multi", [False, True], ids=["messages", "messages-values"])
@pytest.mark.parametrize("outcome", ["accepted", "rejected", "stalled", "stalled-at-exit", "accepted-end-stall", "rejected-end-stall"])
async def test_redis_interrupted_reply_keeps_acknowledged_prefix(monkeypatch, multi, outcome):
    from langchain_core.messages import AIMessageChunk
    from redis.exceptions import ResponseError

    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.worker import RunContext, run_agent

    manager = RunManager()
    record = await manager.create_or_reject("partial")
    store = MemoryRunEventStore()
    fake = _FakeRedis()
    pending_tool = multi and outcome == "stalled"
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake, queue_maxsize=1 if pending_tool else 256)
    started, release = asyncio.Event(), asyncio.Event()
    reject = outcome.startswith("rejected")
    end_stall = outcome.endswith("end-stall")
    end_release = asyncio.Event()
    stalled = outcome.startswith("stalled")
    if stalled or end_stall:
        monkeypatch.setattr("deerflow.runtime.stream_bridge.redis._INTERRUPTED_DRAIN_SECONDS", 0.05)
    original = fake._eval

    async def gated(script, numkeys, *args):
        if end_stall and script == _COMPARE_XADD_SCRIPT and args[6] == "end":
            result = await original(script, numkeys, *args)
            await end_release.wait()
            return result
        if script == _COMPARE_XADD_SCRIPT and args[7] == "messages" and json.loads(args[8])[0]["content"] == "B":
            started.set()
            if stalled:
                result = await original(script, numkeys, *args)
                await release.wait()
                return result
            await release.wait()
            if reject:
                raise ResponseError("rejected B")
        return await original(script, numkeys, *args)

    async def stream(*args, **kwargs):
        # A non-transactional pipeline can accept C even after rejecting B.
        for text in "ABC" if reject and not multi else "AB":
            chunk = (AIMessageChunk(id="reply", content=text), {})
            yield ("messages", chunk) if multi else chunk
            if multi and text == "A":
                yield "values", {}
        if pending_tool:
            # The buffered fragment would block on the slot held by B.
            tool = AIMessageChunk(id="tool", content="", tool_call_chunks=[{"index": 0, "name": "write_file", "args": "{"}])
            yield "messages", (tool, {})
        if outcome != "stalled-at-exit":
            await asyncio.Event().wait()

    async def produce():
        assert await bridge.start_producer_lease(record.run_id)
        await run_agent(
            bridge,
            manager,
            record,
            ctx=RunContext(checkpointer=None, event_store=store),
            agent_factory=lambda **kwargs: SimpleNamespace(astream=stream),
            graph_input={},
            config={},
            stream_modes=["messages-tuple", "values"] if multi else ["messages-tuple"],
        )

    monkeypatch.setattr(fake, "_eval", gated)
    monkeypatch.setattr(bridge, "cleanup", AsyncMock())
    worker = record.task = asyncio.create_task(produce())
    try:
        await asyncio.wait_for(started.wait(), 5)
        await manager.cancel(record.run_id)
        await asyncio.sleep(0)
        if stalled:
            if not pending_tool:
                worker.cancel()
            done, _ = await asyncio.wait({worker}, timeout=1)
            assert worker in done
        else:
            release.set()
        if end_stall:
            done, _ = await asyncio.wait({worker}, timeout=1)
            assert worker in done
        result = await asyncio.gather(worker, return_exceptions=True)
        rows = await store.list_messages(record.thread_id)
        expected = [] if stalled and not multi else ["A" if reject or stalled else "AB"]
        assert [row["content"]["content"] for row in rows] == expected
        assert all(row["metadata"]["partial"] for row in rows)
        if end_stall:
            assert isinstance(result[0], TimeoutError)
        else:
            assert result == [None]
        assert record.status == "interrupted"
        frames = [fields for _, fields in fake.streams[bridge._stream_key(record.run_id)]]
        assert frames[-1]["kind"] == "end"
        assert record.run_id not in bridge._publishers
        assert bridge._producer_active_key(record.run_id) not in fake.values
        if reject and not multi:
            assert [json.loads(f["data"])[0]["content"] for f in frames if f.get("event") == "messages"] == ["A", "C"]
    finally:
        end_release.set()
        release.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await bridge.close()


@pytest.mark.anyio
@pytest.mark.parametrize("accepted", [False, True], ids=["before-append", "lost-reply"])
async def test_redis_edit_replay_snapshot_stall_preserves_confirmed_reply(monkeypatch, accepted):
    from langchain_core.messages import AIMessageChunk

    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.worker import RunContext, run_agent

    manager = RunManager()
    record = await manager.create_or_reject("edit", metadata={"replay_kind": "edit", "regenerate_from_run_id": "source"})
    store = MemoryRunEventStore()
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    ready, stalled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = bridge._write_batch

    async def write(run_id, batch):
        if batch[0].fields.get("event") == "values" and "original" in batch[0].fields["data"]:
            if accepted:
                await original(run_id, batch)
            stalled.set()
            await release.wait()
            raise AssertionError("stalled snapshot was not cancelled")
        return await original(run_id, batch)

    async def stream(*args, **kwargs):
        yield "messages", (AIMessageChunk(id="reply", content="A"), {})
        yield "values", {}
        ready.set()
        await asyncio.Event().wait()

    snapshot = SimpleNamespace(
        values={"messages": [{"role": "user", "content": "original"}]}, config={"configurable": {"thread_id": "edit", "checkpoint_id": "ck", "checkpoint_ns": ""}}, next=(), tasks=(), metadata={}, parent_config=None, created_at=None
    )
    agent = SimpleNamespace(astream=stream, aget_state=AsyncMock(return_value=snapshot))
    monkeypatch.setattr("deerflow.runtime.runs.worker._rollback_to_pre_run_checkpoint", AsyncMock(return_value=True))
    monkeypatch.setattr("deerflow.runtime.stream_bridge.redis._INTERRUPTED_DRAIN_SECONDS", 0.05)
    monkeypatch.setattr(bridge, "_write_batch", write)
    monkeypatch.setattr(bridge, "cleanup", AsyncMock())
    worker = record.task = asyncio.create_task(
        run_agent(bridge, manager, record, ctx=RunContext(checkpointer=None, event_store=store), agent_factory=lambda **kwargs: agent, graph_input={}, config={}, stream_modes=["messages-tuple", "values"])
    )
    try:
        await asyncio.wait_for(ready.wait(), 5)
        await manager.cancel(record.run_id)
        await asyncio.wait_for(stalled.wait(), 2)
        done, _ = await asyncio.wait({worker}, timeout=1)
        assert worker in done
        await worker
        assert record.status == "interrupted" and not record.finalizing
        assert [row["content"]["content"] for row in await store.list_messages("edit")] == ["A"]
        frames = [f.get("event") or f["kind"] for _, f in fake.streams[bridge._stream_key(record.run_id)]]
        assert frames == ["metadata", "messages", "values"] + (["values"] if accepted else []) + ["end"]
        assert bridge._producer_active_key(record.run_id) not in fake.values
    finally:
        release.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await bridge.close()


@pytest.mark.anyio
async def test_redis_owned_end_rejects_late_messages_without_round_trip():
    fake = _FakeRedis()
    lossy = _LostAckRedis(fake)
    bridge = RedisStreamBridge(redis_url="redis://fake", client=lossy)
    run_id = "owned-sealed"
    assert await bridge.start_producer_lease(run_id)
    try:
        await bridge.publish_end(run_id)
        # Losing a retry's reply must not undo the first acknowledgement.
        lossy.drop_next_successful_eval = True
        with pytest.raises(TimeoutError, match="lost Redis EVAL acknowledgement"):
            await bridge.publish_end(run_id)
        before = fake.round_trips
        for event in ("messages", "messages|child", "messages-tuple"):
            with pytest.raises(RuntimeError, match="already ended"):
                await bridge.publish(run_id, event, {"token": "late"})
        assert fake.round_trips == before
        await bridge.publish_end(run_id)
        assert fake.round_trips == before + 1
        assert [f["kind"] for _, f in fake.streams[bridge._stream_key(run_id)]] == ["end"]
    finally:
        await bridge.finish_producer_lease(run_id)
        await bridge.close()


@pytest.mark.anyio
@pytest.mark.parametrize("capacity", [1, 2])
@pytest.mark.parametrize("outcome", ["confirmed", "cancelled", "lost-reply"])
async def test_redis_owned_message_racing_end_cannot_poison_retry(monkeypatch, capacity, outcome):
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake, queue_maxsize=capacity)
    run_id = "end-in-flight"
    written, release = asyncio.Event(), asyncio.Event()
    original = bridge._write_batch

    async def hold_reply(run_id, batch):
        result = await original(run_id, batch)
        if batch[0].fields["kind"] == "end" and not written.is_set():
            written.set()
            await release.wait()
            if outcome == "lost-reply":
                raise TimeoutError("lost END reply")
        return result

    monkeypatch.setattr(bridge, "_write_batch", hold_reply)
    assert await bridge.start_producer_lease(run_id)
    end = asyncio.create_task(bridge.publish_end(run_id))
    try:
        await asyncio.wait_for(written.wait(), 1)
        late = asyncio.create_task(bridge.publish(run_id, "messages", {"token": "late"}))
        await asyncio.sleep(0)
        if outcome == "cancelled":
            end.cancel()
            with pytest.raises(asyncio.CancelledError):
                await end
            await asyncio.sleep(0)
        release.set()
        if outcome == "lost-reply":
            with pytest.raises(TimeoutError, match="lost END reply"):
                await end
        elif outcome == "confirmed":
            await end
        with pytest.raises(RuntimeError, match="already ended"):
            await asyncio.wait_for(late, 1)
        await bridge.publish_end(run_id)
        assert [f["kind"] for _, f in fake.streams[bridge._stream_key(run_id)]] == ["end"]
    finally:
        release.set()
        await asyncio.gather(end, return_exceptions=True)
        await bridge.finish_producer_lease(run_id)
        await bridge.close()


@pytest.mark.anyio
@pytest.mark.parametrize("delivered", [False, True])
async def test_redis_owned_message_after_uncertain_end_awaits_its_own_reply(monkeypatch, delivered):
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "uncertain-end"
    key = bridge._stream_key(run_id)
    original = fake.eval

    async def timeout(*args):
        if delivered:
            await original(*args)
        raise TimeoutError("END socket timeout")

    assert await bridge.start_producer_lease(run_id)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(fake, "eval", timeout)
            with bridge.interrupted_finalization(run_id), pytest.raises(TimeoutError, match="END socket timeout"):
                await bridge.publish_end(run_id)

        # The idle publisher is gone. Only the lease spans both calls.
        assert run_id not in bridge._publishers
        before = fake.round_trips
        if delivered:
            with pytest.raises(RuntimeError, match="already ended"):
                await bridge.publish(run_id, "messages", {"token": "late"})
        else:
            await bridge.publish(run_id, "messages", {"token": "accepted"})
            assert [f["event"] for _, f in fake.streams[key]] == ["messages"]
        assert fake.round_trips == before + 1
        await bridge.publish_end(run_id)
        assert fake.round_trips == before + 2
        assert [f["kind"] for _, f in fake.streams[key]] == (["end"] if delivered else ["event", "end"])
    finally:
        await bridge.finish_producer_lease(run_id)
        await bridge.close()


@pytest.mark.anyio
@pytest.mark.parametrize("delivered", [False, True])
async def test_redis_owned_end_retry_after_interrupted_timeout(monkeypatch, delivered):
    monkeypatch.setattr("deerflow.runtime.stream_bridge.redis._INTERRUPTED_DRAIN_SECONDS", 0.05)
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "retry-after-timeout"
    original = bridge._write_batch
    attempts = []

    async def stalled(run_id, batch):
        attempts.append(batch[0].fields["kind"])
        if len(attempts) == 1:
            if delivered:
                await original(run_id, batch)
            await asyncio.Event().wait()
        return await original(run_id, batch)

    monkeypatch.setattr(bridge, "_write_batch", stalled)
    assert await bridge.start_producer_lease(run_id)
    try:
        with bridge.interrupted_finalization(run_id), pytest.raises(TimeoutError):
            await bridge.publish_end(run_id)
        with pytest.raises(TimeoutError):
            await bridge.publish(run_id, "messages", {"token": "late"})
        await bridge.publish_end(run_id)
        assert attempts == ["end", "end"]
        assert [f["kind"] for _, f in fake.streams[bridge._stream_key(run_id)]] == ["end"]
    finally:
        await bridge.finish_producer_lease(run_id)
        await bridge.close()


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["rejected", "lost-reply", "both-fail", "ownership-lost"])
async def test_redis_deferred_error_failure_still_attempts_end(monkeypatch, failure):
    from langchain_core.messages import AIMessageChunk
    from redis.exceptions import ResponseError

    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.store.memory import MemoryRunStore
    from deerflow.runtime.runs.worker import RunContext, run_agent

    monkeypatch.setattr("deerflow.runtime.stream_bridge.redis._INTERRUPTED_DRAIN_SECONDS", 0.05)
    store = MemoryRunStore()
    manager = RunManager(store=store)
    record = await manager.create_or_reject("deferred-error")
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    original = bridge._write_batch
    attempts = []

    async def write(run_id, batch):
        event = batch[0].fields.get("event") or batch[0].fields["kind"]
        if event == "messages":
            raise ResponseError("token rejected")
        if event in ("error", "end"):
            attempts.append((event, (await store.get(run_id))["status"], bridge._producer_active_key(run_id) in fake.values))
        if event == "error":
            if failure == "ownership-lost":
                record.ownership_lost = True
            if failure == "lost-reply":
                await original(run_id, batch)
                await asyncio.Event().wait()
            raise ResponseError("error frame rejected")
        if event == "end" and failure == "both-fail":
            raise ResponseError("END rejected")
        return await original(run_id, batch)

    async def stream(*args, **kwargs):
        yield AIMessageChunk(id="reply", content="A"), {}

    monkeypatch.setattr(bridge, "_write_batch", write)
    monkeypatch.setattr(bridge, "cleanup", AsyncMock())
    try:
        expected = pytest.raises(TimeoutError) if failure == "lost-reply" else pytest.raises(ResponseError, match="error frame rejected")
        with expected:
            await run_agent(
                bridge, manager, record, ctx=RunContext(checkpointer=None, event_store=MemoryRunEventStore()), agent_factory=lambda **kwargs: SimpleNamespace(astream=stream), graph_input={}, config={}, stream_modes=["messages-tuple"]
            )
        expected_attempts = [("error", "error", True)]
        if failure != "ownership-lost":
            expected_attempts.append(("end", "error", True))
        assert attempts == expected_attempts
        assert bridge._producer_active_key(record.run_id) not in fake.values
        frames = [f["kind"] for _, f in fake.streams[bridge._stream_key(record.run_id)]]
        assert frames.count("end") == int(failure in ("rejected", "lost-reply"))
    finally:
        await bridge.close()


@pytest.mark.anyio
async def test_redis_eager_writer_waits_for_registration():
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "eager-writer"
    assert await bridge.start_producer_lease(run_id)
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    try:
        loop.set_task_factory(asyncio.eager_task_factory)
        await asyncio.wait_for(bridge.publish(run_id, "metadata", {}), 1)
        await bridge.publish(run_id, "messages", "A")
        await asyncio.wait_for(bridge.publish_end(run_id), 1)
        assert [f.get("event") or f["kind"] for _, f in fake.streams[bridge._stream_key(run_id)]] == ["metadata", "messages", "end"]
    finally:
        loop.set_task_factory(previous)
        await bridge.close()


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["error", "end", "lease-release"])
async def test_redis_interrupted_finalization_bounds_writer_even_without_prior_failure(monkeypatch, stage):
    monkeypatch.setattr("deerflow.runtime.stream_bridge.redis._INTERRUPTED_DRAIN_SECONDS", 0.05)
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)
    run_id = "stalled-terminal"
    started, release = asyncio.Event(), asyncio.Event()
    original = bridge._write_batch

    async def delayed(run_id, batch):
        result = await original(run_id, batch)
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        return result

    monkeypatch.setattr(bridge, "_write_batch", delayed)
    assert await bridge.start_producer_lease(run_id)

    async def finalize():
        with bridge.interrupted_finalization(run_id):
            if stage == "lease-release":
                await bridge.publish(run_id, "messages", "late")
                await started.wait()
            else:
                with pytest.raises(TimeoutError):
                    if stage == "error":
                        await bridge.publish(run_id, "error", {})
                    else:
                        await bridge.publish_end(run_id)
        await bridge.finish_producer_lease(run_id)

    task = asyncio.create_task(finalize())
    try:
        await asyncio.wait_for(started.wait(), 1)
        writer = bridge._publishers[run_id].writer
        done, _ = await asyncio.wait({task}, timeout=1)
        assert task in done
        await task
        assert run_id not in bridge._publishers
        assert bridge._producer_active_key(run_id) not in fake.values
        release.set()
        await asyncio.wait_for(writer, 1)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await bridge.close()


@pytest.mark.anyio
async def test_redis_normal_drain_allows_slow_confirmation(monkeypatch):
    monkeypatch.setattr("deerflow.runtime.stream_bridge.redis._INTERRUPTED_DRAIN_SECONDS", 0.01)
    bridge = RedisStreamBridge(redis_url="redis://fake", client=_FakeRedis())
    release, confirmed = asyncio.Event(), asyncio.Event()
    original = bridge._write_batch

    async def delayed(run_id, batch):
        await release.wait()
        return await original(run_id, batch)

    monkeypatch.setattr(bridge, "_write_batch", delayed)
    assert await bridge.start_producer_lease("slow")
    await bridge.publish_with_ack("slow", "messages", "A", confirmed.set)
    drain = asyncio.create_task(bridge.flush_worker_messages("slow"))
    try:
        done, _ = await asyncio.wait({drain}, timeout=0.05)
        assert not done
        release.set()
        await asyncio.wait_for(drain, 1)
        assert confirmed.is_set()
    finally:
        release.set()
        await bridge.close()


@pytest.mark.anyio
@pytest.mark.parametrize("terminal", ["accepted", "lost-lease", "stalled"])
async def test_redis_interrupted_drain_fences_late_replies(monkeypatch, terminal):
    monkeypatch.setattr("deerflow.runtime.stream_bridge.redis._INTERRUPTED_DRAIN_SECONDS", 0.05)
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake, queue_maxsize=2)
    run_id = "late-reply"
    started, release = asyncio.Event(), asyncio.Event()
    acknowledged = []
    original = bridge._write_batch

    async def delayed(run_id, batch):
        if terminal == "stalled" and batch[0].fields["kind"] == "end":
            await release.wait()
        results = await original(run_id, batch)
        if batch[0].fields.get("event") == "messages":
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Simulate a client completing I/O despite cancellation.
                await release.wait()
        return results

    monkeypatch.setattr(bridge, "_write_batch", delayed)
    assert await bridge.start_producer_lease(run_id)
    owner = asyncio.create_task(asyncio.Event().wait())
    bridge.transfer_producer_lease(run_id, owner)
    try:
        await bridge.publish_with_ack(run_id, "messages", "B", lambda: acknowledged.append("B"))
        await asyncio.wait_for(started.wait(), 1)
        state = bridge._publishers[run_id]
        writer = state.writer
        queued = asyncio.create_task(bridge.publish(run_id, "values", {}))
        blocked = asyncio.create_task(bridge.publish(run_id, "messages", "C"))
        await asyncio.sleep(0)
        assert state.pending and state.slots.locked()
        with pytest.raises(TimeoutError, match="drain timed out"):
            await bridge.flush_worker_messages(run_id, interrupted=True)
        for task in (queued, blocked):
            with pytest.raises(TimeoutError, match="drain timed out"):
                await asyncio.wait_for(task, 1)
        if terminal == "lost-lease":
            fake.values[bridge._producer_active_key(run_id)] = "successor"
            with pytest.raises(RuntimeError, match="lease was lost"):
                await bridge.publish_end(run_id)
        elif terminal == "stalled":
            end = asyncio.create_task(bridge.publish_end(run_id))
            done, _ = await asyncio.wait({end}, timeout=1)
            assert end in done
            with pytest.raises(TimeoutError):
                await end
        else:
            await asyncio.wait_for(bridge.publish_end(run_id), 1)
        release.set()
        await asyncio.wait_for(writer, 1)
        assert acknowledged == []
        frames = [fields["kind"] for _, fields in fake.streams[bridge._stream_key(run_id)]]
        assert frames == (["event", "end"] if terminal == "accepted" else ["event"])
    finally:
        release.set()
        await bridge.finish_producer_lease(run_id)
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)
        await bridge.close()


@pytest.mark.anyio
async def test_redis_message_frames_batch_into_few_round_trips():
    """Per-token frames coalesce into pipelined batches instead of one round trip each."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=512, client=fake)
    run_id = "redis-run-batched-messages"
    key = bridge._stream_key(run_id)

    await bridge.start_producer_lease(run_id)
    try:
        before = fake.round_trips
        for index in range(300):
            await bridge.publish(run_id, "messages", {"token": index})
        await bridge.publish_end(run_id)
        round_trips = fake.round_trips - before

        entries = fake.streams[key]
        assert [fields["kind"] for _event_id, fields in entries] == ["event"] * 300 + ["end"]
        assert [json.loads(fields["data"]) for _event_id, fields in entries[:-1]] == [{"token": index} for index in range(300)]
        # 300 frames plus END in batches of at most 256: a small constant, not one round trip per token.
        assert 1 <= round_trips <= 4
    finally:
        await bridge.finish_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_message_frames_do_not_wait_for_the_redis_round_trip():
    """Token frames return while the writer's round trip is still open; ends flush them first."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=64, client=fake)
    run_id = "redis-run-batched-progress"
    key = bridge._stream_key(run_id)
    flush_open = asyncio.Event()
    release_flush = asyncio.Event()
    original_eval = fake.eval
    gate_first_eval = True

    async def gated_eval(script, numkeys, *args):
        nonlocal gate_first_eval
        if gate_first_eval:
            gate_first_eval = False
            flush_open.set()
            await release_flush.wait()
        return await original_eval(script, numkeys, *args)

    await bridge.start_producer_lease(run_id)
    fake.eval = gated_eval
    try:
        await bridge.publish(run_id, "messages", {"token": 0})
        await asyncio.wait_for(flush_open.wait(), timeout=10)

        for index in range(1, 6):
            await asyncio.wait_for(bridge.publish(run_id, "messages", {"token": index}), timeout=1)
        assert fake.streams.get(key, []) == []

        end_task = asyncio.create_task(bridge.publish_end(run_id))
        await asyncio.sleep(0)
        assert not end_task.done()

        release_flush.set()
        await asyncio.wait_for(end_task, timeout=1)

        entries = fake.streams[key]
        assert [fields["kind"] for _event_id, fields in entries] == ["event"] * 6 + ["end"]
        assert [json.loads(fields["data"]) for _event_id, fields in entries[:-1]] == [{"token": index} for index in range(6)]
    finally:
        release_flush.set()
        await bridge.finish_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_control_frame_flushes_queued_message_frames_first():
    """A synchronously written frame lands after every queued token frame it follows."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=64, client=fake)
    run_id = "redis-run-values-after-messages"
    key = bridge._stream_key(run_id)

    await bridge.publish(run_id, "messages", {"token": 1})
    await bridge.publish(run_id, "messages", {"token": 2})
    await bridge.publish(run_id, "values", {"messages": []})

    entries = fake.streams[key]
    assert [fields["event"] for _event_id, fields in entries] == ["messages", "messages", "values"]
    assert json.loads(entries[-1][1]["data"]) == {"messages": []}


@pytest.mark.anyio
async def test_redis_batched_message_write_failure_surfaces_on_next_publish():
    """A failed background write fails the following publish instead of leaving a gap."""
    from redis.exceptions import RedisError

    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=64, client=fake)
    run_id = "redis-run-batched-write-error"
    key = bridge._stream_key(run_id)
    failure_raised = asyncio.Event()
    original_eval = fake.eval
    fail_next_xadd = True

    async def flaky_eval(script, numkeys, *args):
        nonlocal fail_next_xadd
        if script == _COMPARE_XADD_SCRIPT and fail_next_xadd:
            fail_next_xadd = False
            failure_raised.set()
            raise RedisError("simulated link failure")
        return await original_eval(script, numkeys, *args)

    fake.eval = flaky_eval
    await bridge.start_producer_lease(run_id)
    try:
        await bridge.publish(run_id, "messages", {"token": 0})
        await asyncio.wait_for(failure_raised.wait(), timeout=10)

        with pytest.raises(RedisError, match="simulated link failure"):
            await bridge.publish(run_id, "messages", {"token": 1})
        with pytest.raises(RedisError, match="simulated link failure"):
            await bridge.publish_end(run_id)

        assert fail_next_xadd is False
        assert fake.streams.get(key, []) == []
    finally:
        await bridge.finish_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_batched_single_frame_error_surfaces_on_next_publish_when_queue_is_empty():
    """A per-frame pipeline error is recorded even if no queued frame remains."""
    from redis.exceptions import ResponseError

    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=64, client=fake)
    run_id = "redis-run-batched-frame-error"
    key = bridge._stream_key(run_id)
    target_error = ResponseError("OOM command not allowed when used memory > 'maxmemory'.")
    original_eval = fake._eval
    failed_token_one = asyncio.Event()
    token_two_processed = asyncio.Event()

    async def flaky_eval(script, numkeys, *args):
        if script == _COMPARE_XADD_SCRIPT and len(args) == 10 and args[7] == "messages":
            data = json.loads(args[8])
            token = data.get("token") if isinstance(data, dict) else None
            if token == 1:
                failed_token_one.set()
                raise target_error
            if token == 2:
                result = await original_eval(script, numkeys, *args)
                token_two_processed.set()
                return result
        return await original_eval(script, numkeys, *args)

    fake._eval = flaky_eval
    await bridge.start_producer_lease(run_id)
    try:
        await bridge.publish(run_id, "messages", {"token": 0})
        await bridge.publish(run_id, "messages", {"token": 1})
        await bridge.publish(run_id, "messages", {"token": 2})
        await asyncio.wait_for(failed_token_one.wait(), timeout=10)
        await asyncio.wait_for(token_two_processed.wait(), timeout=10)

        for _ in range(100):
            state = bridge._publishers.get(run_id)
            if state is not None and state.error is not None:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("batched frame error was not recorded on the publisher")
        assert state.pending == deque()

        with pytest.raises(ResponseError, match="OOM command not allowed"):
            await bridge.publish(run_id, "messages", {"token": 99})
        with pytest.raises(ResponseError, match="OOM command not allowed"):
            await bridge.publish(run_id, "values", {"messages": []})
        with pytest.raises(ResponseError, match="OOM command not allowed"):
            await bridge.publish_end(run_id)

        entries = fake.streams[key]
        assert [fields["kind"] for _event_id, fields in entries] == ["event", "event"]
        assert [json.loads(fields["data"]) for _event_id, fields in entries] == [{"token": 0}, {"token": 2}]

        # Once the worker has observed the gap it can finalize the stream,
        # but handling the failure must not reopen admission for more data.
        with pytest.raises(ResponseError, match="OOM command not allowed"):
            await bridge.flush_worker_messages(run_id)
        with pytest.raises(ResponseError, match="OOM command not allowed"):
            await bridge.publish(run_id, "messages", {"token": 3})
        with pytest.raises(ResponseError, match="OOM command not allowed"):
            await bridge.publish(run_id, "values", {})
        await bridge.publish(run_id, "error", {"message": "stream write failed"})
        await bridge.publish_end(run_id)
        assert [fields.get("event") or fields["kind"] for _, fields in fake.streams[key]] == ["messages", "messages", "error", "end"]
    finally:
        await bridge.finish_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_close_wakes_backpressure_waiter_without_starting_new_writer():
    """close() fails a publish waiting for queue capacity instead of writing."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=1, client=fake)
    run_id = "redis-run-close-backpressure"
    writer_started = asyncio.Event()
    release_writer = asyncio.Event()
    eval_calls = 0
    original_eval = fake.eval

    async def blocked_eval(script, numkeys, *args):
        nonlocal eval_calls
        if script == _XADD_IF_NO_ACTIVE_PRODUCER_SCRIPT:
            eval_calls += 1
            writer_started.set()
            await release_writer.wait()
        return await original_eval(script, numkeys, *args)

    fake.eval = blocked_eval
    try:
        await bridge.publish(run_id, "messages", {"token": 0})
        await asyncio.wait_for(writer_started.wait(), timeout=10)

        waiter = asyncio.create_task(bridge.publish(run_id, "messages", {"token": 1}))
        for _ in range(10):
            await asyncio.sleep(0)
        assert not waiter.done()

        await asyncio.wait_for(bridge.close(), timeout=1)
        with pytest.raises(RuntimeError, match="Stream bridge is closing"):
            await asyncio.wait_for(waiter, timeout=1)

        assert eval_calls == 1
        assert bridge._publishers == {}
        assert fake.streams.get(bridge._stream_key(run_id), []) == []
    finally:
        release_writer.set()
        if "waiter" in locals() and not waiter.done():
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.anyio
async def test_redis_batched_message_frame_reports_a_lost_lease_on_next_publish():
    """A fence loss discovered by the queued writer cancels its owner and surfaces."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=64, client=fake)
    run_id = "redis-run-batched-lost-lease"
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def producer():
        await bridge.start_producer_lease(run_id)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise
        finally:
            await bridge.finish_producer_lease(run_id)

    owner = asyncio.create_task(producer())
    await asyncio.wait_for(started.wait(), timeout=10)
    try:
        await bridge.publish(run_id, "messages", {"token": 0})
        fake.values[bridge._producer_active_key(run_id)] = "successor-token"

        with pytest.raises(RuntimeError, match="producer lease was lost"):
            await bridge.publish(run_id, "values", {"messages": []})
        await asyncio.wait_for(cancelled.wait(), timeout=10)
        with pytest.raises(RuntimeError, match="producer lease was lost"):
            await bridge.publish(run_id, "messages", {"token": 1})
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError, match="producer lease expired"):
            await asyncio.wait_for(owner, timeout=1)


@pytest.mark.anyio
async def test_redis_finish_producer_lease_flushes_queued_message_frames():
    """Queued token frames land before the active lease key is released."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=64, client=fake)
    run_id = "redis-run-finish-flush"
    key = bridge._stream_key(run_id)

    await bridge.start_producer_lease(run_id)
    await bridge.publish(run_id, "messages", {"token": 0})
    await bridge.publish(run_id, "messages", {"token": 1})
    await bridge.finish_producer_lease(run_id)

    entries = fake.streams[key]
    assert [json.loads(fields["data"]) for _event_id, fields in entries] == [{"token": 0}, {"token": 1}]
    assert bridge._producer_active_key(run_id) not in fake.values


@pytest.mark.anyio
async def test_redis_abort_producer_lease_discards_queued_message_frames():
    """An aborted producer drops the queued token frames instead of writing them."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=64, client=fake)
    run_id = "redis-run-abort-discard"
    key = bridge._stream_key(run_id)

    await bridge.start_producer_lease(run_id)
    await bridge.publish(run_id, "messages", {"token": 0})
    await bridge.abort_producer_lease(run_id)

    assert key not in fake.streams
    assert bridge._producer_active_key(run_id) not in fake.values
    assert bridge._producer_tracking_key(run_id) not in fake.values


def test_redis_is_batched_event_matches_bare_tuple_and_namespaced_messages():
    """Token-mode event classification covers bare, tuple, and subgraph-namespaced names."""
    assert RedisStreamBridge._is_batched_event("messages") is True
    assert RedisStreamBridge._is_batched_event("messages-tuple") is True
    assert RedisStreamBridge._is_batched_event("messages|subgraph:agent-1") is True
    assert RedisStreamBridge._is_batched_event("messages-tuple|subgraph:agent-1") is True
    assert RedisStreamBridge._is_batched_event("values") is False
    assert RedisStreamBridge._is_batched_event("custom|ns1") is False
    assert RedisStreamBridge._is_batched_event("messages_other") is False


@pytest.mark.anyio
async def test_redis_namespaced_and_tuple_message_frames_batch_into_few_round_trips():
    """Subgraph-namespaced ``messages|...`` and ``messages-tuple`` frames coalesce in order."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=128, client=fake)
    run_id = "redis-run-batched-namespaced"
    key = bridge._stream_key(run_id)

    await bridge.start_producer_lease(run_id)
    try:
        before = fake.round_trips
        for index in range(20):
            event_name = "messages|subgraph:agent-1" if index % 2 == 0 else "messages-tuple"
            await bridge.publish(run_id, event_name, {"token": index})
        await bridge.publish(run_id, "values", {"done": True})
        await bridge.publish_end(run_id)
        round_trips = fake.round_trips - before

        entries = fake.streams[key]
        expected_events = ["messages|subgraph:agent-1" if index % 2 == 0 else "messages-tuple" for index in range(20)] + ["values"]
        assert [fields["event"] for _event_id, fields in entries[:-1]] == expected_events
        assert entries[-1][1]["kind"] == "end"
        assert [json.loads(fields["data"]) for _event_id, fields in entries[:-2]] == [{"token": index} for index in range(20)]
        # 20 batched tokens in 1 pipeline + values + END = 3 round trips (far below 22).
        assert round_trips <= 4
    finally:
        await bridge.finish_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_publish_end_surfaces_earlier_batched_token_failure_without_writing_end():
    """A failed queued token fails publish_end immediately and prevents END from landing."""
    from redis.exceptions import ResponseError

    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=64, client=fake)
    run_id = "redis-run-token-fail-before-end"
    key = bridge._stream_key(run_id)
    original_eval = fake._eval

    async def fail_token_eval(script, numkeys, *args):
        if script == _COMPARE_XADD_SCRIPT and len(args) == 10 and args[6] == "event":
            raise ResponseError("OOM command not allowed when used memory > 'maxmemory'.")
        return await original_eval(script, numkeys, *args)

    fake._eval = fail_token_eval
    await bridge.start_producer_lease(run_id)
    try:
        await bridge.publish(run_id, "messages", {"token": 0})
        with pytest.raises(ResponseError, match="OOM command not allowed"):
            await bridge.publish_end(run_id)

        assert fake.streams.get(key, []) == []
    finally:
        await bridge.finish_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_cancelling_control_frame_preserves_accepted_batched_tokens():
    """Cancelling an awaiting values publish does not abort earlier accepted token frames."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=64, client=fake)
    run_id = "redis-run-cancel-control-frame"
    key = bridge._stream_key(run_id)
    eval_started = asyncio.Event()
    release_eval = asyncio.Event()
    original_eval = fake.eval
    gate_first = True

    async def gated_eval(script, numkeys, *args):
        nonlocal gate_first
        if script == _COMPARE_XADD_SCRIPT and gate_first:
            gate_first = False
            eval_started.set()
            await release_eval.wait()
        return await original_eval(script, numkeys, *args)

    await bridge.start_producer_lease(run_id)
    fake.eval = gated_eval
    try:
        await bridge.publish(run_id, "messages", {"token": 0})
        await asyncio.wait_for(eval_started.wait(), timeout=10)

        values_task = asyncio.create_task(bridge.publish(run_id, "values", {"messages": []}))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not values_task.done()

        values_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(values_task, timeout=1)

        release_eval.set()
        await asyncio.wait_for(bridge.publish_end(run_id), timeout=1)

        entries = fake.streams[key]
        assert [fields["kind"] for _event_id, fields in entries] == ["event", "end"]
        assert [fields["event"] for _event_id, fields in entries[:-1]] == ["messages"]
        assert json.loads(entries[0][1]["data"]) == {"token": 0}
    finally:
        release_eval.set()
        await bridge.finish_producer_lease(run_id)


@pytest.mark.anyio
async def test_redis_finish_producer_lease_rejects_backpressure_waiters_without_cancelling_owner():
    """Retiring a lease rejects backpressure waiters instead of writing after release."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=1, client=fake)
    run_id = "redis-run-finish-backpressure"
    key = bridge._stream_key(run_id)
    eval_started = asyncio.Event()
    release_eval = asyncio.Event()
    eval_calls = 0
    original_eval = fake.eval
    owner_cancelled = False

    async def gated_eval(script, numkeys, *args):
        nonlocal eval_calls
        if script == _COMPARE_XADD_SCRIPT:
            eval_calls += 1
            if eval_calls == 1:
                eval_started.set()
                await release_eval.wait()
        return await original_eval(script, numkeys, *args)

    owner_started = asyncio.Event()
    owner_release = asyncio.Event()

    async def owner_loop():
        nonlocal owner_cancelled
        await bridge.start_producer_lease(run_id)
        owner_started.set()
        try:
            await owner_release.wait()
        except asyncio.CancelledError:
            owner_cancelled = True
            raise

    owner = asyncio.create_task(owner_loop())
    await asyncio.wait_for(owner_started.wait(), timeout=10)
    fake.eval = gated_eval
    waiter_one: asyncio.Task[None] | None = None
    waiter_two: asyncio.Task[None] | None = None
    finish_task: asyncio.Task[None] | None = None
    try:
        await bridge.publish(run_id, "messages", {"token": 0})
        await asyncio.wait_for(eval_started.wait(), timeout=10)

        waiter_one = asyncio.create_task(bridge.publish(run_id, "messages", {"token": 1}))
        waiter_two = asyncio.create_task(bridge.publish(run_id, "messages", {"token": 2}))
        for _ in range(10):
            await asyncio.sleep(0)
        assert not waiter_one.done()
        assert not waiter_two.done()

        finish_task = asyncio.create_task(bridge.finish_producer_lease(run_id))
        for _ in range(10):
            await asyncio.sleep(0)
        assert not finish_task.done()

        release_eval.set()
        await asyncio.wait_for(finish_task, timeout=1)
        with pytest.raises(RuntimeError, match="producer lease was already stopped"):
            await asyncio.wait_for(waiter_one, timeout=1)
        with pytest.raises(RuntimeError, match="producer lease was already stopped"):
            await asyncio.wait_for(waiter_two, timeout=1)

        assert eval_calls == 1
        assert owner_cancelled is False
        assert not owner.done()
        assert bridge._producer_active_key(run_id) not in fake.values
        entries = fake.streams[key]
        assert [json.loads(fields["data"]) for _event_id, fields in entries] == [{"token": 0}]
    finally:
        release_eval.set()
        owner_release.set()
        for task in (waiter_one, waiter_two, finish_task, owner):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
async def test_redis_close_rejects_leased_backpressure_waiter_after_flushing_accepted_token():
    """close() flushes accepted leased tokens and rejects waiting publishes instead of dropping them."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=1, client=fake)
    run_id = "redis-run-close-leased-backpressure"
    key = bridge._stream_key(run_id)
    eval_started = asyncio.Event()
    release_eval = asyncio.Event()
    eval_calls = 0
    original_eval = fake.eval

    async def gated_eval(script, numkeys, *args):
        nonlocal eval_calls
        if script == _COMPARE_XADD_SCRIPT:
            eval_calls += 1
            if eval_calls == 1:
                eval_started.set()
                await release_eval.wait()
        return await original_eval(script, numkeys, *args)

    await bridge.start_producer_lease(run_id)
    fake.eval = gated_eval
    waiter: asyncio.Task[None] | None = None
    close_task: asyncio.Task[None] | None = None
    try:
        await bridge.publish(run_id, "messages", {"token": 0})
        await asyncio.wait_for(eval_started.wait(), timeout=10)

        waiter = asyncio.create_task(bridge.publish(run_id, "messages", {"token": 1}))
        for _ in range(10):
            await asyncio.sleep(0)
        assert not waiter.done()

        close_task = asyncio.create_task(bridge.close())
        for _ in range(10):
            await asyncio.sleep(0)

        release_eval.set()
        await asyncio.wait_for(close_task, timeout=1)
        with pytest.raises(RuntimeError, match="Stream bridge is closing"):
            await asyncio.wait_for(waiter, timeout=1)

        assert eval_calls == 1
        assert bridge._publishers == {}
        entries = fake.streams[key]
        assert [json.loads(fields["data"]) for _event_id, fields in entries] == [{"token": 0}]
    finally:
        release_eval.set()
        for task in (waiter, close_task):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
async def test_redis_cleanup_quiesces_unleased_writer_before_deleting_stream():
    """cleanup() stops an unleased fallback writer before deleting the stream."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=64, client=fake)
    run_id = "redis-run-cleanup-unleased-writer"
    eval_started = asyncio.Event()
    release_eval = asyncio.Event()
    original_eval = fake.eval

    async def gated_eval(script, numkeys, *args):
        if script == _XADD_IF_NO_ACTIVE_PRODUCER_SCRIPT:
            eval_started.set()
            await release_eval.wait()
        return await original_eval(script, numkeys, *args)

    fake.eval = gated_eval
    try:
        await bridge.publish(run_id, "messages", {"token": 0})
        await asyncio.wait_for(eval_started.wait(), timeout=10)

        await asyncio.wait_for(bridge.cleanup(run_id), timeout=1)
        assert await bridge.stream_exists(run_id) is False

        release_eval.set()
        for _ in range(10):
            await asyncio.sleep(0)

        assert await bridge.stream_exists(run_id) is False
        assert bridge._publishers == {}
    finally:
        release_eval.set()


@pytest.mark.anyio
async def test_redis_cancelling_publish_while_waiting_for_queue_lock_releases_slot():
    """Cancelling a publish between semaphore acquire and queue lock does not leak a slot."""
    fake = _FakeRedis()
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=1, client=fake)
    run_id = "redis-run-cancel-on-lock"
    key = bridge._stream_key(run_id)

    # Seed the publisher state and hold its queue lock while a publish waits on it.
    state = bridge._publisher_for(run_id)
    try:
        async with state.lock:
            cancelled_publish = asyncio.create_task(bridge.publish(run_id, "messages", {"token": 0}))
            for _ in range(5):
                await asyncio.sleep(0)
            assert not cancelled_publish.done()

            cancelled_publish.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(cancelled_publish, timeout=1)
    finally:
        state.users -= 1
        bridge._release_idle_publisher(run_id, state)

    # Queue capacity (1) must remain available so subsequent publishes do not wedge.
    await asyncio.wait_for(bridge.publish(run_id, "messages", {"token": 1}), timeout=1)
    await asyncio.wait_for(bridge.publish_end(run_id), timeout=1)

    entries = fake.streams[key]
    assert [fields["kind"] for _event_id, fields in entries] == ["event", "end"]
    assert json.loads(entries[0][1]["data"]) == {"token": 1}


@pytest.mark.anyio
async def test_redis_subscribe_waits_for_first_publish(redis_bridge: RedisStreamBridge):
    """A subscriber that starts before the first XADD must not receive END."""
    run_id = "redis-run-first-publish"
    received = []

    async def publish_later() -> None:
        await anyio.sleep(0.05)
        await redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
        await redis_bridge.publish_end(run_id)

    with anyio.fail_after(2):
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(publish_later)
            async for entry in redis_bridge.subscribe(run_id, heartbeat_interval=0.01):
                if entry is HEARTBEAT_SENTINEL:
                    continue
                received.append(entry)
                if entry is END_SENTINEL:
                    break

    assert [entry.event for entry in received[:-1]] == ["metadata"]
    assert received[-1] is END_SENTINEL


@pytest.mark.anyio
async def test_redis_stream_exists_reports_cleanup(redis_bridge: RedisStreamBridge):
    """Callers can detect when retained Redis stream data has been cleaned up."""
    run_id = "redis-run-post-cleanup"
    await redis_bridge.publish(run_id, "event-1", {"n": 1})
    await redis_bridge.publish_end(run_id)

    assert await redis_bridge.stream_exists(run_id) is True
    await redis_bridge.cleanup(run_id)
    assert await redis_bridge.stream_exists(run_id) is False


@pytest.mark.anyio
async def test_redis_transient_error_retries():
    """Transient RedisError during XREAD should be retried, not propagated."""
    from redis.exceptions import RedisError

    fake = _FakeRedis()
    call_count = 0
    original_xread = fake.xread

    async def flaky_xread(streams, count=None, block=None):
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            raise RedisError("Transient connection error")
        return await original_xread(streams, count=count, block=block)

    fake.xread = flaky_xread
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=2, client=fake)

    run_id = "redis-run-retry"
    await bridge.publish(run_id, "event-1", {"n": 1})
    await bridge.publish_end(run_id)

    received = []
    with anyio.fail_after(5):
        async for entry in bridge.subscribe(run_id, heartbeat_interval=0.01):
            received.append(entry)
            if entry is END_SENTINEL:
                break

    assert call_count > 2
    assert [e.event for e in received[:-1]] == ["event-1"]
    assert received[-1] is END_SENTINEL


@pytest.mark.anyio
async def test_redis_transient_error_gives_up_after_max_retries():
    """After exceeding max consecutive errors, RedisError should propagate."""
    from redis.exceptions import RedisError

    fake = _FakeRedis()

    async def always_fail_xread(streams, count=None, block=None):
        raise RedisError("Persistent connection error")

    fake.xread = always_fail_xread
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=2, client=fake)

    with pytest.raises(RedisError, match="Persistent connection error"):
        async for _ in bridge.subscribe("redis-run-fail", heartbeat_interval=0.01):
            pass


@pytest.mark.anyio
async def test_redis_blocking_wakeup_error_gives_up_after_max_retries():
    """Successful snapshots must not hide a permanently failing blocking XREAD."""
    from redis.exceptions import RedisError

    fake = _FakeRedis()
    original_xread = fake.xread

    async def fail_blocking_xread(streams, count=None, block=None):
        if block is not None:
            raise RedisError("Persistent blocking connection error")
        return await original_xread(streams, count=count, block=block)

    fake.xread = fail_blocking_xread
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=2, client=fake)

    with pytest.raises(RedisError, match="Persistent blocking connection error"):
        async for _ in bridge.subscribe("redis-run-blocking-fail", heartbeat_interval=0.01):
            pass


# ---------------------------------------------------------------------------
# Factory tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "heartbeat_interval",
    [
        True,
        False,
        0,
        -1,
        float("inf"),
        float("-inf"),
        float("nan"),
        MAX_HEARTBEAT_INTERVAL_SECONDS + 1,
    ],
)
def test_stream_bridge_config_rejects_invalid_heartbeat_interval(heartbeat_interval):
    with pytest.raises(ValidationError):
        StreamBridgeConfig(heartbeat_interval_seconds=heartbeat_interval)


def test_stream_bridge_config_accepts_numeric_heartbeat_string():
    config = StreamBridgeConfig(heartbeat_interval_seconds="2.5")

    assert config.heartbeat_interval_seconds == 2.5


def test_stream_bridge_producer_lease_recovery_requires_explicit_activation():
    assert StreamBridgeConfig().producer_lease_recovery_enabled is False
    assert StreamBridgeConfig(producer_lease_recovery_enabled=True).producer_lease_recovery_enabled is True


@pytest.mark.parametrize(
    "cleanup_delay",
    [
        True,
        False,
        -1,
        float("inf"),
        float("-inf"),
        float("nan"),
        MAX_RECOVERED_STREAM_CLEANUP_DELAY_SECONDS + 1,
    ],
)
def test_stream_bridge_config_rejects_invalid_recovered_stream_cleanup_delay(cleanup_delay):
    with pytest.raises(ValidationError, match="recovered_stream_cleanup_delay_seconds"):
        StreamBridgeConfig(recovered_stream_cleanup_delay_seconds=cleanup_delay)


@pytest.mark.parametrize("cleanup_delay", [0, 60, MAX_RECOVERED_STREAM_CLEANUP_DELAY_SECONDS])
def test_stream_bridge_config_accepts_valid_recovered_stream_cleanup_delay(cleanup_delay):
    """A delay of 0 is a valid 'delete as soon as END is published' setting."""
    config = StreamBridgeConfig(recovered_stream_cleanup_delay_seconds=cleanup_delay)

    assert config.recovered_stream_cleanup_delay_seconds == float(cleanup_delay)


@pytest.mark.parametrize("heartbeat_interval", [True, MAX_HEARTBEAT_INTERVAL_SECONDS + 1])
def test_memory_bridge_rejects_invalid_default_heartbeat(heartbeat_interval):
    with pytest.raises(ValueError, match="heartbeat_interval"):
        MemoryStreamBridge(heartbeat_interval=heartbeat_interval)


@pytest.mark.anyio
async def test_redis_bridge_rejects_oversized_subscription_heartbeat_before_io():
    fake = _FakeRedis()

    async def fail_if_called(*_args, **_kwargs):
        pytest.fail("Redis I/O must not start for an invalid heartbeat interval")

    fake.xrange = fail_if_called
    bridge = RedisStreamBridge(redis_url="redis://fake", client=fake)

    with pytest.raises(ValueError, match="heartbeat_interval"):
        await anext(
            bridge.subscribe(
                "redis-run-oversized-heartbeat",
                heartbeat_interval=MAX_HEARTBEAT_INTERVAL_SECONDS + 1,
            )
        )


@pytest.mark.anyio
async def test_make_stream_bridge_defaults():
    """make_stream_bridge() with no config yields a MemoryStreamBridge."""
    async with make_stream_bridge() as bridge:
        assert isinstance(bridge, MemoryStreamBridge)
        assert bridge.heartbeat_interval == 15.0


@pytest.mark.anyio
async def test_make_stream_bridge_passes_memory_heartbeat():
    set_stream_bridge_config(
        StreamBridgeConfig(
            type="memory",
            heartbeat_interval_seconds=2.5,
        )
    )
    try:
        async with make_stream_bridge() as bridge:
            assert isinstance(bridge, MemoryStreamBridge)
            assert bridge.heartbeat_interval == 2.5
    finally:
        set_stream_bridge_config(None)


# ---------------------------------------------------------------------------
# _resolve_start_offset: O(1) seq-indexed resolution
# ---------------------------------------------------------------------------


def _linear_resolve(stream, last_event_id):
    """The original linear-scan resolver, kept as a parity reference."""
    if last_event_id is None:
        return stream.start_offset
    for index, entry in enumerate(stream.events):
        if entry.id == last_event_id:
            return stream.start_offset + index + 1
    return stream.start_offset


@pytest.mark.parametrize(
    "event_id,expected",
    [
        ("1718000000000-0", 0),
        ("1718000000000-42", 42),
        ("١-0", None),
        ("1-٠", None),
        ("١-٠", None),
        ("1-" + "9" * 5000, None),
        ("-1", None),  # malformed live-tail sentinel, not a valid event id
        ("garbage", None),  # no separator
        ("1718000000000-x", None),  # non-integer seq
        ("", None),
    ],
)
def test_parse_event_seq(event_id, expected):
    assert MemoryStreamBridge._parse_event_seq(event_id) == expected


@pytest.mark.parametrize(
    "event_id,expected",
    [
        ("0", (0, 0)),
        ("0-0", (0, 0)),
        ("1718000000000", (1718000000000, 0)),
        ("1718000000000-42", (1718000000000, 42)),
        ("18446744073709551615", (18446744073709551615, 0)),
        ("18446744073709551615-0", (18446744073709551615, 0)),
        ("1-18446744073709551615", (1, 18446744073709551615)),
        ("18446744073709551615-18446744073709551615", (18446744073709551615, 18446744073709551615)),
        ("18446744073709551616", None),
        ("18446744073709551616-0", None),
        ("1-18446744073709551616", None),
        ("9" * 5000 + "-0", None),
        ("1-" + "9" * 5000, None),
        ("١-0", None),
        ("1-٠", None),
        ("١-٠", None),
        ("", None),
        ("-1", None),
        ("garbage", None),
        ("1-", None),
        ("1--1", None),
        ("1-0-0", None),
        ("1-0\n", None),
    ],
)
def test_parse_stream_id(event_id, expected):
    assert RedisStreamBridge._parse_stream_id(event_id) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("event_id", "expected"),
    [("0", True), ("0-0", True), ("123", True), ("123-4", True), ("abc", False), ("", False), (None, False), ("18446744073709551616-0", False)],
)
async def test_redis_is_replay_cursor_matches_subscribe_gap_detection(redis_bridge, event_id, expected):
    run_id = "redis-run-cursor-format"
    await redis_bridge.publish(run_id, "values", {"step": 1})
    await redis_bridge.publish_end(run_id)
    with anyio.fail_after(2):
        entries = [entry async for entry in redis_bridge.subscribe(run_id, last_event_id=event_id)]

    assert isinstance(entries[0], StreamGap) is expected
    if expected:
        assert entries[0].requested_event_id == event_id
    assert redis_bridge.is_replay_cursor(event_id) is expected


@pytest.mark.anyio
async def test_resolve_start_offset_matches_linear_scan():
    """Retained and unknown cursors preserve the previous linear-scan behavior."""
    bridge = MemoryStreamBridge(queue_maxsize=4)
    run_id = "run-parity"
    ids = []
    for i in range(10):
        await bridge.publish(run_id, f"e{i}", {"i": i})
        ids.append(bridge._streams[run_id].events[-1].id)  # includes ids that later evict
    stream = bridge._streams[run_id]
    assert stream.start_offset == 6  # 10 published, buffer of 4 retains seq 6..9

    # A foreign id: a retained event's seq but a different timestamp -> must NOT match.
    ts, _, seq_text = stream.events[0].id.rpartition("-")
    foreign_id = f"{int(ts) + 1}-{seq_text}"

    candidates = [None, "garbage", "1718000000000-x", "999999-999999", foreign_id, *ids[5:]]
    for eid in candidates:
        assert bridge._resolve_start_offset(stream, eid) == _linear_resolve(stream, eid), eid

    for evicted_id in ids[:5]:
        assert bridge._resolve_start_offset(stream, evicted_id) == StreamGap(
            requested_event_id=evicted_id,
            earliest_available_event_id=stream.events[0].id,
            latest_available_event_id=stream.events[-1].id,
        )


@pytest.mark.anyio
async def test_memory_low_numeric_foreign_cursor_conservatively_yields_gap():
    """An unverifiable numeric cursor below the watermark takes the safe path."""
    bridge = MemoryStreamBridge(queue_maxsize=2)
    run_id = "run-low-foreign-cursor"
    for index in range(3):
        await bridge.publish(run_id, f"e{index}", {"index": index})

    stream = bridge._streams[run_id]
    timestamp, _, _sequence = stream.events[0].id.rpartition("-")
    foreign_evicted_id = f"{int(timestamp) + 1}-0"

    assert bridge._resolve_start_offset(stream, foreign_evicted_id) == StreamGap(
        requested_event_id=foreign_evicted_id,
        earliest_available_event_id=stream.events[0].id,
        latest_available_event_id=stream.events[-1].id,
    )


@pytest.mark.anyio
async def test_subscribe_with_unknown_last_event_id_replays_from_earliest():
    """A foreign/garbage Last-Event-ID falls back to replaying retained events."""
    bridge = MemoryStreamBridge(queue_maxsize=10)
    run_id = "run-unknown-id"
    await bridge.publish(run_id, "first", {})
    await bridge.publish(run_id, "second", {})
    await bridge.publish_end(run_id)

    received = []
    async for entry in bridge.subscribe(run_id, last_event_id="not-a-real-id", heartbeat_interval=1.0):
        received.append(entry)
        if entry is END_SENTINEL:
            break

    assert [entry.event for entry in received[:-1]] == ["first", "second"]
    assert received[-1] is END_SENTINEL


@pytest.mark.anyio
@pytest.mark.parametrize(
    "last_event_id",
    [
        pytest.param("-1", id="sentinel"),
        pytest.param("1-" + "9" * 5000, id="oversized-sequence"),
        pytest.param("١-0", id="non-ascii-milliseconds"),
        pytest.param("1-٠", id="non-ascii-sequence"),
        pytest.param("١-٠", id="non-ascii-both-components"),
    ],
)
async def test_memory_malformed_last_event_id_is_not_reported_as_gap(last_event_id: str):
    """Malformed cursor policy stays separate from valid evicted cursors."""
    bridge = MemoryStreamBridge(queue_maxsize=2)
    run_id = "run-malformed-id"
    await bridge.publish(run_id, "evicted", {})
    await bridge.publish(run_id, "first", {})
    await bridge.publish(run_id, "second", {})
    await bridge.publish_end(run_id)

    received = [
        entry
        async for entry in bridge.subscribe(
            run_id,
            last_event_id=last_event_id,
            heartbeat_interval=1.0,
        )
    ]

    assert [entry.event for entry in received[:-1]] == ["first", "second"]
    assert received[-1] is END_SENTINEL
    assert all(not isinstance(entry, StreamGap) for entry in received)


@pytest.mark.anyio
async def test_memory_make_gap_handles_empty_events_buffer():
    """_make_gap returns StreamGap with None bounds when events deque is empty."""
    bridge = MemoryStreamBridge(queue_maxsize=2)
    run_id = "run-empty-stream-gap"
    stream = bridge._get_or_create_stream(run_id)
    assert len(stream.events) == 0

    gap = bridge._make_gap(stream, "100-0")
    assert gap == StreamGap(
        requested_event_id="100-0",
        earliest_available_event_id=None,
        latest_available_event_id=None,
    )


def test_memory_stream_bridge_clamps_queue_maxsize():
    """queue_maxsize <= 0 is clamped to at least 1."""
    bridge = MemoryStreamBridge(queue_maxsize=0)
    assert bridge._maxsize == 1
    bridge_neg = MemoryStreamBridge(queue_maxsize=-5)
    assert bridge_neg._maxsize == 1


def test_stream_bridge_config_validates_queue_maxsize():
    """StreamBridgeConfig rejects queue_maxsize < 1."""
    with pytest.raises(ValidationError):
        StreamBridgeConfig(queue_maxsize=0)
    with pytest.raises(ValidationError):
        StreamBridgeConfig(queue_maxsize=-1)


@pytest.mark.anyio
async def test_memory_subscribe_replays_gap_when_buffer_empty_and_cursor_behind_watermark():
    """Subscribing with a cursor behind start_offset when buffer is empty yields StreamGap with None bounds."""
    bridge = MemoryStreamBridge(queue_maxsize=2)
    run_id = "run-empty-retained-gap"
    stream = bridge._get_or_create_stream(run_id)
    # Simulate a stream whose retained buffer was cleared / advanced
    stream.start_offset = 10
    stream.events.clear()

    received = [
        entry
        async for entry in bridge.subscribe(
            run_id,
            last_event_id="5-0",
            heartbeat_interval=0.1,
        )
    ]
    assert len(received) == 1
    assert received[0] == StreamGap(
        requested_event_id="5-0",
        earliest_available_event_id=None,
        latest_available_event_id=None,
    )


@pytest.mark.anyio
async def test_make_stream_bridge_uses_docker_redis_env(monkeypatch):
    """Docker can enable Redis bridge without editing config.yaml."""
    set_stream_bridge_config(None)
    monkeypatch.setenv("DEER_FLOW_STREAM_BRIDGE_REDIS_URL", "redis://redis:6379/0")
    try:
        async with make_stream_bridge() as bridge:
            assert isinstance(bridge, RedisStreamBridge)
            assert bridge._redis_url == "redis://redis:6379/0"
    finally:
        set_stream_bridge_config(None)


@pytest.mark.anyio
async def test_make_stream_bridge_passes_redis_options(monkeypatch):
    """Redis options from config should be forwarded to Redis bridge setup."""
    import deerflow.runtime.stream_bridge.redis as redis_module

    captured: dict = {}

    def fake_from_url(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return _FakeRedis()

    monkeypatch.setattr(redis_module.Redis, "from_url", staticmethod(fake_from_url))
    set_stream_bridge_config(
        StreamBridgeConfig(
            type="redis",
            redis_url="redis://fake:6379/0",
            heartbeat_interval_seconds=2.5,
            max_connections=50,
            stream_ttl_seconds=42,
            producer_lease_recovery_enabled=True,
            legacy_end_scan_enabled=False,
        )
    )
    try:
        async with make_stream_bridge() as bridge:
            assert isinstance(bridge, RedisStreamBridge)
            assert bridge.heartbeat_interval == 2.5
            assert bridge._stream_ttl_seconds == 42
            assert bridge.producer_lease_recovery_enabled is True
            assert bridge._legacy_end_scan_enabled is False
        assert captured["max_connections"] == 50
        assert captured["decode_responses"] is True
    finally:
        set_stream_bridge_config(None)


# ---------------------------------------------------------------------------
# Integration tests against a real Redis server
# ---------------------------------------------------------------------------
#
# Opt-in and self-skipping: when no Redis is reachable these are skipped so
# `make test` stays green without Redis. Point at a server with
# DEER_FLOW_TEST_REDIS_URL (defaults to redis://localhost:6379/15 — DB 15 to
# avoid clobbering real data) and select with `pytest -m integration`. They
# cover what _FakeRedis only approximates: real XADD/XREAD semantics, live-tail
# reconnects for malformed Last-Event-ID values, the server <ms>-<seq> ID
# format, and MAXLEN trimming.

REDIS_TEST_URL = os.environ.get("DEER_FLOW_TEST_REDIS_URL", "redis://localhost:6379/15")


def _redis_available() -> bool:
    try:
        import redis  # sync client, used only for the connectivity probe
    except ImportError:
        return False
    try:
        client = redis.Redis.from_url(REDIS_TEST_URL, socket_connect_timeout=0.5)
        try:
            client.ping()
        finally:
            client.close()
        return True
    except Exception:
        return False


requires_redis = pytest.mark.skipif(not _redis_available(), reason=f"Redis not reachable at {REDIS_TEST_URL}")


@pytest.fixture
async def real_redis_bridge():
    from redis.asyncio import Redis

    client = Redis.from_url(REDIS_TEST_URL, decode_responses=True)
    key_prefix = f"deerflow:test:{uuid.uuid4().hex}"
    bridge = RedisStreamBridge(redis_url=REDIS_TEST_URL, queue_maxsize=2, key_prefix=key_prefix, client=client)
    try:
        yield bridge
    finally:
        async for key in client.scan_iter(f"{key_prefix}:*"):
            await client.delete(key)
        await client.aclose()


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_publish_subscribe_and_id_format(real_redis_bridge):
    run_id = "integ-basic"
    await real_redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
    await real_redis_bridge.publish(run_id, "values", {"step": 1})
    await real_redis_bridge.publish_end(run_id)

    received = []
    async for entry in real_redis_bridge.subscribe(run_id, heartbeat_interval=1.0):
        received.append(entry)
        if entry is END_SENTINEL:
            break

    assert [e.event for e in received[:-1]] == ["metadata", "values"]
    assert received[0].data == {"run_id": run_id}
    assert received[-1] is END_SENTINEL
    # Real Redis stream IDs use the <ms>-<seq> format the fake only approximates.
    assert re.match(r"^\d+-\d+$", received[0].id), received[0].id


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_batched_message_frames_keep_order_in_real_pipelines(real_redis_bridge):
    """Pipelined token batches are appended in order by a real Redis server."""
    bridge = RedisStreamBridge(
        redis_url=REDIS_TEST_URL,
        queue_maxsize=512,
        key_prefix=real_redis_bridge._key_prefix,
        client=real_redis_bridge._redis,
    )
    run_id = "integ-batched-messages"
    key = bridge._stream_key(run_id)
    await bridge.start_producer_lease(run_id)
    try:
        for index in range(300):
            await bridge.publish(run_id, "messages", {"token": index})
        await bridge.publish_end(run_id)

        entries = await bridge._redis.xrange(key)
        kinds = [fields["kind"] for _event_id, fields in entries]
        assert kinds == ["event"] * 300 + ["end"]
        assert [json.loads(fields["data"]) for _event_id, fields in entries[:-1]] == [{"token": index} for index in range(300)]
    finally:
        await bridge.finish_producer_lease(run_id)


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_owned_end_rejects_late_messages(real_redis_bridge):
    bridge = real_redis_bridge
    run_id = "owned-sealed"
    assert await bridge.start_producer_lease(run_id)
    try:
        await bridge.publish(run_id, "messages", {"token": "A"})
        await bridge.publish_end(run_id)
        with pytest.raises(RuntimeError, match="already ended"):
            await bridge.publish(run_id, "messages", {"token": "late"})
        await bridge.publish_end(run_id)
        rows = await bridge._redis.xrange(bridge._stream_key(run_id))
        assert [f.get("event") or f["kind"] for _, f in rows] == ["messages", "end"]
    finally:
        await bridge.finish_producer_lease(run_id)


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_batched_publish_after_end_surfaces_already_ended(real_redis_bridge):
    """A queued message frame rejected by a sealed stream fails the next publish."""
    bridge = RedisStreamBridge(
        redis_url=REDIS_TEST_URL,
        queue_maxsize=64,
        key_prefix=real_redis_bridge._key_prefix,
        client=real_redis_bridge._redis,
    )
    run_id = "integ-batched-after-end"
    await bridge.publish(run_id, "metadata", {"run_id": run_id})
    await bridge.publish_end(run_id)

    await bridge.publish(run_id, "messages", {"token": 0})
    with pytest.raises(RuntimeError, match="already ended"):
        await bridge.publish(run_id, "values", {"messages": []})
    with pytest.raises(RuntimeError, match="already ended"):
        await bridge.publish_end(run_id)


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_publish_end_surfaces_earlier_token_failure_on_sealed_stream(real_redis_bridge):
    """Queuing a token on a sealed stream and calling publish_end immediately raises."""
    bridge = RedisStreamBridge(
        redis_url=REDIS_TEST_URL,
        queue_maxsize=64,
        key_prefix=real_redis_bridge._key_prefix,
        client=real_redis_bridge._redis,
    )
    run_id = "integ-batched-after-end-immediate-end"
    await bridge.publish(run_id, "metadata", {"run_id": run_id})
    await bridge.publish_end(run_id)

    await bridge.publish(run_id, "messages", {"token": 0})
    with pytest.raises(RuntimeError, match="already ended"):
        await bridge.publish_end(run_id)


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_end_is_idempotent_across_independent_clients():
    """Concurrent END writers must serialize through Redis, not local process state."""
    from redis.asyncio import Redis

    clients = [
        Redis.from_url(REDIS_TEST_URL, decode_responses=True),
        Redis.from_url(REDIS_TEST_URL, decode_responses=True),
    ]
    key_prefix = f"deerflow:test:{uuid.uuid4().hex}"
    bridges = [
        RedisStreamBridge(
            redis_url=REDIS_TEST_URL,
            queue_maxsize=2,
            key_prefix=key_prefix,
            client=client,
        )
        for client in clients
    ]
    run_id = "integ-end-idempotent"
    key = bridges[0]._stream_key(run_id)
    try:
        await bridges[0].publish(run_id, "metadata", {"run_id": run_id})
        await asyncio.gather(*(bridge.publish_end(run_id) for bridge in bridges))
        await asyncio.gather(*(bridge.publish_end(run_id) for bridge in bridges))

        entries = await clients[0].xrange(key)
        assert [fields["kind"] for _event_id, fields in entries] == ["event", "end"]

        first_event_id = entries[0][0]
        replayed = [
            entry
            async for entry in bridges[1].subscribe(
                run_id,
                last_event_id=first_event_id,
                heartbeat_interval=1.0,
            )
        ]
        assert replayed == [END_SENTINEL]
    finally:
        async for existing_key in clients[0].scan_iter(f"{key_prefix}:*"):
            await clients[0].delete(existing_key)
        await asyncio.gather(*(client.aclose() for client in clients))


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_expired_producer_recovery_preserves_replay(real_redis_bridge):
    bridge = real_redis_bridge
    client = bridge._redis
    run_id = "integ-expired-producer"
    key = bridge._stream_key(run_id)
    peer = RedisStreamBridge(redis_url=REDIS_TEST_URL, key_prefix=bridge._key_prefix, queue_maxsize=2)
    try:
        await bridge.publish(run_id, "metadata", {})
        await peer.cleanup_expired_producer(run_id)
        await bridge.start_producer_lease(run_id)
        assert not await peer.cleanup_expired_producer(run_id)
        await bridge.publish(run_id, "values", {"tail": True})
        await bridge.finish_producer_lease(run_id)
        before = await client.xrange(key)
        assert [fields["kind"] for _, fields in before] == ["event", "event"]
        await client.expire(key, 60)

        await asyncio.gather(bridge.cleanup_expired_producer(run_id), peer.cleanup_expired_producer(run_id))
        entries = await client.xrange(key)
        assert entries[:-1] == before
        assert entries[-1][1]["kind"] == "end"
        assert 0 < await client.ttl(key) <= 60
        assert await peer.producer_lease_state(run_id) == StreamProducerLeaseState.untracked
        with anyio.fail_after(2):
            assert [entry async for entry in peer.subscribe(run_id, last_event_id=before[-1][0])] == [END_SENTINEL]
    finally:
        await bridge.finish_producer_lease(run_id)
        await peer.close()


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_recovery_end_cannot_race_active_owner(real_redis_bridge):
    """Recovery may append END only after the valid producer's lease is released."""
    from redis.asyncio import Redis

    recovery_client = Redis.from_url(REDIS_TEST_URL, decode_responses=True)
    recovery = RedisStreamBridge(
        redis_url=REDIS_TEST_URL,
        queue_maxsize=2,
        key_prefix=real_redis_bridge._key_prefix,
        client=recovery_client,
    )
    run_id = "integ-end-owner-recovery-race"
    key = real_redis_bridge._stream_key(run_id)
    try:
        await real_redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
        await real_redis_bridge.start_producer_lease(run_id)

        owner_result, recovery_result = await asyncio.gather(
            real_redis_bridge.publish_end(run_id),
            recovery.publish_end(run_id),
            return_exceptions=True,
        )
        assert owner_result is None
        assert isinstance(recovery_result, RuntimeError)
        assert "active producer" in str(recovery_result)

        entries = await recovery_client.xrange(key)
        assert [fields["kind"] for _event_id, fields in entries] == ["event", "end"]

        await real_redis_bridge.finish_producer_lease(run_id)
        await recovery.publish_end(run_id)
        entries = await recovery_client.xrange(key)
        assert [fields["kind"] for _event_id, fields in entries] == ["event", "end"]
    finally:
        await real_redis_bridge.finish_producer_lease(run_id)
        await recovery_client.aclose()


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_end_retry_after_lost_ack_is_idempotent(real_redis_bridge):
    """A retry confirms the retained END without appending a duplicate."""
    run_id = "integ-end-lost-ack"
    key = real_redis_bridge._stream_key(run_id)

    await real_redis_bridge.start_producer_lease(run_id)
    try:
        await real_redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
        lossy = _LostAckRedis(real_redis_bridge._redis)
        real_redis_bridge._redis = lossy
        lossy.drop_next_successful_eval = True

        with pytest.raises(TimeoutError, match="lost Redis EVAL acknowledgement"):
            await real_redis_bridge.publish_end(run_id)

        with pytest.raises(RuntimeError, match="already ended"):
            await real_redis_bridge.publish(run_id, "messages", {"token": "late"})
        await real_redis_bridge.publish_end(run_id)

        entries = await lossy.xrange(key)
        assert [fields["kind"] for _event_id, fields in entries] == ["event", "end"]
    finally:
        await real_redis_bridge.finish_producer_lease(run_id)


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_cleanup_prevents_late_end_from_recreating_stream(real_redis_bridge):
    """An END retry after cleanup is acknowledged as a no-op, not a resurrection."""
    run_id = "integ-end-after-cleanup"
    key = real_redis_bridge._stream_key(run_id)

    await real_redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
    await real_redis_bridge.publish_end(run_id)
    await real_redis_bridge.cleanup(run_id)
    assert await real_redis_bridge._redis.exists(key) == 0

    await real_redis_bridge.publish_end(run_id)

    assert await real_redis_bridge._redis.exists(key) == 0


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
@pytest.mark.parametrize("owned", [False, True], ids=["recovery", "owner"])
async def test_redis_integration_legacy_midstream_end_allows_data_but_deduplicates_end(real_redis_bridge, owned: bool):
    """Pin the fake's legacy-stream decisions against the real Lua scripts."""
    client = real_redis_bridge._redis
    bridge = RedisStreamBridge(redis_url=REDIS_TEST_URL, queue_maxsize=8, key_prefix=real_redis_bridge._key_prefix, client=client)
    run_id = "integ-legacy-data-after-end"
    key = bridge._stream_key(run_id)
    if owned:
        await bridge.start_producer_lease(run_id)
    try:
        await client.xadd(key, {"kind": "end"})
        await client.xadd(key, {"kind": "event", "event": "legacy-late", "data": "{}"})
        before = await client.xrange(key)

        await bridge.publish(run_id, "current-data", {"step": 2})

        entries = await client.xrange(key)
        assert entries[:2] == before
        assert len(entries) == 3
        assert entries[-1][1]["event"] == "current-data"
        await bridge.publish_end(run_id)
        if owned:
            await bridge.finish_producer_lease(run_id)
            await bridge.cleanup_expired_producer(run_id)
        assert await client.xrange(key) == entries
    finally:
        if owned:
            await bridge.finish_producer_lease(run_id)


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_owned_end_recreates_missing_buffer_with_live_lease(real_redis_bridge):
    """A live owner retains the existing XADD behavior after buffer removal."""
    bridge = real_redis_bridge
    client = bridge._redis
    run_id = "integ-owned-missing-buffer"
    key = bridge._stream_key(run_id)
    await bridge.start_producer_lease(run_id)
    try:
        await bridge.publish(run_id, "metadata", {})
        await client.delete(key)

        await bridge.publish_end(run_id)

        assert [fields["kind"] for _event_id, fields in await client.xrange(key)] == ["end"]
    finally:
        await bridge.finish_producer_lease(run_id)


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_replay_transfers_only_requested_payloads(real_redis_bridge):
    """A retained boundary must not send an extra copy of its data to the subscriber."""
    bridge = real_redis_bridge
    run_id = "integ-replay-bounds"
    await bridge.publish(run_id, "values", {"text": "already-seen"})
    # Use a synchronous frame so both entries are visible before XRANGE.
    await bridge.publish(run_id, "updates", {"text": "next-token"})
    key = bridge._stream_key(run_id)
    first, last = await bridge._redis.xrange(key)

    # Inspect just this client's script responses on both cold and warm reads.
    bounds = defaultdict(list)

    def capture(command, reply, **kwargs):
        bounds[command].append(reply)
        return reply

    for command in ("EVAL", "EVALSHA"):
        bridge._redis.set_response_callback(command, partial(capture, command))
    for _ in range(2):
        stream = bridge.subscribe(run_id, last_event_id=first[0])
        try:
            with anyio.fail_after(2):
                event = await anext(stream)
            assert event.id == last[0]
            assert event.data == {"text": "next-token"}
        finally:
            await stream.aclose()
    # The entire stream fits in one read. Only the retained count and END
    # flag are needed to decide whether the cursor precedes the first ID.
    expected = [[2, 0]]
    assert bounds == {"EVAL": expected, "EVALSHA": expected}


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
@pytest.mark.parametrize("size", [63, 64, 65, 67])
async def test_redis_integration_replay_checks_the_cursor_across_batches(real_redis_bridge, size: int):
    bridge = real_redis_bridge
    key = bridge._stream_key("replay")
    end_id = f"{size * 2}-0"
    async with bridge._redis.pipeline(transaction=False) as pipe:
        for index in range(1, size):
            pipe.xadd(key, {"kind": "event", "data": str(index)}, id=f"{index * 2}-0")
        pipe.xadd(key, {"kind": "end"}, id=end_id)
        await pipe.execute()

    # The first cursor exists. The second falls between two retained IDs.
    for cursor in ("2-0", "3-0"):
        with anyio.fail_after(3):
            items = [item async for item in bridge.subscribe("replay", last_event_id=cursor)]
        assert [item.data for item in items[:-1]] == list(range(2, size))
        assert items[-1] is END_SENTINEL
    for cursor in ("1-0", f"{size * 2 + 1}-0"):
        with anyio.fail_after(3):
            assert [item async for item in bridge.subscribe("replay", last_event_id=cursor)] == [StreamGap(cursor, "2-0", end_id)]


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
@pytest.mark.parametrize(
    ("command", "error"),
    [
        ("eval", """ERR unknown command 'EVAL', with args beginning with: 'if fields[index] == "kind"'"""),
        ("evalsha", "ERR unknown command 'EVALSHA', with args beginning with:"),
        ("evalsha", "ERR unknown command `EVALSHA`, with args beginning with:"),
    ],
)
async def test_redis_integration_replay_without_scripting_command(real_redis_bridge, monkeypatch, command, error):
    """A renamed EVALSHA can fail only after the first 64 events were delivered."""
    bridge = real_redis_bridge
    key = bridge._stream_key("replay")
    async with bridge._redis.pipeline(transaction=False) as pipe:
        for index in range(65):
            pipe.xadd(key, {"kind": "event", "data": str(index)})
        pipe.xadd(key, {"kind": "end"})
        await pipe.execute()

    # Have Redis return the server error through redis-py's real pipeline
    # without renaming a command for every client of the test server.
    attempts = 0

    def unavailable(pipe, *args):
        nonlocal attempts
        attempts += 1
        return pipe.execute_command("EVAL", "return redis.error_reply(ARGV[1])", 0, error)

    monkeypatch.setattr(f"redis.asyncio.client.Pipeline.{command}", unavailable)
    with anyio.fail_after(3):
        items = [item async for item in bridge.subscribe("replay")]
    assert attempts == 1
    assert [item.data for item in items[:-1]] == list(range(65))
    assert items[-1] is END_SENTINEL


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
@pytest.mark.parametrize("error", ["unknown command 'EVALSHA_RO'", "unknown command 'XREAD'", "other failure in EVALSHA"])
async def test_redis_integration_replay_propagates_unrelated_errors(real_redis_bridge, monkeypatch, error):
    from redis.exceptions import ResponseError

    await real_redis_bridge.publish_end("replay")
    monkeypatch.setattr("deerflow.runtime.stream_bridge.redis._READ_RETAINED_BOUNDS_SCRIPT", f'return redis.error_reply("ERR {error}")')
    with pytest.raises(ResponseError, match=error):
        await anext(real_redis_bridge.subscribe("replay"))


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_trim_between_script_miss_and_retry(real_redis_bridge, monkeypatch):
    """A failed EXEC can already contain rows that the retry must discard."""
    bridge = real_redis_bridge
    client = bridge._redis
    key = bridge._stream_key("retry")
    await bridge.publish("retry", "messages", {"step": 1})
    await bridge.publish("retry", "messages", {"step": 2})
    await bridge.publish_end("retry")
    first, _, end = await client.xrange(key)
    assert [item async for item in bridge.subscribe("retry", last_event_id=end[0])] == [END_SENTINEL]

    # Force a real NOSCRIPT without flushing other users' scripts. Trim only
    # after Redis executed the failed transaction and before the next one.
    monkeypatch.setattr("deerflow.runtime.stream_bridge.redis._READ_RETAINED_BOUNDS_SHA", "0" * 40)
    pipeline = client.pipeline

    @asynccontextmanager
    async def trim_on_miss(*args, **kwargs):
        try:
            async with pipeline(*args, **kwargs) as pipe:
                yield pipe
        except NoScriptError:
            await client.xtrim(key, maxlen=1, approximate=False)
            raise

    monkeypatch.setattr(client, "pipeline", trim_on_miss)
    with anyio.fail_after(3):
        items = [item async for item in bridge.subscribe("retry", last_event_id=first[0])]
    assert items == [StreamGap(first[0], end[0], end[0])]


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_replays_after_last_event_id(real_redis_bridge):
    run_id = "integ-replay"
    await real_redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
    await real_redis_bridge.publish(run_id, "values", {"step": 1})
    await real_redis_bridge.publish_end(run_id)

    first_pass = []
    async for entry in real_redis_bridge.subscribe(run_id, heartbeat_interval=1.0):
        first_pass.append(entry)
        if entry is END_SENTINEL:
            break

    received = []
    async for entry in real_redis_bridge.subscribe(run_id, last_event_id=first_pass[0].id, heartbeat_interval=1.0):
        received.append(entry)
        if entry is END_SENTINEL:
            break

    assert [e.event for e in received[:-1]] == ["values"]
    assert received[-1] is END_SENTINEL

    # At the END cursor XREAD is empty. The snapshot must still signal completion.
    key = real_redis_bridge._stream_key(run_id)
    end_id = (await real_redis_bridge._redis.xrevrange(key, count=1))[0][0]
    with anyio.fail_after(2):
        terminal = [item async for item in real_redis_bridge.subscribe(run_id, last_event_id=end_id)]
    assert terminal == [END_SENTINEL]


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
@pytest.mark.parametrize("last_event_id", [pytest.param("not-a-valid-id", id="malformed"), *_INVALID_NUMERIC_REDIS_CURSORS])
async def test_redis_integration_invalid_last_event_id_tails_live_events(real_redis_bridge, last_event_id: str):
    """A malformed Last-Event-ID should wait at the live tail."""
    run_id = "integ-bad-leid"
    await real_redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
    received = []

    async def publish_later() -> None:
        await anyio.sleep(0.05)
        await real_redis_bridge.publish(run_id, "values", {"step": 1})
        await real_redis_bridge.publish_end(run_id)

    with anyio.fail_after(2):
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(publish_later)
            async for entry in real_redis_bridge.subscribe(run_id, last_event_id=last_event_id, heartbeat_interval=0.01):
                if entry is HEARTBEAT_SENTINEL:
                    continue
                received.append(entry)
                if entry is END_SENTINEL:
                    break

    assert [e.event for e in received[:-1]] == ["values"]
    assert received[-1] is END_SENTINEL


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
@pytest.mark.parametrize("last_event_id", _INVALID_NUMERIC_REDIS_CURSORS)
async def test_redis_integration_invalid_numeric_cursor_replays_terminal_stream(real_redis_bridge, last_event_id: str):
    run_id = "integ-invalid-numeric-terminal"
    await real_redis_bridge.publish(run_id, "metadata", {"run_id": run_id})
    await real_redis_bridge.publish_end(run_id)

    with anyio.fail_after(2):
        received = [entry async for entry in real_redis_bridge.subscribe(run_id, last_event_id=last_event_id, heartbeat_interval=0.01)]

    assert [entry.event for entry in received[:-1]] == ["metadata"]
    assert received[-1] is END_SENTINEL


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
@pytest.mark.parametrize("last_event_id", ["18446744073709551615-0", "0-18446744073709551615", "18446744073709551615"])
async def test_redis_integration_uint64_boundary_cursor_reports_gap(real_redis_bridge, last_event_id: str):
    run_id = "integ-boundary-cursor"
    await real_redis_bridge.publish(run_id, "metadata", {})
    await real_redis_bridge.publish_end(run_id)

    with anyio.fail_after(2):
        received = [entry async for entry in real_redis_bridge.subscribe(run_id, last_event_id=last_event_id, heartbeat_interval=0.01)]

    assert len(received) == 1
    assert isinstance(received[0], StreamGap)
    assert received[0].requested_event_id == last_event_id


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_maxlen_trims_history(real_redis_bridge):
    """queue_maxsize should bound the retained stream via XADD MAXLEN (exact)."""
    run_id = "integ-maxlen"
    # Fixture sets queue_maxsize=2; publish more data events than that.
    for i in range(6):
        await real_redis_bridge.publish(run_id, f"event-{i}", {"i": i})

    key = real_redis_bridge._stream_key(run_id)
    length = await real_redis_bridge._redis.xlen(key)
    assert length == 2


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_evicted_cursor_yields_gap(real_redis_bridge):
    """Real Redis MAXLEN trimming must produce the same gap contract."""
    run_id = "integ-gap"
    await real_redis_bridge.publish(run_id, "event-1", {"i": 1})
    key = real_redis_bridge._stream_key(run_id)
    first_id = (await real_redis_bridge._redis.xrange(key, count=1))[0][0]
    await real_redis_bridge.publish(run_id, "event-2", {"i": 2})
    await real_redis_bridge.publish(run_id, "event-3", {"i": 3})

    retained = await real_redis_bridge._redis.xrange(key)
    received = [
        entry
        async for entry in real_redis_bridge.subscribe(
            run_id,
            last_event_id=first_id,
            heartbeat_interval=1.0,
        )
    ]

    assert received == [
        StreamGap(
            requested_event_id=first_id,
            earliest_available_event_id=retained[0][0],
            latest_available_event_id=retained[-1][0],
        )
    ]


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_initial_subscriber_yields_gap_when_first_wake_falls_behind(
    real_redis_bridge,
):
    """A real blocking XREAD wake must be validated before first delivery."""
    raw_redis = real_redis_bridge._redis
    delayed = _DelayedBlockingReadRedis(raw_redis)
    real_redis_bridge._redis = delayed
    run_id = "integ-initial-subscriber-gap"
    subscriber = real_redis_bridge.subscribe(run_id, heartbeat_interval=1.0)
    first_item = asyncio.create_task(anext(subscriber))

    with anyio.fail_after(2):
        await delayed.blocking_read_started.wait()
        await real_redis_bridge.publish(run_id, "e1", {"step": 1})
        await delayed.wake_response_captured.wait()
        await real_redis_bridge.publish(run_id, "e2", {"step": 2})
        await real_redis_bridge.publish(run_id, "e3", {"step": 3})
        await real_redis_bridge.publish(run_id, "e4", {"step": 4})
        delayed.release_wake_response.set()
        gap = await first_item

    key = real_redis_bridge._stream_key(run_id)
    retained = await raw_redis.xrange(key)
    assert gap == StreamGap(
        requested_event_id=None,
        earliest_available_event_id=retained[0][0],
        latest_available_event_id=retained[-1][0],
    )
    with pytest.raises(StopAsyncIteration):
        await anext(subscriber)


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
async def test_redis_integration_stream_ttl_reclaims_key():
    """Redis should reclaim retained stream data when cleanup never runs."""
    from redis.asyncio import Redis

    client = Redis.from_url(REDIS_TEST_URL, decode_responses=True)
    key_prefix = f"deerflow:test:{uuid.uuid4().hex}"
    bridge = RedisStreamBridge(
        redis_url=REDIS_TEST_URL,
        queue_maxsize=2,
        key_prefix=key_prefix,
        stream_ttl_seconds=1,
        client=client,
    )
    run_id = "integ-ttl"
    key = bridge._stream_key(run_id)
    try:
        await bridge.publish(run_id, "metadata", {"run_id": run_id})
        assert await client.exists(key) == 1
        assert await client.ttl(key) >= 0
        await anyio.sleep(2.0)

        assert await client.exists(key) == 0
    finally:
        async for existing_key in client.scan_iter(f"{key_prefix}:*"):
            await client.delete(existing_key)
        await client.aclose()


@pytest.mark.parametrize("enabled", [True, False])
def test_stream_bridge_config_legacy_end_scan_switch(enabled):
    assert StreamBridgeConfig().legacy_end_scan_enabled is True
    assert StreamBridgeConfig(legacy_end_scan_enabled=enabled).legacy_end_scan_enabled is enabled


@pytest.mark.anyio
@pytest.mark.parametrize("owned", [False, True], ids=["recovery", "owner"])
@pytest.mark.parametrize("enabled", [True, False], ids=["compatibility-scan", "tail-only"])
async def test_redis_end_scan_switch_and_tail_fast_path(owned, enabled):
    fake = _FakeRedis()
    fake._has_end_marker = Mock(wraps=fake._has_end_marker)
    bridge = RedisStreamBridge(redis_url="redis://fake", queue_maxsize=8, legacy_end_scan_enabled=enabled, client=fake)
    run_id = "scan-switch"
    if owned:
        await bridge.start_producer_lease(run_id)
    try:
        await bridge.publish(run_id, "values", {"content": "x" * 4096})
        assert fake._has_end_marker.call_count == 0
        await bridge.publish_end(run_id)
        assert fake._has_end_marker.call_count == int(enabled)
        await bridge.publish_end(run_id)
        with pytest.raises(RuntimeError, match="already ended"):
            await bridge.publish(run_id, "late", {})
        assert fake._has_end_marker.call_count == int(enabled)
        assert [fields["kind"] for _, fields in fake.streams[bridge._stream_key(run_id)]] == ["event", "end"]
    finally:
        if owned:
            await bridge.finish_producer_lease(run_id)
        await bridge.close()


@pytest.fixture
async def restricted_redis(real_redis_bridge, request):
    from redis.asyncio import ConnectionPool, Redis

    admin = real_redis_bridge._redis
    server = await admin.info("server")
    if int(server["redis_version"].split(".", 1)[0]) < 6:
        pytest.skip("This probe uses Redis 6+ ACLs")
    username = "stream-acl-" + uuid.uuid4().hex
    prefix = real_redis_bridge._key_prefix
    await admin.acl_setuser(username, enabled=True, reset=True, passwords=["+fixture-password"], keys=[f"{prefix}:*"], categories=["+all"], commands=request.param)
    pool = ConnectionPool.from_url(REDIS_TEST_URL, decode_responses=True)
    pool.connection_kwargs.update(username=username, password="fixture-password")
    client = Redis(connection_pool=pool)
    try:
        yield client
    finally:
        await client.aclose()
        await pool.disconnect()
        await admin.acl_deluser(username)


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
@pytest.mark.parametrize("restricted_redis", [["-eval"], ["-evalsha"], ["-xlen"]], indirect=True, ids=["no-eval", "no-evalsha", "no-xlen"])
async def test_redis_integration_stream_reader_with_restricted_commands(real_redis_bridge, restricted_redis):
    await real_redis_bridge.publish("run", "messages", {"step": 1})
    await real_redis_bridge.publish_end("run")
    key = real_redis_bridge._stream_key("run")
    end_id = (await real_redis_bridge._redis.xrevrange(key, count=1))[0][0]
    reader = RedisStreamBridge(redis_url=REDIS_TEST_URL, key_prefix=real_redis_bridge._key_prefix, client=restricted_redis)
    try:
        with anyio.fail_after(3):
            for _ in range(2):
                items = [item async for item in reader.subscribe("run")]
                assert [event.data for event in items[:-1]] == [{"step": 1}]
                assert items[-1] is END_SENTINEL
            assert [item async for item in reader.subscribe("run", last_event_id=end_id)] == [END_SENTINEL]
    finally:
        await reader.close()


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
@pytest.mark.parametrize("restricted_redis", [["-eval", "-xread"]], indirect=True, ids=["no-xread"])
async def test_redis_integration_script_fallback_propagates_denied_reads(real_redis_bridge, restricted_redis):
    from redis.exceptions import NoPermissionError

    reader = RedisStreamBridge(redis_url=REDIS_TEST_URL, key_prefix=real_redis_bridge._key_prefix, client=restricted_redis)
    try:
        with pytest.raises(NoPermissionError, match="(?i)xread"):
            await anext(reader.subscribe("run"))
    finally:
        await reader.close()


@pytest.mark.integration
@requires_redis
@pytest.mark.anyio
@pytest.mark.parametrize("restricted_redis", [["-xrange"]], indirect=True, ids=["no-xrange"])
@pytest.mark.parametrize("owned", [False, True], ids=["recovery", "owner"])
@pytest.mark.parametrize("enabled", [True, False], ids=["compatibility-scan", "tail-only"])
async def test_redis_integration_end_scan_switch_with_xrange_denied(real_redis_bridge, restricted_redis, owned, enabled):
    """Deny XRANGE so real Lua proves that tail-only END never scans history."""
    from redis.exceptions import ResponseError

    admin = real_redis_bridge._redis
    bridge = RedisStreamBridge(redis_url=REDIS_TEST_URL, queue_maxsize=8, key_prefix=real_redis_bridge._key_prefix, legacy_end_scan_enabled=enabled, client=restricted_redis)
    run_id = "scan-switch-acl"
    try:
        if owned:
            await bridge.start_producer_lease(run_id)
        await bridge.publish(run_id, "values", {"content": "x" * 4096})
        if enabled:
            with pytest.raises(ResponseError, match="(?i)acl|permission|user executing|allowed"):
                await bridge.publish_end(run_id)
            assert await admin.xlen(bridge._stream_key(run_id)) == 1
        else:
            await bridge.publish_end(run_id)
            await bridge.publish_end(run_id)
            with pytest.raises(RuntimeError, match="already ended"):
                await bridge.publish(run_id, "late", {})
            assert [fields["kind"] for _, fields in await admin.xrange(bridge._stream_key(run_id))] == ["event", "end"]
    finally:
        await bridge.close()
