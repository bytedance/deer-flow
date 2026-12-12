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
import gc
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


class _BlockingTlsHarness:
    """Shared harness for blocking off-loop TLS setup and tracking worker concurrency."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        fail_first: BaseException | None = None,
        allow_requests: bool = True,
    ) -> None:
        self._monkeypatch = monkeypatch
        self._fail_first = fail_first
        self.allow_requests = allow_requests
        self.loop = asyncio.get_running_loop()
        self.loop_thread = threading.get_ident()
        self.first_started = asyncio.Event()
        self.release = threading.Event()
        self.all_idle = threading.Event()
        self.all_idle.set()
        self._lock = threading.Lock()
        self.worker_starts = 0
        self.active_workers = 0
        self.max_concurrent_workers = 0
        self.context_threads: list[int] = []
        self.captured_kwargs: list[dict[str, object]] = []
        self.constructed_clients: list[httpx.AsyncClient] = []
        self.request_urls: list[str] = []
        self.pending_tasks: list[asyncio.Task[object]] = []

    async def __aenter__(self) -> _BlockingTlsHarness:
        await asyncio.to_thread(lambda: None)
        original_create_context = ssl.create_default_context
        real_async_client = httpx.AsyncClient

        def blocking_default_context(*args, **kwargs):
            caller_thread = threading.get_ident()
            self.context_threads.append(caller_thread)
            self.captured_kwargs.append(dict(kwargs))
            assert caller_thread != self.loop_thread, "TLS trust loading ran on the event loop thread"
            with self._lock:
                self.worker_starts += 1
                self.active_workers += 1
                self.max_concurrent_workers = max(self.max_concurrent_workers, self.active_workers)
                self.all_idle.clear()
                call_number = self.worker_starts
            if call_number == 1:
                self.loop.call_soon_threadsafe(self.first_started.set)
            try:
                if not self.release.is_set():
                    assert self.release.wait(timeout=10.0)
                if call_number == 1 and self._fail_first is not None:
                    raise self._fail_first
                return original_create_context(*args, **kwargs)
            finally:
                with self._lock:
                    self.active_workers -= 1
                    if self.active_workers == 0:
                        self.all_idle.set()

        def tracking_async_client(*args, **kwargs):
            client = real_async_client(*args, **kwargs)
            self.constructed_clients.append(client)
            return client

        async def fake_send(client: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
            if not self.allow_requests:
                raise AssertionError(f"unexpected outbound HTTP request before release: {request.url}")
            assert threading.get_ident() == self.loop_thread
            self.request_urls.append(str(request.url))
            return httpx.Response(200, request=request, json={"status": "ok"})

        self._monkeypatch.setattr(real_async_client, "send", fake_send)
        self._monkeypatch.setattr(ssl, "create_default_context", blocking_default_context)
        self._monkeypatch.setattr(health_module.httpx, "AsyncClient", tracking_async_client)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.release.set()
        for task in self.pending_tasks:
            if not task.done():
                task.cancel()
            with suppress(BaseException):
                await task
        assert await asyncio.to_thread(self.all_idle.wait, 10.0)
        await asyncio.sleep(0)
        for client in self.constructed_clients:
            if not client.is_closed:
                await client.aclose()

    async def start_probe_until_gated(self, url: str) -> asyncio.Task[str]:
        task = asyncio.create_task(_probe_provisioner(url))
        self.pending_tasks.append(task)
        for _ in range(10):
            if health_module._probe_gate("provisioner").locked():
                break
            await asyncio.sleep(0)
        assert health_module._probe_gate("provisioner").locked()
        return task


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
    async with _BlockingTlsHarness(monkeypatch, allow_requests=False) as harness:
        monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 0.2 if timeout_kind == "probe_timeout" else 10.0)
        monkeypatch.setattr(
            health_module,
            "_READINESS_DEADLINE_SECONDS",
            0.2 if timeout_kind == "readiness_deadline" else 10.0,
        )

        status_code, payload = await asyncio.wait_for(
            readiness_payload(
                CheckpointerConfig(type="memory"),
                stream_bridge=MemoryStreamBridge(),
                provisioner_url="http://provisioner:8002",
            ),
            timeout=10.0,
        )

        assert harness.loop_thread not in harness.context_threads
        assert harness.worker_starts == 1
        assert status_code == 200
        assert payload["provisioner"] == PROBE_UNREACHABLE
        assert payload["status"] == "ready"
        assert not health_module._probe_gate("provisioner").locked()

        harness.release.set()
        assert await asyncio.to_thread(harness.all_idle.wait, 10.0)
        await asyncio.sleep(0)
        assert harness.constructed_clients == []
        assert harness.request_urls == []

        harness.allow_requests = True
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
        assert recovery_payload["provisioner"] == PROBE_OK
        assert harness.request_urls == ["http://provisioner:8002/health"]
        assert len(harness.constructed_clients) == 1
        assert harness.constructed_clients[0].is_closed
        assert len(harness.context_threads) == 2


async def test_provisioner_probe_cancelled_during_tls_setup_propagates_and_releases_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling during off-loop TLS setup must propagate CancelledError, leak no client, and release the gate."""
    async with _BlockingTlsHarness(monkeypatch, allow_requests=False) as harness:
        monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)
        task = asyncio.create_task(_probe_provisioner("http://provisioner:8002"))
        start_waiter = asyncio.create_task(harness.first_started.wait())
        harness.pending_tasks.extend([task, start_waiter])

        done, _ = await asyncio.wait({task, start_waiter}, return_when=asyncio.FIRST_COMPLETED, timeout=10.0)
        if task in done:
            assert harness.loop_thread not in harness.context_threads
            raise AssertionError(f"expected probe to block off-loop before cancellation, got {await task!r}")
        assert start_waiter in done

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10.0)
        assert not health_module._probe_gate("provisioner").locked()

        harness.release.set()
        assert await asyncio.to_thread(harness.all_idle.wait, 10.0)
        await asyncio.sleep(0)
        assert harness.constructed_clients == []
        assert harness.request_urls == []

        harness.allow_requests = True
        assert await asyncio.wait_for(_probe_provisioner("http://provisioner:8002"), timeout=10.0) == PROBE_OK
        assert harness.request_urls == ["http://provisioner:8002/health"]
        assert len(harness.constructed_clients) == 1
        assert harness.constructed_clients[0].is_closed
        assert len(harness.context_threads) == 2


