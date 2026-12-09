"""Regression anchors: Gateway readiness provisioner probes must load TLS trust off the event loop.

Constructing ``httpx.AsyncClient`` synchronously loads the system/certifi CA
bundle via ``ssl.create_default_context`` / ``SSLContext.load_verify_locations``
even for plain ``http://`` URLs, and connecting through an ``https://`` proxy
with ``trust_env=True`` lazily calls ``httpcore.default_ssl_context()`` on the
event loop unless the proxy transport carries a prebuilt ``SSLContext``.
Because ``/health/ready`` runs on the shared Gateway event loop, inline trust
loading stalls every other coroutine and probe on that loop, and repeated
timed-out or cancelled probes must not spawn unbounded off-loop worker threads.

Each case drives the real production entry points (``_probe_provisioner`` and
``readiness_payload``) with only the outermost HTTP send or transport network
boundary replaced, explicitly recording the calling thread and kwargs of
``ssl.create_default_context`` because Blockbuster cannot intercept native
OpenSSL trust-store loading and ``_probe_provisioner`` catches ``Exception``.
"""

from __future__ import annotations

import asyncio
import shutil
import ssl
import threading
from contextlib import suppress
from pathlib import Path

import certifi
import httpcore
import httpx
import pytest

import app.gateway.health as health_module
from app.gateway.health import (
    PROBE_NOT_CONFIGURED,
    PROBE_OK,
    PROBE_UNREACHABLE,
    _probe_provisioner,
    readiness_payload,
)
from deerflow.config.checkpointer_config import CheckpointerConfig
from deerflow.runtime import MemoryStreamBridge

pytestmark = pytest.mark.asyncio

_ENV_VARS_TO_CLEAR = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)


@pytest.fixture(autouse=True)
def _isolate_probe_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear ambient proxy/TLS env vars and detach any process-global DB engine."""
    for name in _ENV_VARS_TO_CLEAR:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(health_module, "get_engine", lambda: None)


def _copy_default_ca(dest: Path) -> Path:
    """Copy the certifi CA bundle to *dest* inside a worker thread."""
    shutil.copyfile(certifi.where(), dest)
    return dest


def _write_single_cert_ca(dest: Path) -> Path:
    """Write only the first PEM certificate from certifi to *dest* in a worker thread.

    A single-CA ``SSL_CERT_FILE`` makes target trust (``x509_ca == 1``)
    distinguishable from ``httpcore.default_ssl_context()`` (system CA plus full
    certifi bundle, ``x509_ca > 1``), proving that HTTPS proxies preserve their
    own trust policy instead of reusing the target ``verify`` context.
    """
    bundle = Path(certifi.where()).read_text(encoding="utf-8")
    begin_marker = "-----BEGIN CERTIFICATE-----"
    end_marker = "-----END CERTIFICATE-----"
    start = bundle.index(begin_marker)
    end = bundle.index(end_marker, start) + len(end_marker)
    dest.write_text(bundle[start:end] + "\n", encoding="utf-8")
    return dest


class _StubNetworkStream(httpcore.AsyncNetworkStream):
    """In-memory network stream exercising real httpcore proxy/TLS code paths."""

    def __init__(self, loop_thread: int, tls_handshakes: list[tuple[str | None, ssl.SSLContext]]) -> None:
        self._loop_thread = loop_thread
        self._tls_handshakes = tls_handshakes
        self._recv_buf = bytearray()
        self._send_buf = bytearray()
        self.requests: list[bytes] = []
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        assert threading.get_ident() == self._loop_thread
        if not self._send_buf:
            return b""
        chunk = bytes(self._send_buf[:max_bytes])
        del self._send_buf[:max_bytes]
        return chunk

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        assert threading.get_ident() == self._loop_thread
        self._recv_buf.extend(buffer)
        while b"\r\n\r\n" in self._recv_buf:
            end = self._recv_buf.index(b"\r\n\r\n") + 4
            request = bytes(self._recv_buf[:end])
            del self._recv_buf[:end]
            self.requests.append(request)
            if request.startswith(b"CONNECT "):
                self._send_buf.extend(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                body = b'{"status":"ok"}'
                self._send_buf.extend(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n" + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        assert threading.get_ident() == self._loop_thread
        self._tls_handshakes.append((server_hostname, ssl_context))
        return self

    def get_extra_info(self, info: str) -> object:
        return None


class _StubNetworkBackend(httpcore.AsyncNetworkBackend):
    """In-memory httpcore network backend recording TCP targets and TLS handshakes."""

    def __init__(self, loop_thread: int) -> None:
        self._loop_thread = loop_thread
        self.connect_targets: list[tuple[str, int]] = []
        self.tls_handshakes: list[tuple[str | None, ssl.SSLContext]] = []
        self.streams: list[_StubNetworkStream] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore.AsyncNetworkStream:
        assert threading.get_ident() == self._loop_thread
        self.connect_targets.append((host, port))
        stream = _StubNetworkStream(self._loop_thread, self.tls_handshakes)
        self.streams.append(stream)
        return stream

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: object = None,
    ) -> httpcore.AsyncNetworkStream:
        raise AssertionError(f"unexpected unix socket connection: {path}")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def _install_stub_network_backend(monkeypatch: pytest.MonkeyPatch, backend: _StubNetworkBackend) -> None:
    """Inject *backend* through httpcore's public AsyncConnectionPool network_backend parameter."""
    original_pool_init = httpcore.AsyncConnectionPool.__init__

    def stubbed_pool_init(self, *args, **kwargs):
        if kwargs.get("network_backend") is None:
            kwargs["network_backend"] = backend
        return original_pool_init(self, *args, **kwargs)

    monkeypatch.setattr(httpcore.AsyncConnectionPool, "__init__", stubbed_pool_init)


