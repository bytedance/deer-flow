"""Regression anchors: ChannelManager file ingest and control-plane clients must not block the event loop.

``ChannelManager``'s ``_ingest_inbound_files`` ensures the thread uploads
directory (``mkdir``), enumerates it (``iterdir`` / ``is_file``) to de-duplicate
filenames, and writes each downloaded attachment to disk
(``write_upload_file_no_symlink``) — all blocking filesystem IO. The async
function offloads the directory prep and every per-file write via
``asyncio.to_thread`` while keeping the genuinely async network read
(``file_reader``) on the loop.

Constructing ``httpx.AsyncClient`` (for inbound attachments, Gateway
control-plane calls, or ``langgraph_sdk.get_client()``) synchronously loads the
CA bundle via ``ssl.create_default_context`` / ``SSLContext.load_verify_locations``.
The strict Blockbuster gate catches filesystem regressions, and the TLS tests
explicitly check the calling thread of ``ssl.create_default_context`` (which
Blockbuster cannot intercept) as well as cancellation cleanup and single-flight
client initialization.

Imports are kept at module top so any import-time IO runs at collection (outside
the gate); the surface under test runs on the event loop inside the gated test.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
import threading
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from app.channels import manager as mgr
from app.channels.message_bus import INBOUND_FILE_CLEANUP_KEY, INBOUND_FILE_CONTENT_KEY, InboundMessage, InboundMessageType, MessageBus
from app.channels.store import JsonChannelStore
from deerflow.config import paths as paths_mod
from deerflow.uploads.manager import get_uploads_dir

pytestmark = pytest.mark.asyncio


@pytest.fixture
def isolated_uploads(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    # Rebuild the cached Paths against the tmp home so uploads resolve under it.
    monkeypatch.setattr(paths_mod, "_paths", None)


async def test_ingest_inbound_files_does_not_block_event_loop(isolated_uploads, monkeypatch) -> None:
    # Swap the network reader for an in-memory one to exercise the upload writes.
    async def _fake_reader(f, client):
        return b"payload-bytes"

    monkeypatch.setattr(mgr, "_read_http_inbound_file", _fake_reader)

    msg = InboundMessage(
        channel_name="unit-test-channel",  # absent from INBOUND_FILE_READERS -> default reader
        chat_id="c1",
        user_id="u1",
        text="hi",
        files=[{"type": "file", "filename": "report.txt"}],
    )

    created = await mgr._ingest_inbound_files("t1", msg)

    assert len(created) == 1
    assert created[0]["filename"] == "report.txt"
    written = await asyncio.to_thread(lambda: (get_uploads_dir("t1") / "report.txt").exists())
    assert written, "inbound file should be written under the tmp uploads dir"


async def test_inline_inbound_files_skip_http_client(isolated_uploads, monkeypatch) -> None:
    init = Mock(side_effect=AssertionError("inline files must skip HTTP client construction"))
    create_context = Mock(side_effect=AssertionError("inline files must skip TLS trust loading"))
    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
    monkeypatch.setattr(ssl, "create_default_context", create_context)
    msg = InboundMessage(
        channel_name="telegram",
        chat_id="c1",
        user_id="u1",
        text="hi",
        files=[{"type": "image", "filename": "photo.png", INBOUND_FILE_CONTENT_KEY: b"photo"}],
    )

    created = await mgr._ingest_inbound_files("t1", msg)

    init.assert_not_called()
    create_context.assert_not_called()
    assert created == [{"filename": "photo.png", "size": 5, "path": "/mnt/user-data/uploads/photo.png", "is_image": True}]
    assert msg.files == [{"type": "image", "filename": "photo.png"}]
    assert await asyncio.to_thread(lambda: (get_uploads_dir("t1") / "photo.png").read_bytes()) == b"photo"


async def test_reader_backed_inbound_files_open_client_off_loop(isolated_uploads, monkeypatch) -> None:
    loop_thread = threading.get_ident()
    original_context = ssl.create_default_context
    tls_threads = []
    reads = []

    def create_context(*args, **kwargs):
        tls_threads.append(threading.get_ident())
        return original_context(*args, **kwargs)

    async def read_file(file_info, client):
        reads.append((file_info["filename"], threading.get_ident(), client))
        return b"payload"

    monkeypatch.setattr(ssl, "create_default_context", create_context)
    monkeypatch.setitem(mgr.INBOUND_FILE_READERS, "unit-test-channel", read_file)
    msg = InboundMessage(
        channel_name="unit-test-channel",
        chat_id="c1",
        user_id="u1",
        text="hi",
        files=[{"filename": "first.txt"}, {"filename": "second.txt"}],
    )

    created = await mgr._ingest_inbound_files("t1", msg)

    assert tls_threads and loop_thread not in tls_threads, "TLS trust loading must run off the event loop"
    assert [entry["filename"] for entry in created] == ["first.txt", "second.txt"]
    client = reads[0][2]
    assert isinstance(client, httpx.AsyncClient)
    assert reads == [("first.txt", loop_thread, client), ("second.txt", loop_thread, client)]
    assert client.is_closed


async def test_client_setup_failure_skips_url_attachment_and_keeps_inline_files(isolated_uploads, tmp_path: Path, monkeypatch, caplog) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing-ca.pem"))
    loop_thread = threading.get_ident()
    original_context = ssl.create_default_context
    tls_threads = []

    def create_context(*args, **kwargs):
        tls_threads.append(threading.get_ident())
        return original_context(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", create_context)
    reader_spy = Mock(wraps=mgr._read_http_inbound_file)
    monkeypatch.setattr(mgr, "_read_http_inbound_file", reader_spy)
    cleanup = Mock()
    msg = InboundMessage(
        channel_name="unit-test-channel",
        chat_id="c1",
        user_id="u1",
        text="hi",
        files=[
            {"type": "file", "filename": "before.txt", INBOUND_FILE_CONTENT_KEY: b"before"},
            {"type": "file", "filename": "remote.txt", "url": "https://example.com/remote.txt?sig=secret", INBOUND_FILE_CLEANUP_KEY: cleanup},
            {"type": "file", "filename": "after.txt", INBOUND_FILE_CONTENT_KEY: b"after"},
        ],
    )

    with caplog.at_level(logging.WARNING):
        created = await mgr._ingest_inbound_files("t1", msg)

    assert tls_threads and loop_thread not in tls_threads
    reader_spy.assert_not_called()
    assert [entry["filename"] for entry in created] == ["before.txt", "after.txt"]
    assert await asyncio.to_thread(lambda: (get_uploads_dir("t1") / "before.txt").read_bytes()) == b"before"
    assert await asyncio.to_thread(lambda: (get_uploads_dir("t1") / "after.txt").read_bytes()) == b"after"
    cleanup.assert_called_once_with()
    assert "failed to read inbound file" in caplog.text
    assert "FileNotFoundError" in caplog.text
    assert "remote.txt" in caplog.text
    assert "sig=secret" not in caplog.text


async def test_cancelled_inbound_ingest_drains_client_construction(isolated_uploads, monkeypatch) -> None:
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    construction_started = asyncio.Event()
    release_construction = threading.Event()
    construction_threads = []
    closed_clients = []
    original_init = httpx.AsyncClient.__init__
    original_close = httpx.AsyncClient.aclose
    cleanup = Mock()

    def gated_init(self, *args, **kwargs):
        construction_threads.append(threading.get_ident())
        loop.call_soon_threadsafe(construction_started.set)
        # Let the unfixed implementation fail the thread assertion without hanging.
        if threading.get_ident() != loop_thread:
            assert release_construction.wait(timeout=5)
        original_init(self, *args, **kwargs)

    async def close(self):
        await original_close(self)
        closed_clients.append((threading.get_ident(), self))

    async def read_file(file_info, client):
        pytest.fail("a cancelled ingestion must never call the reader")

    monkeypatch.setattr(httpx.AsyncClient, "__init__", gated_init)
    monkeypatch.setattr(httpx.AsyncClient, "aclose", close)
    monkeypatch.setitem(mgr.INBOUND_FILE_READERS, "unit-test-channel", read_file)
    msg = InboundMessage(
        channel_name="unit-test-channel",
        chat_id="c1",
        user_id="u1",
        text="hi",
        files=[{"filename": "report.txt", INBOUND_FILE_CLEANUP_KEY: cleanup}],
    )

    ingestion = asyncio.create_task(mgr._ingest_inbound_files("t1", msg))
    try:
        await asyncio.wait_for(construction_started.wait(), timeout=5)
        assert loop_thread not in construction_threads, "client construction must run off the event loop"
        ingestion.cancel("caller")
        await asyncio.sleep(0)  # Deliver cancellation while the constructor is parked.
        assert not ingestion.done(), "ingestion must wait for the unfinished client"
        cleanup.assert_not_called()

        release_construction.set()
        with pytest.raises(asyncio.CancelledError, match="caller"):
            await ingestion

        [(close_thread, client)] = closed_clients
        assert close_thread == loop_thread
        assert client.is_closed
        cleanup.assert_called_once_with()
        assert INBOUND_FILE_CLEANUP_KEY not in msg.files[0]
    finally:
        release_construction.set()
        await asyncio.gather(ingestion, return_exceptions=True)


def _make_manager(
    tmp_path: Path,
    *,
    gateway_url: str = "http://localhost:8001",
    langgraph_url: str = "http://localhost:8001/api",
) -> mgr.ChannelManager:
    store = JsonChannelStore(path=tmp_path / "store.json")
    return mgr.ChannelManager(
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


async def test_aget_client_honors_class_level_build_seam_off_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    build_threads: list[int] = []
    sentinel = object()

    def fake_build(self: mgr.ChannelManager) -> object:
        build_threads.append(threading.get_ident())
        return sentinel

    monkeypatch.setattr(mgr.ChannelManager, "_build_langgraph_client", fake_build)
    manager = await asyncio.to_thread(_make_manager, tmp_path)

    assert await manager._aget_client() is sentinel
    assert await manager._aget_client() is sentinel
    assert len(build_threads) == 1
    assert loop_thread not in build_threads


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
