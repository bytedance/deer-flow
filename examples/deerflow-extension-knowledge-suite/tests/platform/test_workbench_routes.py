"""Knowledge workbench Gateway behavior; no database or network services."""

import json

import httpx
import pytest
from deerflow_extension_api.auth import ExtensionPrincipal
from fastapi import FastAPI
from fastapi.testclient import TestClient

import deerflow_extension_knowledge_suite.platform.router as router
from deerflow_extension_knowledge_suite.platform.models import Connection, resource_key
from deerflow_extension_knowledge_suite.platform.service import Platform

D = "/api/extensions/knowledge-platform"
A = {"X-Test-Role": "admin"}
KB = resource_key("weknora", "tenant-local", "managed")
DOC = f"{D}/libraries/{KB}/documents/d1"
PROCESS = f"{D}/spaces/tenant/resources/{KB}/documents/d1"


@pytest.fixture
def harness(monkeypatch):
    monkeypatch.setenv("P_PHASE_READ", "synthetic-read")
    monkeypatch.setenv("P_PHASE_ADMIN", "synthetic-admin")
    conn = Connection(id="tenant-local", base_url="https://fixture.invalid", tenant_id="10000", api_key_env="P_PHASE_ADMIN", read_api_key_env="P_PHASE_READ", tenant_wide_access=True, management_enabled=True)
    state = {"calls": [], "connection": conn, "tenant": 10000, "writes": []}
    state["library"] = {
        "id": "managed",
        "tenant_id": 10000,
        "type": "document",
        "name": "Managed",
        "description": "Original",
        "summary_model_id": "text-old",
        "embedding_model_id": "embed-old",
        "chunking_config": {"chunk_size": 512, "chunk_overlap": 60, "separators": ["\n"]},
        "vlm_config": {"enabled": False, "model_id": ""},
        "asr_config": {"enabled": False, "model_id": "", "language": ""},
        "storage_backend_id": "existing-storage",
        "storage_config": {"provider": "local"},
        "capabilities": {"vector": True},
    }
    state["catalog_rows"] = [{"id": "managed", "name": "Managed", "tenant_id": 10000}]
    state["model_overrides"] = {}
    state["model_rows"] = []
    state["probes"] = []
    state["saved_probes"] = []
    state["probe_available"] = True
    state["document_tag_fields"] = {"tags": []}
    state["document_title"] = "Document"
    state["document_content"] = "Text"
    state["process_message"] = "解析已结束，无法取消"

    class Store:
        def tenant_scope(self, principal, space):
            assert space == "tenant"
            return 7, (state["connection"],)

    async def auth(request, namespace, *, scope):
        if request.headers.get("X-Test-Role") == "admin":
            if (namespace, scope) in state.get("denied", ()):
                raise PermissionError
            return ExtensionPrincipal("admin", is_admin=True)
        if request.headers.get("X-Test-Role") == "internal":
            return ExtensionPrincipal("internal", is_admin=True, is_internal=True)
        if namespace == "knowledge-management":
            raise PermissionError
        return ExtensionPrincipal("reader")

    async def upstream(request):
        path = request.url.path
        state["calls"].append((request.method, path, request.headers.get("X-API-Key")))
        if path == "/api/v1/knowledge-bases" and request.method == "GET":
            data = state["catalog_rows"]
        elif path == "/api/v1/knowledge-bases/managed":
            data = state["library"]
        elif path == "/api/v1/initialization/config/managed":
            if request.method == "GET":
                data = {"hasFiles": True, "nodeExtract": {"enabled": False}, "questionGeneration": {"enabled": False}}
            else:
                payload = json.loads(request.content)
                state["writes"].append(payload)
                state["library"]["summary_model_id"] = payload["llmModelId"]
                data = {}
        elif path == "/api/v1/knowledge-bases/managed/knowledge/file":
            assert request.method == "POST"
            assert request.headers["content-type"].startswith("multipart/form-data;")
            state["uploaded_bytes"] = request.content.count(b"\0")
            data = {"id": "upload-fixture", "knowledge_base_id": "managed", "parse_status": "pending"}
        elif path == "/api/v1/knowledge/manual/d1":
            payload = json.loads(request.content)
            state["writes"].append(payload)
            state["document_title"] = payload["title"]
            state["document_content"] = payload["content"]
            data = {"id": "d1", "type": "manual", "tenant_id": 10000, "knowledge_base_id": "managed"}
        elif path in {"/api/v1/initialization/remote/check", "/api/v1/initialization/embedding/test", "/api/v1/initialization/rerank/check"}:
            state["probes"].append(json.loads(request.content))
            data = {"available": state["probe_available"], "message": "do-not-expose-raw-upstream-error"}
            if path.endswith("/embedding/test"):
                data["dimension"] = 1024 if state["probe_available"] else 0
        elif path in {"/api/v1/models/text-new/debug", "/api/v1/models/embed-old/debug", "/api/v1/models/rank-old/debug"}:
            assert request.method == "POST"
            assert request.headers["content-type"].startswith("multipart/form-data")
            state["saved_probes"].append(request.content)
            data = {"ok": state["probe_available"], "raw_response": {"content": "do-not-expose-native-response"}}
            if path.endswith("/embed-old/debug"):
                data["observations"] = {"dimension": 1024 if state["probe_available"] else 0}
        elif path in {"/api/v1/models/text-new", "/api/v1/models/embed-old", "/api/v1/models/rank-old"}:
            model_id = path.rsplit("/", 1)[1]
            if request.method == "DELETE":
                return httpx.Response(
                    400,
                    json={
                        "success": False,
                        "error": {
                            "code": 2300,
                            "message": "Do not display upstream detail",
                            "details": {
                                "knowledge_bases": [{"id": "managed", "name": "Managed", "bindings": ["summary_model"], "secret": "hide raw data"}],
                                "knowledge_base_total": 1,
                            },
                        },
                    },
                )
            data = {"id": model_id, "tenant_id": 10000, "type": "KnowledgeQA" if model_id == "text-new" else "Embedding", "status": "active", "name": model_id, "is_builtin": False, "source": "remote"}
            if model_id in state["model_overrides"]:
                if request.method == "PUT":
                    state["writes"].append(json.loads(request.content))
                    state["model_overrides"][model_id].update(state["writes"][-1])
                data.update(state["model_overrides"][model_id])
        elif path == "/api/v1/knowledge/d1":
            if request.method == "PUT":
                state["writes"].append(json.loads(request.content))
                state["document_title"] = state["writes"][-1]["title"]
            data = {
                "id": "d1",
                "type": "manual",
                "tenant_id": state["tenant"],
                "knowledge_base_id": "managed",
                "title": state["document_title"],
                "parse_status": "processing",
                "metadata": {"content": state["document_content"], "status": "publish"},
                **state["document_tag_fields"],
            }
        elif path in {"/api/v1/knowledge/d1/cancel-parse", "/api/v1/knowledge/d1/reparse"}:
            return httpx.Response(400, json={"success": False, "error": {"code": 1000, "message": state["process_message"]}})
        elif path == "/api/v1/knowledge-bases/managed/tags":
            data = {"page": 1, "page_size": 1000, "total": 1, "data": [{"id": "t1", "knowledge_base_id": "managed", "tenant_id": 10000, "name": "Tag", "knowledge_count": 0, "chunk_count": 0}]}
        elif path == "/api/v1/knowledge-bases/managed/knowledge":
            if "tag_ids" in request.url.params:
                assert request.url.params["tag_ids"] == "t1"
                assert request.url.params["keyword"] == "guide"
            return httpx.Response(
                200,
                json={"success": True, "page": 1, "page_size": 20, "total": 1, "data": [{"id": "d1", "tenant_id": 10000, "knowledge_base_id": "managed", "title": "guide.md", "parse_status": "completed", **state["document_tag_fields"]}]},
            )
        elif path == "/api/v1/models":
            if request.method == "POST":
                payload = json.loads(request.content)
                state["writes"].append(payload)
                data = {"id": "text-new", "tenant_id": 10000, "status": "active", "is_builtin": False, **payload}
                state["model_overrides"]["text-new"] = data
                return httpx.Response(201, json={"success": True, "data": data})
            data = state["model_rows"]
        else:
            pytest.fail(f"Unexpected synthetic upstream action {request.method} {path}")
        return httpx.Response(200, json={"success": True, "data": data})

    monkeypatch.setattr(router, "arequire_plugin_management", auth)
    app = FastAPI()
    app.include_router(router.build_router(Platform(Store(), transport=httpx.MockTransport(upstream)), management_enabled=True))
    return TestClient(app), state


