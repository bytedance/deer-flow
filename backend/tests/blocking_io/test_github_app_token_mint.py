"""Regression anchors: minting a GitHub App installation token must not read the key on the loop.

``mint_installation_token`` runs on the channel manager's event loop for every
GitHub delivery whose cached token is missing or near expiry. Building the App
JWT reads ``GITHUB_APP_PRIVATE_KEY_PATH`` and signs with the key, so the async
mint does that in a worker thread.

The key lives in a real file and the anchors verify the JWT GitHub receives
against it, so an anchor cannot pass because the key was never read.
"""

from __future__ import annotations

import asyncio
import ssl
import threading
from collections.abc import Iterator
from pathlib import Path

import httpx
import jwt
import pytest
from blockbuster import BlockingError
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.gateway.github import app_auth

pytestmark = pytest.mark.asyncio

_APP_ID = "123456"


def _write_key(path: Path) -> rsa.RSAPublicKey:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return key.public_key()


@pytest.fixture
def key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, rsa.RSAPublicKey]]:
    path = tmp_path / "github-app.pem"
    # Runs before the async test body, still outside any event loop.
    public_key = _write_key(path)
    monkeypatch.setenv("GITHUB_APP_ID", _APP_ID)
    monkeypatch.delenv("GITHUB_APP_PRIVATE_KEY", raising=False)
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_PATH", str(path))
    app_auth._clear_token_cache_for_tests()
    yield path, public_key
    app_auth._clear_token_cache_for_tests()


def _github(seen_jwts: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen_jwts.append(request.headers["Authorization"].removeprefix("Bearer "))
        return httpx.Response(201, json={"token": f"ghs_{len(seen_jwts)}", "expires_at": "2099-01-01T00:00:00Z"})

    return httpx.MockTransport(handler)


async def test_cold_mint_reads_the_private_key_off_the_loop(key_file) -> None:
    _, public_key = key_file
    seen_jwts: list[str] = []
    async with httpx.AsyncClient(transport=_github(seen_jwts)) as client:
        token = await app_auth.mint_installation_token(42, client=client)

    assert token == "ghs_1"
    [app_jwt] = seen_jwts
    assert jwt.decode(app_jwt, public_key, algorithms=["RS256"])["iss"] == _APP_ID


async def test_refresh_reads_a_rotated_key_off_the_loop(key_file) -> None:
    path, first_public_key = key_file
    seen_jwts: list[str] = []
    async with httpx.AsyncClient(transport=_github(seen_jwts)) as client:
        await app_auth.mint_installation_token(42, client=client)
        rotated_public_key = await asyncio.to_thread(_write_key, path)
        token = await app_auth.mint_installation_token(42, client=client, force_refresh=True)

    assert token == "ghs_2"
    jwt.decode(seen_jwts[0], first_public_key, algorithms=["RS256"])
    # The refresh signs with the key now on disk, not the one parsed first.
    jwt.decode(seen_jwts[1], rotated_public_key, algorithms=["RS256"])
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(seen_jwts[1], first_public_key, algorithms=["RS256"])


async def test_default_client_loads_tls_off_loop_and_caches_token(key_file, monkeypatch) -> None:
    _, public_key = key_file
    loop_thread = threading.get_ident()
    tls_threads: list[int] = []
    requests: list[tuple[int, httpx.Request]] = []
    original_load = ssl.SSLContext.load_verify_locations

    def load_verify_locations(self, *args, **kwargs):
        tls_threads.append(threading.get_ident())
        return original_load(self, *args, **kwargs)

    async def handle_async_request(self, request):
        requests.append((threading.get_ident(), request))
        return httpx.Response(201, json={"token": "ghs_default"}, request=request)

    monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", load_verify_locations)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async_request)

    first = await app_auth.mint_installation_token(42)
    second = await app_auth.mint_installation_token(42)

    assert first == second == "ghs_default"
    assert len(requests) == 1
    request_thread, request = requests[0]
    assert request_thread == loop_thread
    assert request.url == httpx.URL("https://api.github.com/app/installations/42/access_tokens")
    authorization = request.headers["Authorization"]
    assert authorization.startswith("Bearer ")
    jwt.decode(authorization.removeprefix("Bearer "), public_key, algorithms=["RS256"])
    assert tls_threads
    assert loop_thread not in tls_threads


@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_cancelled_default_client_drains_construction_and_close(key_file, monkeypatch, cancel_count) -> None:
    real_client = httpx.AsyncClient
    real_close = httpx.AsyncClient.aclose
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    built: list[httpx.AsyncClient] = []
    sent: list[httpx.URL] = []

    def gated_client(*args, **kwargs):
        started.set()
        try:
            assert release.wait(10), "the constructor was never released"
            client = real_client(*args, **kwargs)
            built.append(client)
            return client
        finally:
            finished.set()

    async def gated_close(self):
        close_started.set()
        await release_close.wait()
        await real_close(self)

    async def handle_async_request(self, request):
        sent.append(request.url)
        return httpx.Response(201, request=request, json={"token": "ghs_unreachable"})

    monkeypatch.setattr(httpx, "AsyncClient", gated_client)
    monkeypatch.setattr(real_client, "aclose", gated_close)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async_request)

    pending = asyncio.create_task(app_auth.mint_installation_token(42))
    try:
        assert await asyncio.to_thread(started.wait, 10), "the constructor never started"
        pending.cancel("caller")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not pending.done(), "cancellation escaped before construction finished"
        release.set()

        await asyncio.wait_for(close_started.wait(), timeout=10)
        assert not pending.done(), "cancellation escaped before cleanup finished"
        assert sent == []
        if cancel_count == 2:
            pending.cancel("repeated")
            await asyncio.sleep(0)
            assert not pending.done(), "repeated cancellation interrupted cleanup"

        release_close.set()
        with pytest.raises(asyncio.CancelledError, match="caller"):
            await asyncio.wait_for(pending, timeout=10)

        assert sent == []
        assert len(built) == 1
        assert built[0].is_closed
    finally:
        release.set()
        release_close.set()
        pending.cancel("cleanup")
        await asyncio.gather(pending, return_exceptions=True)
        if started.is_set():
            assert await asyncio.to_thread(finished.wait, 10), "the constructor never finished"
        for client in built:
            if not client.is_closed:
                await real_close(client)


