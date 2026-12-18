"""Exercise real search-tool TLS setup while replacing only network responses."""

import asyncio
import json
import ssl
import threading
from types import SimpleNamespace

import httpx
import pytest

from deerflow.community.anysearch import tools as anysearch
from deerflow.community.anysearch.advanced import anysearch_batch_search_tool, anysearch_capabilities_tool
from deerflow.community.groundroute import tools as groundroute
from deerflow.community.infoquest.infoquest_client import InfoQuestClient
from deerflow.community.webz import tools as webz
from deerflow.community.youcom import tools as youcom


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider",
    ["youcom-keyed", "youcom-keyless", "groundroute-search", "groundroute-fetch", "webz", "anysearch-search", "anysearch-fetch", "anysearch-capabilities", "anysearch-batch"],
)
async def test_search_tool_tls_setup_runs_off_loop(provider, monkeypatch):
    loop_thread = threading.get_ident()
    original_context = ssl.create_default_context
    contexts = []
    clients = []

    def create_context(*args, **kwargs):
        assert threading.get_ident() != loop_thread, "TLS trust loading blocks the event loop"
        context = original_context(*args, **kwargs)
        contexts.append(context)
        return context

    async def send(self, request, **kwargs):
        assert threading.get_ident() == loop_thread
        clients.append(self)
        if provider.startswith("youcom"):
            assert request.url.host == "api.you.com"
            assert request.url.params["count"] == "5"
            if provider == "youcom-keyed":
                assert request.headers["X-API-Key"] == "synthetic-key"
                assert request.url.path == "/v1/search"
            else:
                assert "X-API-Key" not in request.headers
                assert request.url.path == "/v1/agents/search"
            payload = {"results": {"web": [{"url": "https://example.com", "title": "Synthetic", "snippets": ["Synthetic text"]}]}}
        elif provider.startswith("groundroute"):
            assert request.url.host == "api.groundroute.ai"
            assert request.headers["Authorization"] == "Bearer synthetic-key"
            body = json.loads(request.content)
            assert body["max_results"] == (1 if provider.endswith("fetch") else 5)
            payload = {"results": [{"url": "https://example.com", "title": "Synthetic", "snippet": "Synthetic text", "content": "Synthetic text"}]}
        elif provider.startswith("anysearch"):
            assert request.url.host == "api.anysearch.com"
            assert "Authorization" not in request.headers
            if provider.endswith("fetch"):
                assert request.url.path == "/v1/extract"
                assert json.loads(request.content) == {"url": "https://example.com"}
                data = {"content": "Synthetic text"}
            elif provider.endswith("capabilities"):
                assert request.method == "GET"
                assert request.url.path == "/v1/domains"
                data = {"domains": [{"domain": "synthetic", "description": "Synthetic text", "sub_domain_count": 1}]}
            else:
                assert request.url.path == "/v1/search"
                assert json.loads(request.content) == {
                    "query": "synthetic query",
                    "max_results": 5,
                }
                data = {
                    "results": [
                        {
                            "url": "https://example.com",
                            "title": "Synthetic",
                            "snippet": "Synthetic text",
                        }
                    ]
                }
            payload = {"code": 0, "data": data}
        else:
            assert request.url.host == "api.webz.io"
            assert request.headers["Authorization"] == "Bearer synthetic-key"
            assert json.loads(request.content) == {"query": "synthetic query", "k": 5}
            payload = {"results": [{"article": {"url": "https://example.com", "title": "Synthetic", "summary": "Synthetic text"}}]}
        return httpx.Response(200, request=request, json=payload)

    def config():
        key = "" if provider == "youcom-keyless" or provider.startswith("anysearch") else "synthetic-key"
        return SimpleNamespace(get_tool_config=lambda _: SimpleNamespace(use="deerflow.community.anysearch.tools:web_search_tool", model_extra={"api_key": key, "max_results": 5}))

    for module in (youcom, groundroute, webz, anysearch):
        monkeypatch.setattr(module, "get_app_config", config)
    monkeypatch.delenv("YDC_API_KEY", raising=False)
    monkeypatch.delenv("ANYSEARCH_API_KEY", raising=False)
    monkeypatch.setattr(ssl, "create_default_context", create_context)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    module = {"youcom": youcom, "groundroute": groundroute, "webz": webz, "anysearch": anysearch}[provider.split("-", 1)[0]]
    tool = module.web_fetch_tool if provider.endswith("fetch") else module.web_search_tool
    args = {"url": "https://example.com"} if provider.endswith("fetch") else {"query": "synthetic query"}
    if provider == "anysearch-capabilities":
        tool, args = anysearch_capabilities_tool, {}
    elif provider == "anysearch-batch":
        tool, args = anysearch_batch_search_tool, {"queries": [{"query": "synthetic query"}]}
    result = await tool.ainvoke(args)
    assert "Synthetic text" in result
    assert contexts
    assert len(clients) == 1
    assert clients[0].is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args"),
    [(anysearch.web_search_tool, {"query": "synthetic query"}), (anysearch.web_fetch_tool, {"url": "https://example.com"})],
    ids=["search", "fetch"],
)
@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_anysearch_drains_cancelled_client_construction(tool, args, cancel_count, monkeypatch):
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    clients = []
    closed = []
    requests = []

    async def refuse(request):
        requests.append(request.url)
        raise AssertionError("cancelled construction must not send a request")

    class GatedClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            assert threading.get_ident() != loop_thread, "client construction must run off the event loop"
            loop.call_soon_threadsafe(started.set)
            try:
                assert release.wait(10), "the constructor was never released"
                super().__init__(transport=httpx.MockTransport(refuse), **kwargs)
                clients.append(self)
            finally:
                loop.call_soon_threadsafe(finished.set)

        async def aclose(self):
            assert threading.get_ident() == loop_thread, "client cleanup must stay on the event loop"
            await super().aclose()
            closed.append(self.is_closed)

    monkeypatch.setattr(anysearch, "httpx", SimpleNamespace(AsyncClient=GatedClient))
    monkeypatch.setattr(anysearch, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    monkeypatch.delenv("ANYSEARCH_API_KEY", raising=False)
    pending = asyncio.create_task(tool.ainvoke(args))
    start_waiter = asyncio.create_task(started.wait())
    try:
        done, _ = await asyncio.wait({pending, start_waiter}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if pending in done:
            await pending
        assert start_waiter in done, "the constructor never started"
        for _ in range(cancel_count):
            pending.cancel()
            await asyncio.sleep(0)  # Deliver cancellation while construction remains gated.
            assert not pending.done(), "cancellation escaped before the constructor finished"

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, timeout=10)

        assert requests == []
        assert len(clients) == 1
        assert closed == [True]
    finally:
        release.set()
        pending.cancel()
        start_waiter.cancel()
        await asyncio.gather(pending, start_waiter, return_exceptions=True)
        if started.is_set():
            await asyncio.wait_for(finished.wait(), timeout=10)
        for client in clients:
            if not client.is_closed:
                await httpx.AsyncClient.aclose(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["fetch", "web_search_raw_results", "image_search_raw_results"])
async def test_infoquest_client_tls_setup_runs_off_loop(operation, monkeypatch):
    loop_thread = threading.get_ident()
    original_context = ssl.create_default_context
    contexts = []
    clients = []

    def create_context(*args, **kwargs):
        assert threading.get_ident() != loop_thread, "TLS trust loading blocks the event loop"
        context = original_context(*args, **kwargs)
        contexts.append(context)
        return context

    async def send(self, request, **kwargs):
        assert threading.get_ident() == loop_thread
        clients.append(self)
        if operation == "fetch":
            assert request.url.host == "reader.infoquest.bytepluses.com"
            return httpx.Response(200, request=request, json={"reader_result": "<html>Synthetic</html>"})
        assert request.url.host == "search.infoquest.bytepluses.com"
        assert json.loads(request.content)["query"] == "synthetic query"
        return httpx.Response(200, request=request, json={"search_result": {"results": []}})

    monkeypatch.setattr(ssl, "create_default_context", create_context)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)

    client = InfoQuestClient()
    if operation == "fetch":
        result = await client.fetch("https://example.com")
        assert "Synthetic" in result
    else:
        result = await getattr(client, operation)("synthetic query", "")
        assert result == {"search_result": {"results": []}}

    assert contexts
    assert len(clients) == 1
    assert clients[0].is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["searxng", "jina"])