_OFF_LOOP_CASES = [
    ("control_plane_direct", "direct", "http://provisioner:8002", False),
    ("external_direct", "direct", "https://provisioner.example.com", True),
    ("control_plane_readiness_payload", "readiness_payload", "http://provisioner:8002", False),
    ("external_readiness_payload", "readiness_payload", "https://provisioner.example.com", True),
]


@pytest.mark.parametrize(
    ("case", "entry_point", "provisioner_url", "expected_trust_env"),
    _OFF_LOOP_CASES,
    ids=[case for case, _, _, _ in _OFF_LOOP_CASES],
)
async def test_provisioner_probe_loads_tls_off_loop(
    case: str,
    entry_point: str,
    provisioner_url: str,
    expected_trust_env: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    original_create_context = ssl.create_default_context
    context_threads: list[int] = []
    captured_kwargs: list[dict[str, object]] = []
    clients: list[httpx.AsyncClient] = []
    request_urls: list[str] = []
    custom_ca: Path | None = None

    if case == "control_plane_direct":
        monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent-provisioner-ca.pem")
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:8080")
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    elif case == "external_direct":
        custom_ca = await asyncio.to_thread(_copy_default_ca, tmp_path / "custom-ca.pem")
        monkeypatch.setenv("SSL_CERT_FILE", str(custom_ca))
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:8080")
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")

    def record_context(*args, **kwargs):
        context_threads.append(threading.get_ident())
        captured_kwargs.append(dict(kwargs))
        return original_create_context(*args, **kwargs)

    async def fake_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        assert threading.get_ident() == loop_thread
        if self not in clients:
            clients.append(self)
        request_urls.append(str(request.url))
        return httpx.Response(200, request=request, json={"status": "ok"})

    monkeypatch.setattr(ssl, "create_default_context", record_context)
    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)

    if entry_point == "direct":
        verdict = await _probe_provisioner(provisioner_url)
        assert verdict == PROBE_OK
    elif entry_point == "readiness_payload":
        status_code, payload = await readiness_payload(
            CheckpointerConfig(type="memory"),
            stream_bridge=MemoryStreamBridge(),
            provisioner_url=provisioner_url,
        )
        assert status_code == 200
        assert payload == {
            "status": "ready",
            "service": "deer-flow-gateway",
            "database": PROBE_NOT_CONFIGURED,
            "checkpointer": PROBE_NOT_CONFIGURED,
            "stream_bridge": PROBE_NOT_CONFIGURED,
            "provisioner": PROBE_OK,
        }
    else:
        raise AssertionError(f"Unhandled entry_point: {entry_point}")

    assert request_urls == [f"{provisioner_url}/health"]
    assert len(clients) == 1
    assert clients[0].trust_env is expected_trust_env
    assert clients[0].is_closed
    assert loop_thread not in context_threads, f"TLS context loaded on event loop thread in case={case}"
    assert len(context_threads) == 1

    if case == "control_plane_direct":
        assert captured_kwargs[0].get("cafile") != "/nonexistent-provisioner-ca.pem"
    elif case == "external_direct":
        assert custom_ca is not None
        assert captured_kwargs == [{"cafile": str(custom_ca)}]


