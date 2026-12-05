import importlib
import json
import sqlite3

import pytest
import yaml
from test_postgres import database as database
from test_postgres import repo
from test_store import KEY


def legacy_files(tmp_path):
    configuration = tmp_path / "legacy.yaml"
    policy_path = tmp_path / "legacy.sqlite3"
    configuration.write_text(
        yaml.safe_dump(
            {
                "plugins": [
                    {
                        "name": "knowledge-platform",
                        "config": {
                            "connections": [
                                {
                                    "id": "wk-a",
                                    "provider": "weknora",
                                    "provider_config": {
                                        "connections": [
                                            {
                                                "id": "wk-a",
                                                "base_url": "http://weknora-api:8080",
                                                "tenant_id": "10000",
                                                "api_key_env": "WK_MANAGE",
                                                "grants": [{"user_id": "reader", "knowledge_base_ids": ["kb-a"], "operations": ["status", "cancel"]}],
                                            }
                                        ]
                                    },
                                    "resources": [{"base_id": "kb-a", "dataset_id": "wk1_a"}],
                                }
                            ]
                        },
                    }
                ]
            }
        )
    )
    with sqlite3.connect(policy_path) as connection:
        connection.execute("CREATE TABLE platform_policy (id integer, revision integer, data text)")
        data = {"spaces": {"ops": {"title": "Ops", "resources": [KEY], "members": {"reader": "viewer"}}}}
        connection.execute("INSERT INTO platform_policy VALUES (1, 4, ?)", (json.dumps(data),))
    return configuration, policy_path


def load():
    try:
        return importlib.import_module("deerflow_extension_knowledge_suite.platform.migrate_legacy")
    except ModuleNotFoundError as exc:
        if exc.name != "deerflow_extension_knowledge_suite.platform.migrate_legacy":
            raise
        pytest.fail("Read-only legacy migration is not implemented yet")


def test_dry_run_does_not_write_and_never_adds_browse(tmp_path, database):
    _, persistent = repo(database)
    configuration, policy = legacy_files(tmp_path)
    bytes_before = (configuration.read_bytes(), policy.read_bytes())
    result = load().convert(configuration, policy, {"wk-a": "WK_READ"})
    assert result.policy.spaces["ops"].title == "Ops"
    assert result.connections[0].read_api_key_env == "WK_READ"
    assert len(result.grants) == 1
    assert result.grants[0].operations == {"status"}
    assert persistent.read().revision == 0
    assert (configuration.read_bytes(), policy.read_bytes()) == bytes_before


def test_repeat_import_is_idempotent_and_changed_destination_is_not_overwritten(tmp_path, database):
    module, persistent = repo(database)
    migration = load()
    configuration, policy = legacy_files(tmp_path)
    result = migration.convert(configuration, policy, {"wk-a": "WK_READ"})
    assert migration.apply(database, result) == 1
    assert migration.apply(database, result) == 1
    snapshot = persistent.read().document
    snapshot["grants"] = []
    persistent.replace(snapshot, expected_revision=1)
    with pytest.raises(module.RevisionConflict):
        migration.apply(database, result)
    assert persistent.read().document["grants"] == []


def test_explicit_legacy_operation_ceilings_allow_new_browse_only_after_grant(tmp_path, database):
    from test_store import ADMIN, VIEWER

    from deerflow_extension_knowledge_suite.platform.store import Store

    repo(database)
    configuration, policy = legacy_files(tmp_path)
    config = yaml.safe_load(configuration.read_text())
    config["plugins"][0]["config"]["connections"][0]["resources"][0]["operations"] = ["status"]
    configuration.write_text(yaml.safe_dump(config))
    with sqlite3.connect(policy) as conn:
        snapshot = json.loads(conn.execute("SELECT data FROM platform_policy").fetchone()[0])
        snapshot["defaults"] = {"operations": ["status"]}
        snapshot["connections"] = {"wk-a": {"operations": ["status"]}}
        snapshot["spaces"]["ops"]["operations"] = ["status"]
        conn.execute("UPDATE platform_policy SET data = ?", (json.dumps(snapshot),))
    migration = load()
    initial = migration.convert(configuration, policy, {"wk-a": "WK_READ"})
    assert initial.grants[0].operations == {"status"}
    assert migration.apply(database, initial) == 1
    store = Store(database)
    with pytest.raises(PermissionError):
        store.admit(VIEWER, "ops", KEY, "browse")
    store.replace_grant(ADMIN, "ops", KEY, "reader", ["browse"], 1)
    assert store.admit(VIEWER, "ops", KEY, "browse")[0] == 2