async def test_cancelled_default_client_preserves_cancellation_when_construction_fails(key_file, monkeypatch) -> None:
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def failing_client(*args, **kwargs):
        started.set()
        try:
            assert release.wait(10), "the constructor was never released"
            raise RuntimeError("synthetic construction failure")
        finally:
            finished.set()

    monkeypatch.setattr(httpx, "AsyncClient", failing_client)
    pending = asyncio.create_task(app_auth.mint_installation_token(42))
    try:
        assert await asyncio.to_thread(started.wait, 10), "the constructor never started"
        pending.cancel("caller")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not pending.done(), "cancellation escaped before failed construction finished"
        release.set()

        with pytest.raises(asyncio.CancelledError, match="caller"):
            await asyncio.wait_for(pending, timeout=10)
        assert finished.is_set()
    finally:
        release.set()
        pending.cancel("cleanup")
        await asyncio.gather(pending, return_exceptions=True)
        if started.is_set():
            assert await asyncio.to_thread(finished.wait, 10), "the constructor never finished"


async def test_cancelled_default_client_drains_close_failure(key_file, monkeypatch) -> None:
    real_client = httpx.AsyncClient
    real_close = httpx.AsyncClient.aclose
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    close_finished = asyncio.Event()
    built: list[httpx.AsyncClient] = []

    def gated_client(*args, **kwargs):
        started.set()
        try:
            assert release.wait(10), "the constructor was never released"
            client = real_client(*args, **kwargs)
            built.append(client)
            return client
        finally:
            finished.set()

    async def failing_close(self):
        close_started.set()
        await release_close.wait()
        await real_close(self)
        close_finished.set()
        raise OSError("synthetic close failure")

    monkeypatch.setattr(httpx, "AsyncClient", gated_client)
    monkeypatch.setattr(real_client, "aclose", failing_close)

    pending = asyncio.create_task(app_auth.mint_installation_token(42))
    try:
        assert await asyncio.to_thread(started.wait, 10), "the constructor never started"
        pending.cancel("caller")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not pending.done(), "cancellation escaped before construction finished"
        release.set()

        await asyncio.wait_for(close_started.wait(), timeout=10)
        assert not pending.done(), "cancellation escaped before failed cleanup finished"
        release_close.set()

        with pytest.raises(asyncio.CancelledError, match="caller"):
            await asyncio.wait_for(pending, timeout=10)
        assert close_finished.is_set()
        assert len(built) == 1
        assert built[0].is_closed
    finally:
        release.set()
        release_close.set()
        pending.cancel("cleanup")
        await asyncio.gather(pending, return_exceptions=True)
        if started.is_set():
            assert await asyncio.to_thread(finished.wait, 10), "the constructor never finished"
        for client in built:
            if not client.is_closed:
                await real_close(client)


async def test_blocking_probe_inline_app_jwt_actually_trips_the_gate(key_file) -> None:
    """Meta-check: building the App JWT inline on the loop is caught by the gate."""
    with pytest.raises(BlockingError):
        app_auth.mint_app_jwt()
