"""Regression anchors: DingTalk async HTTP clients must load TLS trust off the event loop.

Constructing ``httpx.AsyncClient`` synchronously loads the system/certifi CA
bundle via ``ssl.create_default_context`` / ``SSLContext.load_verify_locations``.
Because ``DingTalkChannel`` shares the Gateway event loop (and runs stream
ticket setup on its own event loop), inline client construction stalls every
other coroutine on that loop.

Each parametrized case drives one real production async entry point with only
the HTTP transport boundary replaced, pins a cached token where appropriate so
each call site is exercised independently, and records the thread identity of
``ssl.create_default_context`` explicitly because Blockbuster cannot intercept
the native OpenSSL loader call.
"""

from __future__ import annotations

import asyncio
import mimetypes
import ssl
import threading
import time
from contextlib import suppress
from pathlib import Path

import httpx
import pytest
from dingtalk_stream.chatbot import ChatbotMessage
from dingtalk_stream.credential import Credential
from dingtalk_stream.handlers import CallbackHandler
from dingtalk_stream.stream import DingTalkStreamClient

from app.channels import dingtalk as dingtalk_module
from app.channels.dingtalk import _CONVERSATION_TYPE_GROUP, _CONVERSATION_TYPE_P2P, DingTalkChannel
from app.channels.message_bus import MessageBus, OutboundMessage, ResolvedAttachment

pytestmark = pytest.mark.asyncio


class _ByteStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self):
        yield self._data


def _channel(*, cached_token: bool = True) -> DingTalkChannel:
    channel = DingTalkChannel(MessageBus(), config={"card_template_id": "tpl_123"})
    channel._client_id = "robot-id"
    channel._client_secret = "robot-secret"
    if cached_token:
        channel._cached_token = "cached-tok"
        channel._token_expires_at = time.monotonic() + 3600.0
    return channel


_CASES = [
    ("access_token", 1, ["/v1.0/oauth2/accessToken"]),
    ("stream_ticket", 1, ["/v1.0/gateway/connections/open"]),
    ("download_by_code", 1, ["/v1.0/robot/messageFiles/download", "/file.bin"]),
    ("send_text_user", 1, ["/v1.0/robot/oToMessages/batchSend"]),
    ("send_text_group", 1, ["/v1.0/robot/groupMessages/send"]),
    ("send_p2p", 1, ["/v1.0/robot/oToMessages/batchSend"]),
    ("send_group", 1, ["/v1.0/robot/groupMessages/send"]),
    ("card_request", 1, ["/v1.0/card/streaming"]),
    ("upload_media", 1, ["/v1.0/files/upload"]),
    ("send_file_p2p", 2, ["/v1.0/files/upload", "/v1.0/robot/oToMessages/batchSend"]),
    ("send_file_group", 2, ["/v1.0/files/upload", "/v1.0/robot/groupMessages/send"]),
]


