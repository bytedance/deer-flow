"""Regression anchor: ingesting inbound channel files must not block the event loop.

``ChannelManager``'s ``_ingest_inbound_files`` ensures the thread uploads
directory (``mkdir``), enumerates it (``iterdir`` / ``is_file``) to de-duplicate
filenames, and writes each downloaded attachment to disk
(``write_upload_file_no_symlink``) — all blocking filesystem IO. The async
function offloads the directory prep and every per-file write via
``asyncio.to_thread`` while keeping the genuinely async network read
(``file_reader``) on the loop. The strict Blockbuster gate catches filesystem
regressions. The TLS tests also check where HTTP client setup and cleanup run.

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
from app.channels.message_bus import INBOUND_FILE_CLEANUP_KEY, INBOUND_FILE_CONTENT_KEY, InboundMessage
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


async def test_run_client_loads_tls_off_loop_and_closes_after_workers_stop(tmp_path, monkeypatch):
    from app.channels.message_bus import MessageBus
    from app.channels.store import JsonChannelStore

    original_context = ssl.create_default_context
    tls_threads = []

    def create_context(*args, **kwargs):
        tls_threads.append(threading.get_ident())
        return original_context(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", create_context)
    manager = mgr.ChannelManager(bus=MessageBus(), store=JsonChannelStore(tmp_path / "store.json"))
    await manager.start()
    try:
        first, second = await asyncio.gather(manager._get_client(), manager._get_client())
        assert first is second
        assert tls_threads and threading.get_ident() not in tls_threads
    finally:
        await manager.stop()
    assert first.http.is_closed
