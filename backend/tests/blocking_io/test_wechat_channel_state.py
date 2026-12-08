"""Regression anchors: WeChat channel filesystem, MIME, and TLS IO must stay off the event loop.

Four production paths perform blocking work and must stay off the shared
Gateway asyncio loop:

1. **Construction** — ``ChannelService._start_channel()`` instantiates the
   channel directly on the async path (``channel_cls(...)`` with no thread
   offload), so ``WechatChannel.__init__`` must be IO-free; persisted state is
   loaded later in ``start()`` via ``asyncio.to_thread``. Constructing the
   channel in an async context used to raise ``BlockingError: Blocking call to
   os.stat`` because ``__init__`` called ``_load_state`` synchronously.

2. **Inbound staging & MIME detection** — ``_handle_update`` resolves MIME
   types for inbound images (without magic bytes) and documents via
   ``mimetypes.guess_type`` (which stats/reads system ``mime.types`` on a cold
   process) and stages downloaded files (``mkdir`` + ``write_bytes`` + cleanup);
   all of it must offload via ``asyncio.to_thread``.

3. **Auth state & startup sweep** — ``_ensure_authenticated`` reads persisted
   auth state (``read_text``) and ``start()`` sweeps stale staging files off
   the event loop.

4. **HTTP client TLS trust loading** — ``_ensure_client`` lazily constructs the
   shared ``httpx.AsyncClient``. Building it synchronously loads the CA trust
   bundle via ``ssl.create_default_context`` on the event loop; ``_ensure_client``
   must load TLS trust off-loop via ``httpx.create_ssl_context()``, deduplicate
   concurrent initialization, rebuild closed clients, and leak no client on
   cancellation or concurrent ``stop()``. TLS anchors record the thread identity
   of ``ssl.create_default_context`` explicitly because Blockbuster cannot
   intercept the native OpenSSL loader call.

If any filesystem/MIME work regresses back onto the event loop, the strict
Blockbuster gate raises ``BlockingError`` and these tests fail. Test-only file
setup is wrapped in ``asyncio.to_thread`` so scaffolding IO never masks or trips
the gate for the code under test.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import ssl
import threading
import time
from contextlib import suppress
from pathlib import Path

import httpx
import pytest

from app.channels import wechat as wechat_module
from app.channels.base import ChannelUnavailable
from app.channels.message_bus import MessageBus, OutboundMessage, ResolvedAttachment, cleanup_inbound_files
from app.channels.wechat import WechatChannel, _encrypt_aes_128_ecb

pytestmark = pytest.mark.asyncio


class _ByteStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self):
        yield self._data


async def _reset_mimetypes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Reset mimetypes completely so cold lookup deterministically hits disk."""
    mime_file = tmp_path / "mime.types"
    await asyncio.to_thread(
        mime_file.write_text,
        "text/plain txt\napplication/pdf pdf\nimage/jpeg jpg\n",
        encoding="utf-8",
    )
    # Snapshot module globals so teardown undoes mimetypes.init()'s rebinding.
    for name in ("suffix_map", "encodings_map", "types_map", "common_types"):
        monkeypatch.setattr(mimetypes, name, getattr(mimetypes, name))
    monkeypatch.setattr(mimetypes, "inited", False)
    monkeypatch.setattr(mimetypes, "_db", None)
    monkeypatch.setattr(mimetypes, "knownfiles", [str(mime_file)])


async def test_wechat_constructor_is_io_free_on_async_path(tmp_path: Path) -> None:
    """``__init__`` must not touch the filesystem — ``_start_channel`` constructs inline."""
    bus = MessageBus()
    # Seed an auth file that WOULD restore a different token if __init__ read it.
    auth_path = tmp_path / "wechat-auth.json"
    await asyncio.to_thread(auth_path.write_text, json.dumps({"status": "confirmed", "bot_token": "from-disk"}))

    # Direct construction on the event loop, no asyncio.to_thread wrapper —
    # this is exactly the production _start_channel path. If __init__ regresses
    # to doing os.stat / read_text (e.g. re-adding _load_state here), the gate
    # raises BlockingError right at this line.
    channel = WechatChannel(bus=bus, config={"bot_token": "from-config", "state_dir": str(tmp_path)})
    # Token came from config, not the disk file — proving __init__ did not read it.
    assert channel._bot_token == "from-config"


