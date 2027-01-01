"""Pin the shared socket guard's contracts (TDD for test infra)."""

from __future__ import annotations

import socket

import pytest
from support.no_network import deny_connect

MESSAGE = "guarded regression must not use the network"


def test_loopback_connect_reaches_the_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[object, object]] = []

    def connect(sock: object, address: object) -> None:
        seen.append((sock, address))

    # The guard forwards to the connect that was in place when it was installed.
    monkeypatch.setattr(socket.socket, "connect", connect)
    deny_connect(monkeypatch, MESSAGE)
    sock = object()

    socket.socket.connect(sock, ("127.0.0.1", 63100))
    socket.socket.connect(sock, ("::1", 63100, 0, 0))

    assert seen == [(sock, ("127.0.0.1", 63100)), (sock, ("::1", 63100, 0, 0))]


def test_every_other_connect_fails_with_the_message(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_connect(monkeypatch, MESSAGE)

    with pytest.raises(AssertionError, match=MESSAGE):
        socket.socket.connect(object(), ("192.0.2.1", 443))


def test_socketpair_can_be_created_under_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    # asyncio builds its self-pipe from socketpair(); on Windows that is a loopback connect.
    deny_connect(monkeypatch, MESSAGE)

    client, server = socket.socketpair()

    try:
        client.sendall(b"ping")
        assert server.recv(4) == b"ping"
    finally:
        client.close()
        server.close()
