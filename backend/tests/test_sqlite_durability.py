"""``database.sqlite_synchronous`` on every connection that writes the SQLite database.

``synchronous`` is a property of one connection. Each case therefore opens a
writer through its production factory and reads the pragma back on that writer's
own connection. A second connection would only report its own setting.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager

import aiosqlite
import pytest
from pydantic import ValidationError
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
from deerflow.config.checkpointer_config import CheckpointerConfig, load_checkpointer_config_from_dict
from deerflow.config.database_config import DatabaseConfig
from deerflow.persistence import engine as engine_mod

NORMAL, FULL = 1, 2


def _config(tmp_path, level, *, checkpointer=None) -> AppConfig:
    database = {"backend": "sqlite", "sqlite_dir": str(tmp_path / "db")}
    if level is not None:
        database["sqlite_synchronous"] = level
    (tmp_path / "db").mkdir(exist_ok=True)
    return AppConfig.model_validate(
        {
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "agent_storage": {"backend": "db"},
            "database": database,
            "checkpointer": checkpointer,
        }
    )


@pytest.fixture
def use_config():
    def install(config: AppConfig) -> AppConfig:
        set_app_config(config)
        return config

    yield install
    reset_app_config()


@pytest.fixture(autouse=True)
def sync_engines(monkeypatch):
    """Give each test its own cache of synchronous engines, and dispose them."""
    from deerflow.persistence.agents import sql

    engines: dict = {}
    monkeypatch.setattr(sql, "_engines", engines)
    yield engines
    for engine in engines.values():
        engine.dispose()


def _sqlite_default(tmp_path) -> int:
    """The level a WAL connection gets from this SQLite build, which varies by distribution."""
    with sqlite3.connect(tmp_path / "control.db") as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        level = conn.execute("PRAGMA synchronous").fetchone()[0]
    conn.close()
    return level


def _read(conn) -> tuple[str, int]:
    return conn.execute("PRAGMA journal_mode").fetchone()[0], conn.execute("PRAGMA synchronous").fetchone()[0]


async def _aread(conn) -> tuple[str, int]:
    async with conn.execute("PRAGMA journal_mode") as cursor:
        journal_mode = (await cursor.fetchone())[0]
    async with conn.execute("PRAGMA synchronous") as cursor:
        return journal_mode, (await cursor.fetchone())[0]


# --- Application tables -----------------------------------------------------


@contextmanager
def _recorded_writes():
    """Record the durability of the connection behind every SQLAlchemy write statement."""
    writes: list[tuple[Engine, str, int]] = []

    def record(conn, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith(("PRAGMA", "SELECT")):
            return
        cursor = conn.connection.dbapi_connection.cursor()
        cursor.execute("PRAGMA synchronous")
        writes.append((conn.engine, statement, cursor.fetchone()[0]))
        cursor.close()

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield writes
    finally:
        event.remove(Engine, "before_cursor_execute", record)


@pytest.mark.asyncio
@pytest.mark.parametrize(("level", "expected"), [(None, None), ("normal", NORMAL), ("full", FULL)])
async def test_bootstrap_and_orm_writes_use_the_configured_level(tmp_path, level, expected):
    database = _config(tmp_path, level).database
    try:
        with _recorded_writes() as writes:
            await engine_mod.init_engine_from_config(database)
        app_engine = engine_mod.get_engine()
        async with app_engine.connect() as conn:
            assert (await conn.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
            assert (await conn.execute(text("PRAGMA synchronous"))).scalar() == (expected or NORMAL)
            assert (await conn.execute(text("PRAGMA busy_timeout"))).scalar() == 30000
            assert (await conn.execute(text("PRAGMA foreign_keys"))).scalar() == 1
        app_levels = {found for engine, _, found in writes if engine is app_engine.sync_engine}
        migration_levels = {found for engine, _, found in writes if engine is not app_engine.sync_engine}
    finally:
        await engine_mod.close_engine()

    assert app_levels == {expected or NORMAL}
    # Alembic stamps the revision through an engine of its own.
    assert migration_levels == {expected or _sqlite_default(tmp_path)}


def _agent_store(config):
    from deerflow.persistence.agents import make_agent_store

    make_agent_store(config)


def _managed_subagent_store(config):
    from deerflow.persistence.managed_subagents import make_managed_subagent_store

    make_managed_subagent_store(config)


def _mcp_agent_grant_store(config):
    from deerflow.persistence.mcp_agent_grants import make_mcp_agent_grant_store

    make_mcp_agent_grant_store(config)


def _project_memory(_config):
    from deerflow.projects.memory import get_project_memory_repository

    get_project_memory_repository()


def _mcp_oauth_tokens(config):
    from app.gateway.mcp_oauth_tokens import build_mcp_oauth_token_store

    build_mcp_oauth_token_store(config)


def _channel_runtime_config(config):
    from app.channels.runtime_config_store import resolve_runtime_config_store

    resolve_runtime_config_store(config, cipher=None)


@pytest.mark.parametrize(("level", "expected"), [(None, NORMAL), ("normal", NORMAL), ("full", FULL)])
@pytest.mark.parametrize("open_store", [_agent_store, _managed_subagent_store, _mcp_agent_grant_store, _project_memory, _mcp_oauth_tokens, _channel_runtime_config])
def test_synchronous_stores_use_the_configured_level(tmp_path, use_config, monkeypatch, sync_engines, open_store, level, expected):
    config = use_config(_config(tmp_path, level))
    monkeypatch.setattr(engine_mod, "_session_factory", object())  # the channel store requires a started Gateway
    open_store(config)
    (engine,) = sync_engines.values()
    with engine.connect() as conn:
        assert conn.scalar(text("PRAGMA journal_mode")) == "wal"
        assert conn.scalar(text("PRAGMA synchronous")) == expected


def test_a_cached_engine_is_not_reused_for_another_level(tmp_path):
    from deerflow.persistence.agents.sql import get_sync_sessionmaker

    url = f"sqlite:///{tmp_path / 'app.db'}"
    with get_sync_sessionmaker(url)() as unset, get_sync_sessionmaker(url, sqlite_synchronous="full")() as full:
        assert unset.scalar(text("PRAGMA synchronous")) == NORMAL
        assert full.scalar(text("PRAGMA synchronous")) == FULL


# --- LangGraph checkpointer and Store ---------------------------------------


@pytest.mark.parametrize("legacy", [False, True], ids=["database", "legacy-checkpointer"])
@pytest.mark.parametrize(("level", "expected"), [(None, None), ("normal", NORMAL), ("full", FULL)])
def test_sync_checkpointer_and_store_use_the_configured_level(tmp_path, use_config, level, expected, legacy):
    from deerflow.runtime.checkpointer import checkpointer_context
    from deerflow.runtime.store import store_context

    section = {"type": "sqlite", "connection_string": str(tmp_path / "legacy.db")} if legacy else None
    use_config(_config(tmp_path, level, checkpointer=section))
    expected = expected or _sqlite_default(tmp_path)
    with checkpointer_context() as saver, store_context() as store:
        assert _read(saver.conn) == ("wal", expected)
        assert _read(store.conn) == ("wal", expected)
    assert (tmp_path / "legacy.db").exists() is legacy


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True], ids=["database", "legacy-checkpointer"])
@pytest.mark.parametrize(("level", "expected"), [(None, None), ("normal", NORMAL), ("full", FULL)])
async def test_async_checkpointer_and_store_use_the_configured_level(tmp_path, level, expected, legacy):
    from deerflow.runtime.checkpointer import make_checkpointer
    from deerflow.runtime.store import make_store

    section = {"type": "sqlite", "connection_string": str(tmp_path / "legacy.db")} if legacy else None
    config = _config(tmp_path, level, checkpointer=section)
    expected = expected or _sqlite_default(tmp_path)
    async with make_checkpointer(config) as saver, make_store(config) as store:
        assert await _aread(saver.conn) == ("wal", expected)
        assert await _aread(store.conn) == ("wal", expected)
    assert (tmp_path / "legacy.db").exists() is legacy


def test_legacy_checkpointer_section_can_override_the_inherited_level(tmp_path):
    section = {"type": "sqlite", "connection_string": "legacy.db"}
    assert _config(tmp_path, "full", checkpointer=section).checkpointer.sqlite_synchronous == "full"
    assert _config(tmp_path, "full", checkpointer={**section, "sqlite_synchronous": "normal"}).checkpointer.sqlite_synchronous == "normal"
    assert _config(tmp_path, None, checkpointer=section).checkpointer.sqlite_synchronous is None


@pytest.fixture
def legacy_singletons(tmp_path):
    """Set the legacy section without ``AppConfig``, as an embedded host can, and open both singletons."""
    from deerflow.runtime.checkpointer import get_checkpointer, reset_checkpointer
    from deerflow.runtime.store import get_store, reset_store

    def reset():
        reset_checkpointer()
        reset_store()
        load_checkpointer_config_from_dict(None)

    def configure(**section):
        load_checkpointer_config_from_dict({"type": "sqlite", "connection_string": str(tmp_path / "legacy.db"), **section})
        return get_checkpointer, get_store

    reset()
    yield configure
    reset()


@pytest.mark.parametrize(
    ("level", "section", "expected"),
    [("normal", {}, NORMAL), ("full", {}, FULL), ("full", {"sqlite_synchronous": "normal"}, NORMAL), (None, {}, None)],
    ids=["normal", "full", "explicit-override", "unset"],
)
def test_directly_set_legacy_section_inherits_the_level(tmp_path, use_config, legacy_singletons, level, section, expected):
    use_config(_config(tmp_path, level))
    for get in legacy_singletons(**section):
        assert _read(get().conn) == ("wal", expected or _sqlite_default(tmp_path)), get.__name__


def test_directly_set_legacy_section_works_without_an_app_config(tmp_path, monkeypatch, legacy_singletons):
    def missing(*_args):
        raise FileNotFoundError

    monkeypatch.setattr(AppConfig, "resolve_config_path", missing)
    reset_app_config()
    for get in legacy_singletons():
        assert _read(get().conn) == ("wal", _sqlite_default(tmp_path)), get.__name__


@pytest.mark.parametrize(
    ("level", "section", "expected"),
    [("normal", {}, NORMAL), ("full", {}, FULL), ("full", {"sqlite_synchronous": "normal"}, NORMAL)],
    ids=["normal", "full", "explicit-override"],
)
def test_store_opened_before_the_app_config_is_loaded_inherits_the_level(tmp_path, monkeypatch, legacy_singletons, level, section, expected):
    path = tmp_path / "config.yaml"
    path.write_text(
        f"sandbox:\n  use: deerflow.sandbox.local:LocalSandboxProvider\ndatabase:\n  backend: sqlite\n  sqlite_dir: {tmp_path}\n  sqlite_synchronous: {level}\ncheckpointer:\n  type: sqlite\n  connection_string: {tmp_path / 'legacy.db'}\n"
    )
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(path))
    reset_app_config()
    try:
        get_checkpointer, get_store = legacy_singletons(**section)
        assert _read(get_store().conn) == ("wal", expected)
        if not section:  # the load replaced the directly set section with the one of the file
            assert _read(get_checkpointer().conn) == ("wal", expected)
            assert _read(get_store().conn) == ("wal", expected)
    finally:
        reset_app_config()


@pytest.mark.asyncio
async def test_in_memory_checkpointer_accepts_a_level(tmp_path):
    from deerflow.runtime.checkpointer import make_checkpointer

    config = _config(tmp_path, "full", checkpointer={"type": "sqlite", "connection_string": ":memory:"})
    async with make_checkpointer(config) as saver:
        assert await _aread(saver.conn) == ("memory", FULL)


# --- Refusing a level that did not take effect ------------------------------

# This built-in VFS has no shared memory, so SQLite keeps the rollback journal
# and reports no error.
_NO_WAL = "vfs=unix-dotfile"
needs_posix_vfs = pytest.mark.skipif(os.name != "posix", reason="unix-dotfile is a POSIX VFS")


@contextmanager
def _no_leaked_connection():
    """Each aiosqlite connection owns a thread, which must end after a refusal."""
    before = set(threading.enumerate())
    yield
    started = [thread for thread in threading.enumerate() if thread not in before and not thread.name.startswith("asyncio_")]
    for thread in started:
        thread.join(timeout=10)  # close() returns shortly before the thread exits
    assert not [thread for thread in started if thread.is_alive()]


@needs_posix_vfs
def test_sync_engine_refuses_a_level_without_wal(tmp_path):
    from deerflow.persistence.agents.sql import get_sync_sessionmaker

    url = f"sqlite:///file:{tmp_path / 'app.db'}?{_NO_WAL}&uri=true"
    with get_sync_sessionmaker(url)() as session:
        assert session.scalar(text("PRAGMA journal_mode")) == "delete"  # unset: tolerated, as before
    with pytest.raises(RuntimeError, match=r"app\.db reports journal_mode=delete"), get_sync_sessionmaker(url, sqlite_synchronous="full")() as session:
        session.scalar(text("SELECT 1"))


@needs_posix_vfs
@pytest.mark.asyncio
@pytest.mark.parametrize("journal_mode", ["delete", "memory"])
async def test_gateway_engine_refuses_a_level_without_wal(tmp_path, journal_mode):
    # An embedded host can preset the journal mode. A file that keeps its rollback
    # journal in memory reports the same mode as an in-memory database.
    def preset(connection, _record):
        cursor = connection.cursor()
        cursor.execute(f"PRAGMA journal_mode={journal_mode}")
        cursor.close()

    url = f"sqlite+aiosqlite:///file:{tmp_path / 'app.db'}?{_NO_WAL}&uri=true"
    event.listen(Engine, "connect", preset)
    try:
        with _no_leaked_connection():
            try:
                with pytest.raises(RuntimeError, match=rf"app\.db reports journal_mode={journal_mode}"):
                    await engine_mod.init_engine("sqlite", url=url, sqlite_dir=str(tmp_path), sqlite_synchronous="full")
            finally:
                await engine_mod.close_engine()
    finally:
        event.remove(Engine, "connect", preset)


@needs_posix_vfs
def test_migrations_refuse_a_level_without_wal(tmp_path):
    from sqlalchemy.ext.asyncio import create_async_engine

    from deerflow.persistence import bootstrap

    # Alembic reads only the URL of this engine and opens its own.
    engine = create_async_engine(f"sqlite+aiosqlite:///file:{tmp_path / 'app.db'}?{_NO_WAL}&uri=true")
    config = bootstrap._get_alembic_config(engine, sqlite_synchronous="full")
    with _no_leaked_connection(), pytest.raises(RuntimeError, match=r"app\.db reports journal_mode=delete"):
        bootstrap._stamp(config, "head")


@needs_posix_vfs
@pytest.mark.asyncio
@pytest.mark.parametrize("opener", ["make_checkpointer", "make_store"])
async def test_async_checkpointer_and_store_refuse_a_level_without_wal(tmp_path, monkeypatch, opener):
    from deerflow import runtime

    connect = aiosqlite.connect
    monkeypatch.setattr(aiosqlite, "connect", lambda path, **kwargs: connect(f"file:{path}?{_NO_WAL}", uri=True, **kwargs))
    config = _config(tmp_path, "full", checkpointer={"type": "sqlite", "connection_string": str(tmp_path / "legacy.db")})
    with _no_leaked_connection():
        with pytest.raises(RuntimeError, match=r"legacy\.db reports journal_mode=delete"):
            async with getattr(runtime, opener)(config):
                pass


@needs_posix_vfs
def test_directly_set_legacy_section_refuses_a_level_without_wal(tmp_path, monkeypatch, use_config, legacy_singletons):
    use_config(_config(tmp_path, "full"))
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda path, **kwargs: connect(f"file:{path}?{_NO_WAL}", uri=True, **kwargs))
    for get in legacy_singletons():
        with pytest.raises(RuntimeError, match=r"legacy\.db reports journal_mode=delete"):
            get()


@pytest.mark.parametrize("value", ["off", False, True, "extra", 2])
def test_unsupported_levels_are_rejected(value):
    with pytest.raises(ValidationError):
        DatabaseConfig(backend="sqlite", sqlite_synchronous=value)
    with pytest.raises(ValidationError):
        CheckpointerConfig(type="sqlite", sqlite_synchronous=value)
