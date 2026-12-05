import asyncio
import json

import httpx
import pytest

from deerflow_extension_knowledge_suite.management.administration import WeKnoraAdministration
from deerflow_extension_knowledge_suite.management.contracts import ManagementCredentialUnavailable


def run(adapter, action, **kwargs):
    return asyncio.run(adapter.execute(action, **kwargs))


def response(data=None, status=200):
    return httpx.Response(status, json={"success": True, "data": data})


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("WK_R_TEST", "fake-read-key-123")
    monkeypatch.setenv("WK_M_TEST", "fake-manager-key-123")
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://provider.example")
    seen = []

    def factory(answer):
        def handler(req):
            seen.append(req)
            return answer(req) if callable(answer) else answer

        return WeKnoraAdministration("http://mock-weknora", "10000", "WK_R_TEST", "WK_M_TEST", transport=httpx.MockTransport(handler))

    return factory, seen


@pytest.mark.parametrize(
    ("action", "kwargs", "method", "path", "key", "reply"),
    [
        ("library_get", {"kb": "kb-1"}, "GET", "/knowledge-bases/kb-1", "read", {"id": "kb-1", "tenant_id": 10000}),
        ("library_create", {"data": {"name": "Library", "type": "document", "summary_model_id": "m", "embedding_model_id": "e"}}, "POST", "/knowledge-bases", "manager", {"id": "kb-1", "tenant_id": 10000}),
        ("library_update", {"kb": "kb-1", "data": {"name": "Library", "description": "kept"}}, "PUT", "/knowledge-bases/kb-1", "manager", {"id": "kb-1"}),
        ("library_delete", {"kb": "kb-1"}, "DELETE", "/knowledge-bases/kb-1", "manager", None),
        ("settings_get", {"kb": "kb-1"}, "GET", "/initialization/config/kb-1", "read", {"hasFiles": True}),
        ("settings_update", {"kb": "kb-1", "data": {"llmModelId": "m", "documentSplitting": {"chunkSize": 300}}}, "PUT", "/initialization/config/kb-1", "manager", None),
        ("document_get", {"kb": "kb-1", "doc": "d1"}, "GET", "/knowledge/d1", "read", {"id": "d1", "knowledge_base_id": "kb-1", "tenant_id": 10000}),
        ("document_delete", {"kb": "kb-1", "doc": "d1"}, "DELETE", "/knowledge/d1", "manager", {"task_id": "a-delete-task"}),
        ("document_stages", {"kb": "kb-1", "doc": "d1", "params": {"attempt": 2}}, "GET", "/knowledge/d1/stages", "read", {"knowledge_id": "d1"}),
        ("document_update", {"kb": "kb-1", "doc": "d1", "data": {"title": "new"}}, "PUT", "/knowledge/d1", "manager", {"id": "d1", "knowledge_base_id": "kb-1"}),
        ("document_update_manual", {"kb": "kb-1", "doc": "d1", "data": {"content": "part", "status": "draft"}}, "PUT", "/knowledge/manual/d1", "manager", {"id": "d1", "knowledge_base_id": "kb-1"}),
        ("tag_list", {"kb": "kb-1"}, "GET", "/knowledge-bases/kb-1/tags", "read", {"data": [], "total": 0, "page": 1, "page_size": 1000}),
        ("tag_create", {"kb": "kb-1", "data": {"name": "tag"}}, "POST", "/knowledge-bases/kb-1/tags", "manager", {"id": "tag1"}),
        ("tag_update", {"kb": "kb-1", "tag": "42", "data": {"name": "tag"}}, "PUT", "/knowledge-bases/kb-1/tags/42", "manager", {"id": "tag1"}),
        ("tag_delete", {"kb": "kb-1", "tag": "42"}, "DELETE", "/knowledge-bases/kb-1/tags/42", "manager", None),
        ("document_tags_update", {"kb": "kb-1", "doc": "d1", "data": {"updates": {"d1": ["t1"]}}}, "PUT", "/knowledge/tags", "manager", None),
        ("models_list", {}, "GET", "/models", "manager", []),
        ("model_get", {"model": "model1"}, "GET", "/models/model1", "manager", {"id": "model1"}),
        ("model_create", {"data": {"name": "demo", "type": "KnowledgeQA", "source": "remote", "parameters": {"base_url": "https://provider.example/v1"}}}, "POST", "/models", "manager", {"id": "model1"}),
        ("model_delete", {"model": "model1"}, "DELETE", "/models/model1", "manager", None),
        ("model_providers", {}, "GET", "/models/providers", "manager", []),
        ("model_catalog_resolve", {"data": {"provider": "openai", "model_name": "demo"}}, "POST", "/models/catalog/resolve", "manager", {}),
        ("model_test_text", {"data": {"modelName": "demo", "baseUrl": "https://provider.example/v1"}}, "POST", "/initialization/remote/check", "manager", {"available": True}),
        ("model_test_embedding", {"data": {"modelName": "demo", "source": "remote", "baseUrl": "https://provider.example/v1"}}, "POST", "/initialization/embedding/test", "manager", {"available": True, "dimension": 1024}),
        ("model_test_rerank", {"data": {"modelName": "demo", "baseUrl": "https://provider.example/v1"}}, "POST", "/initialization/rerank/check", "manager", {"available": True}),
        ("model_credentials_set", {"model": "model1", "data": {"api_key": "new-provider-only"}}, "PUT", "/models/model1/credentials", "manager", {"fields": {}}),
        ("model_credentials_clear", {"model": "model1", "field": "app_secret"}, "DELETE", "/models/model1/credentials/app_secret", "manager", None),
    ],
)
def test_each_operation_uses_only_its_fixed_route_and_key(setup, action, kwargs, method, path, key, reply):
    factory, seen = setup

    def answer(req):
        if action == "model_credentials_set" and req.method == "GET":
            return response({"id": "model1", "tenant_id": 10000, "source": "remote", "parameters": {"base_url": "https://provider.example/v1"}})
        return response(reply) if action != "model_credentials_clear" else httpx.Response(204)

    result = run(factory(answer), action, **kwargs)
    assert isinstance(result, (list, dict))
    if action == "model_credentials_set":
        assert len(seen) == 2 and seen[0].url.path == "/api/v1/models/model1"
        assert seen[0].headers["x-api-key"] == "fake-manager-key-123"
    else:
        assert len(seen) == 1
    req = seen[-1]
    assert req.method == method and req.url.path == "/api/v1" + path
    assert req.headers["x-api-key"] == "fake-" + key + "-key-123"
    assert req.headers["x-tenant-id"] == "10000"
    if action == "document_tags_update":
        assert json.loads(req.content) == {"kb_id": "kb-1", "updates": {"d1": ["t1"]}}


