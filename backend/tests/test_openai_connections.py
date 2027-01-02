"""OpenAI-compatible models keep their async connections apart per event loop."""

from __future__ import annotations

import asyncio
import gc
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Barrier, Event, Thread, get_ident

import httpx
import openai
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
    gc.collect()  # LangChain's own clients, unused here, close themselves when they are collected.
    monkeypatch.setattr(httpx.AsyncClient, "aclose", record)

    async def next_loop():
        assert await _ask(model) == "ok"
        assert abandoned not in model.root_async_client._client._pools
        gc.collect()
        await asyncio.sleep(0)
        assert closed == []
        await model.root_async_client.close()

    gc.disable()  # Only the collection above counts: one that runs in another thread closes nothing.
    try:
        asyncio.run(next_loop())
    finally:
        gc.enable()


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
def test_cookies_travel_as_with_one_httpx_client(stream):
    """A gateway can use a cookie to keep a client on one server, and can set it on a redirect."""
    steps = {
        "https://provider.invalid/v1": (307, "/second", ["server=a7; Path=/", "trial=1; Path=/"]),
        "https://provider.invalid/second": (308, "https://other.invalid/third", ["server=b2; Path=/", "trial=; Path=/; Max-Age=0"]),
        "https://other.invalid/third": (200, "", ["other=1; Path=/"]),
        "https://provider.invalid/cut": (307, "/down", ["last=c3; Path=/"]),
    }

    def cookies_received(client_type) -> list[tuple[str, str | None]]:
        received = []

        async def body():
            yield b"ok"

        def answer(request: httpx.Request) -> httpx.Response:
            received.append((str(request.url), request.headers.get("cookie")))
            if request.url.path == "/down":
                raise httpx.ConnectError("down", request=request)
            status, location, cookies = steps[str(request.url)]
            return httpx.Response(status, headers=[("location", location), *(("set-cookie", cookie) for cookie in cookies)], content=body())

        def build_pool() -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=httpx.MockTransport(answer), follow_redirects=True)

        client = build_pool() if client_type is httpx.AsyncClient else client_type(build_pool)

        async def requests():
            response = await client.send(client.build_request("POST", "https://provider.invalid/v1"), stream=stream)
            assert response.is_closed is not stream
            with pytest.raises(httpx.ConnectError):
                await client.send(client.build_request("POST", "https://provider.invalid/cut"), stream=stream)
            await response.aclose()

        for _ in range(2):
            asyncio.run(requests())
        return received

    received = cookies_received(PerLoopAsyncClient)
    assert received == cookies_received(httpx.AsyncClient)
    assert received[:5] == [
        ("https://provider.invalid/v1", None),
        ("https://provider.invalid/second", "server=a7; trial=1"),
        ("https://other.invalid/third", None),
        ("https://provider.invalid/cut", "server=b2"),
        ("https://provider.invalid/down", "server=b2; last=c3"),
    ]
    assert received[5] == ("https://provider.invalid/v1", "server=b2; last=c3"), "another loop sends them too"


_ACCOUNT = {
    "api_key": "sk-test",
    "default_headers": {"x-tenant": "test", "X-Tenant": "other"},
    "default_query": {"region": ["east", "west"], "tenant": 1, "upstream": httpx.URL("https://user:test@upstream.invalid")},
    "model_kwargs": {"extra_headers": httpx.Headers({"authorization": "Bearer test"})},
}
_OTHER_ACCOUNTS = {
    "key": {"api_key": "sk-other"},
    "organization": {"organization": "other"},
    "headers": {"default_headers": {"X-Tenant": "other", "x-tenant": "test"}},
    "query": {"default_query": {**_ACCOUNT["default_query"], "tenant": True}},
    "password in the query": {"default_query": {**_ACCOUNT["default_query"], "upstream": httpx.URL("https://user:other@upstream.invalid")}},
    "headers per request": {"model_kwargs": {"extra_headers": httpx.Headers({"authorization": "Bearer other"})}},
    "query per request": {"model_kwargs": {**_ACCOUNT["model_kwargs"], "extra_query": {"tenant": "other"}}},
    "OPENAI_API_KEY": {"api_key": None},
    "OPENAI_PROJECT_ID": {},
    "OPENAI_BASE_URL": {"base_url": None},
}