@pytest.mark.parametrize(
    ("case", "provisioner_url", "proxy_env", "proxy_url"),
    [
        ("https_target_tunnel", "https://provisioner.example.com", "HTTPS_PROXY", "https://proxy.example:8443"),
        ("http_target_forward", "http://provisioner.example.com", "HTTP_PROXY", "https://proxy.example:8443"),
        ("all_proxy_https_target", "https://provisioner.example.com", "ALL_PROXY", "https://proxy.example:8443"),
    ],
    ids=["https_target_tunnel", "http_target_forward", "all_proxy_https_target"],
)
async def test_provisioner_probe_loads_https_proxy_trust_off_loop_through_transport(
    case: str,
    provisioner_url: str,
    proxy_env: str,
    proxy_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTPS proxy connections must prebuild proxy trust off-loop without clobbering proxy trust policy."""
    loop_thread = threading.get_ident()
    single_ca = await asyncio.to_thread(_write_single_cert_ca, tmp_path / f"{case}-single-ca.pem")
    monkeypatch.setenv("SSL_CERT_FILE", str(single_ca))
    monkeypatch.setenv(proxy_env, proxy_url)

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

    proxy_host, proxy_ctx = backend.tls_handshakes[0]
    assert proxy_host == "proxy.example"
    assert proxy_ctx.cert_store_stats()["x509_ca"] > 1
    if provisioner_url.startswith("https://"):
        assert len(backend.tls_handshakes) == 2
        target_host, target_ctx = backend.tls_handshakes[1]
        assert target_host == "provisioner.example.com"
        assert proxy_ctx is not target_ctx
        assert target_ctx.cert_store_stats()["x509_ca"] == 1
        assert backend.streams[0].requests[0].startswith(b"CONNECT provisioner.example.com:443 ")
        assert backend.streams[0].requests[1].startswith(b"GET /health ")
    else:
        assert len(backend.tls_handshakes) == 1
        assert backend.streams[0].requests[0].startswith(b"GET http://provisioner.example.com/health ")


@pytest.mark.parametrize(
    ("case", "no_proxy"),
    [("wildcard", "*"), ("host_match", "provisioner.example.com")],
    ids=["wildcard", "host_match"],
)
async def test_provisioner_probe_respects_no_proxy_for_https_proxy(
    case: str,
    no_proxy: str,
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
    if case == "wildcard":
        assert len(context_threads) == 1
    assert len(backend.tls_handshakes) == 1
    target_host, target_ctx = backend.tls_handshakes[0]
    assert target_host == "provisioner.example.com"
    assert target_ctx.cert_store_stats()["x509_ca"] == 1
    assert len(backend.streams) == 1
    assert backend.streams[0].closed


@pytest.mark.parametrize("cancel_mode", ["cancel", "probe_timeout"], ids=["cancel", "probe_timeout"])
async def test_consecutive_cancelled_probes_reuse_single_inflight_trust_load(
    cancel_mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated cancellations or timeouts must share the single in-flight trust load instead of spawning more workers."""
    async with _BlockingTlsHarness(monkeypatch, allow_requests=False) as harness:
        if cancel_mode == "cancel":
            monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)
            probe1 = await harness.start_probe_until_gated("http://provisioner:8002")
            await asyncio.wait_for(harness.first_started.wait(), timeout=10.0)
            probe1.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(probe1, timeout=10.0)
            assert not health_module._probe_gate("provisioner").locked()

            probe2 = await harness.start_probe_until_gated("http://provisioner:8002")
            assert not probe2.done()
            probe2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(probe2, timeout=10.0)
            assert not health_module._probe_gate("provisioner").locked()
        else:
            monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 0.2)
            assert await asyncio.wait_for(_probe_provisioner("http://provisioner:8002"), timeout=10.0) == PROBE_UNREACHABLE
            assert harness.first_started.is_set()
            assert await asyncio.wait_for(_probe_provisioner("http://provisioner:8002"), timeout=10.0) == PROBE_UNREACHABLE
            assert not health_module._probe_gate("provisioner").locked()

        assert harness.worker_starts == 1
        assert harness.max_concurrent_workers == 1
        assert harness.constructed_clients == []

        harness.allow_requests = True
        monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)
        probe3 = await harness.start_probe_until_gated("http://provisioner:8002")
        harness.release.set()
        assert await asyncio.wait_for(probe3, timeout=10.0) == PROBE_OK
        assert harness.worker_starts == 1
        assert harness.max_concurrent_workers == 1
        assert harness.request_urls == ["http://provisioner:8002/health"]
        assert len(harness.constructed_clients) == 1
        assert harness.constructed_clients[0].is_closed


