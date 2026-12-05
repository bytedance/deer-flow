import httpx
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_postgres import database as database
from test_store import ADMIN, KEY, OTHER, VIEWER
from test_store import build_store as build_store

import deerflow_extension_knowledge_suite.platform.router as routes
from deerflow_extension_knowledge_suite.platform.service import Platform

PATH = f"/api/extensions/knowledge-platform/spaces/ops/resources/{KEY}/documents"
ADMIN_PATH = "/api/extensions/knowledge-platform/admin/access"


@pytest.fixture
def wire(monkeypatch, build_store):
    monkeypatch.setenv("WK_READ", "test-key")
    monkeypatch.setenv("WK_MANAGE", "test-manage")
    store = build_store()
    calls = []
    rows = [{"id": "document-a", "knowledge_base_id": "kb-a", "tenant_id": 10000, "title": "guide.pdf", "parse_status": "completed"}]

    def response(request):
        calls.append(request)
        if request.url.path == "/api/v1/knowledge-bases":
            return httpx.Response(200, json={"success": True, "data": [{"id": "kb-a", "tenant_id": 10000, "name": "Operations"}, {"id": "kb-c", "tenant_id": 10000, "name": "Handbook"}]})
        assert request.url.path == "/api/v1/knowledge-bases/kb-a/knowledge"
        return httpx.Response(200, json={"success": True, "data": rows, "total": len(rows), "page": 1, "page_size": 20})

    async def authenticate(request, namespace, *, scope):
        if request.headers.get("x-test-user") == "admin":
            return ADMIN
        return VIEWER

    monkeypatch.setattr(routes, "arequire_plugin_management", authenticate)

    def client():
        app = FastAPI()
        app.include_router(routes.build_router(Platform(store, transport=httpx.MockTransport(response)), management_enabled=True))
        return TestClient(app)

    return client, calls, rows


def test_authorized_document_list_excludes_wrong_library_and_has_no_secrets(wire):
    factory, calls, _ = wire
    with factory() as client:
        r = client.get(PATH)
        assert r.status_code == 200, r.text
        assert r.json()["items"] == [{"id": "document-a", "title": "guide.pdf", "status": "completed"}]
        assert calls[0].headers["X-API-Key"] == "test-key"
        assert calls[0].headers["X-Tenant-ID"] == "10000"
        assert "test-key" not in r.text
        assert client.get(PATH.replace(KEY, OTHER)).status_code in {403, 404}
        assert len(calls) == 1


def test_revoke_applies_on_next_request(wire):
    factory, calls, _ = wire
    with factory() as client:
        assert client.get(PATH).status_code == 200
        assert client.get(ADMIN_PATH).status_code == 403
        p = {"space": "ops", "resource": KEY, "user_id": "reader", "operations": [], "expected_revision": 1}
        updated = client.put(ADMIN_PATH, json=p, headers={"x-test-user": "admin"})
        assert updated.status_code == 200, updated.text
        assert client.get(PATH).status_code in {403, 404}
        assert len(calls) == 1


def test_database_failure_returns_503_without_upstream_call(wire, database):
    factory, calls, _ = wire
    with psycopg.connect(database) as conn:
        conn.execute("DROP SCHEMA knowledge_platform CASCADE")
    with factory() as client:
        response = client.get(PATH)
        assert response.status_code == 503, response.text
        assert "rk_test_only" not in response.text
    assert not calls


def test_rejects_upstream_rows_from_another_library(wire):
    factory, _, rows = wire
    rows[0]["knowledge_base_id"] = "kb-b"
    with factory() as client:
        response = client.get(PATH)
    assert response.status_code == 502
    assert "guide.pdf" not in response.text


def test_admin_discovery_does_not_grant_access(wire):
    factory, calls, _ = wire
    path = "/api/extensions/knowledge-platform/admin/connections/wk-a/candidates"
    with factory() as client:
        assert client.get(path).status_code == 403
        assert len(calls) == 0
        assert client.get(path, headers={"x-test-user": "admin"}).json()["items"] == [{"id": "kb-a", "title": "Operations"}, {"id": "kb-c", "title": "Handbook"}]
        assert client.get(PATH.replace(KEY, OTHER)).status_code in {403, 404}
    assert len(calls) == 1