@pytest.mark.parametrize("other", _OTHER_ACCOUNTS)
def test_models_share_cookies_only_within_one_account(monkeypatch, other):
    def cookies(**settings):
        return GuardedChatOpenAI(**{"model": "test-model", "base_url": "https://accounts.invalid/v1", **_ACCOUNT, **settings}).root_async_client._client.cookies

    from_environment = _OTHER_ACCOUNTS[other] if other.isupper() else {}
    value = "https://user:{}@accounts.invalid/v1" if other == "OPENAI_BASE_URL" else "{}"
    if other.isupper():
        monkeypatch.setenv(other, value.format("test"))
    cookies(**from_environment).set("session", "of-this-account")
    assert dict(cookies(**from_environment, model_kwargs={**_ACCOUNT["model_kwargs"], "extra_query": {}})) == {"session": "of-this-account"}
    if other.isupper():
        monkeypatch.setenv(other, value.format("other"))
    assert dict(cookies(**_OTHER_ACCOUNTS[other])) == {}


def test_models_whose_key_comes_from_a_function_share_no_cookies():
    """The function can return the key of another account for each of them."""

    async def key_of_the_current_account() -> str:
        return "sk-test"

    models = [GuardedChatOpenAI(model="test-model", base_url="https://accounts.invalid/v1", api_key=key_of_the_current_account) for _ in range(2)]
    models[0].root_async_client._client.cookies.set("session", "of-the-first-account")
    assert dict(models[1].root_async_client._client.cookies) == {}


class _Builds:
    """Builds pools, each held up until ``release`` is set."""

    def __init__(self, *failures: Exception) -> None:
        self.failures = list(failures)
        self.threads = []
        self.pools = []
        self.started = Event()
        self.release = Event()

    def __call__(self) -> httpx.AsyncClient:
        self.threads.append(get_ident())
        self.started.set()
        assert self.release.wait(30)
        if self.failures:
            raise self.failures.pop()
        pool = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200)))
        self.pools.append(pool)
        return pool


async def _status(client: PerLoopAsyncClient) -> int:
    return (await client.send(client.build_request("GET", "https://provider.invalid"))).status_code


async def _waiting_calls(client: PerLoopAsyncClient, count: int) -> list[asyncio.Task]:
    """Start calls and return once each of them waits for a pool."""
    calls = [asyncio.create_task(_status(client)) for _ in range(count)]
    await asyncio.sleep(0)
    return calls


def test_pool_is_built_once_per_loop_and_off_the_loop():
    """Building a client reads the TLS trust store, which would hold up every other task on the loop."""
    builds = _Builds()
    client = PerLoopAsyncClient(builds)

    async def requests():
        first, *others = await _waiting_calls(client, 5)
        first.cancel()
        await asyncio.wait([first])
        others += await _waiting_calls(client, 1)
        builds.release.set()
        assert first.cancelled()
        assert await asyncio.gather(*others) == [200] * 5
        assert await _status(client) == 200
        await client.aclose()
        return get_ident()

    loop_thread = asyncio.run(requests())
    assert len(builds.threads) == 1 and builds.threads != [loop_thread]


@pytest.mark.parametrize("ending", [OSError, asyncio.CancelledError])
def test_failed_build_reaches_every_waiting_call_and_the_next_call_builds_again(ending):
    builds = _Builds(*[OSError("no trust store")] * (ending is OSError))
    client = PerLoopAsyncClient(builds)

    async def requests():
        calls = await _waiting_calls(client, 3)
        [build] = client._pools.values()
        assert builds.started.wait(30)
        if ending is asyncio.CancelledError:
            build.cancel()  # As an executor does that is shut down with work in its queue.
        builds.release.set()
        while not build.done():
            await asyncio.sleep(0)
        assert await _status(client) == 200, "the very next call, before asyncio has told anybody of the failure"
        assert [type(result) for result in await asyncio.gather(*calls, return_exceptions=True)] == [ending] * 3
        assert await _status(client) == 200
        await client.aclose()

    asyncio.run(requests())
    assert len(builds.threads) == 2


def test_failed_build_that_no_call_waits_for_is_forgotten():
    builds = _Builds(OSError("no trust store"))
    client = PerLoopAsyncClient(builds)
    logged = []

    async def cancelled_call():
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: logged.append(context))
        [call] = await _waiting_calls(client, 1)
        assert builds.started.wait(30)
        call.cancel()
        await asyncio.wait([call])
        builds.release.set()

    asyncio.run(cancelled_call())
    assert builds.failures == [], "the build has failed"
    assert client._pools == {}
    gc.collect()
    assert logged == []