async def test_wechat_inbound_file_staging_does_not_block_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Staging a downloaded inbound image resolves cold MIME and writes through ``asyncio.to_thread``."""
    await _reset_mimetypes(monkeypatch, tmp_path)

    bus = MessageBus()
    published = []

    async def capture(msg):
        published.append(msg)

    bus.publish_inbound = capture  # type: ignore[method-assign]

    channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})

    plaintext = b"fake-image-bytes"
    aes_key = b"1234567890abcdef"
    encrypted = _encrypt_aes_128_ecb(plaintext, aes_key)

    async def _fake_download(_url: str, *, timeout: float | None = None, max_bytes: int | None = None):
        return encrypted

    channel._download_cdn_bytes = _fake_download  # type: ignore[method-assign]

    await channel._handle_update(
        {
            "message_type": 1,
            "message_id": 101,
            "from_user_id": "wx-1",
            "context_token": "ctx-img",
            "item_list": [
                {
                    "type": 2,
                    "image_item": {"aeskey": aes_key.hex(), "media": {"full_url": "https://cdn.weixin.qq.com/image.bin"}},
                }
            ],
        }
    )

    assert len(published) == 1
    assert len(published[0].files) == 1
    assert published[0].files[0]["mime_type"] == "image/jpeg"
    staged = Path(published[0].files[0]["path"])
    staged_exists = await asyncio.to_thread(staged.exists)
    assert staged_exists, "inbound image should be staged under the tmp state dir"
    await cleanup_inbound_files(published[0].files)
    assert not await asyncio.to_thread(staged.parent.exists), "staging cleanup must also stay off-loop"


async def test_wechat_inbound_document_staging_does_not_block_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Staging a downloaded inbound document resolves cold MIME and writes through ``asyncio.to_thread``."""
    await _reset_mimetypes(monkeypatch, tmp_path)

    bus = MessageBus()
    published = []

    async def capture(msg):
        published.append(msg)

    bus.publish_inbound = capture  # type: ignore[method-assign]

    channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})

    plaintext = b"%PDF-1.4\nhello"
    aes_key = b"1234567890abcdef"
    encrypted = _encrypt_aes_128_ecb(plaintext, aes_key)

    async def _fake_download(_url: str, *, timeout: float | None = None, max_bytes: int | None = None):
        return encrypted

    channel._download_cdn_bytes = _fake_download  # type: ignore[method-assign]

    await channel._handle_update(
        {
            "message_type": 1,
            "message_id": 102,
            "from_user_id": "wx-1",
            "context_token": "ctx-doc",
            "item_list": [
                {
                    "type": 4,
                    "file_item": {
                        "file_name": "report.pdf",
                        "aeskey": aes_key.hex(),
                        "media": {"full_url": "https://cdn.weixin.qq.com/report.bin"},
                    },
                }
            ],
        }
    )

    assert len(published) == 1
    assert len(published[0].files) == 1
    assert published[0].files[0]["mime_type"] == "application/pdf"
    staged = Path(published[0].files[0]["path"])
    staged_exists = await asyncio.to_thread(staged.exists)
    assert staged_exists, "inbound document should be staged under the tmp state dir"
    await cleanup_inbound_files(published[0].files)
    assert not await asyncio.to_thread(staged.parent.exists), "staging cleanup must also stay off-loop"


async def test_wechat_auth_state_load_does_not_block_event_loop(tmp_path: Path) -> None:
    """``_ensure_authenticated`` reads persisted auth state through ``asyncio.to_thread``."""
    bus = MessageBus()
    # bot_token="" forces _ensure_authenticated to fall through to the
    # _load_auth_state branch (offloaded) instead of returning early.
    channel = WechatChannel(bus=bus, config={"bot_token": "", "state_dir": str(tmp_path)})

    auth_path = tmp_path / "wechat-auth.json"
    await asyncio.to_thread(auth_path.write_text, json.dumps({"status": "confirmed", "bot_token": "loaded-token"}))

    result = await channel._ensure_authenticated()

    assert result is True
    assert channel._bot_token == "loaded-token"