async def test_remaining_search_clients_build_tls_off_loop(provider, monkeypatch):
    loop_thread = threading.get_ident()
    original_context = ssl.create_default_context
    contexts = []
    clients = []

    def create_context(*args, **kwargs):
        assert threading.get_ident() != loop_thread, "TLS trust loading blocks the event loop"
        context = original_context(*args, **kwargs)
        contexts.append(context)
        return context

    async def send(self, request, **kwargs):
        assert threading.get_ident() == loop_thread
        clients.append(self)
        if provider == "searxng":
            assert request.url.host == "searx.example"
            payload = {"results": [{"url": "https://example.com", "title": "Synthetic", "content": "Synthetic text"}]}
            return httpx.Response(200, request=request, json=payload)
        assert request.url.host == "r.jina.ai"
        return httpx.Response(200, request=request, text="Synthetic text")

    monkeypatch.setattr(ssl, "create_default_context", create_context)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)

    if provider == "searxng":
        from deerflow.community.searxng.searxng_client import SearxngClient

        result = await SearxngClient("https://searx.example").search("synthetic query", max_results=1)
        assert result and result[0]["url"] == "https://example.com"
    else:
        from deerflow.community.jina_ai.jina_client import JinaClient

        result = await JinaClient().crawl("https://example.com", max_retries=0)
        assert result == "Synthetic text"

    assert contexts
    assert len(clients) == 1
    assert clients[0].is_closed
