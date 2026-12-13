"""Encrypted MCP user credentials, runtime authorization and owner API."""

import asyncio
import importlib
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from langchain_core.tools import ToolException
from langchain_mcp_adapters.interceptors import MCPToolCallRequest
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from deerflow.config.credentials_key import CredentialsCipher
from deerflow.config.extensions_config import ExtensionsConfig, McpUserScopedAuthConfig
from deerflow.mcp import credential_store
from deerflow.mcp.client import build_server_params, without_env_var
from deerflow.mcp.credential_store import McpUserCredentialStore
from deerflow.mcp.user_scoped_auth import build_user_scoped_auth_interceptor, resolve_stdio_user_connection, user_scoped_stdio_catalog_revision
from deerflow.persistence import bootstrap
from deerflow.persistence.base import Base
from deerflow.persistence.mcp_user_credentials import McpUserCredentialRow, SqlMcpUserCredentialRepository
from deerflow.persistence.postgres_schema import dsn_with_search_path


@pytest.fixture(params=["sqlite", "postgres"])
def repository(request, tmp_path):
    schema = None
    if request.param == "sqlite":
        engine = sa.create_engine(f"sqlite:///{(tmp_path / 'credentials.db').as_posix()}")
    else:
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI")
        schema = f"mcp_credentials_{uuid.uuid4().hex}"
        admin = sa.create_engine(make_url(uri).set(drivername="postgresql+psycopg"))
        try:
            with admin.begin() as conn:
                conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        finally:
            admin.dispose()
        engine = sa.create_engine(make_url(dsn_with_search_path(uri, schema)).set(drivername="postgresql+psycopg"))
    Base.metadata.create_all(engine, tables=[McpUserCredentialRow.__table__])
    factory = sessionmaker(engine, expire_on_commit=False)
    try:
        yield SqlMcpUserCredentialRepository(factory), factory
    finally:
        if schema:
            with engine.begin() as conn:
                conn.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


@pytest.fixture
def store(repository, monkeypatch):
    result = McpUserCredentialStore(repository[0], cipher=CredentialsCipher.from_keys([Fernet.generate_key()]))
    monkeypatch.setattr(credential_store, "_store", result)
    return result


def config():
    return ExtensionsConfig.model_validate(
        {
            "mcpServers": {
                "shared": {"type": "stdio", "command": "python", "user_auth": {"credential_source": "database", "env_var": "SERVICE_TOKEN"}},
                "remote": {"type": "http", "url": "https://mcp.example.invalid", "user_auth": {"credential_source": "database"}},
            }
        }
    )


def test_encryption_owner_server_isolation_restart_and_revocation(store, repository):
    for owner, server in [("alice", "shared"), ("bob", "shared"), ("alice", "other")]:
        store.save(owner, server, f"secret-{owner}-{server}")
    row = repository[0].get("alice", "shared")
    assert row.credential_enc.startswith("fernet:v2:")
    assert "secret-alice" not in row.credential_enc
    peer = McpUserCredentialStore(repository[0], cipher=store._explicit_cipher)
    assert peer.load("alice", "shared").value == "secret-alice-shared"
    assert peer.load("bob", "shared").value == "secret-bob-shared"
    assert peer.load("alice", "other").value == "secret-alice-other"
    assert peer.load("stranger", "shared") is None
    assert "secret-alice" not in repr(peer.load("alice", "shared"))
    assert store.revoke("alice", "shared") != row.revision
    assert peer.load("alice", "shared") is None
    assert repository[0].get("alice", "shared").credential_enc is None
    assert peer.load("bob", "shared") is not None


def test_concurrent_first_writers_use_atomic_upsert(store):
    barrier = threading.Barrier(2)

    def write(value):
        barrier.wait(timeout=10)
        return store.save("alice", "shared", value)

    with ThreadPoolExecutor(max_workers=2) as pool:
        versions = list(pool.map(write, ["first", "second"]))
    saved = store.load("alice", "shared")
    assert len(set(versions)) == 2
    assert saved.revision in versions
    assert saved.value in {"first", "second"}


def test_wrong_key_denies_and_key_rotation_reads_old_rows(store, repository):
    store.save("alice", "shared", "private")
    wrong = Fernet.generate_key()
    assert McpUserCredentialStore(repository[0], cipher=CredentialsCipher.from_keys([wrong])).load("alice", "shared") is None
    old_key = Fernet.generate_key()
    old_store = McpUserCredentialStore(repository[0], cipher=CredentialsCipher.from_keys([old_key]))
    old_store.save("alice", "shared", "old-private")
    rotating = McpUserCredentialStore(repository[0], cipher=CredentialsCipher.from_keys([wrong, old_key]))
    assert rotating.load("alice", "shared").value == "old-private"
    rotating.save("alice", "shared", "new-private")
    assert old_store.load("alice", "shared") is None
    assert McpUserCredentialStore(repository[0], cipher=CredentialsCipher.from_keys([wrong])).load("alice", "shared").value == "new-private"