@pytest.mark.parametrize(
    "timeout_kind",
    ["probe_timeout", "readiness_deadline"],
    ids=["probe_timeout", "readiness_deadline"],
)
async def test_provisioner_probe_timeout_during_tls_setup_leaks_no_client_and_releases_gate(
    timeout_kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timing out during off-loop TLS setup must construct no client and release the gate."""
    # Pre-warm the default executor so the short timeout fires after the worker has entered.
    await asyncio.to_thread(lambda: None)

    loop_thread = threading.get_ident()
    worker_entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    original_create_default_context = ssl.create_default_context
    real_async_client = httpx.AsyncClient
    context_threads: list[int] = []
    constructed_clients: list[httpx.AsyncClient] = []
    request_urls: list[str] = []
    allow_requests = False

    def blocking_default_context(*args, **kwargs):
        caller_thread = threading.get_ident()
        context_threads.append(caller_thread)
        assert caller_thread != loop_thread, "TLS trust loading ran on the event loop thread"
        if not release.is_set():
            worker_entered.set()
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

    async def fake_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        if not allow_requests:
            raise AssertionError(f"unexpected outbound HTTP request during timed-out setup: {request.url}")
        assert threading.get_ident() == loop_thread
        request_urls.append(str(request.url))
        return httpx.Response(200, request=request, json={"status": "ok"})

    monkeypatch.setattr(real_async_client, "send", fake_send)
    monkeypatch.setattr(ssl, "create_default_context", blocking_default_context)
    monkeypatch.setattr(health_module.httpx, "AsyncClient", tracking_async_client)
    monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 0.2 if timeout_kind == "probe_timeout" else 10.0)
    monkeypatch.setattr(
        health_module,
        "_READINESS_DEADLINE_SECONDS",
        0.2 if timeout_kind == "readiness_deadline" else 10.0,
    )

    try:
        status_code, payload = await asyncio.wait_for(
            readiness_payload(
                CheckpointerConfig(type="memory"),
                stream_bridge=MemoryStreamBridge(),
                provisioner_url="http://provisioner:8002",
            ),
            timeout=10.0,
        )

        assert loop_thread not in context_threads, "TLS trust loading ran on the event loop thread"
        assert worker_entered.is_set(), "TLS setup never entered worker thread before timeout"
        assert status_code == 200
        assert payload == {
            "status": "ready",
            "service": "deer-flow-gateway",
            "database": PROBE_NOT_CONFIGURED,
            "checkpointer": PROBE_NOT_CONFIGURED,
            "stream_bridge": PROBE_NOT_CONFIGURED,
            "provisioner": PROBE_UNREACHABLE,
        }
        assert not health_module._probe_gate("provisioner").locked()

        release.set()
        assert await asyncio.to_thread(finished.wait, 10.0)
        await asyncio.sleep(0)
        assert constructed_clients == []
        assert request_urls == []

        allow_requests = True
        monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)
        monkeypatch.setattr(health_module, "_READINESS_DEADLINE_SECONDS", 10.0)

        recovery_status, recovery_payload = await asyncio.wait_for(
            readiness_payload(
                CheckpointerConfig(type="memory"),
                stream_bridge=MemoryStreamBridge(),
                provisioner_url="http://provisioner:8002",
            ),
            timeout=10.0,
        )
        assert recovery_status == 200
        assert recovery_payload == {
            "status": "ready",
            "service": "deer-flow-gateway",
            "database": PROBE_NOT_CONFIGURED,
            "checkpointer": PROBE_NOT_CONFIGURED,
            "stream_bridge": PROBE_NOT_CONFIGURED,
            "provisioner": PROBE_OK,
        }
        assert request_urls == ["http://provisioner:8002/health"]
        assert len(constructed_clients) == 1
        assert constructed_clients[0].is_closed
        assert len(context_threads) == 2
        assert loop_thread not in context_threads
    finally:
        release.set()
        if worker_entered.is_set():
            assert await asyncio.to_thread(finished.wait, 10.0)
        for client in constructed_clients:
            if not client.is_closed:
                await client.aclose()


async def test_provisioner_probe_cancelled_during_tls_setup_propagates_and_releases_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling during off-loop TLS setup must propagate CancelledError, leak no client, and release the gate."""
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    worker_entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    original_create_default_context = ssl.create_default_context
    real_async_client = httpx.AsyncClient
    context_threads: list[int] = []
    constructed_clients: list[httpx.AsyncClient] = []
    request_urls: list[str] = []
    allow_requests = False

    def blocking_default_context(*args, **kwargs):
        caller_thread = threading.get_ident()
        context_threads.append(caller_thread)
        assert caller_thread != loop_thread, "TLS trust loading ran on the event loop thread"
        if not release.is_set():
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

    async def fake_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        if not allow_requests:
            raise AssertionError(f"unexpected outbound HTTP request during cancelled setup: {request.url}")
        assert threading.get_ident() == loop_thread
        request_urls.append(str(request.url))
        return httpx.Response(200, request=request, json={"status": "ok"})

    monkeypatch.setattr(real_async_client, "send", fake_send)
    monkeypatch.setattr(ssl, "create_default_context", blocking_default_context)
    monkeypatch.setattr(health_module.httpx, "AsyncClient", tracking_async_client)
    monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)

    task = asyncio.create_task(_probe_provisioner("http://provisioner:8002"))
    start_waiter = asyncio.create_task(started.wait())
    try:
        done, _ = await asyncio.wait({task, start_waiter}, return_when=asyncio.FIRST_COMPLETED, timeout=10.0)
        if task in done:
            assert loop_thread not in context_threads, "TLS trust loading ran on the event loop thread"
            result = await task
            raise AssertionError(f"expected probe to block in off-loop TLS setup before cancellation, got {result!r}")
        assert start_waiter in done, "TLS setup never started off-loop"

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10.0)

        assert not health_module._probe_gate("provisioner").locked()

        release.set()
        assert await asyncio.to_thread(finished.wait, 10.0)
        await asyncio.sleep(0)
        assert constructed_clients == []
        assert request_urls == []

        allow_requests = True
        verdict = await asyncio.wait_for(_probe_provisioner("http://provisioner:8002"), timeout=10.0)
        assert verdict == PROBE_OK
        assert request_urls == ["http://provisioner:8002/health"]
        assert len(constructed_clients) == 1
        assert constructed_clients[0].is_closed
        assert len(context_threads) == 2
        assert loop_thread not in context_threads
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
            await asyncio.sleep(0)
        for client in constructed_clients:
            if not client.is_closed:
                await client.aclose()


