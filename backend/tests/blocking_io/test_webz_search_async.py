"""Webz configuration and domain matching must not run on the agent event loop."""

import json
import threading
from types import SimpleNamespace

import httpx
import pytest


@pytest.mark.asyncio
async def test_webz_configuration_runs_off_event_loop(monkeypatch):
    import deerflow.community.webz.tools as module

    loop_thread = threading.get_ident()
    config_threads = []
    parse_threads = []
    parse = module.domain_list
    match_threads = []
    match = module.matches_domain_scope

    def track_parse(*args):
        parse_threads.append(threading.get_ident())
        return parse(*args)

    def track_match(*args):
        match_threads.append(threading.get_ident())
        return match(*args)

    def config():
        config_threads.append(threading.get_ident())
        return SimpleNamespace(get_tool_config=lambda _: SimpleNamespace(model_extra={"api_key": "synthetic-key", "include_domains": ["bücher.example"]}))

    monkeypatch.setattr(module, "get_app_config", config)
    monkeypatch.setattr(module, "domain_list", track_parse)
    monkeypatch.setattr(module, "matches_domain_scope", track_match)
    url = "https://xn--bcher-kva.example/news"
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"results": [{"article": {"url": url}}]}))
    monkeypatch.setattr(module, "httpx", SimpleNamespace(AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs)))
    result = json.loads(await module.web_search_tool.ainvoke({"query": "news"}))
    assert result["results"][0]["url"] == url
    assert parse_threads and loop_thread not in parse_threads
    assert match_threads and loop_thread not in match_threads
    assert config_threads and all(thread != loop_thread for thread in config_threads)
