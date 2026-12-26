"""OpenAI-compatible models keep their async connections apart per event loop."""

from __future__ import annotations

import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread, get_ident

import httpx
import pytest

from deerflow.models.openai_connections import PerLoopAsyncClient
from deerflow.models.openai_response import GuardedChatOpenAI


@pytest.fixture
def provider(monkeypatch):
    """A local provider that leaves connections open, as real ones do. Yields the model factory and the connections it saw."""
    connections = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            connections.append(self.client_address)
            self.rfile.read(int(self.headers["content-length"]))
            choice = {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}
            body = json.dumps({"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "test-model", "choices": [choice]}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()

    def build(**settings) -> GuardedChatOpenAI:
        return GuardedChatOpenAI(**{"model": "test-model", "api_key": "sk-test", "base_url": f"http://127.0.0.1:{server.server_port}/v1", "max_retries": 0, "timeout": 30.0, **settings})

    try:
        yield build, connections
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def _ask(model: GuardedChatOpenAI) -> str:
    return (await model.ainvoke("hello")).content


@pytest.mark.parametrize("subagent_model", ["equal settings", "copy", "no timeout", "httpx timeout"])
def test_models_work_on_two_event_loops_and_reuse_connections(provider, subagent_model):
    build, connections = provider
    settings = {"no timeout": {"timeout": None}, "httpx timeout": {"timeout": httpx.Timeout(30.0)}}.get(subagent_model, {})
    lead_model = build(**settings)
    subagent_model = lead_model if subagent_model == "httpx timeout" else lead_model.model_copy() if subagent_model == "copy" else build(**settings)

    with asyncio.Runner() as lead, asyncio.Runner() as subagent:
        try:
            for _ in range(3):
                assert lead.run(_ask(lead_model)) == "ok"
                assert subagent.run(_ask(subagent_model)) == "ok"
        finally:
            lead.run(lead_model.root_async_client.close())
            subagent.run(subagent_model.root_async_client.close())

    assert len(connections) == 6
    assert len(set(connections)) == 2, "each loop opens one connection and uses it again"


def test_models_with_equal_settings_share_connections_on_one_loop(provider):
    build, connections = provider

    async def two_runs():
        for _ in range(2):
            assert await _ask(build()) == "ok"
        await build().root_async_client.close()
        assert await _ask(build()) == "ok", "closing gives up the connections, not the client"
        await build().root_async_client.close()

    asyncio.run(two_runs())
    assert len(set(connections)) == 2


def test_connections_of_a_closed_loop_are_dropped_without_closing_them_elsewhere(provider, monkeypatch):
    """A connection that another loop closes can take a live request there with it."""
    build, _ = provider
    closed = []
    close = httpx.AsyncClient.aclose

    async def record(client):
        closed.append(type(client))
        await close(client)

    model = build()
    asyncio.run(_ask(model))
    [abandoned] = model.root_async_client._client._pools
    monkeypatch.setattr(httpx.AsyncClient, "aclose", record)

    async def next_loop():
        assert await _ask(model) == "ok"
        assert abandoned not in model.root_async_client._client._pools
        assert closed == []
        await model.root_async_client.close()

    asyncio.run(next_loop())


def test_cookies_of_a_provider_are_sent_back_from_every_loop():
    """A gateway can use a cookie to keep a client on one server."""
    received = []

    def answer(request: httpx.Request) -> httpx.Response:
        received.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "server=a7"})

    client = PerLoopAsyncClient(lambda: httpx.AsyncClient(transport=httpx.MockTransport(answer)))

    async def request():
        await client.send(client.build_request("GET", "https://provider.invalid"))
        await client.aclose()

    asyncio.run(request())
    asyncio.run(request())
    assert received == [None, "server=a7"]


def test_pool_is_built_once_per_loop_and_off_the_loop():
    """Building a client reads the TLS trust store, which would hold up every other task on the loop."""
    built_on = []

    def build_pool():
        built_on.append(get_ident())
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200)))

    client = PerLoopAsyncClient(build_pool)

    async def two_requests():
        for _ in range(2):
            assert (await client.send(client.build_request("GET", "https://provider.invalid"))).status_code == 200
        await client.aclose()
        return get_ident()

    loop_thread = asyncio.run(two_requests())
    assert len(built_on) == 1 and built_on != [loop_thread]


@pytest.mark.parametrize("choice", ["client", "client of another model", "proxy"])
def test_client_or_proxy_of_the_caller_is_kept(choice):
    from langchain_openai import ChatOpenAI

    given = {
        "client": lambda: {"http_async_client": httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(500)))},
        "client of another model": lambda: {"http_async_client": ChatOpenAI(model="test-model", api_key="sk-test", timeout=httpx.Timeout(1.0)).root_async_client._client},
        "proxy": lambda: {"openai_proxy": "http://proxy.invalid:3128"},
    }[choice]()
    model = GuardedChatOpenAI(model="test-model", api_key="sk-test", **given)

    assert not isinstance(model.root_async_client._client, PerLoopAsyncClient)
    assert model.root_async_client._client is model.http_async_client
    asyncio.run(model.root_async_client.close())


@pytest.mark.parametrize("environment", [{}, {"HTTPS_PROXY": "http://proxy.invalid:3128"}], ids=["direct", "proxy"])
@pytest.mark.parametrize("settings", [{}, {"http_socket_options": ()}, {"timeout": (5.0, 60.0)}], ids=["default", "no-socket-options", "timeouts"])
def test_pool_keeps_the_choices_of_langchain(monkeypatch, environment, settings):
    from langchain_openai import ChatOpenAI

    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    # LangChain and DeerFlow cache clients by address, so each case needs its own.
    settings = {"model": "test-model", "api_key": "sk-test", "base_url": f"https://{len(environment)}-{len(str(settings))}.invalid/v1", **settings}

    def choices(client):
        proxies = {pattern.pattern: transport is not None for pattern, transport in client._mounts.items()}
        return client.timeout, client.base_url, client.follow_redirects, proxies, client._transport._pool._socket_options, client._transport._pool._max_connections

    ours = GuardedChatOpenAI(**settings).root_async_client._client
    assert choices(ours._build_pool()) == choices(ChatOpenAI(**settings).root_async_client._client)