def test_workbench_upload_forwards_50_mib_and_rejects_one_more_byte(harness):
    client, state = harness
    path = f"{D}/spaces/tenant/resources/{KB}/files?filename=boundary.txt"
    headers = {**A, "Content-Type": "application/octet-stream"}
    limit = 50 * 1024 * 1024
    payload = bytes(limit + 1)
    ok = client.post(path, headers=headers, content=payload[:-1])
    assert ok.status_code == 202
    assert state["uploaded_bytes"] == limit
    calls = list(state["calls"])
    rejected = client.post(path, headers=headers, content=payload)
    assert rejected.status_code == 413
    assert state["calls"] == calls


def test_library_viewer_admission_and_ordinary_document_projection(harness):
    client, state = harness
    response = client.get(D + "/libraries")
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["resource_id"] == KB
    assert response.json()["role"] == "viewer"
    assert client.get(DOC).status_code == 200
    assert client.get(DOC + "/edit").status_code == 403
    assert client.delete(DOC).status_code == 403
    assert all(key == "synthetic-read" for _, _, key in state["calls"])
    assert "content" not in client.get(DOC).json().get("metadata", {})


@pytest.mark.parametrize("headers,role", [({}, "viewer"), (A, "manager")])
def test_library_cards_expose_only_available_catalog_metadata(harness, headers, role):
    client, state = harness
    state["catalog_rows"] = [
        {
            "id": "managed",
            "name": "Managed",
            "tenant_id": 10000,
            "description": "真实知识库简介",
            "knowledge_count": 0,
            "updated_at": "2026-12-03T05:00:00Z",
            "summary_model_id": "never-expose-this-model",
            "document_count": 919,
        },
        {"id": "unreported", "name": "Unreported", "tenant_id": 10000, "document_count": 888},
        {"id": "foreign", "name": "Foreign", "tenant_id": 99, "description": "foreign metadata", "knowledge_count": 8},
    ]
    response = client.get(D + "/libraries", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["role"] == role
    managed, unreported = body["items"]
    assert managed["resource_id"] == KB
    assert (managed["description"], managed["document_count"], managed["updated_at"]) == (
        "真实知识库简介",
        0,
        "2026-12-03T05:00:00Z",
    )
    assert {"description", "document_count", "updated_at"}.isdisjoint(unreported)
    assert "never-expose-this-model" not in response.text and "foreign metadata" not in response.text
    assert ("cancel" in managed["operations"]) is (role == "manager")
    assert state["calls"] == [("GET", "/api/v1/knowledge-bases", "synthetic-read")]

    effective = client.get(D + "/spaces/tenant", headers=headers).json()
    assert {"description", "document_count", "updated_at"}.isdisjoint(effective["resources"][0])


def test_model_and_tag_changes_are_fail_closed(harness):
    client, state = harness
    assert client.get(D + "/models").status_code == 403
    assert client.get(D + "/models", headers={"X-Test-Role": "internal"}).status_code == 403
    assert client.delete(f"{D}/libraries/{KB}/tags/t1?force=true", headers=A).status_code == 422
    assert client.request("DELETE", f"{D}/libraries/{KB}/tags/t1", headers=A, json={"content_only": True}).status_code == 422
    assert not state["calls"]
    assert client.get(D + "/models", headers=A).json() == {"items": []}
    assert state["calls"][0][2] == "synthetic-admin"


def test_cross_tenant_document_cannot_be_deleted(harness):
    client, state = harness
    state["tenant"] = 11
    assert client.delete(DOC, headers=A).status_code in {403, 502}
    assert all(method == "GET" for method, _, _ in state["calls"])


def test_settings_payload_preserves_existing_editor_configuration():
    from deerflow_extension_knowledge_suite.platform.workbench.libraries import _settings_payload

    library = {
        "summary_model_id": "text-old",
        "embedding_model_id": "embed-old",
        "chunking_config": {"chunk_size": 512, "chunk_overlap": 60, "separators": ["\n"], "enable_parent_child": True, "parser_engine_rules": [{"extensions": ["pdf"], "engine": "mineru"}]},
        "vlm_config": {"enabled": True, "model_id": "vlm-existing", "description_language": "zh"},
        "asr_config": {"enabled": True, "model_id": "asr-existing", "language": "en"},
        "storage_backend_id": "existing-storage",
        "storage_config": {"provider": "minio"},
    }
    facts = {"hasFiles": True, "nodeExtract": {"enabled": True, "nodes": [], "customInstructions": "keep"}, "questionGeneration": {"enabled": False, "questionCount": 6}}
    saved = _settings_payload(library, facts)
    assert saved["multimodal"] == {"enabled": True}
    assert saved["asr_config"] == library["asr_config"]
    assert saved["storageBackendId"] == "existing-storage" and saved["storageProvider"] == "minio"
    assert saved["documentSplitting"]["enableParentChild"] is True
    assert saved["documentSplitting"]["parserEngineRules"] == library["chunking_config"]["parser_engine_rules"]
    assert saved["nodeExtract"] == facts["nodeExtract"]
    assert saved["questionGeneration"] == facts["questionGeneration"]
    with pytest.raises(ValueError, match="storage"):
        _settings_payload({k: v for k, v in library.items() if k not in ("storage_config", "storage_backend_id")}, facts)


def test_unknown_filters_and_bad_confirmation_fail_before_outbound(harness):
    client, state = harness
    old_list = f"{D}/spaces/tenant/resources/{KB}/documents"
    assert client.get(old_list + "?knowledge_base_ids=foreign").status_code == 422
    assert client.get(old_list + "?keyword=x&keyword=y").status_code == 422
    assert client.get(old_list + "?sort_order=DESC").status_code == 422
    assert client.delete(f"{D}/libraries/{KB}", headers=A).status_code == 422
    assert not state["calls"]


def test_remote_model_only_in_workbench_and_no_stored_test_credentials(harness):
    client, state = harness
    model = {"name": "offline-model", "source": "local", "type": "KnowledgeQA", "parameters": {"base_url": "https://model.invalid/api", "provider": "generic"}}
    assert client.post(D + "/models", headers=A, json=model).status_code == 422
    probe = {"modelName": "offline-model", "baseUrl": "https://model.invalid/api", "provider": "generic", "modelId": "stored"}
    assert client.post(D + "/models/tests/text", headers=A, json=probe).status_code == 422
    assert not state["calls"]


def test_ordinary_manual_edit_preserves_published_state(harness):
    client, state = harness
    response = client.put(DOC + "/manual", headers=A, json={"title": "Edited", "content": "Updated source."})
    assert response.status_code == 200, response.text
    assert state["writes"] == [{"title": "Edited", "content": "Updated source.", "status": "publish"}]
    assert state["calls"][-1] == ("PUT", "/api/v1/knowledge/manual/d1", "synthetic-admin")


def test_manual_body_at_the_limit_is_returned_complete(harness):
    client, state = harness
    content = "x" * (262_144 - 1) + "界"
    state["document_content"] = content
    response = client.get(DOC + "/edit", headers=A)
    assert response.status_code == 200
    assert response.json()["metadata"]["content"] == content

    updated = "改" + content[1:]
    response = client.put(DOC + "/manual", headers=A, json={"title": "Document", "content": updated})
    assert response.status_code == 200
    assert state["document_content"] == updated

    response = client.put(DOC + "/manual", headers=A, json={"title": "Document", "content": updated + "日"})
    assert response.status_code == 422
    assert state["document_content"] == updated
    assert len(state["writes"]) == 1


def test_oversized_manual_body_is_preview_only_and_rename_does_not_write_it(harness):
    client, state = harness
    original = "x" * 262_144 + "\nLast paragraph"
    state["document_content"] = original
    response = client.get(DOC + "/edit", headers=A)
    assert response.status_code == 200, response.text
    metadata = response.json()["metadata"]
    assert "content" not in metadata
    assert metadata["content_editable"] is False
    assert len(metadata["content_preview"]) <= 32_000
    assert original.startswith(metadata["content_preview"])

    response = client.put(DOC + "/manual", headers=A, json={"title": "Stale client", "content": original[:262_144]})
    assert response.status_code == 422
    assert not state["writes"]

    response = client.put(DOC, headers=A, json={"title": "Renamed"})
    assert response.status_code == 200, response.text
    assert state["writes"] == [{"title": "Renamed"}]
    assert state["document_title"] == "Renamed"
    assert state["document_content"] == original
    assert state["calls"][-1] == ("PUT", "/api/v1/knowledge/d1", "synthetic-admin")


def test_library_model_change_uses_both_projections_and_does_not_touch_other_settings(harness):
    client, state = harness
    url = f"{D}/libraries/{KB}/settings"
    assert client.put(url, headers=A, json={"embeddingModelId": "changed"}).status_code == 422
    assert not state["writes"]
    response = client.put(url, headers=A, json={"llmModelId": "text-new"})
    assert response.status_code == 200, response.text
    assert response.json()["llmModelId"] == "text-new"
    write = state["writes"][0]
    assert write["embeddingModelId"] == "embed-old"
    assert write["storageBackendId"] == "existing-storage"
    assert write["documentSplitting"]["chunkOverlap"] == 60
    assert write["asr_config"]["enabled"] is False
    assert write["nodeExtract"]["enabled"] is False
    assert ("GET", "/api/v1/initialization/config/managed", "synthetic-read") in state["calls"]
    assert ("PUT", "/api/v1/initialization/config/managed", "synthetic-admin") in state["calls"]


def test_document_tag_filter_checks_scope_before_query(harness):
    client, state = harness
    path = f"{D}/spaces/tenant/resources/{KB}/documents"
    assert client.get(path, params={"tag_ids": "foreign", "keyword": "guide"}).status_code == 403
    assert all(not path.endswith("/knowledge") for _, path, _ in state["calls"])
    page = client.get(path, params={"tag_ids": "t1", "keyword": "guide"})
    assert page.status_code == 200, page.text
    assert page.json()["items"][0]["title"] == "guide.md"
    assert all(key == "synthetic-read" for _, _, key in state["calls"])


def test_model_delete_conflict_exposes_only_bounded_reference_data(harness):
    client, _ = harness
    result = client.delete(D + "/models/text-new", headers=A)
    assert result.status_code == 409, result.text
    detail = result.json()["detail"]
    assert detail["code"] == "model_in_use"
    assert detail["usage"]["knowledge_bases"] == [{"id": "managed", "name": "Managed", "bindings": ["summary_model"]}]
    assert "hide raw data" not in result.text


def test_cancel_finishing_race_returns_structured_conflict_without_retry(harness):
    client, state = harness
    assert client.post(PROCESS + "/cancel", json={}).status_code == 403
    assert not state["calls"]

    result = client.post(PROCESS + "/cancel", headers=A, json={})
    assert result.status_code == 409, result.text
    assert result.json() == {"detail": {"code": "parse_already_finished"}}
    assert [call for call in state["calls"] if call[0] == "POST"] == [
        ("POST", "/api/v1/knowledge/d1/cancel-parse", "synthetic-admin"),
    ]


def test_unknown_cancel_error_and_reprocess_error_remain_sanitized(harness):
    client, state = harness
    result = client.post(PROCESS + "/reprocess", headers=A, json={})
    assert result.status_code == 502, result.text
    assert "parse_already_finished" not in result.text

    state["process_message"] = "secret unexpected provider message"
    result = client.post(PROCESS + "/cancel", headers=A, json={})
    assert result.status_code == 502, result.text
    assert "secret" not in result.text and "parse_already_finished" not in result.text


def _document_responses(client):
    list_url = PROCESS.rsplit("/", 1)[0]
    return (
        client.get(list_url),
        client.get(list_url, params={"tag_ids": "t1", "keyword": "guide"}),
        client.get(DOC),
    )


def _response_row(response):
    assert response.status_code == 200, response.text
    envelope = response.json()
    return envelope["items"][0] if "items" in envelope else envelope


def test_bound_document_tags_visible_on_both_lists_and_detail(harness):
    client, state = harness
    tag = {"tenant_id": 10000, "knowledge_base_id": "managed", "id": "t1", "seq_id": 23, "name": "Current"}
    state["document_tag_fields"] = {"tags": [tag, tag], "tag_id": 99, "tag_ids": [99]}
    for response in _document_responses(client):
        row = _response_row(response)
        assert row["tag_ids"] == ["t1"]
        assert row["tags"] == [{"id": "t1", "name": "Current"}]
        assert "tag_id" not in row
    assert all(key == "synthetic-read" for _, _, key in state["calls"])


@pytest.mark.parametrize(
    "tag_override,code",
    [
        ({"knowledge_base_id": "other-library"}, 403),
        ({"tenant_id": 999, "name": "other-tenant"}, 403),
        ({"id": True, "name": "bad-id"}, 502),
    ],
)
def test_invalid_native_document_tags_fail_closed(harness, tag_override, code):
    client, state = harness
    state["document_tag_fields"] = {"tags": [{"tenant_id": 10000, "knowledge_base_id": "managed", "id": "t1", "name": "Current"} | tag_override]}
    for response in _document_responses(client):
        assert response.status_code == code, response.text
        assert not any(leak in response.text for leak in ("other-library", "other-tenant", "bad-id"))
    assert all(key == "synthetic-read" for _, _, key in state["calls"])


def test_observed_legacy_tag_ids_are_canonical_without_invented_assignments(harness):
    client, state = harness
    state["document_tag_fields"] = {"tag_id": 42, "tag_ids": [42, "42", "t1"]}
    for response in _document_responses(client):
        row = _response_row(response)
        assert row["tag_id"] == "42"
        assert row["tag_ids"] == ["42", "t1"]
        assert "tags" not in row

    state["document_tag_fields"] = {"tag_id": True, "tag_ids": [True, "t1"]}
    for response in _document_responses(client):
        row = _response_row(response)
        assert "tag_id" not in row and "tag_ids" not in row


def model_settings_fixture(model_type, **parameters):
    return {
        "type": model_type,
        "display_name": "Saved model",
        "description": "Original",
        "parameters": {"provider": "generic", "base_url": "https://model.invalid/v1", **parameters},
        "credentials": {"api_key": {"configured": True}},
    }


@pytest.mark.parametrize(
    "model_id,kind,settings",
    [
        ("text-new", "KnowledgeQA", {"context_window": 8192}),
        ("embed-old", "Embedding", {"embedding_parameters": {"dimension": 1024}}),
        ("rank-old", "Rerank", {}),
    ],
)
def test_edit_saved_model_without_manual_origins_preserves_connection(harness, monkeypatch, model_id, kind, settings):
    client, state = harness
    monkeypatch.delenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", raising=False)
    state["model_overrides"][model_id] = model_settings_fixture(kind, **settings)
    path = f"{D}/models/{model_id}"
    response = client.put(path, headers=A, json={"display_name": "Edited name"})
    assert response.status_code == 200, response.text
    saved = client.get(path, headers=A).json()
    assert saved["display_name"] == "Edited name"
    sent = state["writes"][-1]["parameters"]
    assert sent["provider"] == "generic"
    assert sent["base_url"] == "https://model.invalid/v1"
    assert "api_key" not in sent
    assert saved["credentials"] == {"api_key": {"configured": True}}
    assert client.put(path, headers=A, json={"parameters": {"provider": "openai"}}).status_code == 422
    assert client.put(path, headers=A, json={"parameters": {"base_url": "https://somewhere.invalid/v1"}}).status_code == 422
    # An explicitly configured operator policy still applies.
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://other.invalid")
    assert client.put(path, headers=A, json={"display_name": "Not written"}).status_code == 422
    assert len(state["writes"]) == 1


def test_embedding_patch_preserves_stored_compat_and_locks_dimension(harness, monkeypatch):
    client, state = harness
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://model.invalid")
    fixture = model_settings_fixture(
        "Embedding",
        spec={"compat": {"accepts_truncate_prompt_tokens": False}},
        embedding_parameters={"dimension": 1024, "truncate_prompt_tokens": 0, "supports_dimension_override": False},
    )
    state["model_overrides"]["embed-old"] = fixture
    path = D + "/models/embed-old"
    before = client.get(path, headers=A).json()
    assert before.get("configuration_editable") is not False
    update = client.put(path, headers=A, json={"display_name": "Updated embedding", "parameters": {"embedding_parameters": {"truncate_prompt_tokens": 96}}})
    assert update.status_code == 200, update.text
    readback = client.get(path, headers=A).json()
    assert readback["display_name"] == "Updated embedding"
    assert readback["parameters"]["embedding_parameters"] == {"dimension": 1024, "truncate_prompt_tokens": 96, "supports_dimension_override": False}
    assert state["writes"][-1]["parameters"]["spec"] == {"compat": {"accepts_truncate_prompt_tokens": False}}
    assert state["library"]["embedding_model_id"] == "embed-old"
    assert readback["credentials"] == {"api_key": {"configured": True}}
    assert client.put(path, headers=A, json={"parameters": None}).status_code == 422
    assert client.put(path, headers=A, json={"parameters": {"embedding_parameters": {"dimension": 768}}}).status_code == 422
    assert client.put(path, headers=A, json={"parameters": {"embedding_parameters": {"supports_dimension_override": True}}}).status_code == 422
    assert client.put(path, headers=A, json={"parameters": {"spec": {"compat": {"path": "/other"}}}}).status_code == 422
    assert len(state["writes"]) == 1


@pytest.mark.parametrize(
    "model_id,kind,native_route",
    [
        ("text-new", "KnowledgeQA", "/api/v1/initialization/remote/check"),
        ("embed-old", "Embedding", "/api/v1/initialization/embedding/test"),
        ("rank-old", "Rerank", "/api/v1/initialization/rerank/check"),
    ],
)
def test_replacement_key_probe_is_bound_to_saved_model_and_never_writes(harness, monkeypatch, model_id, kind, native_route):
    client, state = harness
    monkeypatch.delenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", raising=False)
    embedding = {"embedding_parameters": {"dimension": 1024, "supports_dimension_override": False}} if kind == "Embedding" else {}
    state["model_overrides"][model_id] = {**model_settings_fixture(kind, interface_type="fixture-protocol", **embedding), "name": "saved-model"}
    path = f"{D}/models/{model_id}/test-key"
    params = {"api_key": "synthetic-new-provider-key"}
    assert client.post(path, json=params).status_code == 403
    for invalid in ({"api_key": ""}, {"api_key": None}, {**params, "baseUrl": "https://other.invalid"}, {**params, "modelId": "another"}):
        assert client.post(path, headers=A, json=invalid).status_code == 422
    assert client.post(path + "?provider=other", headers=A, json=params).status_code == 422
    assert not state["calls"]
    result = client.post(path, headers=A, json=params)
    assert result.status_code == 200, result.text
    assert result.json()["available"] is True
    assert "synthetic-new-provider-key" not in result.text and "do-not-expose" not in result.text
    assert state["calls"] == [
        ("GET", f"/api/v1/models/{model_id}", "synthetic-admin"),
        ("POST", native_route, "synthetic-admin"),
    ]
    probe = state["probes"][-1]
    assert (probe["modelId"], probe["modelName"], probe["baseUrl"], probe["provider"]) == (model_id, "saved-model", "https://model.invalid/v1", "generic")
    assert probe["apiKey"] == params["api_key"] and probe["interfaceType"] == "fixture-protocol"
    if kind == "Embedding":
        assert probe["dimension"] == 1024 and result.json()["dimension"] == 1024
    assert not state["saved_probes"] and not state["writes"]

    state["model_overrides"][model_id]["tenant_id"] = 10001
    state["calls"].clear()
    wrong_tenant = client.post(path, headers=A, json=params)
    assert wrong_tenant.status_code == 403
    assert len(state["calls"]) == 1 and state["calls"][0][0] == "GET"


@pytest.mark.parametrize(
    ("model_id", "model_type"),
    [
        ("text-new", "KnowledgeQA"),
        ("embed-old", "Embedding"),
        ("rank-old", "Rerank"),
    ],
)
def test_saved_model_probe_uses_only_id_and_safe_fixed_sample_without_allowlist(harness, monkeypatch, model_id, model_type):
    client, state = harness
    monkeypatch.delenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", raising=False)
    state["model_overrides"][model_id] = model_settings_fixture(
        model_type,
        interface_type="synthetic-protocol",
        **({"embedding_parameters": {"dimension": 1024}} if model_type == "Embedding" else {}),
    )
    path = f"{D}/models/{model_id}/test"
    assert client.post(path).status_code == 403
    assert client.post(path, headers=A, json={"baseUrl": "https://other.invalid"}).status_code == 422
    assert client.post(path + "?baseUrl=https://other.invalid", headers=A).status_code == 422
    assert state["calls"] == []
    result = client.post(path, headers=A)
    assert result.status_code == 200, result.text
    expected = {"available": True}
    if model_type == "Embedding":
        expected["dimension"] = 1024
    assert result.json() == expected
    assert len(state["saved_probes"]) == 1
    body = state["saved_probes"][0]
    assert b'name="input"' in body and b'name="options"' in body
    assert b"model.invalid" not in body and b"synthetic-protocol" not in body
    assert b"apiKey" not in body and b"provider" not in body
    assert state["calls"][-1] == ("POST", f"/api/v1/models/{model_id}/debug", "synthetic-admin")
    assert not state["probes"]
    state["probe_available"] = False
    failure = client.post(path, headers=A)
    assert failure.status_code == 200 and failure.json() == {"available": False}
    assert not state["writes"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"is_builtin": True},
        {"tenant_id": 10001},
        {"source": "local"},
        {"status": "inactive"},
        {"parameters": {"provider": "generic", "base_url": "ftp://malformed.invalid/v1"}},
        {"parameters": {"provider": "weknoracloud", "base_url": "https://model.invalid/v1"}},
        {"parameters": {"provider": "generic", "base_url": "https://model.invalid/v1", "custom_headers": {"x-test": "not-forwarded"}}},
    ],
)
def test_saved_probe_rejects_unadmitted_model_or_unrepresentable_configuration(harness, monkeypatch, overrides):
    client, state = harness
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://model.invalid")
    state["model_overrides"]["embed-old"] = {**model_settings_fixture("Embedding"), **overrides}
    response = client.post(D + "/models/embed-old/test", headers=A)
    assert response.status_code in {403, 422}, response.text
    assert not state["probes"] and not state["saved_probes"]