@pytest.mark.parametrize(
    ("action", "kwargs"),
    [
        ("excluded", {}),
        ("document_get", {"kb": "kb1", "doc": "batch"}),
        ("document_get", {"kb": "kb1", "doc": "search"}),
        ("document_get", {"kb": "kb1", "doc": "%2e%2e"}),
        ("model_credentials_clear", {"model": "m", "field": "custom_headers"}),
        ("tag_delete", {"kb": "kb1", "tag": "2", "params": {"force": "true"}}),
        ("document_stages", {"kb": "kb1", "doc": "d1", "params": {"attempt": True}}),
        ("library_update", {"kb": "kb1", "data": {"name": "n", "description": "d", "config": {"wiki_config": {}}}}),
        ("document_tags_update", {"kb": "kb1", "doc": "d1", "data": {"updates": {"wrong-doc": ["t1"]}}}),
        ("model_test_text", {"data": {"modelName": "m", "baseUrl": "http://unapproved.invalid/v1"}}),
        ("model_test_text", {"data": {"modelName": "m", "baseUrl": "https://provider.example@unapproved.invalid/v1"}}),
        ("model_test_text", {"data": {"modelName": "m", "baseUrl": "https://provider.example/v1", "modelId": "uses-saved-secret"}}),
        ("model_update", {"model": "m", "data": {"parameters": {"custom_headers": {"Host": "unapproved.invalid"}}}}),
    ],
)
def test_unsafe_input_is_rejected_before_http(setup, action, kwargs):
    factory, seen = setup
    with pytest.raises(ValueError):
        run(factory(response()), action, **kwargs)
    assert seen == []