@pytest.mark.parametrize(
    ("case", "provisioner_url", "proxy_env", "proxy_url", "no_proxy"),
    [
        ("https_target_tunnel", "https://provisioner.example.com", "HTTPS_PROXY", "https://proxy.example:8443", None),
        ("http_target_forward", "http://provisioner.example.com", "HTTP_PROXY", "https://proxy.example:8443", None),
        ("all_proxy_https_target", "https://provisioner.example.com", "ALL_PROXY", "https://proxy.example:8443", None),
        (
            "uppercase_scheme_no_proxy",
            "https://provisioner.example.com",
            "HTTPS_PROXY",
            "https://proxy.example:8443",
            "HTTPS://",
        ),
    ],
    ids=["https_target_tunnel", "http_target_forward", "all_proxy_https_target", "uppercase_scheme_no_proxy"],
)
async def test_provisioner_probe_loads_https_proxy_trust_off_loop_through_transport(
    case: str,
    provisioner_url: str,
    proxy_env: str,
    proxy_url: str,
    no_proxy: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTPS proxy connections must prebuild proxy trust off-loop without clobbering proxy trust policy."""
    loop_thread = threading.get_ident()
    single_ca = await asyncio.to_thread(_write_single_cert_ca, tmp_path / f"{case}-single-ca.pem")
    monkeypatch.setenv("SSL_CERT_FILE", str(single_ca))
    monkeypatch.setenv(proxy_env, proxy_url)
    if no_proxy is not None:
        monkeypatch.setenv("NO_PROXY", no_proxy)

    original_create_context = ssl.create_default_context
    context_threads: list[int] = []
    backend = _StubNetworkBackend(loop_thread)

    def record_context(*args, **kwargs):
        context_threads.append(threading.get_ident())
        return original_create_context(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", record_context)
    _install_stub_network_backend(monkeypatch, backend)

    verdict = await _probe_provisioner(provisioner_url)

    assert verdict == PROBE_OK
    assert backend.connect_targets == [("proxy.example", 8443)]
    assert loop_thread not in context_threads, f"TLS context loaded on event loop thread in case={case}"
    assert len(context_threads) == 2

    assert len(backend.streams) == 1
    assert backend.streams[0].closed
    if provisioner_url.startswith("https://"):
        assert len(backend.tls_handshakes) == 2
        proxy_host, proxy_ctx = backend.tls_handshakes[0]
        target_host, target_ctx = backend.tls_handshakes[1]
        assert proxy_host == "proxy.example"
        assert target_host == "provisioner.example.com"
        assert proxy_ctx is not target_ctx
        assert target_ctx.cert_store_stats()["x509_ca"] == 1
        assert proxy_ctx.cert_store_stats()["x509_ca"] > 1
        assert backend.streams[0].requests[0].startswith(b"CONNECT provisioner.example.com:443 ")
        assert backend.streams[0].requests[1].startswith(b"GET /health ")
    else:
        assert len(backend.tls_handshakes) == 1
        proxy_host, proxy_ctx = backend.tls_handshakes[0]
        assert proxy_host == "proxy.example"
        assert proxy_ctx.cert_store_stats()["x509_ca"] > 1
        assert backend.streams[0].requests[0].startswith(b"GET http://provisioner.example.com/health ")


@pytest.mark.parametrize(
    ("case", "no_proxy", "expected_context_calls"),
    [
        ("wildcard", "*", 1),
        ("scheme_match", "https://", 1),
        ("host_match", "provisioner.example.com", 2),
    ],
    ids=["wildcard", "scheme_match", "host_match"],
)
async def test_provisioner_probe_respects_no_proxy_for_https_proxy(
    case: str,
    no_proxy: str,
    expected_context_calls: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``NO_PROXY`` must still bypass an ``HTTPS_PROXY`` mount without loading TLS on the event loop."""
    loop_thread = threading.get_ident()
    single_ca = await asyncio.to_thread(_write_single_cert_ca, tmp_path / f"{case}-no-proxy-ca.pem")
    monkeypatch.setenv("SSL_CERT_FILE", str(single_ca))
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.example:8443")
    monkeypatch.setenv("NO_PROXY", no_proxy)

    original_create_context = ssl.create_default_context
    context_threads: list[int] = []
    backend = _StubNetworkBackend(loop_thread)

    def record_context(*args, **kwargs):
        context_threads.append(threading.get_ident())
        return original_create_context(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", record_context)
    _install_stub_network_backend(monkeypatch, backend)

    verdict = await _probe_provisioner("https://provisioner.example.com")

    assert verdict == PROBE_OK
    assert backend.connect_targets == [("provisioner.example.com", 443)]
    assert loop_thread not in context_threads
    assert len(context_threads) == expected_context_calls
    assert len(backend.tls_handshakes) == 1
    target_host, target_ctx = backend.tls_handshakes[0]
    assert target_host == "provisioner.example.com"
    assert target_ctx.cert_store_stats()["x509_ca"] == 1
    assert len(backend.streams) == 1
    assert backend.streams[0].closed


@pytest.mark.parametrize(
    "cancel_mode",
    ["cancel", "probe_timeout"],
    ids=["cancel", "probe_timeout"],
)
async def test_consecutive_cancelled_probes_reuse_single_inflight_trust_load(
    cancel_mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated cancellations or timeouts must share the single in-flight trust load instead of spawning more workers."""
    await asyncio.to_thread(lambda: None)

    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    original_create_default_context = ssl.create_default_context
    real_async_client = httpx.AsyncClient
    context_threads: list[int] = []
    constructed_clients: list[httpx.AsyncClient] = []
    request_urls: list[str] = []
    worker_lock = threading.Lock()
    worker_starts = 0
    active_workers = 0
    max_concurrent_workers = 0
    allow_requests = False

    def blocking_default_context(*args, **kwargs):
        nonlocal worker_starts, active_workers, max_concurrent_workers
        caller_thread = threading.get_ident()
        context_threads.append(caller_thread)
        assert caller_thread != loop_thread, "TLS trust loading ran on the event loop thread"
        with worker_lock:
            worker_starts += 1
            active_workers += 1
            max_concurrent_workers = max(max_concurrent_workers, active_workers)
            call_number = worker_starts
        if call_number == 1:
            loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(timeout=10.0)
            return original_create_default_context(*args, **kwargs)
        finally:
            with worker_lock:
                active_workers -= 1
                if active_workers == 0:
                    finished.set()

    def tracking_async_client(*args, **kwargs):
        client = real_async_client(*args, **kwargs)
        constructed_clients.append(client)
        return client

    async def fake_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        if not allow_requests:
            raise AssertionError(f"unexpected outbound HTTP request before release: {request.url}")
        assert threading.get_ident() == loop_thread
        request_urls.append(str(request.url))
        return httpx.Response(200, request=request, json={"status": "ok"})

    monkeypatch.setattr(real_async_client, "send", fake_send)
    monkeypatch.setattr(ssl, "create_default_context", blocking_default_context)
    monkeypatch.setattr(health_module.httpx, "AsyncClient", tracking_async_client)

    pending_tasks: list[asyncio.Task[object]] = []
    try:
        if cancel_mode == "cancel":
            monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)
            probe1 = asyncio.create_task(_probe_provisioner("http://provisioner:8002"))
            pending_tasks.append(probe1)
            await asyncio.wait_for(started.wait(), timeout=10.0)

            probe1.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(probe1, timeout=10.0)
            assert not health_module._probe_gate("provisioner").locked()

            probe2 = asyncio.create_task(_probe_provisioner("http://provisioner:8002"))
            pending_tasks.append(probe2)
            for _ in range(10):
                if health_module._probe_gate("provisioner").locked():
                    break
                await asyncio.sleep(0)
            assert health_module._probe_gate("provisioner").locked()
            assert not probe2.done()

            probe2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(probe2, timeout=10.0)
            assert not health_module._probe_gate("provisioner").locked()
        else:
            monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 0.2)
            verdict1 = await asyncio.wait_for(_probe_provisioner("http://provisioner:8002"), timeout=10.0)
            assert verdict1 == PROBE_UNREACHABLE
            assert started.is_set()
            assert not health_module._probe_gate("provisioner").locked()

            verdict2 = await asyncio.wait_for(_probe_provisioner("http://provisioner:8002"), timeout=10.0)
            assert verdict2 == PROBE_UNREACHABLE
            assert not health_module._probe_gate("provisioner").locked()

        assert worker_starts == 1
        assert max_concurrent_workers == 1
        assert constructed_clients == []

        allow_requests = True
        monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)
        probe3 = asyncio.create_task(_probe_provisioner("http://provisioner:8002"))
        pending_tasks.append(probe3)
        for _ in range(10):
            if health_module._probe_gate("provisioner").locked():
                break
            await asyncio.sleep(0)
        assert health_module._probe_gate("provisioner").locked()

        release.set()
        verdict3 = await asyncio.wait_for(probe3, timeout=10.0)
        assert verdict3 == PROBE_OK
        assert worker_starts == 1
        assert max_concurrent_workers == 1
        assert len(context_threads) == 1
        assert loop_thread not in context_threads
        assert request_urls == ["http://provisioner:8002/health"]
        assert len(constructed_clients) == 1
        assert constructed_clients[0].is_closed
    finally:
        release.set()
        for task in pending_tasks:
            if not task.done():
                task.cancel()
            with suppress(BaseException):
                await task
        if worker_starts > 0:
            assert await asyncio.to_thread(finished.wait, 10.0)
            await asyncio.sleep(0)
        for client in constructed_clients:
            if not client.is_closed:
                await client.aclose()


async def test_different_trust_env_waits_for_inflight_worker_without_spawning_second(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe with a different trust-env key must wait for the in-flight worker instead of running two concurrently."""
    await asyncio.to_thread(lambda: None)

    custom_ca = await asyncio.to_thread(_copy_default_ca, tmp_path / "external-ca.pem")
    monkeypatch.setenv("SSL_CERT_FILE", str(custom_ca))

    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    first_started = asyncio.Event()
    release_first = threading.Event()
    first_finished = threading.Event()
    original_create_default_context = ssl.create_default_context
    real_async_client = httpx.AsyncClient
    context_threads: list[int] = []
    captured_kwargs: list[dict[str, object]] = []
    constructed_clients: list[httpx.AsyncClient] = []
    request_urls: list[str] = []
    worker_lock = threading.Lock()
    worker_starts = 0
    active_workers = 0
    max_concurrent_workers = 0

    def blocking_default_context(*args, **kwargs):
        nonlocal worker_starts, active_workers, max_concurrent_workers
        caller_thread = threading.get_ident()
        context_threads.append(caller_thread)
        captured_kwargs.append(dict(kwargs))
        assert caller_thread != loop_thread, "TLS trust loading ran on the event loop thread"
        with worker_lock:
            worker_starts += 1
            active_workers += 1
            max_concurrent_workers = max(max_concurrent_workers, active_workers)
            call_number = worker_starts
        try:
            if call_number == 1:
                loop.call_soon_threadsafe(first_started.set)
                assert release_first.wait(timeout=10.0)
            return original_create_default_context(*args, **kwargs)
        finally:
            with worker_lock:
                active_workers -= 1
            if call_number == 1:
                first_finished.set()

    def tracking_async_client(*args, **kwargs):
        client = real_async_client(*args, **kwargs)
        constructed_clients.append(client)
        return client

    async def fake_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        assert threading.get_ident() == loop_thread
        request_urls.append(str(request.url))
        return httpx.Response(200, request=request, json={"status": "ok"})

    monkeypatch.setattr(real_async_client, "send", fake_send)
    monkeypatch.setattr(ssl, "create_default_context", blocking_default_context)
    monkeypatch.setattr(health_module.httpx, "AsyncClient", tracking_async_client)

    pending_tasks: list[asyncio.Task[object]] = []
    try:
        monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)
        control_probe = asyncio.create_task(_probe_provisioner("http://provisioner:8002"))
        pending_tasks.append(control_probe)
        await asyncio.wait_for(first_started.wait(), timeout=10.0)

        control_probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(control_probe, timeout=10.0)
        assert not health_module._probe_gate("provisioner").locked()

        # Different trust_env key while worker 1 is still blocked: must bound concurrency to 1 and honor timeout.
        monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 0.2)
        external_timeout_verdict = await asyncio.wait_for(
            _probe_provisioner("https://provisioner.example.com"),
            timeout=10.0,
        )
        assert external_timeout_verdict == PROBE_UNREACHABLE
        assert worker_starts == 1
        assert max_concurrent_workers == 1
        assert not health_module._probe_gate("provisioner").locked()

        # Once worker 1 finishes, the external probe loads its own trust_env=True context with SSL_CERT_FILE.
        monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)
        external_probe = asyncio.create_task(_probe_provisioner("https://provisioner.example.com"))
        pending_tasks.append(external_probe)
        for _ in range(10):
            if health_module._probe_gate("provisioner").locked():
                break
            await asyncio.sleep(0)
        assert health_module._probe_gate("provisioner").locked()
        assert worker_starts == 1

        release_first.set()
        verdict = await asyncio.wait_for(external_probe, timeout=10.0)
        assert verdict == PROBE_OK
        assert worker_starts == 2
        assert max_concurrent_workers == 1
        assert loop_thread not in context_threads
        assert captured_kwargs[0].get("cafile") != str(custom_ca)
        assert captured_kwargs[1] == {"cafile": str(custom_ca)}
        assert request_urls == ["https://provisioner.example.com/health"]
        assert len(constructed_clients) == 1
        assert constructed_clients[0].trust_env is True
        assert constructed_clients[0].is_closed
    finally:
        release_first.set()
        for task in pending_tasks:
            if not task.done():
                task.cancel()
            with suppress(BaseException):
                await task
        if worker_starts > 0:
            assert await asyncio.to_thread(first_finished.wait, 10.0)
            await asyncio.sleep(0)
        for client in constructed_clients:
            if not client.is_closed:
                await client.aclose()