def test_saved_test_preserves_native_provider_autodetection(harness, monkeypatch):
    client, state = harness
    monkeypatch.delenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", raising=False)
    state["model_overrides"]["text-new"] = model_settings_fixture("KnowledgeQA", provider="")
    reply = client.post(D + "/models/text-new/test", headers=A)
    assert reply.status_code == 200, reply.text
    assert state["calls"][-1] == ("POST", "/api/v1/models/text-new/debug", "synthetic-admin")
    assert not state["probes"]


def test_model_compat_patch_roundtrip_and_clear_preserve_other_spec(harness, monkeypatch):
    client, state = harness
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://model.invalid")
    state["model_overrides"]["text-new"] = model_settings_fixture("KnowledgeQA", spec={"reasoning": False})
    path = D + "/models/text-new"
    compat = {"max_tokens_field": "max_completion_tokens", "supports_temperature": False}
    update = client.put(path, headers=A, json={"parameters": {"spec": {"compat": compat}}})
    assert update.status_code == 200, update.text
    assert client.get(path, headers=A).json()["parameters"]["spec"] == {"reasoning": False, "compat": compat}
    assert state["writes"][-1]["parameters"]["spec"] == {"reasoning": False, "compat": compat}
    assert client.put(path, headers=A, json={"description": "safe edit"}).status_code == 200
    assert state["writes"][-1]["parameters"]["spec"]["compat"] == compat
    cleared = client.put(path, headers=A, json={"parameters": {"spec": {"compat": {}}}})
    assert cleared.status_code == 200
    saved = client.get(path, headers=A).json()["parameters"]["spec"]
    assert saved.get("compat", {}) == {} and saved["reasoning"] is False
    assert state["writes"][-1]["parameters"]["spec"] == {"reasoning": False, "compat": {}}
    assert all("api_key" not in p["parameters"] for p in state["writes"])


