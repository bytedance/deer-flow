import importlib
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict


@pytest.fixture
def database():
    dsn = os.getenv("RANGE_KNOWLEDGE_TEST_DSN")
    if os.getenv("KNOWLEDGE_SUITE_ISOLATED_TEST") != "1" or not dsn:
        pytest.skip("PostgreSQL integration requires tests/run-isolated.sh")
    if not conninfo_to_dict(dsn).get("dbname", "").startswith("rk_test_"):
        pytest.fail("Refusing to reset a database without the disposable rk_test_ prefix")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS knowledge_platform CASCADE")
    return dsn


def migration(name):
    module = importlib.import_module("deerflow_extension_knowledge_suite.platform.postgres")
    path = Path(module.__file__).with_name("migrations") / name
    assert path.is_file(), f"Missing packaged migration: {name}"
    return path.read_text()


def repo(dsn):
    module = importlib.import_module("deerflow_extension_knowledge_suite.platform.postgres")
    with psycopg.connect(dsn) as conn:
        conn.execute(migration("001_initial.sql"))
    return module, module.PostgresState(dsn)


def _table_names(conn):
    return [row[0] for row in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'knowledge_platform' ORDER BY tablename")]


def test_migration_directory_packages_initial_sql_connection_helpers_and_guide():
    module = importlib.import_module("deerflow_extension_knowledge_suite.platform.postgres")
    directory = Path(module.__file__).with_name("migrations")
    assert sorted(path.name for path in directory.glob("*.sql")) == ["001_initial.sql", "replace-weknora-connection.sql", "seed-weknora-connection.sql"]
    assert (directory / "postgresql.md").is_file()


def test_fresh_schema_has_a_single_state_table_and_tenant_seed(database):
    _, store = repo(database)
    with psycopg.connect(database) as conn:
        assert _table_names(conn) == ["state"]
    initial = store.read()
    assert initial.revision == 0
    assert initial.document == {"authorization_mode": "tenant_roles", "connections": []}


def test_reopen_retains_state_and_reapplying_baseline_does_not_reset_it(database):
    _, first = repo(database)
    initial = first.read()
    state = {"authorization_mode": "tenant_roles", "connections": [{"id": "weknora"}]}
    assert first.replace(state, expected_revision=initial.revision) == 1
    _, second = repo(database)
    reopened = second.read()
    assert reopened.revision == 1
    assert reopened.document == state


def test_stale_revision_rejected(database):
    module, state = repo(database)
    state.replace({"connections": [{"id": "new"}]}, expected_revision=0)
    with pytest.raises(module.RevisionConflict):
        state.replace({"connections": [{"id": "stale"}]}, expected_revision=0)
    assert state.read().revision == 1
    assert state.read().document["connections"] == [{"id": "new"}]


def test_concurrent_compare_and_swap_has_one_winner(database):
    module, state = repo(database)
    rendezvous = Barrier(2)

    def update(value):
        rendezvous.wait(timeout=8)
        try:
            return value, state.replace({"connections": [{"id": value}]}, expected_revision=0)
        except module.RevisionConflict:
            return value, None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = dict(pool.map(update, ("first", "second")))
    winner = [name for name, revision in outcomes.items() if revision == 1]
    assert len(winner) == 1
    assert list(outcomes.values()).count(None) == 1
    assert state.read().document == {"connections": [{"id": winner[0]}]}


def test_runtime_role_can_replace_without_schema_ddl_privileges(database):
    module, _ = repo(database)
    with psycopg.connect(database) as conn:
        conn.execute("CREATE ROLE rk_state_runtime LOGIN PASSWORD 'runtime_only_test'")
        conn.execute("GRANT USAGE ON SCHEMA knowledge_platform TO rk_state_runtime")
        conn.execute("GRANT SELECT, UPDATE ON knowledge_platform.state TO rk_state_runtime")
    owner = urlsplit(database)
    runtime_dsn = urlunsplit(owner._replace(netloc=f"rk_state_runtime:runtime_only_test@{owner.netloc.rsplit('@', 1)[-1]}"))
    runtime = module.PostgresState(runtime_dsn)
    assert runtime.read().revision == 0
    assert runtime.replace({"connections": []}, expected_revision=0) == 1
    with pytest.raises(psycopg.errors.InsufficientPrivilege), psycopg.connect(runtime_dsn) as conn:
        conn.execute("CREATE TABLE knowledge_platform.runtime_must_not_create (id bigint PRIMARY KEY)")


def _refresh_weknora(conn, tenant_id, base_url):
    # The installer uses psql's quoted variables; send equivalent literals via psycopg.
    statement = migration("replace-weknora-connection.sql")
    for name, value in {"tenant_id": tenant_id, "base_url": base_url}.items():
        statement = statement.replace(f":'{name}'", sql.Literal(value).as_string(conn))
    conn.execute(statement)


def _weknora(tenant_id="312", base_url="http://old-weknora:8080", managed=True):
    return {
        "id": "weknora",
        "provider": "weknora",
        "tenant_id": tenant_id,
        "base_url": base_url,
        "read_api_key_env": "WEKNORA_USER_KEY",
        "api_key_env": "WEKNORA_ADMIN_KEY",
        "tenant_wide_access": True,
        "management_enabled": managed,
    }


def test_reinstall_rebinds_only_one_weknora_connection_without_recreating_table(database):
    _, store = repo(database)
    # Keep the entire platform disabled. A connection refresh must not enable it.
    before = {"authorization_mode": "tenant_roles", "connections": [_weknora()], "policy": {"defaults": {"enabled": False}}}
    store.replace(before, expected_revision=0)
    with psycopg.connect(database) as conn:
        oid = conn.execute("SELECT 'knowledge_platform.state'::regclass::oid").fetchone()
        conn.execute("CREATE TABLE knowledge_platform.unrelated_marker (id integer PRIMARY KEY)")
        conn.execute("INSERT INTO knowledge_platform.unrelated_marker VALUES (9)")
        _refresh_weknora(conn, "721", "http://new-weknora:8080")
        assert conn.execute("SELECT 'knowledge_platform.state'::regclass::oid").fetchone() == oid
        assert conn.execute("SELECT * FROM knowledge_platform.unrelated_marker").fetchone() == (9,)
    after = store.read()
    assert after.revision == 2
    assert after.document == {**before, "connections": [_weknora("721", "http://new-weknora:8080", managed=False)]}
    with psycopg.connect(database) as conn:
        _refresh_weknora(conn, "721", "http://new-weknora:8080")
    assert store.read() == after


def test_reinstall_same_target_does_not_revoke_existing_management(database):
    _, store = repo(database)
    store.replace({"authorization_mode": "tenant_roles", "connections": [_weknora()]}, expected_revision=0)
    before = store.read()
    with psycopg.connect(database) as conn:
        _refresh_weknora(conn, "312", "http://old-weknora:8080/")
    assert store.read() == before


def test_reinstall_can_register_an_empty_tenant_policy(database):
    _, store = repo(database)
    with psycopg.connect(database) as conn:
        _refresh_weknora(conn, "721", "http://new-weknora:8080")
    after = store.read()
    assert after.revision == 1
    assert after.document == {"authorization_mode": "tenant_roles", "connections": [_weknora("721", "http://new-weknora:8080", managed=False)]}


@pytest.mark.parametrize(
    "mode,connections",
    [
        ("explicit", [_weknora()]),
        ("tenant_roles", [_weknora(), {**_weknora(), "id": "other"}]),
        ("tenant_roles", [{**_weknora(), "id": "other"}]),
        ("tenant_roles", [{**_weknora(), "tenant_wide_access": False}]),
    ],
)
def test_reinstall_refuses_to_change_an_incompatible_policy(database, mode, connections):
    _, store = repo(database)
    store.replace({"authorization_mode": mode, "connections": connections}, expected_revision=0)
    before = store.read()
    with pytest.raises(psycopg.errors.RaiseException, match="single WeKnora"), psycopg.connect(database) as conn:
        _refresh_weknora(conn, "721", "http://new-weknora:8080")
    assert store.read() == before


@pytest.mark.parametrize(
    "extra,connection_fields",
    [
        ({}, {"extra": False}),
        ({}, {"management_enabled": "true"}),
        ({}, {"tenant_id": 312}),
        ({"grants": [{"space": "another-policy"}]}, {}),
        ({"policy": {"spaces": {"another-policy": {}}}}, {}),
    ],
)
def test_reinstall_refuses_malformed_or_explicit_grant_state(database, extra, connection_fields):
    _, store = repo(database)
    current = {"authorization_mode": "tenant_roles", "connections": [{**_weknora(), **connection_fields}], **extra}
    store.replace(current, expected_revision=0)
    before = store.read()
    with pytest.raises(psycopg.errors.RaiseException, match="single WeKnora"), psycopg.connect(database) as conn:
        _refresh_weknora(conn, "721", "http://new-weknora:8080")
    assert store.read() == before


def test_reinstall_does_not_preserve_an_invalid_stored_url(database):
    _, store = repo(database)
    before = {"authorization_mode": "tenant_roles", "connections": [_weknora(base_url="http://old-weknora:8080//")]}
    store.replace(before, expected_revision=0)
    with psycopg.connect(database) as conn:
        _refresh_weknora(conn, "312", "http://old-weknora:8080")
    after = store.read()
    assert after.revision == 2
    assert after.document == {**before, "connections": [_weknora(managed=False)]}