@pytest.mark.asyncio
async def test_runtime_rotation_rollback_revocation_and_peer_revision(store, monkeypatch):
    current = config()
    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls: current))
    auth = current.mcp_servers["shared"].user_auth
    base = without_env_var(build_server_params("shared", current.mcp_servers["shared"]), auth.env_var)
    generations, revisions = [], []
    for value in ["A", "B", "A"]:
        await asyncio.to_thread(store.save, "alice", "shared", value)
        connection, generation = await resolve_stdio_user_connection("shared", "alice", base, auth.env_var)
        assert connection["env"][auth.env_var] == value
        generations.append(generation)
        revisions.append(await asyncio.to_thread(user_scoped_stdio_catalog_revision, "alice"))
    assert len(set(generations)) == len(set(revisions)) == 3
    # A peer sees changes even if it missed the intermediate B value.
    assert await asyncio.to_thread(user_scoped_stdio_catalog_revision, "bob") != revisions[-1]
    await asyncio.to_thread(store.revoke, "alice", "shared")
    with pytest.raises(ToolException, match="No credential"):
        await resolve_stdio_user_connection("shared", "alice", base, auth.env_var)
    assert await asyncio.to_thread(user_scoped_stdio_catalog_revision, "alice") not in revisions


@pytest.mark.asyncio
async def test_http_runtime_reads_live_database_and_denies_outage(store, repository, monkeypatch):
    current = config()
    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls: current))
    interceptor = build_user_scoped_auth_interceptor(current)
    request = MCPToolCallRequest(name="act", args={}, server_name="remote", runtime=SimpleNamespace(context={"user_id": "alice"}, server_info=None))
    calls = []

    async def handler(request):
        calls.append(request.headers)
        return request.headers

    for value in ["Bearer A", "Bearer B"]:
        await asyncio.to_thread(store.save, "alice", "remote", value)
        assert (await interceptor(request, handler))["Authorization"] == value
    await asyncio.to_thread(store.revoke, "alice", "remote")
    with pytest.raises(ToolException, match="No credential"):
        await interceptor(request, handler)
    injected = []

    def fail(*args):
        injected.append(True)
        raise RuntimeError("sensitive-storage-parameter")

    monkeypatch.setattr(repository[0], "get", fail)
    with pytest.raises(ToolException, match="storage is unavailable") as error:
        await interceptor(request, handler)
    assert injected and "sensitive" not in str(error.value)
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["destination", "disabled", "auth"])
async def test_cached_http_tool_denies_live_connection_changes(store, monkeypatch, change):
    snapshot = config()
    current = snapshot.model_copy(deep=True)
    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls: current))
    interceptor = build_user_scoped_auth_interceptor(snapshot)
    await asyncio.to_thread(store.save, "alice", "remote", "Bearer private")
    if change == "destination":
        current.mcp_servers["remote"].url = "https://different.example.invalid"
    elif change == "disabled":
        current.mcp_servers["remote"].enabled = False
    else:
        current.mcp_servers["remote"].user_auth.header = "X-API-Key"
    calls = []

    async def handler(request):
        calls.append(request)

    request = MCPToolCallRequest(name="act", args={}, server_name="remote", runtime=SimpleNamespace(context={"user_id": "alice"}, server_info=None))
    with pytest.raises(ToolException, match="configuration changed"):
        await interceptor(request, handler)
    assert not calls


@pytest.mark.parametrize("kwargs", [{"users": {"alice": "secret"}}, {"on_missing": "passthrough"}])
def test_database_mode_rejects_legacy_fallback(kwargs):
    from pydantic import ValidationError

    from app.gateway.routers.mcp import McpUserScopedAuthConfigResponse

    for model in [McpUserScopedAuthConfig, McpUserScopedAuthConfigResponse]:
        with pytest.raises(ValidationError):
            model(credential_source="database", **kwargs)


def test_config_api_preserves_and_changes_credential_source():
    from app.gateway.routers.mcp import McpServerConfigResponse, _mask_server_config, _merge_preserving_secrets

    existing = McpServerConfigResponse(type="http", url="https://mcp.example.invalid", user_auth={"users": {"alice": "private"}})
    incoming = McpServerConfigResponse(type="http", url=existing.url, user_auth={"credential_source": "database", "users": {}})
    merged = _merge_preserving_secrets(incoming, existing)
    assert merged.user_auth.credential_source == "database" and not merged.user_auth.users
    partial = McpServerConfigResponse(type="http", url=existing.url, user_auth={"enabled": False})
    assert _merge_preserving_secrets(partial, merged).user_auth.credential_source == "database"
    assert _mask_server_config(merged).user_auth.credential_source == "database"