def test_bind_existing_upstream_library_does_not_grant_access(wire):
    factory, calls, _ = wire
    with factory() as client:
        r = client.put(
            "/api/extensions/knowledge-platform/admin/resources",
            json={
                "space": "ops",
                "connection_id": "wk-a",
                "base_id": "kb-c",
                "expected_revision": 1,
            },
            headers={"x-test-user": "admin"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["title"] == "Handbook"
        assert r.json()["revision"] == 2
        assert client.get(PATH.replace(KEY, r.json()["resource_id"])).status_code in {403, 404}
    assert len(calls) == 1


def test_admin_can_explicitly_add_viewer_without_granting_any_write(wire):
    factory, _, _ = wire
    headers = {"x-test-user": "admin"}
    base = {"space": "ops", "resource": KEY, "user_id": "another-reader", "expected_revision": 1, "add_viewer": True}
    with factory() as client:
        assert client.put(ADMIN_PATH, json={**base, "operations": ["upload"]}, headers=headers).status_code == 422
        assert client.put(ADMIN_PATH, json={**base, "operations": ["browse"]}, headers=headers).status_code == 200
        policy = client.get("/api/extensions/knowledge-platform/policy", headers=headers).json()
        assert policy["policy"]["spaces"]["ops"]["members"]["another-reader"] == "viewer"
        grant = next(g for g in client.get(ADMIN_PATH, headers=headers).json()["grants"] if g["user_id"] == "another-reader")
        assert grant["operations"] == ["browse"]


def test_revocation_commits_without_audit_table(wire, database):
    factory, _, _ = wire
    headers = {"x-test-user": "admin"}
    with factory() as client:
        response = client.put(
            ADMIN_PATH,
            json={
                "space": "ops",
                "resource": KEY,
                "user_id": "reader",
                "operations": [],
                "expected_revision": 1,
            },
            headers=headers,
        )
    assert response.status_code == 200
    with psycopg.connect(database) as conn:
        assert conn.execute("SELECT to_regclass('knowledge_platform.audit_log')").fetchone() == (None,)
        assert conn.execute("SELECT revision, document->'grants' FROM knowledge_platform.state").fetchone() == (2, [])


def test_ingest_still_checks_current_postgres_grant_and_uses_management_key(wire, build_store, monkeypatch):
    from deerflow_extension_knowledge_suite.management.weknora import dataset_identity

    store = build_store()
    document = store.state.read().document
    document["connections"][0]["resources"][0]["dataset_id"] = dataset_identity("http://weknora-api:8080", "10000", "kb-a")
    document["grants"].append({"space": "ops", "resource": KEY, "user_id": "operator", "operations": ["capabilities", "manual"]})
    store.state.replace(document, expected_revision=1)
    requests = []

    def upstream(request):
        requests.append(request)
        assert request.headers["X-API-Key"] == "test-manage"
        if request.method == "GET":
            return httpx.Response(200, json={"success": True, "data": {"id": "kb-a", "capabilities": {}}})
        assert request.method == "POST"
        assert request.url.path.endswith("/knowledge/manual")
        return httpx.Response(202, json={"success": True, "data": {"id": "new-doc", "knowledge_base_id": "kb-a", "parse_status": "pending"}})

    app = FastAPI()
    app.include_router(routes.build_router(Platform(store, transport=httpx.MockTransport(upstream)), management_enabled=True))
    with TestClient(app) as client:
        payload = {"kind": "manual", "title": "fixture", "content": "synthetic fixture"}
        assert client.post(PATH, json=payload).status_code == 403
        assert requests == []
        response = client.post(PATH, json=payload, headers={"x-test-user": "admin"})
        assert response.status_code == 202, response.text
        assert response.json()["document_id"] == "new-doc"
    assert [r.method for r in requests] == ["GET", "GET", "POST"]


def test_plugin_requires_postgres_and_rejects_direct_adapter_config(monkeypatch):
    from deerflow_extension_knowledge_suite import install

    monkeypatch.delenv("KNOWLEDGE_PLATFORM_DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="PostgreSQL URL"):
        install(None, {})
    with pytest.raises(ValueError, match="routes_enabled"):
        install(None, {"routes_enabled": True})


def enable_tenant_roles(store, *, management=True):
    snap = store.state.read()
    document = snap.document
    document["authorization_mode"] = "tenant_roles"
    document["connections"][0].update(tenant_wide_access=True, management_enabled=management)
    document["connections"][0].pop("resources")
    document.pop("policy")
    document.pop("grants")
    store.state.replace(document, expected_revision=snap.revision)


def test_tenant_roles_uses_current_catalog_without_space_grants(wire, build_store):
    factory, calls, _ = wire
    store = build_store()
    enable_tenant_roles(store)
    assert [conn.id for conn in store.tenant_connections()] == ["wk-a"]
    root = "/api/extensions/knowledge-platform"
    with factory() as client:
        overview = client.get(root + "/spaces")
        assert overview.status_code == 200
        assert overview.json()["mode"] == "tenant_roles"
        assert [x["space_id"] for x in overview.json()["items"]] == ["tenant"]
        user_libraries = client.get(root + "/spaces/tenant").json()["resources"]
        assert [(row["title"], row["operations"]) for row in user_libraries] == [
            ("Operations", ["browse"]),
            ("Handbook", ["browse"]),
        ]
        admin_libraries = client.get(root + "/spaces/tenant", headers={"x-test-user": "admin"}).json()["resources"]
        assert all("upload" in row["operations"] for row in admin_libraries)
        assert client.get(root + "/admin/access", headers={"x-test-user": "admin"}).status_code == 403
        assert client.get(root + "/spaces/ops", headers={"x-test-user": "admin"}).status_code == 403
        assert client.get(PATH.replace("spaces/ops", "spaces/tenant")).json()["total"] == 1
        prior = len(calls)
        response = client.post(PATH.replace("spaces/ops", "spaces/tenant"), json={"kind": "manual", "title": "fake", "content": "not sent"})
        assert response.status_code == 403
        assert len(calls) == prior


def test_tenant_roles_readonly_connection_has_no_admin_writes(wire, build_store):
    factory, calls, _ = wire
    enable_tenant_roles(build_store(), management=False)
    with factory() as client:
        data = client.get("/api/extensions/knowledge-platform/spaces/tenant", headers={"x-test-user": "admin"}).json()
        assert all(x["operations"] == ["browse"] for x in data["resources"])
        response = client.post(
            PATH.replace("spaces/ops", "spaces/tenant"),
            json={"kind": "manual", "title": "fake", "content": "not allowed"},
            headers={"x-test-user": "admin"},
        )
        assert response.status_code == 403
        assert all(x.method == "GET" for x in calls)


def test_admin_can_manage_new_library_without_a_legacy_binding(wire, build_store):
    from deerflow_extension_knowledge_suite.platform.models import resource_key

    store = build_store()
    enable_tenant_roles(store)
    seen = []

    def upstream(request):
        seen.append((request.method, request.url.path, request.headers["X-API-Key"]))
        if request.url.path == "/api/v1/knowledge-bases":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": [
                        {"id": "kb-c", "name": "New library", "tenant_id": 10000},
                        {"id": "kb-z", "name": "Foreign tenant", "tenant_id": 10001},
                    ],
                },
            )
        if request.method == "GET":
            assert request.url.path == "/api/v1/knowledge-bases/kb-c"
            return httpx.Response(200, json={"success": True, "data": {"id": "kb-c", "capabilities": {}}})
        assert request.url.path == "/api/v1/knowledge-bases/kb-c/knowledge/manual"
        return httpx.Response(
            202,
            json={
                "success": True,
                "data": {
                    "id": "new-doc",
                    "knowledge_base_id": "kb-c",
                    "parse_status": "pending",
                },
            },
        )

    app = FastAPI()
    app.include_router(routes.build_router(Platform(store, transport=httpx.MockTransport(upstream)), management_enabled=True))
    prefix = "/api/extensions/knowledge-platform/spaces/tenant"
    key = resource_key("weknora", "wk-a", "kb-c")
    with TestClient(app) as client:
        data = client.get(prefix, headers={"x-test-user": "admin"}).json()
        assert [row["title"] for row in data["resources"]] == ["New library"]
        response = client.post(
            prefix + f"/resources/{key}/documents",
            json={
                "kind": "manual",
                "title": "test only",
                "content": "synthetic",
            },
            headers={"x-test-user": "admin"},
        )
        assert response.status_code == 202
        assert response.json()["document_id"] == "new-doc"
    assert all(k == "test-key" for _, p, k in seen if p == "/api/v1/knowledge-bases")
    assert seen[-1] == ("POST", "/api/v1/knowledge-bases/kb-c/knowledge/manual", "test-manage")
