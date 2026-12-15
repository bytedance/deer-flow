import json
from copy import deepcopy

import pytest
from langgraph_sdk.sse import SSEDecoder

from deerflow.runtime.stream_bridge import END_SENTINEL, MemoryStreamBridge


def _nested_payload(depth):
    value = ["original"]
    for _ in range(depth):
        value = [value]
    return value


def _payload_leaf(value):
    while isinstance(value, list) and len(value) == 1 and isinstance(value[0], list):
        value = value[0]
    return value


def test_snapshot_preserves_custom_hook_memo_overrides_for_values_and_keys():
    from deerflow.runtime.stream_bridge.memory import _snapshot_payload

    atom = "plain-value"

    class Hook:
        def __deepcopy__(self, memo):
            memo[id(atom)] = "hook-replacement"
            return "hook"

    payload = {"hook": Hook(), "value": atom, atom: 1}
    assert _snapshot_payload(payload) == deepcopy(payload)


@pytest.mark.parametrize("container_type", [list, dict])
def test_snapshot_restores_container_memo_before_copying_aliases(container_type):
    from deerflow.runtime.stream_bridge.memory import _snapshot_payload

    shared = container_type()

    class Hook:
        def __deepcopy__(self, memo):
            memo[id(shared)] = "override"
            return "hook"

    if container_type is list:
        shared.append(Hook())
    else:
        shared["hook"] = Hook()
    payload = {"a": shared, "b": shared}
    copied = _snapshot_payload(payload)
    assert copied == deepcopy(payload)
    assert copied["a"] is copied["b"]


@pytest.mark.asyncio
async def test_deep_snapshot_isolates_producer_readers_and_replay():
    bridge = MemoryStreamBridge()
    payload = {"paths": _nested_payload(1200)}
    try:
        await bridge.publish("run", "metadata", {"run_id": "run"})
        await bridge.publish("run", "updates", payload)
        _payload_leaf(payload["paths"]).append("producer-edit")
        await bridge.publish_end("run")

        first = [entry async for entry in bridge.subscribe("run")]
        assert _payload_leaf(first[1].data["paths"]) == ["original"]
        _payload_leaf(first[1].data["paths"]).append("reader-edit")

        other = [entry async for entry in bridge.subscribe("run")]
        replay = [entry async for entry in bridge.subscribe("run", last_event_id=first[0].id)]
        assert _payload_leaf(other[1].data["paths"]) == ["original"]
        assert _payload_leaf(replay[0].data["paths"]) == ["original"]
        assert replay[0].id == first[1].id
        assert replay[0].data is not other[1].data
        assert first[-1] is other[-1] is replay[-1] is END_SENTINEL
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_snapshot_keeps_aliases_cycles_and_custom_deepcopy_behavior():
    class HookedList(list):
        def __deepcopy__(self, memo):
            return ["custom-copy"]

    class HookedInt(int):
        def __deepcopy__(self, memo):
            return "custom-int-copy"

    shared = []
    shared.append(shared)
    payload = {"a": shared, "b": shared, ("key", 1): (HookedList([1]), HookedInt(2))}
    expected = deepcopy(payload)
    bridge = MemoryStreamBridge()
    try:
        await bridge.publish("run", "updates", payload)
        await bridge.publish_end("run")
        entries = [entry async for entry in bridge.subscribe("run")]
        copied = entries[0].data
        assert copied["a"] is copied["b"]
        assert copied["a"][0] is copied["a"]
        assert copied["a"] is not shared
        assert copied[("key", 1)] == expected[("key", 1)]
        assert entries[-1] is END_SENTINEL
    finally:
        await bridge.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["custom", "messages"])
@pytest.mark.parametrize("depth", [600, 1200, 20000])
async def test_deep_worker_frame_survives_real_bridge_and_sdk_replay(mode, depth):
    from langchain_core.messages import AIMessage

    from app.gateway.services import format_sse
    from deerflow.runtime.runs.worker import _publish_stream_item, _SubagentEventBuffer
    from deerflow.subagents.step_events import capture_step_message

    bridge = MemoryStreamBridge()
    message = AIMessage(content="REAL", id="answer", tool_calls=[{"name": "t", "args": {"p": _nested_payload(depth)}, "id": "c1", "type": "tool_call"}])
    captured = []
    assert capture_step_message(message, captured, set())
    chunk = {"type": "task_running", "task_id": "c1", "message": captured[0], "message_index": 1} if mode == "custom" else (message, {})
    try:
        await bridge.publish("run", "metadata", {"run_id": "run"})
        # Exercise wire publication with run-event persistence disabled.
        await _publish_stream_item(bridge=bridge, run_id="run", mode=mode, chunk=chunk, namespace=(), file_tool_chunk_batcher=None, subagent_events=_SubagentEventBuffer(None, "thread", "run"))
        await bridge.publish_end("run")

        entries = [entry async for entry in bridge.subscribe("run")]
        replay = [entry async for entry in bridge.subscribe("run", last_event_id=entries[0].id)]
        for event in (entries[1], replay[0]):
            decoder = SSEDecoder()
            frames = []
            for line in format_sse(event.event, event.data, event_id=event.id).encode().split(b"\n"):
                if (frame := decoder.decode(line)) is not None and frame.event:
                    frames.append(frame)
            [decoded] = frames
            assert decoded.id == entries[1].id
            assert decoded.event == mode
            message_data = decoded.data["message"] if mode == "custom" else decoded.data[0]
            assert message_data["content"] == "REAL"
            assert message_data["id"] == "answer"
            assert message_data["tool_calls"][0]["name"] == "t"
            assert message_data["tool_calls"][0]["id"] == "c1"
            node = message_data["tool_calls"][0]["args"]["p"]
            levels = 0
            while isinstance(node, list):
                assert len(node) == 1
                node = node[0]
                levels += 1
            if depth == 600:
                assert levels == depth + 1
                assert node == "original"
            else:
                assert 0 < levels <= 1000
                assert node is None
        assert entries[-1] is replay[-1] is END_SENTINEL
    finally:
        await bridge.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [600, 1200, 20000])