async def test_wechat_startup_sweeps_stale_auth_staging_off_loop(tmp_path: Path) -> None:
    orphan = tmp_path / ".wechat-auth.json.deerflow-orphan.tmp"

    def seed():
        orphan.write_text("stale-credential", encoding="utf-8")
        old = time.time() - 2 * 24 * 60 * 60
        os.utime(orphan, (old, old))
        (tmp_path / "wechat-getupdates.json").write_text(json.dumps({"get_updates_buf": "saved-cursor"}), encoding="utf-8")

    await asyncio.to_thread(seed)
    # No token and no QR login: start loads state, then exits before any network
    # setup. Construction itself must remain free of filesystem work.
    channel = WechatChannel(bus=MessageBus(), config={"state_dir": str(tmp_path), "qrcode_login_enabled": False})

    await channel.start()

    assert not await asyncio.to_thread(orphan.exists)
    assert channel._get_updates_buf == "saved-cursor"


_TLS_CASES = [
    ("start", ["/ilink/bot/getupdates"]),
    ("send", ["/ilink/bot/sendmessage"]),
    ("send_file_image", ["/ilink/bot/getuploadurl", "/upload-img", "/ilink/bot/sendmessage"]),
    ("send_file_document", ["/ilink/bot/getuploadurl", "/upload-file", "/ilink/bot/sendmessage"]),
    ("request_login_qrcode", ["/ilink/bot/get_bot_qrcode"]),
    ("request_login_status", ["/ilink/bot/get_qrcode_status"]),
    ("download_cdn_bytes", ["/file.bin"]),
]


