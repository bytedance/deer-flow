import copy

import pytest

from deerflow_extension_knowledge_suite.platform.models import DatabaseState

BASE = {
    "authorization_mode": "tenant_roles",
    "connections": [
        {
            "id": "wk",
            "provider": "weknora",
            "base_url": "http://weknora.test:8080/",
            "tenant_id": "10000",
            "read_api_key_env": "WK_READ",
            "api_key_env": "WK_MANAGE",
            "tenant_wide_access": True,
            "management_enabled": False,
        }
    ],
}


@pytest.mark.parametrize("legacy", ["grants", "spaces", "connection_policy", "resources", "operations", "tools"])
def test_tenant_state_rejects_legacy_per_account_or_per_library_configuration(legacy):
    state = copy.deepcopy(BASE)
    if legacy == "grants":
        state["grants"] = [
            {
                "space": "s",
                "resource": "kp1_" + "f" * 64,
                "user_id": "alice",
                "operations": ["browse"],
            }
        ]
    if legacy == "spaces":
        state["policy"] = {"spaces": {"s": {"title": "old space"}}}
    if legacy == "connection_policy":
        state["policy"] = {"connections": {"wk": {"operations": ["browse"]}}}
    if legacy == "resources":
        state["connections"][0]["resources"] = [{"base_id": "kb-a", "dataset_id": "wk1_a"}]
    if legacy in {"operations", "tools"}:
        state["policy"] = {"defaults": {legacy: ["browse"] if legacy == "operations" else ["knowledge_search"]}}
    with pytest.raises(ValueError, match="Tenant-role state"):
        DatabaseState.model_validate(state)


def test_tenant_state_needs_no_resources_and_supports_emergency_stop():
    snapshot = DatabaseState.model_validate({**BASE, "policy": {"defaults": {"enabled": False}}})
    assert snapshot.connections[0].resources == ()
    assert not snapshot.policy.defaults.enabled
    assert snapshot.model_dump(mode="json", exclude_unset=True) == {
        **BASE,
        "policy": {"defaults": {"enabled": False}},
    }


def test_tenant_state_rejects_duplicate_dynamic_connection_to_same_tenant():
    state = copy.deepcopy(BASE)
    state["connections"].append(
        {
            **state["connections"][0],
            "id": "second-name",
            "base_url": "http://Weknora.test:8080",
        }
    )
    with pytest.raises(ValueError, match="Duplicate tenant catalog"):
        DatabaseState.model_validate(state)
