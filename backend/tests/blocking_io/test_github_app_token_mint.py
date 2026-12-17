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
    requests: list[httpx.Request] = []
    original_load = ssl.SSLContext.load_verify_locations

    def load_verify_locations(self, *args, **kwargs):
        tls_threads.append(threading.get_ident())
        return original_load(self, *args, **kwargs)

    async def send(self, request, **kwargs):
        requests.append(request)
        return httpx.Response(201, json={"token": "ghs_default"}, request=request)

    monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", load_verify_locations)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)

    first = await app_auth.mint_installation_token(42)
    second = await app_auth.mint_installation_token(42)

    assert first == second == "ghs_default"
    assert len(requests) == 1
    assert requests[0].url == httpx.URL("https://api.github.com/app/installations/42/access_tokens")
    authorization = requests[0].headers["Authorization"]
    assert authorization.startswith("Bearer ")
    jwt.decode(authorization.removeprefix("Bearer "), public_key, algorithms=["RS256"])
    assert tls_threads
    assert loop_thread not in tls_threads


async def test_cancelled_default_client_closes_late_client(key_file, monkeypatch) -> None:
    real_client = httpx.AsyncClient
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    built: list[httpx.AsyncClient] = []
    sent: list[httpx.URL] = []

    def gated_client(*args, **kwargs):
        started.set()
        assert release.wait(10), "the constructor was never released"
        client = real_client(*args, **kwargs)
        built.append(client)
        finished.set()
        return client

    async def send(self, request, **kwargs):
        sent.append(request.url)
        return httpx.Response(201, request=request, json={"token": "ghs_unreachable"})

    monkeypatch.setattr(httpx, "AsyncClient", gated_client)
    monkeypatch.setattr(real_client, "send", send)

    pending = asyncio.ensure_future(app_auth.mint_installation_token(42))
    assert await asyncio.to_thread(started.wait, 10), "the constructor never started"
    pending.cancel()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await pending

    assert await asyncio.to_thread(finished.wait, 10), "the constructor never finished"
    assert sent == []
    assert len(built) == 1
    assert built[0].is_closed


async def test_blocking_probe_inline_app_jwt_actually_trips_the_gate(key_file) -> None:
    """Meta-check: building the App JWT inline on the loop is caught by the gate."""
    with pytest.raises(BlockingError):
        app_auth.mint_app_jwt()