@pytest.mark.parametrize(
    ("case", "expected_paths"),
    _TLS_CASES,
    ids=[case for case, _ in _TLS_CASES],
)
async def test_wechat_http_client_loads_tls_off_loop(
    case: str,
    expected_paths: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every real WeChat HTTP entry point must load TLS trust off the event loop."""
    loop_thread = threading.get_ident()
    original_create_context = ssl.create_default_context
    context_threads: list[int] = []
    clients: list[httpx.AsyncClient] = []
    request_paths: list[str] = []
    poll_reached = asyncio.Event()
    poll_release = asyncio.Event()

    def record_context(*args, **kwargs):
        context_threads.append(threading.get_ident())
        return original_create_context(*args, **kwargs)

    async def fake_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        assert threading.get_ident() == loop_thread
        if self not in clients:
            clients.append(self)
        request_paths.append(request.url.path)

        if request.url.path == "/ilink/bot/getupdates":
            poll_reached.set()
            await poll_release.wait()
            return httpx.Response(200, request=request, json={"ret": 0, "msgs": []})
        if request.url.path == "/ilink/bot/sendmessage":
            return httpx.Response(200, request=request, json={"ret": 0})
        if request.url.path == "/ilink/bot/getuploadurl":
            upload_path = "/upload-img" if case == "send_file_image" else "/upload-file"
            return httpx.Response(
                200,
                request=request,
                json={"ret": 0, "upload_full_url": f"https://cdn.weixin.qq.com{upload_path}", "upload_param": "up-1"},
            )
        if request.url.path in {"/upload-img", "/upload-file"}:
            return httpx.Response(200, request=request, headers={"x-encrypted-param": "enc-param-1"})
        if request.url.path == "/ilink/bot/get_bot_qrcode":
            return httpx.Response(200, request=request, json={"qrcode": "qr-1", "qrcode_img_content": "https://example.invalid/qr"})
        if request.url.path == "/ilink/bot/get_qrcode_status":
            return httpx.Response(200, request=request, json={"status": "wait"})
        if request.url.path == "/file.bin":
            return httpx.Response(200, request=request, stream=_ByteStream(b"payload-bytes"))
        raise AssertionError(f"unexpected request path: {request.url.path}")

    monkeypatch.setattr(ssl, "create_default_context", record_context)
    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)

    bot_token = "" if case in {"request_login_qrcode", "request_login_status"} else "test-token"
    channel = WechatChannel(bus=MessageBus(), config={"bot_token": bot_token, "state_dir": str(tmp_path)})

    try:
        if case == "start":
            await channel.start()
            await asyncio.wait_for(poll_reached.wait(), timeout=10.0)
        elif case == "send":
            msg = OutboundMessage(
                channel_name="wechat",
                chat_id="wx-1",
                thread_id="thread-1",
                text="hello",
                metadata={"context_token": "ctx-1"},
            )
            await channel.send(msg)
        elif case == "send_file_image":
            sample = tmp_path / "photo.png"
            png_bytes = b"\x89PNG\r\n\x1a\npayload"
            await asyncio.to_thread(sample.write_bytes, png_bytes)
            msg = OutboundMessage(
                channel_name="wechat",
                chat_id="wx-1",
                thread_id="thread-1",
                text="",
                metadata={"context_token": "ctx-1"},
            )
            attachment = ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/photo.png",
                actual_path=sample,
                filename="photo.png",
                mime_type="image/png",
                size=len(png_bytes),
                is_image=True,
            )
            assert await channel.send_file(msg, attachment) is True
        elif case == "send_file_document":
            sample = tmp_path / "report.pdf"
            pdf_bytes = b"%PDF-1.4\nhello"
            await asyncio.to_thread(sample.write_bytes, pdf_bytes)
            msg = OutboundMessage(
                channel_name="wechat",
                chat_id="wx-1",
                thread_id="thread-1",
                text="",
                metadata={"context_token": "ctx-1"},
            )
            attachment = ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/report.pdf",
                actual_path=sample,
                filename="report.pdf",
                mime_type="application/pdf",
                size=len(pdf_bytes),
                is_image=False,
            )
            assert await channel.send_file(msg, attachment) is True
        elif case == "request_login_qrcode":
            payload = await channel.request_login_qrcode()
            assert payload["qrcode"] == "qr-1"
        elif case == "request_login_status":
            payload = await channel.request_login_status("qr-1")
            assert payload["status"] == "wait"
        elif case == "download_cdn_bytes":
            assert await channel._download_cdn_bytes("https://cdn.weixin.qq.com/file.bin") == b"payload-bytes"
        else:
            raise AssertionError(f"Unhandled case: {case}")

        await channel.stop()
    finally:
        poll_release.set()
        await channel.stop()

    assert request_paths == expected_paths
    assert len(clients) == 1
    assert clients[0].is_closed
    assert channel._client is None
    assert len(context_threads) >= 1
    assert loop_thread not in context_threads, f"TLS context loaded on event loop thread in case={case}"


async def test_wechat_ensure_client_rebuilds_closed_client_off_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_ensure_client`` must rebuild a closed ``httpx.AsyncClient`` with off-loop TLS."""
    loop_thread = threading.get_ident()
    original_create_context = ssl.create_default_context
    context_threads: list[int] = []

    def record_context(*args, **kwargs):
        context_threads.append(threading.get_ident())
        return original_create_context(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", record_context)

    channel = WechatChannel(bus=MessageBus(), config={"bot_token": "test-token", "state_dir": str(tmp_path)})
    rebuilt: httpx.AsyncClient | None = None
    try:
        first = await channel._ensure_client()
        await first.aclose()
        assert first.is_closed

        rebuilt = await channel._ensure_client()
        assert rebuilt is not first
        assert not rebuilt.is_closed
        assert len(context_threads) >= 2
        assert loop_thread not in context_threads
    finally:
        await channel.stop()

    assert rebuilt is not None and rebuilt.is_closed
    assert channel._client is None


async def test_wechat_concurrent_ensure_client_constructs_single_client_off_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent callers of ``_ensure_client`` must share one off-loop TLS setup and client."""
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    worker_entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    original_create_default_context = ssl.create_default_context
    context_threads: list[int] = []
    constructed_clients: list[httpx.AsyncClient] = []
    real_async_client = httpx.AsyncClient

    def blocking_default_context(*args, **kwargs):
        caller_thread = threading.get_ident()
        context_threads.append(caller_thread)
        assert caller_thread != loop_thread, "TLS trust loading ran on the event loop thread"
        worker_entered.set()
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(timeout=10.0)
            return original_create_default_context(*args, **kwargs)
        finally:
            finished.set()

    def tracking_async_client(*args, **kwargs):
        client = real_async_client(*args, **kwargs)
        constructed_clients.append(client)
        return client

    monkeypatch.setattr(ssl, "create_default_context", blocking_default_context)
    monkeypatch.setattr(wechat_module.httpx, "AsyncClient", tracking_async_client)

    channel = WechatChannel(bus=MessageBus(), config={"bot_token": "test-token", "state_dir": str(tmp_path)})
    tasks = [asyncio.create_task(channel._ensure_client()) for _ in range(3)]
    start_waiter = asyncio.create_task(started.wait())
    try:
        done, _ = await asyncio.wait({*tasks, start_waiter}, return_when=asyncio.FIRST_COMPLETED, timeout=10.0)
        finished_tasks = [t for t in tasks if t in done]
        if finished_tasks:
            await finished_tasks[0]
            raise AssertionError("expected callers to block on gated off-loop TLS setup")
        assert start_waiter in done, "TLS setup never started off-loop"

        # Let the remaining callers enter _client_lock before releasing the worker.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert all(not t.done() for t in tasks)

        release.set()
        clients = await asyncio.wait_for(asyncio.gather(*tasks), timeout=10.0)
        assert clients[0] is clients[1] is clients[2]
        assert len(constructed_clients) == 1
        assert len(context_threads) == 1
        assert loop_thread not in context_threads

        await channel.stop()
        assert clients[0].is_closed
        assert channel._client is None
    finally:
        release.set()
        start_waiter.cancel()
        with suppress(asyncio.CancelledError):
            await start_waiter
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if worker_entered.is_set():
            assert await asyncio.to_thread(finished.wait, 10.0)
        await channel.stop()


async def test_wechat_cancelled_tls_setup_leaks_no_http_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling while TLS trust loads in a worker thread must not construct a client or jam the lock."""
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    worker_entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    original_create_default_context = ssl.create_default_context
    context_threads: list[int] = []
    constructed_clients: list[httpx.AsyncClient] = []
    real_async_client = httpx.AsyncClient
    gate_first = True

    def blocking_default_context(*args, **kwargs):
        nonlocal gate_first
        caller_thread = threading.get_ident()
        context_threads.append(caller_thread)
        assert caller_thread != loop_thread, "TLS trust loading ran on the event loop thread"
        if gate_first:
            gate_first = False
            worker_entered.set()
            loop.call_soon_threadsafe(started.set)
            try:
                assert release.wait(timeout=10.0)
                return original_create_default_context(*args, **kwargs)
            finally:
                finished.set()
        return original_create_default_context(*args, **kwargs)

    def tracking_async_client(*args, **kwargs):
        client = real_async_client(*args, **kwargs)
        constructed_clients.append(client)
        return client

    async def unexpected_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        raise AssertionError(f"unexpected outbound HTTP request during cancelled setup: {request.url}")

    monkeypatch.setattr(real_async_client, "send", unexpected_send)
    monkeypatch.setattr(ssl, "create_default_context", blocking_default_context)
    monkeypatch.setattr(wechat_module.httpx, "AsyncClient", tracking_async_client)

    channel = WechatChannel(bus=MessageBus(), config={"bot_token": "", "state_dir": str(tmp_path)})
    task = asyncio.create_task(channel.request_login_qrcode())
    start_waiter = asyncio.create_task(started.wait())
    try:
        done, _ = await asyncio.wait({task, start_waiter}, return_when=asyncio.FIRST_COMPLETED, timeout=10.0)
        if task in done:
            # Surface the underlying failure immediately instead of timing out.
            await task
            raise AssertionError("expected task to block in off-loop TLS setup before cancellation")
        assert start_waiter in done, "TLS setup never started off-loop"

        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10.0)

        assert await asyncio.to_thread(finished.wait, 10.0)
        assert constructed_clients == []
        assert channel._client is None

        # A subsequent call must recover cleanly (the initialization lock is not wedged).
        recovered = await asyncio.wait_for(channel._ensure_client(), timeout=10.0)
        assert not recovered.is_closed
        assert len(constructed_clients) == 1
        assert len(context_threads) == 2
        assert loop_thread not in context_threads

        await channel.stop()
        assert recovered.is_closed
        assert channel._client is None
    finally:
        release.set()
        start_waiter.cancel()
        with suppress(asyncio.CancelledError):
            await start_waiter
        if not task.done():
            task.cancel()
        with suppress(BaseException):
            await task
        if worker_entered.is_set():
            assert await asyncio.to_thread(finished.wait, 10.0)
        await channel.stop()


async def test_wechat_stop_during_tls_setup_leaks_no_http_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``stop()`` must return without waiting on TLS setup and invalidate in-flight/queued callers."""
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    worker_entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    original_create_default_context = ssl.create_default_context
    context_threads: list[int] = []
    constructed_clients: list[httpx.AsyncClient] = []
    real_async_client = httpx.AsyncClient
    gate_first = True

    def blocking_default_context(*args, **kwargs):
        nonlocal gate_first
        caller_thread = threading.get_ident()
        context_threads.append(caller_thread)
        assert caller_thread != loop_thread, "TLS trust loading ran on the event loop thread"
        if gate_first:
            gate_first = False
            worker_entered.set()
            loop.call_soon_threadsafe(started.set)
            try:
                assert release.wait(timeout=10.0)
                return original_create_default_context(*args, **kwargs)
            finally:
                finished.set()
        return original_create_default_context(*args, **kwargs)

    def tracking_async_client(*args, **kwargs):
        client = real_async_client(*args, **kwargs)
        constructed_clients.append(client)
        return client

    async def unexpected_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        raise AssertionError(f"unexpected outbound HTTP request during stop race: {request.url}")

    monkeypatch.setattr(real_async_client, "send", unexpected_send)
    monkeypatch.setattr(ssl, "create_default_context", blocking_default_context)
    monkeypatch.setattr(wechat_module.httpx, "AsyncClient", tracking_async_client)

    channel = WechatChannel(bus=MessageBus(), config={"bot_token": "", "state_dir": str(tmp_path)})
    task_a = asyncio.create_task(channel.request_login_qrcode())
    task_b: asyncio.Task[httpx.AsyncClient] | None = None
    start_waiter = asyncio.create_task(started.wait())
    try:
        done, _ = await asyncio.wait({task_a, start_waiter}, return_when=asyncio.FIRST_COMPLETED, timeout=10.0)
        if task_a in done:
            await task_a
            raise AssertionError("expected task_a to block in off-loop TLS setup before stop()")
        assert start_waiter in done, "TLS setup never started off-loop"

        # Queue a second caller behind _client_lock before stop() fires.
        task_b = asyncio.create_task(channel._ensure_client())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task_b.done()

        # stop() must complete immediately without releasing the blocked TLS worker.
        await asyncio.wait_for(channel.stop(), timeout=10.0)

        release.set()
        with pytest.raises(ChannelUnavailable):
            await asyncio.wait_for(task_a, timeout=10.0)
        with pytest.raises(ChannelUnavailable):
            await asyncio.wait_for(task_b, timeout=10.0)

        assert await asyncio.to_thread(finished.wait, 10.0)
        assert constructed_clients == []
        assert channel._client is None

        # After stop() settles, a fresh generation can initialize a new client cleanly.
        rebuilt = await asyncio.wait_for(channel._ensure_client(), timeout=10.0)
        assert not rebuilt.is_closed
        assert len(constructed_clients) == 1
        assert len(context_threads) == 2
        assert loop_thread not in context_threads

        await channel.stop()
        assert rebuilt.is_closed
        assert channel._client is None
    finally:
        release.set()
        start_waiter.cancel()
        with suppress(asyncio.CancelledError):
            await start_waiter
        for pending in (task_a, task_b):
            if pending is not None and not pending.done():
                pending.cancel()
        await asyncio.gather(*(t for t in (task_a, task_b) if t is not None), return_exceptions=True)
        if worker_entered.is_set():
            assert await asyncio.to_thread(finished.wait, 10.0)
        await channel.stop()
