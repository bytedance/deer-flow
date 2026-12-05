from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_postgres import database as database
from test_postgres import repo

from deerflow_extension_knowledge_suite.platform.models import resource_key
from deerflow_extension_knowledge_suite.platform.store import Store

ADMIN = SimpleNamespace(user_id="operator", is_internal=False, is_admin=True)
VIEWER = SimpleNamespace(user_id="reader", is_internal=False, is_admin=False)
KEY = resource_key("weknora", "wk-a", "kb-a")
OTHER = resource_key("weknora", "wk-a", "kb-b")


def state():
    return {
        "connections": [
            {
                "id": "wk-a",
                "base_url": "http://weknora-api:8080",
                "tenant_id": "10000",
                "api_key_env": "WK_MANAGE",
                "read_api_key_env": "WK_READ",
                "resources": [
                    {"base_id": "kb-a", "dataset_id": "wk1_a", "title": "Operations"},
                    {"base_id": "kb-b", "dataset_id": "wk1_b", "title": "Private"},
                ],
            }
        ],
        "policy": {"spaces": {"ops": {"title": "Ops", "resources": [KEY, OTHER], "members": {"reader": "viewer", "operator": "manager"}}}},
        "grants": [{"space": "ops", "resource": KEY, "user_id": "reader", "operations": ["browse"]}],
    }


@pytest.fixture
def build_store(database):
    _, persistent = repo(database)
    persistent.replace(state(), expected_revision=0)
    return lambda: Store(database)


def test_title_and_library_scope_come_from_postgres(build_store):
    store = build_store()
    result = store.effective(VIEWER, "ops")
    assert result["revision"] == 1
    assert [(item["title"], item["resource_id"], item["operations"]) for item in result["resources"]] == [
        ("Operations", KEY, ["browse"]),
    ]
    with pytest.raises(PermissionError):
        store.admit(VIEWER, "ops", OTHER, "browse")
    with pytest.raises(PermissionError):
        store.admit(VIEWER, "ops", KEY, "upload")


def test_revoke_is_visible_without_restarting_store(build_store):
    store = build_store()
    old = store.admit(VIEWER, "ops", KEY, "browse")
    assert old[0] == 1
    assert store.replace_grant(ADMIN, "ops", KEY, "reader", [], 1)["revision"] == 2
    with pytest.raises(PermissionError):
        store.admit(VIEWER, "ops", KEY, "browse")


def test_nonadmin_cannot_write_grants_and_invalid_binding_is_rejected(build_store):
    store = build_store()
    with pytest.raises(PermissionError):
        store.replace_grant(VIEWER, "ops", KEY, "reader", ["browse"], 1)
    with pytest.raises(ValueError):
        store.replace_grant(ADMIN, "ops", KEY, "not-member", ["browse"], 1)
    with pytest.raises(ValueError):
        store.replace_grant(ADMIN, "ops", KEY, "reader", ["upload"], 1)
    assert store.effective(VIEWER, "ops")["revision"] == 1


def test_stored_credentials_and_factorys_are_not_admitted(build_store):
    store = build_store()
    _, persistent = repo_for_existing(store)
    forged = deepcopy(state())
    forged["connections"][0]["base_url"] = "http://user:secret@weknora-api:8080"
    persistent.replace(forged, expected_revision=1)
    from deerflow_extension_knowledge_suite.platform.postgres import StorageUnavailable

    with pytest.raises(StorageUnavailable):
        store.effective(VIEWER, "ops")


def repo_for_existing(store):
    from deerflow_extension_knowledge_suite.platform import postgres

    return postgres, store.state


def test_managed_tenant_rejects_same_read_and_write_credential_reference(build_store):
    from deerflow_extension_knowledge_suite.platform.postgres import StorageUnavailable

    store = build_store()
    state = store.state.read().document
    state["authorization_mode"] = "tenant_roles"
    state.pop("policy")
    state.pop("grants")
    conn = state["connections"][0]
    conn.pop("resources")
    conn.update(tenant_wide_access=True, management_enabled=True, read_api_key_env=conn["api_key_env"])
    store.state.replace(state, expected_revision=1)
    with pytest.raises(StorageUnavailable):
        store.tenant_connections()
