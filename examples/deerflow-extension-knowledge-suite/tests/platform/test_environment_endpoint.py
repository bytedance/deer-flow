import asyncio
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest
from test_postgres import database as database
from test_postgres import repo

from deerflow_extension_knowledge_suite.management.contracts import ProcessingOptions
from deerflow_extension_knowledge_suite.platform.models import Connection, resource_key
from deerflow_extension_knowledge_suite.platform.postgres import StorageUnavailable
from deerflow_extension_knowledge_suite.platform.service import Platform
from deerflow_extension_knowledge_suite.platform.store import Store

ENV_ENDPOINT = {
    "id": "wk-preview",
    "tenant_id": "10000",
    "provider": "weknora",
    "endpoint_source": "environment",
    "tenant_wide_access": True,
    "management_enabled": False,
}
VIEWER = SimpleNamespace(user_id="preview-viewer", is_internal=False, is_admin=False)
ADMIN = SimpleNamespace(user_id="preview-operator", is_internal=False, is_admin=True)
EXPLICIT_ENDPOINT = {
    "id": "wk-other",
    "tenant_id": "20000",
    "provider": "weknora",
    "base_url": "https://external.invalid",
    "api_key_env": "WRITE_KEY_REF",
    "read_api_key_env": "READ_KEY_REF",
    "tenant_wide_access": True,
    "management_enabled": True,
}


def _seed(database, connections, *, mode="tenant_roles"):
    _, state = repo(database)
    doc = {"authorization_mode": mode, "connections": connections}
    state.replace(doc, expected_revision=0)
    return Store(database), doc


@pytest.fixture
def preview(database, monkeypatch):
    monkeypatch.setenv("WEKNORA_BASE_URL", "http://weknora.test:8080")
    monkeypatch.setenv("WEKNORA_RETRIEVE_KEY", "preview-test-retrieval-value")
    monkeypatch.delenv("WEKNORA_MANAGEMENT_KEY", raising=False)
    return _seed(database, [deepcopy(ENV_ENDPOINT)])


def test_resolution_keeps_runtime_read_only_and_never_persists_env_values(preview):
    store, persisted = preview
    (connection,) = store.tenant_connections()
    assert isinstance(connection, Connection)
    assert connection.id == "wk-preview"
    assert str(connection.base_url).rstrip("/") == "http://weknora.test:8080"
    assert connection.tenant_id == "10000"
    assert connection.read_api_key_env == "WEKNORA_RETRIEVE_KEY"
    assert connection.api_key_env is None and connection.management_enabled is False
    assert "preview-test-retrieval-value" not in repr(connection)
    scope = store.tenant_scope(VIEWER, "tenant")
    assert scope is not None
    assert scope[1] == (connection,)
    assert store.state.read().document == persisted


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tenant_wide_access", False),
        ("tenant_wide_access", 1),
        ("management_enabled", 0),
        ("base_url", "https://unexpected.invalid"),
        ("read_api_key_env", "UNEXPECTED_KEY_REF"),
        ("api_key_env", "UNEXPECTED_KEY_REF"),
        ("key", "unexpected-secret"),
        ("resources", []),
    ],
)
def test_persisted_env_endpoint_cannot_supply_addresses_or_credentials(database, field, value):
    row = {**ENV_ENDPOINT, field: value}
    store, _ = _seed(database, [row])
    with pytest.raises(StorageUnavailable, match="Invalid knowledge platform snapshot"):
        store.tenant_connections()


def test_environment_endpoint_requires_one_connection_and_tenant_role_mode(database):
    store, _ = _seed(database, [ENV_ENDPOINT, EXPLICIT_ENDPOINT])
    with pytest.raises(StorageUnavailable, match="Invalid knowledge platform snapshot"):
        store.tenant_connections()
    store.state.replace({"authorization_mode": "explicit", "connections": [ENV_ENDPOINT]}, expected_revision=1)
    with pytest.raises(StorageUnavailable, match="Invalid knowledge platform snapshot"):
        store.tenant_connections()


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("WEKNORA_BASE_URL", None),
        ("WEKNORA_BASE_URL", "ssh://weknora.test"),
        ("WEKNORA_BASE_URL", "http://user:password@weknora.test"),
        ("WEKNORA_BASE_URL", "http://weknora.test/path"),
        ("WEKNORA_BASE_URL", "http://weknora.test/?token=sensitive-fixture"),
        ("WEKNORA_BASE_URL", "http://weknora.test/#sensitive-fixture"),
        ("WEKNORA_BASE_URL", "http://weknora.test\n"),
        ("WEKNORA_RETRIEVE_KEY", None),
        ("WEKNORA_RETRIEVE_KEY", "line-one\nline-two"),
        ("WEKNORA_RETRIEVE_KEY", "   "),
    ],
)
def test_bad_env_is_sanitized_and_blocks_before_provider_http(preview, monkeypatch, variable, value):
    store, _ = preview
    monkeypatch.delenv(variable)
    if value is not None:
        monkeypatch.setenv(variable, value)
    monkeypatch.setenv("WK_READ", "never-fall-back")
    requests = []

    def remote(request):
        requests.append(request)
        return httpx.Response(200, json={"success": True, "data": []})

    platform = Platform(store, transport=httpx.MockTransport(remote))
    with pytest.raises(StorageUnavailable, match="Environment-backed WeKnora connection unavailable") as exc:
        asyncio.run(platform.effective(VIEWER, "tenant"))
    assert requests == []
    for sensitive in ("sensitive-fixture", "password", "line-one", "never-fall-back"):
        assert sensitive not in str(exc.value)