def test_get_return_validates_tenant_and_parent_against_provider(setup):
    factory, _ = setup
    with pytest.raises(PermissionError):
        run(factory(response({"id": "d1", "knowledge_base_id": "kb-other", "tenant_id": 10000})), "document_get", kb="kb1", doc="d1")
    with pytest.raises(PermissionError):
        run(factory(response({"id": "kb1", "tenant_id": 99333})), "library_get", kb="kb1")


def test_response_secret_and_trace_dtos(setup):
    factory, _ = setup
    result = run(
        factory(
            response(
                {
                    "id": "m",
                    "tenant_id": 10000,
                    "name": "demo",
                    "parameters": {"api_key": "echoed-credential", "app_secret": "other-secret", "provider": "generic", "custom_headers": {"x-api-key": "secret"}},
                    "credentials": {"api_key": {"configured": True, "secret": "echoed-credential"}, "unexpected": {"configured": True}},
                }
            )
        ),
        "model_get",
        model="m",
    )
    assert result["parameters"] == {"provider": "generic"}
    assert result["credentials"] == {"api_key": {"configured": True}}
    result = run(
        factory(
            response(
                {
                    "knowledge_id": "d1",
                    "parse_status": "failed",
                    "trace": {"name": "root", "input": {"key": "private"}, "children": [{"name": "parse", "status": "failed", "output": "private", "langfuse_trace_id": "private"}]},
                    "last_error": {"message": "private", "code": "parse_failed"},
                }
            )
        ),
        "document_stages",
        kb="kb1",
        doc="d1",
    )
    assert "private" not in json.dumps(result)
    assert result["trace"]["children"][0]["status"] == "failed"


def test_original_and_replacement_origins_do_not_share_stored_credentials(setup, monkeypatch):
    factory, seen = setup
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://provider.example,https://future.example")

    def answer(req):
        return response({"id": "m", "tenant_id": 10000, "type": "KnowledgeQA", "source": "remote", "name": "old", "parameters": {"base_url": "https://provider.example/v1", "provider": "openai", "api_key": "old-secret"}})

    adapter = factory(answer)
    with pytest.raises(ValueError, match="new model"):
        run(adapter, "model_update", model="m", data={"parameters": {"base_url": "https://future.example/v1"}})
    assert [req.method for req in seen] == ["GET"]


def test_model_same_origin_update_preserves_current_nonsecret_fields(setup):
    factory, seen = setup

    def answer(req):
        return response(
            {"id": "m", "tenant_id": 10000, "type": "KnowledgeQA", "source": "remote", "name": "old", "description": "keep", "parameters": {"base_url": "https://provider.example/v1", "provider": "openai", "api_key": "old-secret"}}
        )

    run(factory(answer), "model_update", model="m", data={"display_name": "Friendly"})
    assert [req.method for req in seen] == ["GET", "PUT"]
    outgoing = json.loads(seen[-1].content)
    assert outgoing["name"] == "old" and outgoing["description"] == "keep"
    assert outgoing["parameters"]["provider"] == "openai" and "old-secret" not in seen[-1].content.decode()


def test_bad_credential_redirect_and_upstream_error_are_closed(setup, monkeypatch):
    factory, seen = setup
    with pytest.raises(RuntimeError) as caught:
        run(factory(httpx.Response(302, headers={"Location": "https://private-host.example"})), "library_get", kb="kb1")
    assert "private-host" not in str(caught.value)
    assert len(seen) == 1
    with pytest.raises(PermissionError) as caught:
        run(factory(httpx.Response(403, json={"error": "sealed-secret"})), "library_get", kb="kb1")
    assert "sealed-secret" not in str(caught.value)
    monkeypatch.delenv("WK_M_TEST")
    with pytest.raises(ManagementCredentialUnavailable):
        run(factory(response()), "models_list")
    assert len(seen) == 2


