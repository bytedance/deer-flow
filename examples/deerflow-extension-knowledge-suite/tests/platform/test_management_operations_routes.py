"""Knowledge operations boundary contracts through the real registration and mock upstream."""

import json
from types import SimpleNamespace

import httpx
import pytest
from deerflow_extension_api.auth import ExtensionPrincipal
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from deerflow_extension_knowledge_suite.platform.router import body, bounded, invoke
from deerflow_extension_knowledge_suite.platform.workbench.operations_routes import register_management_operations

RESOURCE = "kp1_" + "a" * 64
DOC = f"/libraries/{RESOURCE}/documents/doc-a/chunks"
R, M = "fake-read-phase2", "fake-manager-phase2"


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setenv("PHASE_ADV_R", R)
    monkeypatch.setenv("PHASE_ADV_M", M)
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://allowed.invalid")
    connection = SimpleNamespace(
        id="preview",
        tenant_id="42",
        base_url="http://provider-fixture",
        read_api_key_env="PHASE_ADV_R",
        api_key_env="PHASE_ADV_M",
        management_enabled=True,
    )
    calls = []

    def build(handler, *, admin=True):
        def upstream_handler(request):
            calls.append(request)
            return handler(request)

        class Platform:
            store = SimpleNamespace(tenant_scope=lambda principal, scope: (5, [connection]))
            transport = httpx.MockTransport(upstream_handler)

            async def _tenant_entries(self, principal, connections):
                return {RESOURCE: ({"native_base_id": "kb-a"}, connection)}

        async def guest(request: Request):
            if request.headers.get("x-test-deny"):
                raise HTTPException(403, "Denied")
            return ExtensionPrincipal("subject", is_admin=admin)

        async def manager(principal=Depends(guest)):
            if not principal.is_admin:
                raise HTTPException(403, "Denied")
            return principal

        app = FastAPI()
        router = APIRouter()
        register_management_operations(router, Platform(), principal=guest, manager=manager, invoke=invoke, body=body, bounded=bounded)
        app.include_router(router)
        return TestClient(app)

    return build, calls


def reply(data, **fields):
    return httpx.Response(200, json={"success": True, "data": data, **fields})


def test_viewer_reads_same_scope_chunk_detail_and_page_with_r_key(gateway):
    build, seen = gateway
    row = {"id": "chunk-a", "tenant_id": 42, "knowledge_base_id": "kb-a", "knowledge_id": "doc-a", "chunk_type": "text", "content": "safe"}

    def handler(req):
        assert req.headers["x-api-key"] == R
        if req.url.path.endswith("/knowledge/doc-a"):
            return reply({"id": "doc-a", "knowledge_base_id": "kb-a", "tenant_id": 42})
        if req.url.path.endswith("/by-id/chunk-a"):
            return reply(row)
        return reply([row], total=1, page=1, page_size=20)

    with build(handler, admin=False) as user:
        assert user.get(DOC).json()["items"] == [{"id": "chunk-a", "content": "safe"}]
        assert user.get(DOC + "/chunk-a").json() == {"id": "chunk-a", "content": "safe"}
        assert user.get(DOC + "?chunk_type=image_caption").status_code == 422
        assert user.get("/retrieval/settings").status_code == 403
        assert user.post("/models/model-a/debug", json={"confirm_cost": True, "input": "hi"}).status_code == 404
    assert len(seen) == 4


def test_rerank_patch_is_singleton_merge_with_revision_and_selected_model(gateway):
    build, seen = gateway
    settings = {"embedding_top_k": 50, "keyword_threshold": 0.32, "rerank_model_id": "", "rrf_k": 60}

    def handler(req):
        assert req.headers["x-api-key"] == M
        if req.url.path.endswith("/models/reranker"):
            return reply({"id": "reranker", "tenant_id": 42, "status": "active", "type": "Rerank"})
        assert req.url.path == "/api/v1/tenants/kv/retrieval-config"
        if req.method == "PUT":
            request = json.loads(req.content)
            settings.clear()
            settings.update(request)
        return reply(dict(settings))

    with build(handler) as admin:
        before = admin.get("/retrieval/settings").json()
        assert len(before["revision"]) == 64
        good = admin.put(
            "/retrieval/settings",
            json={
                "revision": before["revision"],
                "config": {"rerank_model_id": "reranker", "rerank_top_k": 5},
            },
        )
        assert good.status_code == 200
        assert good.json()["config"] == {"embedding_top_k": 50, "keyword_threshold": 0.32, "rerank_model_id": "reranker", "rerank_top_k": 5, "rrf_k": 60}
        assert good.json()["revision"] != before["revision"]
        assert admin.put("/retrieval/settings", json={"revision": before["revision"], "config": {"rerank_top_k": 6}}).status_code == 409
    assert len([req for req in seen if req.method == "PUT"]) == 1


@pytest.mark.parametrize("record", [{"type": "KnowledgeQA"}, {"status": "inactive"}, {"tenant_id": 99}])
def test_wrong_reranker_never_commits_tenant_settings(gateway, record):
    build, seen = gateway

    def handler(req):
        if req.url.path.endswith("/models/reranker"):
            return reply({"id": "reranker", "tenant_id": 42, "status": "active", "type": "Rerank"} | record)
        return reply({"rerank_model_id": "", "embedding_top_k": 50})

    with build(handler) as admin:
        before = admin.get("/retrieval/settings").json()
        assert admin.put(
            "/retrieval/settings",
            json={
                "revision": before["revision"],
                "config": {"rerank_model_id": "reranker"},
            },
        ).status_code in (403, 422)
    assert all(req.method == "GET" for req in seen)


def test_removed_sample_debug_route_does_not_call_upstream(gateway):
    build, seen = gateway
    with build(lambda req: pytest.fail("unexpected upstream request")) as admin:
        assert admin.post("/models/model-a/debug", json={"confirm_cost": True, "input": "hi"}).status_code == 404
    assert seen == []