@pytest.mark.parametrize(
    ("kind", "allowed"),
    [
        ("text", {"max_tokens_field": "max_tokens"}),
        ("embedding", {"send_encoding_format": False, "accepts_truncate_prompt_tokens": False}),
        ("rerank", {"send_top_n": False}),
    ],
)
def test_typed_compat_reaches_draft_probe_without_opening_unbounded_fields(harness, monkeypatch, kind, allowed):
    client, state = harness
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://model.invalid")
    root = D + f"/models/tests/{kind}"
    body = {"modelName": "fixture", "provider": "generic", "baseUrl": "https://model.invalid/v1"}
    assert client.post(root, headers=A, json={**body, "spec": {"compat": allowed}}).status_code == 200
    assert state["probes"][-1]["spec"]["compat"] == allowed
    for rejected in ({"path": "/other"}, {"extra_body": {"model": "override"}}, {"headers": {"Authorization": "synthetic"}}, {"max_tokens_field": "arbitrary"}, {"accepts_truncate_prompt_tokens": 1}):
        assert client.post(root, headers=A, json={**body, "spec": {"compat": rejected}}).status_code == 422
    assert len(state["probes"]) == 1


def test_create_model_applies_safe_compat_without_substituting_credentials(harness, monkeypatch):
    client, state = harness
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://model.invalid")
    compat = {"max_tokens_field": "max_completion_tokens", "supports_temperature": False}
    model = {"name": "text-fixture", "type": "KnowledgeQA", "source": "remote", "parameters": {"provider": "generic", "base_url": "https://model.invalid/v1", "spec": {"compat": compat}}}
    root = D + "/models"
    assert client.post(root, json=model).status_code == 403
    created = client.post(root, headers=A, json=model)
    assert created.status_code == 201, created.text
    assert state["writes"][-1]["parameters"]["spec"] == {"compat": compat}
    assert client.get(root + "/text-new", headers=A).json()["parameters"]["spec"]["compat"] == compat
    model["parameters"]["spec"]["compat"] = {"send_encoding_format": False}
    assert client.post(root, headers=A, json=model).status_code == 422
    assert len(state["writes"]) == 1


