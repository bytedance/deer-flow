"""Regression anchors: ChannelManager Gateway and LangGraph HTTP clients must load TLS trust off the event loop.

Constructing ``httpx.AsyncClient`` (directly or via ``langgraph_sdk.get_client()``)
synchronously builds an ``SSLContext`` and loads the CA bundle via
``ssl.create_default_context`` / ``SSLContext.load_verify_locations``. Because
``ChannelManager`` shares the Gateway event loop, inline client setup stalls every
concurrent request, stream, and probe on that loop.

Each case drives the real ``ChannelManager`` async control-plane and run-client
entry points with only the HTTP transport boundary replaced, recording the
thread identity of ``ssl.create_default_context`` explicitly because Blockbuster
cannot intercept the native OpenSSL trust-store loader.
"""

from __future__ import annotations

import asyncio
import ssl
import threading
from pathlib import Path

import httpx
import pytest

from app.channels.manager import ChannelManager
from app.channels.message_bus import InboundMessage, InboundMessageType, MessageBus
from app.channels.store import JsonChannelStore

pytestmark = pytest.mark.asyncio


def _make_manager(
    tmp_path: Path,
    *,
    gateway_url: str = "http://localhost:8001",
    langgraph_url: str = "http://localhost:8001/api",
) -> ChannelManager:
    store = JsonChannelStore(path=tmp_path / "store.json")
    return ChannelManager(
        bus=MessageBus(),
        store=store,
        gateway_url=gateway_url,
        langgraph_url=langgraph_url,
    )


@pytest.mark.parametrize(
    ("method_name", "gateway_url"),
    [
        ("_goal_request", "http://localhost:8001"),
        ("_goal_request", "https://gateway.example.com"),
        ("_fetch_gateway_json", "http://localhost:8001"),
        ("_fetch_gateway_json", "https://gateway.example.com"),
    ],
)
async def test_channel_gateway_client_loads_tls_off_loop(
    method_name: str,
    gateway_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    original_create_context = ssl.create_default_context
    original_init = httpx.AsyncClient.__init__
    tls_threads: list[int] = []
    request_threads: list[int] = []
    created_clients: list[httpx.AsyncClient] = []

    def record_context(*args, **kwargs):
        tls_threads.append(threading.get_ident())
        return original_create_context(*args, **kwargs)

    def tracked_init(self: httpx.AsyncClient, *args, **kwargs) -> None:
        original_init(self, *args, **kwargs)
        created_clients.append(self)

    async def fake_handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request_threads.append(threading.get_ident())
        return httpx.Response(200, request=request, json={"goal": None, "models": []})

    monkeypatch.setattr(ssl, "create_default_context", record_context)
    monkeypatch.setattr(httpx.AsyncClient, "__init__", tracked_init)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_handle_async_request)

    manager = await asyncio.to_thread(_make_manager, tmp_path, gateway_url=gateway_url)
    if method_name == "_goal_request":
        payload = await manager._goal_request("get", "thread-1", headers={"X-Test": "1"})
    else:
        payload = await manager._fetch_gateway_json("/api/models")

    assert payload == {"goal": None, "models": []}
    assert tls_threads, "real HTTPX TLS context initialization must run"
    assert loop_thread not in tls_threads, "Gateway HTTPX client TLS setup must run off the event loop"
    assert request_threads == [loop_thread]
    assert len(created_clients) == 1
    assert created_clients[0].is_closed


