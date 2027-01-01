"""Socket guard for regressions that must not reach a model provider.

Windows has no native ``socketpair()``: the standard library emulates it by
binding a loopback listener and connecting to it, and asyncio creates that
pair for its self-pipe when an event loop starts. A guard that fails every
``connect`` therefore fires on the loop's own setup whenever the test's event
loop is created after the guard, and every test in the module errors before
it runs.
"""

from __future__ import annotations

import socket

import pytest


def deny_connect(monkeypatch: pytest.MonkeyPatch, message: str) -> None:
    """Fail every outbound ``connect`` except asyncio's loopback pair on Windows.

    ``message`` names the guarded regression. Only ``connect`` is replaced;
    a module that also wants ``connect_ex`` closed patches it itself.
    """
    connect = socket.socket.connect

    def deny(sock: object, address: object) -> None:
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return connect(sock, address)
        raise AssertionError(message)

    monkeypatch.setattr(socket.socket, "connect", deny)