def test_loops_that_start_together_build_their_own_pools():
    """Both find a closed loop to forget, and one of them must not see the other change the pools."""
    both_start, both_build = Barrier(2), Barrier(2)
    builds = _Builds()
    builds.release.set()
    client = PerLoopAsyncClient(builds)
    closed = asyncio.new_event_loop()
    closed.run_until_complete(_status(client))
    closed.close()
    looking = []
    both_look = Event()

    def is_closed():
        looking.append(get_ident())
        if len(looking) == 2:
            both_look.set()
        both_look.wait(0.5)  # Time for the other loop to get in, if nothing keeps it out.
        return True

    def build_pool():
        both_build.wait(30)
        return builds()

    async def requests():
        both_start.wait(30)
        assert await asyncio.gather(*(_status(client) for _ in range(3))) == [200] * 3
        await client.aclose()

    closed.is_closed = is_closed
    client._build_pool = build_pool
    results = []
    threads = [Thread(target=lambda: results.append(asyncio.run(requests())), daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    del closed.is_closed
    assert len(looking) == 1
    assert len(results) == 2
    assert [pool.is_closed for pool in builds.pools] == [False, True, True]


def test_closing_during_a_build_leaves_the_waiting_calls_alone():
    builds = _Builds()
    client = PerLoopAsyncClient(builds)

    async def close_after(call):
        await call
        await client.aclose()

    async def requests():
        calls = await _waiting_calls(client, 1)
        await client.aclose()
        # The first of these closes the finished pool while the second is on its way to it.
        calls += [asyncio.create_task(close_after(_status(client))), asyncio.create_task(_status(client))]
        await asyncio.sleep(0)
        builds.release.set()
        assert await asyncio.gather(*calls) == [200, None, 200]
        await client.aclose()

    asyncio.run(requests())
    assert all(pool.is_closed for pool in builds.pools)


def test_loop_that_closes_during_a_build_is_forgotten():
    builds = _Builds()
    client = PerLoopAsyncClient(builds)
    abandoned = asyncio.new_event_loop()
    try:
        [call] = abandoned.run_until_complete(_waiting_calls(client, 1))
        assert builds.started.wait(30)
        call.cancel()
        abandoned.run_until_complete(asyncio.wait([call]))
    finally:
        abandoned.close()
        builds.release.set()

    async def next_loop():
        assert await _status(client) == 200
        assert list(client._pools) == [asyncio.get_running_loop()]
        await client.aclose()

    asyncio.run(next_loop())
    assert len(builds.threads) == 2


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


@pytest.mark.filterwarnings("ignore:Parameters .* should be specified explicitly")
@pytest.mark.parametrize("passed", ["both", "completions", "in model_kwargs"])
def test_sdk_clients_of_the_caller_are_kept(provider, passed):
    """A caller can hook into the requests of the clients it passes and decorate them, also when LangChain built them."""
    from langchain_openai import ChatOpenAI

    build, connections = provider
    hooked = []

    async def hook(request: httpx.Request) -> None:
        hooked.append(request.url.path)

    class Decorated:
        def __init__(self, completions) -> None:
            self._completions = completions

        def __getattr__(self, name: str):
            return getattr(self._completions, name)

    configured = ChatOpenAI(model="test-model", api_key="sk-test", base_url=build().openai_api_base, timeout=httpx.Timeout(30.0))
    configured.root_async_client._client.event_hooks = {"request": [hook]}
    clients = {"root_async_client": configured.root_async_client, "async_client": Decorated(configured.async_client)}
    if passed == "completions":
        del clients["root_async_client"]
    model = build(model_kwargs=dict(clients)) if passed == "in model_kwargs" else build(**clients)

    async def one_call():
        assert await _ask(model) == "ok"
        await configured.root_async_client.close()

    asyncio.run(one_call())
    assert all(getattr(model, name) is client for name, client in clients.items())
    assert len(hooked) == len(connections) == 1
    assert GuardedChatOpenAI.model_validate(model).async_client is clients["async_client"]


def test_clients_that_langchain_builds_are_not_taken_for_a_choice(provider):
    build, _ = provider
    given = openai.AsyncOpenAI(api_key="sk-test")
    model = build(root_async_client=given)  # langchain-openai 1.2.1 replaces it, because no ``async_client`` came with it.
    assert model.root_async_client is given or isinstance(model.root_async_client._client, PerLoopAsyncClient)

    emptied = model.model_copy(update={"async_client": None, "root_async_client": None})
    refilled = GuardedChatOpenAI.model_validate(emptied)
    assert isinstance(refilled.root_async_client._client, PerLoopAsyncClient)
    assert refilled.async_client._client is refilled.root_async_client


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