async def test_cancelled_inflight_trust_load_failure_leaves_no_unretrieved_exception_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing orphaned trust load must neither warn as unretrieved nor break waiting/subsequent probes."""
    await asyncio.to_thread(lambda: None)

    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    loop_errors: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))

    first_started = asyncio.Event()
    release_first = threading.Event()
    first_finished = threading.Event()
    original_create_default_context = ssl.create_default_context
    real_async_client = httpx.AsyncClient
    worker_lock = threading.Lock()
    worker_starts = 0
    constructed_clients: list[httpx.AsyncClient] = []
    request_urls: list[str] = []

    def failing_first_context(*args, **kwargs):
        nonlocal worker_starts
        assert threading.get_ident() != loop_thread, "TLS trust loading ran on the event loop thread"
        with worker_lock:
            worker_starts += 1
            call_number = worker_starts
        if call_number == 1:
            loop.call_soon_threadsafe(first_started.set)
            try:
                assert release_first.wait(timeout=10.0)
                raise OSError("simulated CA bundle read error")
            finally:
                first_finished.set()
        return original_create_default_context(*args, **kwargs)

    def tracking_async_client(*args, **kwargs):
        client = real_async_client(*args, **kwargs)
        constructed_clients.append(client)
        return client

    async def fake_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        assert threading.get_ident() == loop_thread
        request_urls.append(str(request.url))
        return httpx.Response(200, request=request, json={"status": "ok"})

    monkeypatch.setattr(real_async_client, "send", fake_send)
    monkeypatch.setattr(ssl, "create_default_context", failing_first_context)
    monkeypatch.setattr(health_module.httpx, "AsyncClient", tracking_async_client)
    monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)

    pending_tasks: list[asyncio.Task[object]] = []
    try:
        cancelled_probe = asyncio.create_task(_probe_provisioner("http://provisioner:8002"))
        pending_tasks.append(cancelled_probe)
        await asyncio.wait_for(first_started.wait(), timeout=10.0)

        cancelled_probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cancelled_probe, timeout=10.0)

        # A different-key probe waits for the failing worker, ignores its error, and runs its own clean load.
        recovery_probe = asyncio.create_task(_probe_provisioner("https://provisioner.example.com"))
        pending_tasks.append(recovery_probe)
        for _ in range(10):
            if health_module._probe_gate("provisioner").locked():
                break
            await asyncio.sleep(0)
        assert health_module._probe_gate("provisioner").locked()

        release_first.set()
        verdict = await asyncio.wait_for(recovery_probe, timeout=10.0)
        await asyncio.sleep(0)

        assert verdict == PROBE_OK
        assert worker_starts == 2
        assert request_urls == ["https://provisioner.example.com/health"]
        assert len(constructed_clients) == 1
        assert constructed_clients[0].is_closed
        assert loop_errors == []
    finally:
        release_first.set()
        for task in pending_tasks:
            if not task.done():
                task.cancel()
            with suppress(BaseException):
                await task
        if worker_starts > 0:
            assert await asyncio.to_thread(first_finished.wait, 10.0)
            await asyncio.sleep(0)
        for client in constructed_clients:
            if not client.is_closed:
                await client.aclose()
        loop.set_exception_handler(previous_handler)