@pytest.mark.parametrize(
    "langgraph_url",
    [
        "http://localhost:8001/api",
        "https://gateway.example.com/api",
    ],
)
async def test_channel_langgraph_client_loads_tls_off_loop(
    langgraph_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    original_create_context = ssl.create_default_context
    tls_threads: list[int] = []

    def record_context(*args, **kwargs):
        tls_threads.append(threading.get_ident())
        return original_create_context(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", record_context)

    manager = await asyncio.to_thread(_make_manager, tmp_path, langgraph_url=langgraph_url)
    client = await manager._aget_client()
    try:
        assert tls_threads, "real LangGraph HTTPX TLS initialization must run"
        assert loop_thread not in tls_threads, "LangGraph client TLS setup must run off the event loop"
        assert await manager._aget_client() is client
    finally:
        await client.aclose()


async def test_concurrent_aget_client_dedupes_off_loop_and_does_not_block_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    construction_started = asyncio.Event()
    release_construction = threading.Event()
    construction_threads: list[int] = []
    built_clients: list[httpx.AsyncClient] = []
    original_init = httpx.AsyncClient.__init__

    def gated_init(self: httpx.AsyncClient, *args, **kwargs) -> None:
        construction_threads.append(threading.get_ident())
        loop.call_soon_threadsafe(construction_started.set)
        if threading.get_ident() != loop_thread:
            assert release_construction.wait(timeout=5)
        original_init(self, *args, **kwargs)
        built_clients.append(self)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", gated_init)
    manager = await asyncio.to_thread(_make_manager, tmp_path)

    first = asyncio.create_task(manager._aget_client())
    second = asyncio.create_task(manager._aget_client())
    try:
        await asyncio.wait_for(construction_started.wait(), timeout=5)
        assert loop_thread not in construction_threads, "LangGraph client construction must run off the event loop"

        # An unrelated coroutine on the same event loop must still advance while
        # the worker thread is initializing TLS trust.
        unrelated_ran = False

        async def unrelated_probe() -> None:
            nonlocal unrelated_ran
            await asyncio.sleep(0)
            unrelated_ran = True

        await asyncio.wait_for(unrelated_probe(), timeout=1)
        assert unrelated_ran

        release_construction.set()
        c1, c2 = await asyncio.gather(first, second)
        assert c1 is c2
        assert len(built_clients) == 1
    finally:
        release_construction.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
        for item in results:
            if hasattr(item, "aclose"):
                await item.aclose()


async def test_cancelled_aget_client_drains_and_closes_late_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    construction_started = asyncio.Event()
    release_construction = threading.Event()
    construction_threads: list[int] = []
    closed_clients: list[tuple[int, httpx.AsyncClient]] = []
    original_init = httpx.AsyncClient.__init__
    original_aclose = httpx.AsyncClient.aclose

    def gated_init(self: httpx.AsyncClient, *args, **kwargs) -> None:
        construction_threads.append(threading.get_ident())
        loop.call_soon_threadsafe(construction_started.set)
        if threading.get_ident() != loop_thread:
            assert release_construction.wait(timeout=5)
        original_init(self, *args, **kwargs)

    async def tracked_aclose(self: httpx.AsyncClient) -> None:
        await original_aclose(self)
        closed_clients.append((threading.get_ident(), self))

    monkeypatch.setattr(httpx.AsyncClient, "__init__", gated_init)
    monkeypatch.setattr(httpx.AsyncClient, "aclose", tracked_aclose)
    manager = await asyncio.to_thread(_make_manager, tmp_path)

    task = asyncio.create_task(manager._aget_client())
    try:
        await asyncio.wait_for(construction_started.wait(), timeout=5)
        assert loop_thread not in construction_threads
        task.cancel("caller-cancelled")
        await asyncio.sleep(0)
        assert not task.done(), "cancelled _aget_client must wait to close the late client"

        release_construction.set()
        with pytest.raises(asyncio.CancelledError, match="caller-cancelled"):
            await task

        assert manager._client is None
        assert len(closed_clients) == 1
        close_thread, client = closed_clients[0]
        assert close_thread == loop_thread
        assert client.is_closed
    finally:
        release_construction.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_cancelled_gateway_client_drains_and_closes_late_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    construction_started = asyncio.Event()
    release_construction = threading.Event()
    construction_threads: list[int] = []
    closed_clients: list[tuple[int, httpx.AsyncClient]] = []
    original_init = httpx.AsyncClient.__init__
    original_aclose = httpx.AsyncClient.aclose

    def gated_init(self: httpx.AsyncClient, *args, **kwargs) -> None:
        construction_threads.append(threading.get_ident())
        loop.call_soon_threadsafe(construction_started.set)
        if threading.get_ident() != loop_thread:
            assert release_construction.wait(timeout=5)
        original_init(self, *args, **kwargs)

    async def tracked_aclose(self: httpx.AsyncClient) -> None:
        await original_aclose(self)
        closed_clients.append((threading.get_ident(), self))

    monkeypatch.setattr(httpx.AsyncClient, "__init__", gated_init)
    monkeypatch.setattr(httpx.AsyncClient, "aclose", tracked_aclose)
    manager = await asyncio.to_thread(_make_manager, tmp_path)

    task = asyncio.create_task(manager._goal_request("get", "thread-1", headers={"X-Test": "1"}))
    try:
        await asyncio.wait_for(construction_started.wait(), timeout=5)
        assert loop_thread not in construction_threads
        task.cancel("gateway-cancelled")
        await asyncio.sleep(0)
        assert not task.done(), "cancelled _goal_request must wait to close the late client"

        release_construction.set()
        with pytest.raises(asyncio.CancelledError, match="gateway-cancelled"):
            await task

        assert len(closed_clients) == 1
        close_thread, client = closed_clients[0]
        assert close_thread == loop_thread
        assert client.is_closed
    finally:
        release_construction.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_handle_command_new_loads_langgraph_client_off_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    original_create_context = ssl.create_default_context
    tls_threads: list[int] = []
    replies: list[object] = []

    def record_context(*args, **kwargs):
        tls_threads.append(threading.get_ident())
        return original_create_context(*args, **kwargs)

    async def fake_handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/threads"):
            return httpx.Response(200, request=request, json={"thread_id": "new-thread-1"})
        return httpx.Response(200, request=request, json={})

    async def capture_outbound(msg) -> None:
        replies.append(msg)

    monkeypatch.setattr(ssl, "create_default_context", record_context)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_handle_async_request)

    manager = await asyncio.to_thread(_make_manager, tmp_path)
    manager.bus.subscribe_outbound(capture_outbound)
    try:
        msg = InboundMessage(
            channel_name="slack",
            chat_id="C1",
            user_id="U1",
            text="/new",
            msg_type=InboundMessageType.COMMAND,
        )
        await manager._handle_command(msg)
        assert tls_threads and loop_thread not in tls_threads
        assert len(replies) == 1
        assert replies[0].text == "New conversation started."
    finally:
        if manager._client is not None:
            await manager._client.aclose()