def test_unapproved_existing_compat_is_not_exposed_or_overwritten(harness, monkeypatch):
    client, state = harness
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://model.invalid")
    state["model_overrides"]["text-new"] = model_settings_fixture("KnowledgeQA", spec={"compat": {"extra_body": {"secret": "mock-hidden"}}})
    root = D + "/models/text-new"
    result = client.get(root, headers=A)
    assert result.json()["configuration_editable"] is False and "mock-hidden" not in result.text
    assert client.put(root, headers=A, json={"parameters": {"spec": {"compat": {}}}}).status_code == 422
    assert not state["writes"]


@pytest.mark.parametrize(
    "denied",
    [
        {("knowledge-management", "read"), ("knowledge-management", "write")},
        {("knowledge-management", "write")},
        {("knowledge-platform", "write")},
    ],
)
def test_library_lists_do_not_advertise_disabled_management(harness, denied):
    client, state = harness
    state["denied"] = denied
    for url, items in ((D + "/libraries", "items"), (D + "/spaces/tenant", "resources")):
        result = client.get(url, headers=A)
        assert result.status_code == 200
        assert result.json()["role"] == "viewer"
        assert result.json()[items][0]["operations"] == ["browse"]
    assert client.delete(DOC, headers=A).status_code == 403
    assert all(key == "synthetic-read" for _, _, key in state["calls"])


