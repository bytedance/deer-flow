"""Async connections of the OpenAI-compatible models, kept apart per event loop."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import lru_cache
from threading import Lock
from typing import Any

import openai
from langchain_openai.chat_models import _client_utils as _langchain_clients
from langchain_openai.chat_models.base import BaseChatOpenAI

# The HTTP library that the installed langchain-openai and openai releases use.
_httpx = _langchain_clients.httpx


class PerLoopAsyncClient(openai.DefaultAsyncHttpxClient):
    """Sends each request over connections that belong to the running event loop.

    The lead agent and its subagents call models on different event loops, and an
    open connection works only on the loop that opened it. langchain-openai 1.2.1
    shares one client, so one pool of connections, between all models with equal
    settings, and newer releases share it between copies of a model. A call that
    picks up a connection from the other loop fails with "Connection error." or hangs.

    A pool lives as long as its loop. It is never closed by the garbage collector:
    that can run on another loop, and closing a connection from there can cut off a
    live request.
    """

    def __init__(self, build_pool: Callable[[], Any], **settings: Any) -> None:
        # ``send`` never uses this client's own transport.
        super().__init__(transport=_httpx.AsyncBaseTransport(), **settings)
        self._build_pool = build_pool
        self._pools: dict[asyncio.AbstractEventLoop, Any] = {}
        self._pools_lock = Lock()

    async def send(self, request: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        pool = self._pools.get(loop)
        if pool is None:
            # Building a client reads the TLS trust store from disk.
            pool = await asyncio.to_thread(self._build_pool)
            with self._pools_lock:
                for closed in [known for known in self._pools if known.is_closed()]:
                    del self._pools[closed]
                pool = self._pools.setdefault(loop, pool)
        response = await pool.send(request, **kwargs)
        # The next request is built from this client's cookies, not from the pool's.
        self.cookies.extract_cookies(response)
        return response

    async def aclose(self) -> None:
        """Close the running loop's connections. Other loops and later requests are not affected."""
        with self._pools_lock:
            pool = self._pools.pop(asyncio.get_running_loop(), None)
        if pool is not None:
            await pool.aclose()


def _build_client(base_url: Any, timeout: Any, socket_options: tuple[Any, ...]) -> PerLoopAsyncClient:
    settings = {"base_url": base_url, "timeout": timeout}

    def build_pool() -> Any:
        if not socket_options:
            return openai.DefaultAsyncHttpxClient(**settings)
        transport = _httpx.AsyncHTTPTransport(socket_options=list(socket_options), limits=_langchain_clients._DEFAULT_CONNECTION_LIMITS)
        return openai.DefaultAsyncHttpxClient(transport=transport, **settings)

    return PerLoopAsyncClient(build_pool, **settings)


_shared_client = lru_cache(_build_client)


def per_loop_client_for(model: BaseChatOpenAI) -> PerLoopAsyncClient | None:
    """Return the client that replaces LangChain's default one, or None if the caller chose a client or a proxy."""
    default = getattr(model.root_async_client, "_client", None)
    if model.http_async_client is not None or type(default) is not _langchain_clients._AsyncHttpxClientWrapper:
        return None

    # The same choice LangChain made for its default client.
    bypass = _langchain_clients._should_bypass_socket_options_for_proxy_env(
        http_socket_options=model.http_socket_options,
        http_client=model.http_client,
        http_async_client=None,
        openai_proxy=model.openai_proxy,
    )
    socket_options = () if bypass else _langchain_clients._resolve_socket_options(model.http_socket_options)
    try:
        return _shared_client(str(default.base_url), model.request_timeout, socket_options)
    except TypeError:  # An ``httpx.Timeout`` is not hashable; LangChain does not share a client then either.
        return _build_client(default.base_url, model.request_timeout, socket_options)