def test_admin_wire_uses_only_fixed_read_key_and_denies_management(preview):
    store, _ = preview
    requests = []

    def remote(request):
        assert request.method == "GET"
        assert request.url.host == "weknora.test"
        assert request.headers["x-api-key"] == "preview-test-retrieval-value"
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": [
                    {"id": "preview-base", "name": "Fixtures", "tenant_id": "10000"},
                ],
            },
        )

    platform = Platform(store, transport=httpx.MockTransport(remote))
    effective = asyncio.run(platform.effective(ADMIN, "tenant"))
    assert effective["resources"][0]["operations"] == ["browse"]
    with pytest.raises(PermissionError):
        asyncio.run(platform.invoke(ADMIN, "tenant", resource_key("weknora", "wk-preview", "preview-base"), "upload"))
    assert len(requests) == 2


def test_existing_explicit_endpoint_ignores_fixed_preview_env(database, monkeypatch):
    monkeypatch.delenv("WEKNORA_BASE_URL", raising=False)
    monkeypatch.delenv("WEKNORA_RETRIEVE_KEY", raising=False)
    store, previous = _seed(database, [EXPLICIT_ENDPOINT])
    (connection,) = store.tenant_connections()
    assert str(connection.base_url).rstrip("/") == EXPLICIT_ENDPOINT["base_url"]
    assert connection.api_key_env == EXPLICIT_ENDPOINT["api_key_env"]
    assert connection.read_api_key_env == EXPLICIT_ENDPOINT["read_api_key_env"]
    assert connection.management_enabled
    assert store.state.read().document == previous


READ_VALUE = "preview-test-retrieval-value"
MANAGE_VALUE = "preview-test-management-value"
PREVIEW_BASE = "preview-base"
PREVIEW_DOCUMENT = "preview-document"
PREVIEW_RESOURCE = resource_key("weknora", "wk-preview", PREVIEW_BASE)


@pytest.fixture
def managed_preview(preview, monkeypatch):
    store, persisted = preview
    persisted["connections"][0]["management_enabled"] = True
    store.state.replace(persisted, expected_revision=1)
    monkeypatch.setenv("WEKNORA_MANAGEMENT_KEY", MANAGE_VALUE)
    return store, persisted


def test_managed_environment_resolves_fixed_distinct_refs_without_persisting_them(managed_preview):
    store, persisted = managed_preview
    (connection,) = store.tenant_connections()
    assert connection.read_api_key_env == "WEKNORA_RETRIEVE_KEY"
    assert connection.api_key_env == "WEKNORA_MANAGEMENT_KEY"
    assert connection.management_enabled is True
    assert store.state.read().document == persisted
    serialized = connection.model_dump_json()
    for forbidden in ("weknora.test", "WEKNORA_RETRIEVE_KEY", "WEKNORA_MANAGEMENT_KEY", READ_VALUE, MANAGE_VALUE):
        assert forbidden not in serialized


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("WEKNORA_MANAGEMENT_KEY", None),
        ("WEKNORA_MANAGEMENT_KEY", "   "),
        ("WEKNORA_MANAGEMENT_KEY", "malformed\nmanager"),
        ("WEKNORA_MANAGEMENT_KEY", READ_VALUE),
        ("WEKNORA_RETRIEVE_KEY", None),
    ],
)
def test_managed_environment_fails_closed_with_missing_invalid_or_equal_keys(managed_preview, monkeypatch, variable, value):
    store, _ = managed_preview
    monkeypatch.delenv(variable)
    if value is not None:
        monkeypatch.setenv(variable, value)
    monkeypatch.setenv("WK_MANAGE", "unrelated-fallback")
    requests = []
    platform = Platform(store, transport=httpx.MockTransport(lambda request: requests.append(request)))
    with pytest.raises(StorageUnavailable, match="Environment-backed WeKnora connection unavailable") as error:
        asyncio.run(platform.effective(ADMIN, "tenant"))
    assert requests == []
    for forbidden in (READ_VALUE, MANAGE_VALUE, "malformed", "unrelated-fallback"):
        assert forbidden not in str(error.value)