@pytest.mark.asyncio
async def test_session_guard_denies_before_identity_or_config(monkeypatch):
    from starlette.requests import Request

    from app.gateway.routers import mcp_user_credentials as routes

    calls = []

    async def identity(request):
        calls.append(True)
        return SimpleNamespace(id="alice")

    monkeypatch.setattr(routes, "get_current_user_from_request", identity)
    for source in [None, "pat", "internal", "disabled"]:
        request = Request({"type": "http", "state": {"auth_source": source}})
        with pytest.raises(HTTPException) as error:
            await routes._owner(request)
        assert error.value.status_code == 403
    assert not calls
    from app.gateway.auth_disabled import AUTH_SOURCE_SESSION

    request = Request({"type": "http", "state": {"auth_source": AUTH_SOURCE_SESSION}})
    assert await routes._owner(request) == "alice"
    assert calls == [True]


@pytest.mark.asyncio
async def test_store_lifecycle_and_missing_store_deny(monkeypatch):
    from app.gateway import mcp_user_credentials as lifecycle

    sentinel = object()
    monkeypatch.setattr(credential_store, "_store", sentinel)
    monkeypatch.setattr(lifecycle, "build_mcp_user_credential_store", lambda config: None)
    async with lifecycle.mcp_user_credential_persistence(None):
        with pytest.raises(credential_store.McpCredentialStoreUnavailable):
            credential_store.get_mcp_user_credential_store()
    assert credential_store.get_mcp_user_credential_store() is sentinel


@pytest.mark.parametrize("config", [SimpleNamespace(), SimpleNamespace(database=SimpleNamespace(backend="memory"))])
def test_non_sql_gateway_has_no_credential_store(config):
    from app.gateway.mcp_user_credentials import build_mcp_user_credential_store

    assert build_mcp_user_credential_store(config) is None


@pytest.mark.asyncio
async def test_gateway_lifecycle_uses_migrated_application_database(tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.gateway.mcp_user_credentials import mcp_user_credential_persistence
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.persistence.agents import sql as agents_sql

    database = DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path))
    engine = create_async_engine(database.app_sqlalchemy_url)
    cipher = CredentialsCipher.from_keys([Fernet.generate_key()])
    monkeypatch.setattr(credential_store, "get_credentials_cipher", lambda: cipher)
    previous = credential_store._store
    try:
        await bootstrap.bootstrap_schema(engine, backend="sqlite")
        async with mcp_user_credential_persistence(SimpleNamespace(database=database)):
            installed = credential_store.get_mcp_user_credential_store()
            await asyncio.to_thread(installed.save, "alice", "remote", "private")
        assert credential_store._store is previous
        async with mcp_user_credential_persistence(SimpleNamespace(database=database)):
            restarted = credential_store.get_mcp_user_credential_store()
            assert restarted is not installed
            assert (await asyncio.to_thread(restarted.load, "alice", "remote")).value == "private"
    finally:
        await engine.dispose()
        sync_engine = agents_sql._engines.pop(database.app_sync_sqlalchemy_url, None)
        if sync_engine is not None:
            await asyncio.to_thread(sync_engine.dispose)


def test_database_credentials_register_encryption_key_consumer():
    from app.gateway.deps import credentials_key_consumers

    settings = SimpleNamespace(extensions=config())
    assert set(credentials_key_consumers(settings)) == {"mcpServers.shared.user_auth.enabled=true", "mcpServers.remote.user_auth.enabled=true"}


def test_catalog_outage_never_reuses_successful_revision(store, repository, monkeypatch):
    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls: config()))
    store.save("alice", "shared", "private")
    before = user_scoped_stdio_catalog_revision("alice")
    calls = []

    def fail(*args):
        calls.append(True)
        raise RuntimeError("sensitive")

    monkeypatch.setattr(repository[0], "revisions", fail)
    during = user_scoped_stdio_catalog_revision("alice")
    assert during and during != before and during != user_scoped_stdio_catalog_revision("alice")
    assert calls == [True, True]


