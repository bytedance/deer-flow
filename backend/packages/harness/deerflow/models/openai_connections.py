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


def _has_failed(build: asyncio.Future[Any]) -> bool:
    return build.done() and (build.cancelled() or build.exception() is not None)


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
        self._pools: dict[asyncio.AbstractEventLoop, asyncio.Future[Any]] = {}
        self._pools_lock = Lock()

    async def _running_pool(self) -> Any:
        """Return the running loop's pool. Calls that arrive while it is being built wait for that one build."""
        loop = asyncio.get_running_loop()
        while True:
            with self._pools_lock:
                build = self._pools.get(loop)
                if build is None or _has_failed(build):
                    for closed in [known for known in self._pools if known.is_closed()]:
                        del self._pools[closed]
                    # Building a client reads the TLS trust store from disk.
                    build = self._pools[loop] = loop.run_in_executor(None, self._build_pool)
                    build.add_done_callback(self._forget_failed_build)
            # A call that is cancelled must not take the build away from the others.
            pool = await asyncio.shield(build)
            # ``aclose`` can run after the build and before this call.
            if self._pools.get(loop) is build:
                return pool

    def _forget_failed_build(self, build: asyncio.Future[Any]) -> None:
        """Keep no error, and nothing it refers to, after the waiting calls got it."""
        loop = build.get_loop()
        with self._pools_lock:
            if _has_failed(build) and self._pools.get(loop) is build:
                del self._pools[loop]

    async def send(self, request: Any, **kwargs: Any) -> Any:
        pool = await self._running_pool()
        # One cookie jar for all loops. The pool reads and fills it at every step of a redirect.
        pool.cookies = self.cookies.jar
        return await pool.send(request, **kwargs)

    async def aclose(self) -> None:
        """Close the running loop's connections. Other loops and later requests are not affected."""
        loop = asyncio.get_running_loop()
        with self._pools_lock:
            build = self._pools.get(loop)
            if build is None or not build.done() or _has_failed(build):
                return  # A pool has no connections before its build is complete.
            del self._pools[loop]
        await build.result().aclose()


def _build_client(base_url: Any, timeout: Any, socket_options: tuple[Any, ...]) -> PerLoopAsyncClient:
    settings = {"base_url": base_url, "timeout": timeout}

    def build_pool() -> Any:
        if not socket_options:
            return openai.DefaultAsyncHttpxClient(**settings)
        transport = _httpx.AsyncHTTPTransport(socket_options=list(socket_options), limits=_langchain_clients._DEFAULT_CONNECTION_LIMITS)
        return openai.DefaultAsyncHttpxClient(transport=transport, **settings)

    return PerLoopAsyncClient(build_pool, **settings)


def _account(model: BaseChatOpenAI) -> tuple[Any, ...]:
    """Return all that a model signs in with."""
    sdk = model.root_async_client  # It has also read the environment.
    extra = model.model_kwargs

    def as_sent(query: Any) -> tuple[Any, ...]:
        # 1 and True are equal but are sent differently, and a list or a URL is no usable key.
        return tuple((name, sdk.qs.stringify({name: value})) for name, value in (query or {}).items())

    headers = [tuple((values or {}).items()) for values in (sdk._custom_headers, extra.get("extra_headers"))]
    return sdk.api_key, sdk.organization, sdk.project, *headers, as_sent(sdk._custom_query), as_sent(extra.get("extra_query"))


@lru_cache
def _shared_client(_account: tuple[Any, ...], *settings: Any) -> PerLoopAsyncClient:
    """Share a client, and with it the cookies, only between models of one account."""
    return _build_client(*settings)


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
    settings = (str(model.root_async_client.base_url), model.request_timeout, socket_options)
    if callable(model.openai_api_key):  # It can return the key of another account for the next model.
        return _build_client(*settings)
    try:
        return _shared_client(_account(model), *settings)
    except TypeError:  # An ``httpx.Timeout`` is not hashable; LangChain does not share a client then either.
        return _build_client(*settings)