async def test_different_trust_env_waits_for_inflight_worker_without_spawning_second(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe with a different trust-env key must wait for the in-flight worker instead of running two concurrently."""
    custom_ca = await asyncio.to_thread(_copy_default_ca, tmp_path / "external-ca.pem")
    monkeypatch.setenv("SSL_CERT_FILE", str(custom_ca))

    async with _BlockingTlsHarness(monkeypatch) as harness:
        monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)
        control_probe = await harness.start_probe_until_gated("http://provisioner:8002")
        await asyncio.wait_for(harness.first_started.wait(), timeout=10.0)
        control_probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(control_probe, timeout=10.0)

        monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 0.2)
        assert await asyncio.wait_for(_probe_provisioner("https://provisioner.example.com"), timeout=10.0) == PROBE_UNREACHABLE
        assert harness.worker_starts == 1
        assert harness.max_concurrent_workers == 1

        monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)
        external_probe = await harness.start_probe_until_gated("https://provisioner.example.com")
        assert harness.worker_starts == 1
        harness.release.set()
        assert await asyncio.wait_for(external_probe, timeout=10.0) == PROBE_OK
        assert harness.worker_starts == 2
        assert harness.max_concurrent_workers == 1
        assert harness.captured_kwargs[0].get("cafile") != str(custom_ca)
        assert harness.captured_kwargs[1] == {"cafile": str(custom_ca)}
        assert harness.request_urls == ["https://provisioner.example.com/health"]
        assert len(harness.constructed_clients) == 1
        assert harness.constructed_clients[0].is_closed


async def test_orphaned_inflight_trust_load_failure_is_retrieved_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unawaited failing trust load must retrieve its exception in the done callback and let later probes recover."""
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))

    try:
        async with _BlockingTlsHarness(monkeypatch, fail_first=OSError("simulated CA read error")) as harness:
            monkeypatch.setattr(health_module, "_PROBE_TIMEOUT_SECONDS", 10.0)
            cancelled_probe = await harness.start_probe_until_gated("http://provisioner:8002")
            await asyncio.wait_for(harness.first_started.wait(), timeout=10.0)
            cancelled_probe.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(cancelled_probe, timeout=10.0)

            # Release while nobody is awaiting the in-flight task so the done callback must retrieve its exception.
            harness.release.set()
            assert await asyncio.to_thread(harness.all_idle.wait, 10.0)
            await asyncio.sleep(0)
            gc.collect()
            assert loop_errors == []
            assert health_module._INFLIGHT_PROVISIONER_TLS.get(loop) is None

            assert await asyncio.wait_for(_probe_provisioner("http://provisioner:8002"), timeout=10.0) == PROBE_OK
            assert harness.worker_starts == 2
            assert harness.request_urls == ["http://provisioner:8002/health"]
            assert len(harness.constructed_clients) == 1
            assert harness.constructed_clients[0].is_closed
    finally:
        loop.set_exception_handler(previous_handler)
