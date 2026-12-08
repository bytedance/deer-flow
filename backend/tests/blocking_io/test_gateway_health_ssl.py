"""Regression anchors: Gateway readiness provisioner probes must load TLS trust off the event loop.

Constructing ``httpx.AsyncClient`` synchronously loads the system/certifi CA
bundle via ``ssl.create_default_context`` / ``SSLContext.load_verify_locations``
even for plain ``http://`` URLs, and repeats the load for proxy transports when
``trust_env=True``. Because ``/health/ready`` runs on the shared Gateway event
loop, inline client construction stalls every other coroutine and probe on that
loop.

Each case drives the real production entry points (``_probe_provisioner`` and
``readiness_payload``) with only the outermost HTTP send boundary replaced,
explicitly recording the calling thread and kwargs of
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
        for client in constructed_clients:
            if not client.is_closed:
                await client.aclose()
