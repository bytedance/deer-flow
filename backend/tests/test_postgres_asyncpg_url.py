"""Async ORM URLs preserve TLS requirements without changing libpq consumers."""

import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic import context
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from support.postgres import asyncpg_test_url

from deerflow.config.database_config import DatabaseConfig
from deerflow.persistence import engine as engine_mod


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+asyncpg"])
@pytest.mark.parametrize("mode", [None, "disable", "allow", "prefer", "require", "verify-ca", "verify-full"])
def test_async_orm_url_preserves_tls_credentials_and_query_options(scheme, mode):
    uri = f"{scheme}://us%40er%3Aname:p%40ss%2Fword%3A%25@localhost:5432/deerflow_test?target_session_attrs=read-write"
    if mode is not None:
        uri += f"&sslmode={mode}"
    config = DatabaseConfig(backend="postgres", postgres_url=uri)
    url = make_url(config.app_sqlalchemy_url)
    _, kwargs = url.get_dialect()().create_connect_args(url)
    assert url.drivername == "postgresql+asyncpg"
    assert kwargs["user"] == "us@er:name"
    assert kwargs["password"] == "p@ss/word:%"
    assert kwargs["target_session_attrs"] == "read-write"
    assert "sslmode" not in kwargs
    if mode is None:
        assert "ssl" not in kwargs
    else:
        assert kwargs["ssl"] == mode
    assert config.postgres_url == uri
    assert make_url(config.app_sync_sqlalchemy_url).query == make_url(uri).query
    assert asyncpg_test_url(uri) == config.app_sqlalchemy_url


@pytest.mark.parametrize("query", ["ssl=require", "ssl=require&sslmode=require"])
def test_explicit_matching_ssl_options_are_preserved(query):
    config = DatabaseConfig(backend="postgres", postgres_url=f"postgresql://user:password@localhost/test?{query}")
    assert make_url(config.app_sqlalchemy_url).query == {"ssl": "require"}


@pytest.mark.parametrize(
    "query",
    [
        "ssl=require&sslmode=disable",
        "sslmode=invalid",
        "sslmode=",
        "ssl=invalid",
        "ssl=",
        "sslmode=require&sslmode=disable",
        "ssl=require&ssl=disable",
        "channel_binding=require",
        "channel_binding=prefer",
        "channel_binding=disable",
        "channel_binding=invalid",
        "channel_binding=",
        "application_name=one&application_name=two",
        "connect_timeout=5&connect_timeout=10",
        "connect_timeout=invalid",
        "connect_timeout=",
    ],
)
def test_unsupported_or_ambiguous_options_are_rejected_without_secrets(query):
    config = DatabaseConfig(backend="postgres", postgres_url=f"postgresql://user:private-password@localhost/test?{query}")
    with pytest.raises(ValueError) as caught:
        _ = config.app_sqlalchemy_url
    assert "private-password" not in str(caught.value)
    assert make_url(config.app_sync_sqlalchemy_url).query == make_url(config.postgres_url).query


def test_asyncpg_url_normalization_is_idempotent():
    from deerflow.persistence.postgres_url import normalize_asyncpg_url

    normalized = normalize_asyncpg_url("postgres://user:p%40ss+word@localhost/test?sslmode=verify-full&application_name=web%20app")
    assert make_url(normalized).password == "p@ss+word"
    assert normalize_asyncpg_url(normalized) == normalized


@pytest.mark.parametrize("scheme", ["sqlite", "mysql", "postgresql+psycopg"])
def test_asyncpg_url_rejects_other_drivers(scheme):
    from deerflow.persistence.postgres_url import normalize_asyncpg_url

    with pytest.raises(ValueError, match="PostgreSQL"):
        normalize_asyncpg_url(f"{scheme}://user:password@localhost/test")