@pytest.mark.asyncio
async def test_owner_api_write_only_validation_isolation_and_authorization(store, monkeypatch):
    from app.gateway.routers import mcp_user_credentials as routes

    current = config()
    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls: current))
    app = FastAPI()
    app.include_router(routes.router)
    owner = "alice"

    async def identity():
        if owner is None:
            raise HTTPException(401)
        return owner

    app.dependency_overrides[routes._owner] = identity
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = "/api/mcp/user-credentials"
        response = await client.put(path + "/remote", json={"credential": "Bearer hidden"})
        assert response.status_code == 204 and not response.content
        response = await client.get(path)
        assert response.headers["cache-control"] == "no-store"
        assert {row["server_key"]: row["configured"] for row in response.json()["credentials"]} == {"shared": False, "remote": True}
        assert "hidden" not in response.text
        owner = "bob"
        assert not any(row["configured"] for row in (await client.get(path)).json()["credentials"])
        assert (await client.delete(path + "/remote")).status_code == 204
        assert (await asyncio.to_thread(store.load, "alice", "remote")).value == "Bearer hidden"
        for payload in [{"credential": "hidden\n"}, {"credential": 123}, {"credential": "hidden", "owner_user_id": "alice"}]:
            response = await client.put(path + "/remote", json=payload)
            assert response.status_code == 422 and "hidden" not in response.text
        assert (await client.put(path + "/unknown", json={"credential": "hidden"})).status_code == 404
        owner = None
        config_reads = []
        monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls: config_reads.append(True)))
        assert (await client.get(path)).status_code == 401
        assert (await client.put(path + "/remote", json={"credential": "hidden"})).status_code == 401
        assert not config_reads


@pytest.mark.asyncio
async def test_owner_api_storage_failures_do_not_expose_secrets(store, repository, monkeypatch, caplog):
    from app.gateway.routers import mcp_user_credentials as routes

    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls: config()))
    app = FastAPI()
    app.include_router(routes.router)

    async def identity():
        return "alice"

    app.dependency_overrides[routes._owner] = identity
    calls = []

    def fail(*args):
        calls.append(True)
        raise RuntimeError("private-sql-parameter")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = "/api/mcp/user-credentials"
        for method, url, operation in [("GET", path, "get"), ("PUT", path + "/remote", "write"), ("DELETE", path + "/remote", "write")]:
            with monkeypatch.context() as patch:
                patch.setattr(repository[0], operation, fail)
                response = await client.request(method, url, **({"json": {"credential": "private-user-input"}} if method == "PUT" else {}))
                assert response.status_code == 503
                assert "private" not in response.text
        assert len(calls) == 3 and "private" not in caplog.text
        monkeypatch.setattr(credential_store, "_store", None)
        assert (await client.get(path)).status_code == 503


@pytest.mark.asyncio
async def test_owner_api_body_limits_and_removed_server_revocation(store, monkeypatch):
    from app.gateway.routers import mcp_user_credentials as routes

    current = config()
    current.mcp_servers["group/remote"] = current.mcp_servers["remote"]
    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls: current))
    app = FastAPI()
    app.include_router(routes.router)

    async def identity():
        return "alice"

    app.dependency_overrides[routes._owner] = identity
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = "/api/mcp/user-credentials/group/remote"
        for body, expected in [(b"not-json-private", 422), (b'{"credential":"' + b"a" * 16385 + b'"}', 422), (b"a" * 65537, 413)]:
            response = await client.put(path, content=body)
            assert response.status_code == expected and "private" not in response.text
        assert (await client.put(path, json={"credential": "private"})).status_code == 204
        current.mcp_servers.pop("group/remote")
        assert (await client.delete(path)).status_code == 204
        assert await asyncio.to_thread(store.load, "alice", "group/remote") is None
        assert (await client.delete("/api/mcp/user-credentials/unknown")).status_code == 404


def test_migration_upgrade_idempotency_orm_shape_and_downgrade(repository):
    from alembic.config import Config
    from support.postgres import asyncpg_test_url

    engine = repository[1].kw["bind"]
    McpUserCredentialRow.__table__.drop(engine)
    cfg = Config()
    cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
    if engine.dialect.name == "postgresql":
        url = asyncpg_test_url(os.environ["TEST_POSTGRES_URI"])
        with engine.connect() as conn:
            cfg.set_main_option("deerflow_pg_schema", conn.scalar(sa.text("SELECT current_schema()")))
    else:
        url = engine.url.set(drivername="sqlite+aiosqlite").render_as_string(hide_password=False)
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(cfg, "0066_coord_task_list_index")
    command.upgrade(cfg, "0067_mcp_user_credentials")
    try:
        with engine.connect() as conn:
            assert "mcp_user_credentials" in sa.inspect(conn).get_table_names()
            context = MigrationContext.configure(conn, opts={"include_object": lambda obj, name, type_, reflected, compare_to: name == "mcp_user_credentials" if type_ == "table" else True})
            assert not compare_metadata(context, Base.metadata)
        revision = importlib.import_module("deerflow.persistence.migrations.versions.0067_mcp_user_credentials")
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            revision.upgrade()
            revision.upgrade()
        command.downgrade(cfg, "0066_coord_task_list_index")
        assert "mcp_user_credentials" not in sa.inspect(engine).get_table_names()
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            revision.downgrade()
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()