def test_read_only_mode_ignores_even_an_invalid_management_key(preview, monkeypatch):
    store, _ = preview
    monkeypatch.setenv("WEKNORA_MANAGEMENT_KEY", "invalid\nmanager")
    (connection,) = store.tenant_connections()
    assert connection.api_key_env is None
    assert connection.management_enabled is False


def test_ordinary_user_cannot_attempt_document_mutation(managed_preview):
    store, _ = managed_preview
    requests = []
    platform = Platform(store, transport=httpx.MockTransport(lambda request: requests.append(request)))
    with pytest.raises(PermissionError):
        asyncio.run(platform.invoke(VIEWER, "tenant", PREVIEW_RESOURCE, "reprocess", ProcessingOptions(), document=PREVIEW_DOCUMENT))
    assert requests == []


def _managed_upstream(request, exchanges, *, base_id=PREVIEW_BASE):
    method, path = request.method, request.url.path
    exchanges.append((method, path))
    if (method, path) == ("GET", "/api/v1/knowledge-bases"):
        assert request.headers["x-api-key"] == READ_VALUE
        data = [{"id": base_id, "name": "Preview fixtures", "tenant_id": "10000"}]
    elif (method, path) == ("GET", f"/api/v1/knowledge-bases/{base_id}/knowledge"):
        assert request.headers["x-api-key"] == READ_VALUE
        data = [{"id": PREVIEW_DOCUMENT, "knowledge_base_id": base_id, "tenant_id": "10000", "title": "Fixture", "parse_status": "completed"}]
    elif (method, path) == ("GET", f"/api/v1/knowledge-bases/{base_id}"):
        assert request.headers["x-api-key"] == MANAGE_VALUE
        data = {"id": base_id, "capabilities": {}}
    elif (method, path) in {
        ("GET", f"/api/v1/knowledge/{PREVIEW_DOCUMENT}"),
        ("POST", f"/api/v1/knowledge/{PREVIEW_DOCUMENT}/reparse"),
    }:
        assert request.headers["x-api-key"] == MANAGE_VALUE
        data = {"id": PREVIEW_DOCUMENT, "knowledge_base_id": base_id, "parse_status": "pending"}
    else:
        pytest.fail(f"Unexpected provider route: {method} {path}")
    return httpx.Response(200, json={"success": True, "data": data, "total": 1, "page": 1, "page_size": 20})


def test_managed_environment_admin_browse_uses_read_key_and_reparse_uses_management_key(managed_preview):
    store, _ = managed_preview
    exchanges = []
    platform = Platform(store, transport=httpx.MockTransport(lambda request: _managed_upstream(request, exchanges)))
    response = asyncio.run(platform.documents(ADMIN, "tenant", PREVIEW_RESOURCE, 1, 20))
    assert [item["id"] for item in response["items"]] == [PREVIEW_DOCUMENT]
    assert exchanges == [
        ("GET", "/api/v1/knowledge-bases"),
        ("GET", f"/api/v1/knowledge-bases/{PREVIEW_BASE}/knowledge"),
    ]
    exchanges.clear()
    result = asyncio.run(platform.invoke(ADMIN, "tenant", PREVIEW_RESOURCE, "reprocess", ProcessingOptions(), document=PREVIEW_DOCUMENT))
    assert result.document_id == PREVIEW_DOCUMENT
    assert exchanges[-1] == ("POST", f"/api/v1/knowledge/{PREVIEW_DOCUMENT}/reparse")


def test_environment_never_advertises_or_attempts_url_ingestion(managed_preview):
    store, _ = managed_preview
    exchanges = []
    platform = Platform(store, transport=httpx.MockTransport(lambda request: _managed_upstream(request, exchanges)))
    directory = asyncio.run(platform.effective(ADMIN, "tenant"))
    assert "url" not in directory["resources"][0]["operations"]
    assert "manual" in directory["resources"][0]["operations"]
    caps = asyncio.run(platform.invoke(ADMIN, "tenant", PREVIEW_RESOURCE, "capabilities"))
    assert "url" not in caps.operations
    with pytest.raises(PermissionError):
        asyncio.run(platform.invoke(ADMIN, "tenant", PREVIEW_RESOURCE, "url"))
    assert all(method == "GET" for method, _ in exchanges)


def test_explicit_managed_endpoint_keeps_url_operation(database, monkeypatch):
    row = {**EXPLICIT_ENDPOINT, "tenant_id": "10000"}
    store, _ = _seed(database, [row])
    monkeypatch.setenv("READ_KEY_REF", READ_VALUE)
    monkeypatch.setenv("WRITE_KEY_REF", MANAGE_VALUE)
    exchanges = []
    platform = Platform(store, transport=httpx.MockTransport(lambda request: _managed_upstream(request, exchanges)))
    directory = asyncio.run(platform.effective(ADMIN, "tenant"))
    assert "url" in directory["resources"][0]["operations"]