def registered_text_model(**overrides):
    return {
        **model_settings_fixture("KnowledgeQA"),
        "id": "text-new",
        "name": "registered",
        "tenant_id": 10000,
        "is_builtin": False,
        "source": "remote",
        "status": "active",
        **overrides,
    }


def test_draft_model_probe_without_allowlist_reuses_exact_weknora_connection(harness, monkeypatch):
    client, state = harness
    monkeypatch.delenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", raising=False)
    state["model_rows"] = [registered_text_model()]
    draft = {"modelName": "another-chat", "provider": "generic", "baseUrl": "https://model.invalid/v1", "apiKey": "draft-only-key"}
    result = client.post(D + "/models/tests/text", headers=A, json=draft)
    assert result.status_code == 200, result.text
    assert result.json()["available"] is True
    assert state["probes"] == [draft]
    assert state["calls"] == [
        ("GET", "/api/v1/models", "synthetic-admin"),
        ("POST", "/api/v1/initialization/remote/check", "synthetic-admin"),
    ]
    assert not state["writes"]


@pytest.mark.parametrize(
    "row,change",
    [
        ({}, {"baseUrl": "https://model.invalid/different-base"}),
        ({}, {"provider": "unrelated"}),
        ({"tenant_id": 10001}, {}),
        ({"is_builtin": True}, {}),
        ({"status": "inactive"}, {}),
        ({"type": "Embedding", "parameters": {"provider": "openai", "base_url": "https://model.invalid/v1"}}, {"provider": "openai"}),
    ],
)
def test_draft_model_probe_never_dials_an_unregistered_connection(harness, monkeypatch, row, change):
    client, state = harness
    monkeypatch.delenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", raising=False)
    state["model_rows"] = [registered_text_model(**row)]
    draft = {"modelName": "another-chat", "provider": "generic", "baseUrl": "https://model.invalid/v1", "apiKey": "draft-only", **change}
    result = client.post(D + "/models/tests/text", headers=A, json=draft)
    assert result.status_code == (403 if row.get("tenant_id") else 422)
    assert not state["probes"] and not state["saved_probes"]