async def test_deep_custom_frame_persists_with_default_event_store_enabled(depth):
    # Regression for the #7717 review: the worker passes the ORIGINAL (uncapped)
    # chunk to _SubagentEventBuffer, whose step builder json.dumps the raw args
    # and whose default MemoryRunEventStore deep-copies the result. Both recurse
    # and fail the run before best-effort write handling. The previous regression
    # disabled the store (_SubagentEventBuffer(None, ...)), hiding this path.
    # This drives the real publish -> buffer -> store chain with the default
    # store enabled and asserts the step persists instead of raising.
    from langchain_core.messages import AIMessage

    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.worker import _publish_stream_item, _SubagentEventBuffer
    from deerflow.subagents.step_events import capture_step_message

    bridge = MemoryStreamBridge()
    event_store = MemoryRunEventStore()
    message = AIMessage(
        content="REAL",
        id="answer",
        tool_calls=[{"name": "t", "args": {"p": _nested_payload(depth)}, "id": "c1", "type": "tool_call"}],
    )
    captured = []
    assert capture_step_message(message, captured, set())
    chunk = {"type": "task_running", "task_id": "c1", "message": captured[0], "message_index": 1}
    buffer = _SubagentEventBuffer(event_store, "thread-1", "run-1")
    try:
        await bridge.publish("run-1", "metadata", {"run_id": "run-1"})
        # Must not raise RecursionError from json.dumps / deepcopy.
        await _publish_stream_item(
            bridge=bridge,
            run_id="run-1",
            mode="custom",
            chunk=chunk,
            namespace=(),
            file_tool_chunk_batcher=None,
            subagent_events=buffer,
        )
        await buffer.flush()
        assert buffer.writes_confirmed is True

        events = await event_store.list_events("thread-1", "run-1")
        assert len(events) == 1
        content = events[0]["content"]
        tool_call = content["tool_calls"][0]
        assert tool_call["name"] == "t"
        # The persisted step stays JSON-encodable (DB store) and was deep-copied
        # successfully (memory store); the deep arg is bounded, not lost as an
        # error frame.
        json.dumps(content, default=str, ensure_ascii=False)
        node = tool_call["args"]["p"]
        levels = 0
        while isinstance(node, list):
            levels += 1
            node = node[0]
        assert levels <= 256
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_cyclic_custom_frame_persists_with_default_event_store_enabled():
    from langchain_core.messages import AIMessage

    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.worker import _publish_stream_item, _SubagentEventBuffer
    from deerflow.subagents.step_events import capture_step_message

    cyclic_args = {}
    cyclic_args["self"] = cyclic_args
    bridge = MemoryStreamBridge()
    event_store = MemoryRunEventStore()
    message = AIMessage(
        content="REAL",
        id="answer",
        tool_calls=[{"name": "t", "args": cyclic_args, "id": "c1", "type": "tool_call"}],
    )
    captured = []
    assert capture_step_message(message, captured, set())
    chunk = {"type": "task_running", "task_id": "c1", "message": captured[0], "message_index": 1}
    buffer = _SubagentEventBuffer(event_store, "thread-1", "run-1")
    try:
        await bridge.publish("run-1", "metadata", {"run_id": "run-1"})
        await _publish_stream_item(
            bridge=bridge,
            run_id="run-1",
            mode="custom",
            chunk=chunk,
            namespace=(),
            file_tool_chunk_batcher=None,
            subagent_events=buffer,
        )
        await buffer.flush()
        assert buffer.writes_confirmed is True
        events = await event_store.list_events("thread-1", "run-1")
        assert len(events) == 1
        args = events[0]["content"]["tool_calls"][0]["args"]
        # model_dump() unrolls the reference into a finite chain, so exact shape
        # is pydantic-version dependent; the contract is termination plus a
        # JSON- and deepcopy-safe bounded value (no RecursionError / error frame).
        json.dumps(args, default=str, ensure_ascii=False)
        deepcopy(args)
        json.dumps(events[0]["content"], default=str, ensure_ascii=False)
    finally:
        await bridge.close()