def test_documents_list_only_needs_read_key_and_bounds_queries_and_projection(setup, monkeypatch):
    factory, seen = setup
    monkeypatch.delenv("WK_M_TEST")
    reply = httpx.Response(
        200,
        json={
            "success": True,
            "page": 2,
            "page_size": 20,
            "total": 21,
            "data": [
                {
                    "id": "d1",
                    "knowledge_base_id": "kb1",
                    "tenant_id": 10000,
                    "title": "Document",
                    "parse_status": "completed",
                    "file_type": "pdf",
                    "metadata": {"content": "not catalog data"},
                }
            ],
        },
    )
    result = run(
        factory(reply),
        "documents_list",
        kb="kb1",
        params={
            "page": 2,
            "keyword": "some text",
            "file_type": "pdf",
            "tag_ids": ["t1", "t2"],
            "sort_by": "file_name",
            "sort_order": "asc",
        },
    )
    assert result["total"] == 21 and result["items"][0]["status"] == "completed"
    assert "metadata" not in result["items"][0]
    assert seen[0].headers["x-api-key"] == "fake-read-key-123"
    assert dict(seen[0].url.params) == {"page": "2", "page_size": "20", "keyword": "some text", "file_type": "pdf", "tag_ids": "t1,t2", "sort_by": "file_name", "sort_order": "asc"}
    with pytest.raises(ValueError):
        run(factory(reply), "documents_list", kb="kb1", params={"agent_id": "excluded"})
    assert len(seen) == 1


def test_nested_tag_page_retains_usage_and_rejects_truncated_count(setup):
    factory, seen = setup
    row = {"id": "t1", "seq_id": 9, "knowledge_base_id": "kb1", "tenant_id": 10000, "name": "Tag", "knowledge_count": 3, "chunk_count": 1}
    blob = {"page": 1, "page_size": 1000, "total": 1, "data": [row]}
    assert run(factory(response(blob)), "tag_list", kb="kb1") == [row]
    assert dict(seen[0].url.params) == {"page": "1", "page_size": "1000"}
    blob["total"] = 1001
    with pytest.raises(RuntimeError, match="incomplete"):
        run(factory(response(blob)), "tag_list", kb="kb1")


def test_model_scope_and_provider_secrets_are_never_resent(setup):
    factory, seen = setup
    with pytest.raises(ValueError):
        run(
            factory(response()),
            "model_create",
            data={
                "source": "local",
                "name": "excluded-download",
                "type": "KnowledgeQA",
                "parameters": {},
            },
        )
    with pytest.raises(ValueError):
        run(factory(response()), "model_test_text", data={"modelName": "model", "baseUrl": "https://sub.provider.example"})
    assert seen == []
    result = run(
        factory(response({"available": True, "message": "echo-provider-token"})),
        "model_test_text",
        data={
            "modelName": "model",
            "baseUrl": "https://provider.example/v1",
            "apiKey": "echo-provider-token",
        },
    )
    assert result == {"available": True, "message": "Connection available"}
    assert json.loads(seen[0].content)["apiKey"] == "echo-provider-token"


def test_model_in_use_native_400_keeps_bounded_result_and_no_internal_error(setup):
    factory, _ = setup
    error = httpx.Response(
        400,
        json={
            "success": False,
            "error": {
                "code": 2300,
                "message": "private diagnostic",
                "details": {
                    "knowledge_bases": [{"id": "kb1", "name": "Library", "bindings": ["embedding_model"], "secret": "private"}],
                    "agents": [],
                    "long_term_memory": {"bindings": []},
                    "knowledge_base_total": 1,
                    "agent_total": 0,
                },
            },
        },
    )
    with pytest.raises(FileExistsError) as caught:
        run(factory(error), "model_delete", model="m")
    assert caught.value.details == {
        "knowledge_bases": [{"id": "kb1", "name": "Library", "bindings": ["embedding_model"]}],
        "agents": [],
        "long_term_memory": {"bindings": []},
        "knowledge_base_total": 1,
        "agent_total": 0,
    }
    assert "private" not in str(caught.value)


