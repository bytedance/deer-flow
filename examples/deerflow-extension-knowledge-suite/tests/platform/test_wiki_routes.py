import httpx
import pytest
from deerflow_extension_api.auth import ExtensionPrincipal
from fastapi import FastAPI
from fastapi.testclient import TestClient

import deerflow_extension_knowledge_suite.platform.router as gateway
from deerflow_extension_knowledge_suite.platform.models import Connection, resource_key
from deerflow_extension_knowledge_suite.platform.service import Platform

SCOPE = resource_key("weknora", "localwiki", "kb")
URL = f"/api/extensions/knowledge-platform/libraries/{SCOPE}/wiki"
ADMIN = {"x-role": "admin"}


@pytest.fixture
def fixture(monkeypatch):
    monkeypatch.setenv("WIKI_TEST_R", "test-retrieve")
    monkeypatch.setenv("WIKI_TEST_M", "test-manage")
    connection = Connection(id="localwiki", tenant_id="10", base_url="https://fixture.invalid", read_api_key_env="WIKI_TEST_R", api_key_env="WIKI_TEST_M", tenant_wide_access=True, management_enabled=True)
    calls = []
    state = {"enabled": True}
    published = {
        "id": "public",
        "tenant_id": 10,
        "knowledge_base_id": "kb",
        "slug": "concept/public",
        "title": "Public",
        "page_type": "concept",
        "status": "published",
        "version": 3,
        "content": "**Text** [[concept/draft]] ![asset](provider://secret.png)",
        "in_links": ["concept/draft"],
        "out_links": ["concept/draft"],
    }
    draft = published | {"id": "draft", "slug": "concept/draft", "title": "Hidden title", "status": "draft", "content": "Hidden body"}

    class Store:
        def tenant_scope(self, principal, space):
            return 1, (connection,)

    async def auth(request, namespace, *, scope):
        result = ExtensionPrincipal("person", is_admin=request.headers.get("x-role") == "admin")
        if namespace == "knowledge-management" and not result.is_admin:
            raise PermissionError
        return result

    async def upstream(request):
        path = request.url.path
        key = request.headers["X-API-Key"]
        calls.append((request.method, path, key, dict(request.url.params)))
        if path == "/api/v1/knowledge-bases":
            return httpx.Response(200, json={"success": True, "data": [{"id": "kb", "tenant_id": 10, "name": "Test"}]})
        if path == "/api/v1/knowledge-bases/kb":
            return httpx.Response(200, json={"success": True, "data": {"id": "kb", "tenant_id": 10, "indexing_strategy": {"wiki_enabled": state["enabled"]}}})
        if path.endswith("/wiki/pages"):
            pages = [published] if request.url.params.get("status") == "published" else [published, draft]
            return httpx.Response(200, json={"pages": pages, "total": len(pages), "page": 1, "page_size": int(request.url.params.get("page_size", "20")), "total_pages": 1})
        if path.endswith("/wiki/folders"):
            folder = {"id": "empty", "tenant_id": 10, "knowledge_base_id": "kb", "parent_id": "", "name": "New empty folder", "has_children": False, "page_count": 0}
            merged = len(request.url.params.get("page_types", "").split(",")) > 1
            return httpx.Response(200, json={"parent_id": "", "folders": [folder] if merged else []})
        if path.endswith("/wiki/folders/empty") and request.method == "PUT":
            return httpx.Response(200, json={"id": "empty", "tenant_id": 10, "knowledge_base_id": "kb", "parent_id": "", "name": "Renamed"})
        if path.endswith("/pages/concept/draft"):
            return httpx.Response(200, json=draft)
        if path.endswith("/pages/concept/public"):
            if request.method == "PUT":
                return httpx.Response(409, json={"error": "provider raw"})
            return httpx.Response(200, json=published)
        pytest.fail(f"Unexpected request: {request.method} {path}")

    monkeypatch.setattr(gateway, "arequire_plugin_management", auth)
    platform = Platform(Store(), transport=httpx.MockTransport(upstream))
    app = FastAPI()
    app.include_router(gateway.build_router(platform, management_enabled=True))
    return TestClient(app), calls, state


def test_viewer_reads_published_pages_only_and_scopes_all_aggregates(fixture):
    client, calls, _ = fixture
    page = client.get(URL + "/pages/concept/public")
    assert page.status_code == 200, page.text
    assert page.json()["in_links"] == []
    assert "concept/draft" not in page.text and "provider://" not in page.text
    assert client.get(URL + "/pages/concept/draft").status_code == 404
    assert client.get(URL + "/pages", params={"status": "draft"}).status_code == 200
    graph = client.get(URL + "/graph").json()
    assert len(graph["nodes"]) == 1 and graph["edges"] == [] and graph["meta"]["total"] == 1
    assert client.get(URL + "/stats").json()["total_pages"] == 1
    assert all(method == "GET" and key == "test-retrieve" for method, _, key, _ in calls)
    assert all(query.get("status") == "published" for _, path, _, query in calls if path.endswith("/wiki/pages"))


def test_manager_writes_and_disabled_library_fail_closed(fixture):
    client, calls, state = fixture
    assert client.put(URL + "/pages/concept/public", json={"version": 3, "title": "Changed"}).status_code == 403
    assert client.put(URL + "/pages/concept/public", headers=ADMIN, json={"title": "No version"}).status_code == 422
    assert not calls
    response = client.put(URL + "/pages/concept/public", headers=ADMIN, json={"version": 3, "title": "Changed"})
    assert response.status_code == 409 and "provider raw" not in response.text
    assert [key for method, _, key, _ in calls if method == "PUT"] == ["test-manage"]
    detail = client.get(URL + "/pages/concept/public", headers=ADMIN).json()
    assert detail["content_editable"] is False
    assert "provider://" not in detail["content"]
    assert client.put(URL + "/pages/concept/public", headers=ADMIN, json={"version": 3, "content": detail["content"]}).status_code == 422
    assert [key for method, _, key, _ in calls if method == "PUT"] == ["test-manage"]
    state["enabled"] = False
    assert client.get(URL + "/pages").status_code == 422
    assert client.post(URL + "/auto-fix", headers=ADMIN, json={"confirm": False}).status_code == 422


def test_index_is_derived_even_for_manager_and_never_triggers_native_lazy_create(fixture):
    client, calls, _ = fixture
    result = client.get(URL + "/index", headers=ADMIN)
    assert result.status_code == 200, result.text
    assert len(result.json()["groups"][0]["items"]) == 2
    assert not any(path.endswith("/wiki/index") for _, path, _, _ in calls)
    assert all(method == "GET" and key == "test-retrieve" for method, _, key, _ in calls)


def test_empty_folder_is_visible_to_manager_and_can_be_renamed(fixture):
    client, calls, _ = fixture
    default_listing = client.get(URL + "/folders", headers=ADMIN)
    assert default_listing.status_code == 200, default_listing.text
    assert [row["id"] for row in default_listing.json()["folders"]] == ["empty"]
    assert client.get(URL + "/folders").json()["folders"] == []

    result = client.put(URL + "/folders/empty", headers=ADMIN, json={"name": "Renamed"})
    assert result.status_code == 200, result.text
    assert result.json()["name"] == "Renamed"
    assert [(method, key) for method, _, key, _ in calls if method == "PUT"] == [("PUT", "test-manage")]
    assert all(len(params.get("page_types", "").split(",")) > 1 for method, path, _, params in calls if method == "GET" and path.endswith("/wiki/folders"))