@pytest.mark.parametrize(
    ("case", "expected_clients", "expected_paths"),
    _CASES,
    ids=[case for case, _, _ in _CASES],
)
async def test_dingtalk_http_client_loads_tls_off_loop(
    case: str,
    expected_clients: int,
    expected_paths: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    original_create_context = ssl.create_default_context
    context_threads: list[int] = []
    clients: list[httpx.AsyncClient] = []
    request_paths: list[str] = []

    def record_context(*args, **kwargs):
        context_threads.append(threading.get_ident())
        return original_create_context(*args, **kwargs)

    async def fake_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        assert threading.get_ident() == loop_thread
        if self not in clients:
            clients.append(self)
        request_paths.append(request.url.path)

        if request.url.path == "/v1.0/oauth2/accessToken":
            return httpx.Response(200, request=request, json={"accessToken": "fresh-tok", "expireIn": 7200})
        if request.url.path == "/v1.0/gateway/connections/open":
            return httpx.Response(200, request=request, json={"endpoint": "wss://stream.example", "ticket": "t-1"})
        if request.url.path == "/v1.0/robot/messageFiles/download":
            return httpx.Response(200, request=request, json={"downloadUrl": "https://files.example/file.bin"})
        if request.url.path == "/file.bin":
            return httpx.Response(200, request=request, stream=_ByteStream(b"payload-bytes"))
        if request.url.path == "/v1.0/files/upload":
            body = await request.aread()
            assert b'filename="upload"' in body
            assert b"Content-Type: application/octet-stream" in body
            return httpx.Response(200, request=request, json={"mediaId": "media-1"})
        return httpx.Response(200, request=request, json={"processQueryKey": "ok"})

    monkeypatch.setattr(ssl, "create_default_context", record_context)
    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)

    if case == "access_token":
        channel = _channel(cached_token=False)
        assert await channel._get_access_token() == "fresh-tok"
    elif case == "stream_ticket":
        channel = _channel()
        sdk_client = DingTalkStreamClient(Credential("robot-id", "robot-secret"))
        sdk_client.register_callback_handler(ChatbotMessage.TOPIC, CallbackHandler())
        # Avoid the SDK's UDP socket.connect(('8.8.8.8', 80)) probe under the strict gate.
        monkeypatch.setattr(sdk_client, "get_host_ip", lambda: "127.0.0.1")
        payload = await channel._open_stream_connection(sdk_client)
        assert payload == {"endpoint": "wss://stream.example", "ticket": "t-1"}
    elif case == "download_by_code":
        channel = _channel()
        assert await channel._download_by_code("dl-code") == b"payload-bytes"
    elif case == "send_text_user":
        channel = _channel()
        await channel._send_text_message_to_user("robot-id", "staff-1", "hello")
    elif case == "send_text_group":
        channel = _channel()
        await channel._send_text_message_to_group("robot-id", "conv-1", "hello")
    elif case == "send_p2p":
        channel = _channel()
        await channel._send_p2p_message("robot-id", "staff-1", "hello")
    elif case == "send_group":
        channel = _channel()
        await channel._send_group_message("robot-id", "conv-1", "hello")
    elif case == "card_request":
        channel = _channel()
        await channel._card_request("PUT", "/v1.0/card/streaming", {"outTrackId": "track-1"})
    elif case in {"upload_media", "send_file_p2p", "send_file_group"}:
        # Reset mimetypes completely (including _db and knownfiles) so omitting
        # an explicit multipart content type deterministically trips Blockbuster
        # even when earlier tests in the same process initialized mimetypes.
        mime_file = tmp_path / "mime.types"
        await asyncio.to_thread(mime_file.write_text, "text/plain txt\n", encoding="utf-8")
        # Snapshot module globals so teardown undoes mimetypes.init()'s rebinding on a red run.
        for name in ("suffix_map", "encodings_map", "types_map", "common_types"):
            monkeypatch.setattr(mimetypes, name, getattr(mimetypes, name))
        monkeypatch.setattr(mimetypes, "inited", False)
        monkeypatch.setattr(mimetypes, "_db", None)
        monkeypatch.setattr(mimetypes, "knownfiles", [str(mime_file)])

        sample = tmp_path / "note.txt"
        await asyncio.to_thread(sample.write_bytes, b"hello")
        channel = _channel()
        if case == "upload_media":
            assert await channel._upload_media(sample, "file") == "media-1"
        else:
            conv_type = _CONVERSATION_TYPE_GROUP if case == "send_file_group" else _CONVERSATION_TYPE_P2P
            msg = OutboundMessage(
                channel_name="dingtalk",
                chat_id="conv-1" if conv_type == _CONVERSATION_TYPE_GROUP else "staff-1",
                thread_id="thread-1",
                text="",
                metadata={"conversation_type": conv_type, "sender_staff_id": "staff-1", "conversation_id": "conv-1"},
            )
            attachment = ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/note.txt",
                actual_path=sample,
                filename="note.txt",
                mime_type="text/plain",
                size=5,
                is_image=False,
            )
            assert await channel.send_file(msg, attachment) is True
    else:
        raise AssertionError(f"Unhandled case: {case}")

    assert request_paths == expected_paths
    assert len(clients) == expected_clients
    assert all(client.is_closed for client in clients)
    assert len(context_threads) >= expected_clients
    assert loop_thread not in context_threads, f"TLS context loaded on event loop thread in case={case}"


async def test_dingtalk_cancelled_tls_setup_leaks_no_http_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling while TLS trust loads in a worker thread must not construct or leak a client."""
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    worker_entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    original_create_default_context = ssl.create_default_context
    constructed_clients: list[httpx.AsyncClient] = []
    real_async_client = httpx.AsyncClient

    def blocking_default_context(*args, **kwargs):
        assert threading.get_ident() != loop_thread, "TLS trust loading ran on the event loop thread"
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

    async def unexpected_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        raise AssertionError(f"unexpected outbound HTTP request during cancelled setup: {request.url}")

    monkeypatch.setattr(real_async_client, "send", unexpected_send)
    monkeypatch.setattr(ssl, "create_default_context", blocking_default_context)
    monkeypatch.setattr(dingtalk_module.httpx, "AsyncClient", tracking_async_client)

    channel = _channel()
    task = asyncio.create_task(channel._send_p2p_message("robot-id", "staff-1", "hello"))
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
            await task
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

    assert constructed_clients == []