@pytest.mark.parametrize("query", ["connect_timeout=5s", "connect_timeout=", "connect_timeout=5&connect_timeout=10"])
def test_direct_engine_rejects_invalid_connect_timeout(query):
    from deerflow.persistence.postgres_url import with_asyncpg_options

    with pytest.raises(ValueError, match="connect_timeout"):
        with_asyncpg_options(f"postgresql+asyncpg://localhost/test?{query}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "expected_name", "value", "timeout"),
    [
        ("web+app", "web+app", "5", 5),
        ("web%2Bapp", "web+app", "+5", 5),
        ("web%20app", "web app", "1", 2),
        ("gateway", "gateway", "0", None),
        ("gateway", "gateway", "-1", None),
    ],
)
async def test_libpq_options_reach_asyncpg_with_schema_and_command_timeout(monkeypatch, name, expected_name, value, timeout):
    asyncpg = pytest.importorskip("asyncpg")
    uri = f"postgresql://localhost/test?application_name={name}&connect_timeout={value}"
    config = DatabaseConfig(backend="postgres", postgres_url=uri, postgres_schema="tenant", command_timeout=42)

    connect = AsyncMock(side_effect=ConnectionRefusedError)
    monkeypatch.setattr(asyncpg, "connect", connect)
    try:
        with pytest.raises(ConnectionRefusedError):
            await engine_mod.init_engine_from_config(config)
        connect.assert_awaited_once_with(host="localhost", database="test", server_settings={"application_name": expected_name, "search_path": "tenant"}, timeout=timeout, command_timeout=42)
    finally:
        await engine_mod.close_engine()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("option", "overrides", "expected"),
    [
        ("application_name=web+app", {}, {"server_settings": {"application_name": "web+app"}}),
        ("application_name=web", {"server_settings": None}, {"server_settings": {"application_name": "web"}}),
        ("connect_timeout=5", {}, {"timeout": 5}),
        ("application_name=web&connect_timeout=5", {"server_settings": {"application_name": "worker"}, "timeout": 3}, {}),
    ],
)
async def test_direct_engine_translates_libpq_options(monkeypatch, option, overrides, expected):
    asyncpg = pytest.importorskip("asyncpg")
    config = DatabaseConfig(backend="postgres", postgres_url=f"postgresql://localhost/test?{option}")
    connect = AsyncMock(side_effect=ConnectionRefusedError)
    monkeypatch.setattr(asyncpg, "connect", connect)
    engine = create_async_engine(config.app_sqlalchemy_url, connect_args=overrides)
    try:
        with pytest.raises(ConnectionRefusedError):
            await engine.connect()
        connect.assert_awaited_once_with(host="localhost", database="test", **(overrides | expected))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_raw_libpq_url_bootstraps_through_database_config(monkeypatch):
    uri = os.environ.get("TEST_POSTGRES_URI")
    if not uri:
        pytest.skip("requires TEST_POSTGRES_URI")
    schema = "asyncpg_url_" + uuid4().hex
    base = make_url(uri).difference_update_query(["application_name", "connect_timeout"])
    uri = base.render_as_string(hide_password=False)
    uri += ("&" if base.query else "?") + "application_name=web%20app+worker&connect_timeout=+5"
    config = DatabaseConfig(backend="postgres", postgres_url=uri, postgres_schema=schema)
    migration_names = []
    run_migrations = context.run_migrations

    def record_migration_name():
        migration_names.append(context.get_bind().scalar(text("SHOW application_name")))
        run_migrations()

    monkeypatch.setattr(context, "run_migrations", record_migration_name)
    cleanup = create_async_engine(config.app_sqlalchemy_url)
    try:
        await engine_mod.init_engine_from_config(config)
        assert migration_names == ["web app+worker"]
        async with engine_mod.get_engine().connect() as conn:
            assert await conn.scalar(text("SELECT current_schema()")) == schema
            assert await conn.scalar(text("SHOW application_name")) == "web app+worker"
            assert await conn.scalar(text("SELECT version_num FROM alembic_version"))
            assert await conn.scalar(text("SELECT to_regclass('runs')")) == "runs"
        assert config.postgres_url == uri
    finally:
        await engine_mod.close_engine()
        try:
            async with cleanup.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        finally:
            await cleanup.dispose()