def test_saved_model_api_key_can_be_replaced_without_manual_origins(setup, monkeypatch):
    factory, seen = setup
    monkeypatch.delenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", raising=False)
    row = {"id": "m", "tenant_id": 10000, "source": "remote", "is_builtin": False,
           "parameters": {"base_url": "https://provider.example/v1", "provider": "generic"}}

    def answer(req):
        if req.method == "GET":
            return response(row)
        return response({"fields": {"api_key": {"configured": True}}})

    result = run(factory(answer), "model_credentials_set", model="m", data={"api_key": "synthetic-replacement"})
    assert result == {"fields": {"api_key": {"configured": True}}}
    assert [(req.method, req.url.path) for req in seen] == [
        ("GET", "/api/v1/models/m"), ("PUT", "/api/v1/models/m/credentials"),
    ]
    assert json.loads(seen[-1].content) == {"api_key": "synthetic-replacement"}
    assert "synthetic-replacement" not in json.dumps(result)
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://other.example")
    with pytest.raises(ValueError, match="not approved"):
        run(factory(answer), "model_credentials_set", model="m", data={"api_key": "unwritten"})
    assert [req.method for req in seen] == ["GET", "PUT", "GET"]


def test_setting_and_testing_never_send_weknora_keys_as_provider_credentials(setup):
    factory, seen = setup
    with pytest.raises(ValueError, match="service credentials"):
        run(
            factory(response()),
            "model_test_text",
            data={
                "modelName": "m",
                "baseUrl": "https://provider.example/v1",
                "apiKey": "fake-manager-key-123",
            },
        )
    assert seen == []


def test_model_update_with_unroundtrippable_existing_configuration_is_refused(setup):
    factory, seen = setup

    def answer(req):
        return response({"id": "m", "tenant_id": 10000, "type": "KnowledgeQA", "source": "remote", "name": "old", "parameters": {"base_url": "https://provider.example/v1", "provider": "openai", "custom_headers": {"x-private": "private"}}})

    with pytest.raises(ValueError, match="advanced configuration"):
        run(factory(answer), "model_update", model="m", data={"display_name": "Friendly"})
    assert [req.method for req in seen] == ["GET"]


def test_open_model_dto_with_missing_tenant_does_not_allow_document_catalog(setup):
    factory, _ = setup
    reply = httpx.Response(200, json={"success": True, "page": 1, "page_size": 20, "total": 1, "data": [{"id": "d1", "knowledge_base_id": "kb1", "title": "Unchecked"}]})
    with pytest.raises(PermissionError):
        run(factory(reply), "documents_list", kb="kb1")


def test_partial_embedding_edit_preserves_other_vendor_parameters(setup):
    factory, seen = setup

    def answer(req):
        return response(
            {
                "id": "e",
                "tenant_id": 10000,
                "type": "Embedding",
                "source": "remote",
                "name": "embed",
                "parameters": {"base_url": "https://provider.example/v1", "provider": "generic", "embedding_parameters": {"dimension": 768, "truncate_prompt_tokens": 1024, "supports_dimension_override": True}},
            }
        )

    run(factory(answer), "model_update", model="e", data={"parameters": {"embedding_parameters": {"dimension": 1024}}})
    assert json.loads(seen[-1].content)["parameters"]["embedding_parameters"] == {
        "dimension": 1024,
        "truncate_prompt_tokens": 1024,
        "supports_dimension_override": True,
    }


@pytest.mark.parametrize(
    "body",
    [
        {"provider": "weknoracloud", "baseUrl": "https://provider.example/v1", "modelName": "m"},
        {"baseUrl": "https://weknora.weixin.qq.com", "modelName": "m"},
    ],
)
def test_platform_managed_vendor_does_not_use_upstream_tenant_credential_fallback(setup, monkeypatch, body):
    factory, seen = setup
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://provider.example,https://weknora.weixin.qq.com")
    with pytest.raises(ValueError, match="managed provider"):
        run(factory(response()), "model_test_text", data=body)
    assert seen == []
