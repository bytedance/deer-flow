import asyncio
from threading import get_ident
from types import SimpleNamespace

import httpx

from deerflow_extension_knowledge_suite.management.catalog import WeKnoraCatalog


def test_catalog_client_initialization_does_not_block_event_loop(monkeypatch):
    loop_thread = get_ident()
    async_client = httpx.AsyncClient

    def check_thread(**kwargs):
        assert get_ident() != loop_thread
        return async_client(**kwargs)

    monkeypatch.setenv("TEST_CATALOG_KEY", "catalog-only")
    monkeypatch.setattr(httpx, "AsyncClient", check_thread)
    connection = SimpleNamespace(
        read_api_key_env="TEST_CATALOG_KEY",
        base_url="http://weknora.test",
        tenant_id="10000",
    )
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"success": True, "data": []}),
    )
    assert asyncio.run(WeKnoraCatalog(transport=transport).libraries(connection)) == {"items": []}