def test_draft_model_probe_without_key_never_uses_inherited_operator_credentials(harness, monkeypatch):
    client, state = harness
    monkeypatch.delenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", raising=False)
    state["model_rows"] = [registered_text_model()]
    draft = {"modelName": "another-chat", "provider": "generic", "baseUrl": "https://model.invalid/v1"}
    result = client.post(D + "/models/tests/text", headers=A, json=draft)
    assert result.status_code == 422
    assert not state["probes"] and not state["saved_probes"]


@pytest.mark.parametrize("kind,model_type", [("text", "KnowledgeQA"), ("embedding", "Embedding"), ("rerank", "Rerank")])
def test_registered_generic_connection_supports_draft_tests_and_creates_for_all_three_types(harness, monkeypatch, kind, model_type):
    client, state = harness
    monkeypatch.delenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", raising=False)
    state["model_rows"] = [registered_text_model()]
    endpoint = "https://model.invalid/v1"
    draft = {"modelName": "new-model", "provider": "generic", "baseUrl": endpoint, "apiKey": "draft-fixture-only"}
    params = {"provider": "generic", "base_url": endpoint, "api_key": "draft-fixture-only"}
    if kind == "embedding":
        draft["dimension"] = 1024
        params["embedding_parameters"] = {"dimension": 1024}
    response = client.post(f"{D}/models/tests/{kind}", headers=A, json=draft)
    assert response.status_code == 200, response.text
    assert response.json()["available"] is True
    assert state["probes"] == [draft]
    assert not state["writes"]
    result = client.post(f"{D}/models", headers=A, json={"name": "new-model", "type": model_type, "source": "remote", "parameters": params})
    assert result.status_code == 201, result.text
    assert "draft-fixture-only" not in result.text
    if kind == "embedding":
        params["embedding_parameters"] = {"dimension": 1024, "supports_dimension_override": False, "truncate_prompt_tokens": 0}
    assert state["writes"][-1]["parameters"] == params


@pytest.mark.parametrize(
    "parameters",
    [
        {"provider": "generic", "base_url": "https://another.invalid/v1", "api_key": "draft"},
        {"provider": "generic", "base_url": "https://model.invalid/v2", "api_key": "draft"},
        {"provider": "unrelated", "base_url": "https://model.invalid/v1", "api_key": "draft"},
        {"provider": "generic", "base_url": "https://model.invalid/v1"},
    ],
)
def test_no_allowlist_create_keeps_unregistered_connections_and_inherited_keys_blocked(harness, monkeypatch, parameters):
    client, state = harness
    monkeypatch.delenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", raising=False)
    state["model_rows"] = [registered_text_model()]
    result = client.post(f"{D}/models", headers=A, json={"name": "new-model", "type": "KnowledgeQA", "source": "remote", "parameters": parameters})
    assert result.status_code == 422
    assert not state["writes"]
