"""The revision builds the ORM's tables, keeps existing agents, and reverses."""

import asyncio
import os
import sqlite3
import uuid
from contextlib import closing

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.util import CommandError
from sqlalchemy import Table, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from support.postgres import asyncpg_test_url

from deerflow.persistence import bootstrap
from deerflow.persistence.agents.model import AgentRow
from deerflow.persistence.base import Base
from deerflow.persistence.postgres_schema import build_asyncpg_connect_args

TABLES = {"user_groups", "agent_shares"}


@pytest.fixture
def sqlite_sharing_db(tmp_path):
    path = tmp_path / "migration.db"
    config = Config()
    config.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
    config.set_main_option("sqlalchemy.url", bootstrap._escape_url_for_alembic(f"sqlite+aiosqlite:///{path}"))
    config.set_main_option("deerflow_sqlite_synchronous", "full")
    command.upgrade(config, "0070_group_shared_agents")
    with closing(sqlite3.connect(path, timeout=0)) as peer:
        assert peer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        yield config, peer


@pytest.mark.parametrize("journal_mode", ["wal", "delete"])
@pytest.mark.parametrize("migrate", [command.upgrade, command.downgrade])
def test_sqlite_noop_migrations_can_read_beside_a_writer(sqlite_sharing_db, journal_mode, migrate):
    config, peer = sqlite_sharing_db
    if journal_mode == "delete":
        config.remove_main_option("deerflow_sqlite_synchronous")  # Otherwise each connection enables WAL.
        assert peer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    with peer:
        peer.execute("BEGIN IMMEDIATE")
        migrate(config, "0070_group_shared_agents")
        migrate(config, "0070")
        assert peer.in_transaction


def test_sqlite_stamp_purge_rewrites_an_already_current_version(sqlite_sharing_db):
    config, peer = sqlite_sharing_db
    peer.execute("CREATE TABLE removed_versions (revision TEXT)")
    peer.execute("""
        CREATE TRIGGER record_purge AFTER DELETE ON alembic_version
        BEGIN INSERT INTO removed_versions VALUES (OLD.version_num); END
    """)
    command.stamp(config, "0070_group_shared_agents", purge=True)
    assert peer.execute("SELECT revision FROM removed_versions").fetchall() == [("0070_group_shared_agents",)]
    assert peer.execute("SELECT version_num FROM alembic_version").fetchall() == [("0070_group_shared_agents",)]


@pytest.mark.parametrize(("migrate", "target"), [(command.upgrade, "head"), (command.upgrade, "0070"), (command.downgrade, "-1")])
def test_sqlite_migration_rechecks_version_after_acquiring_writer(sqlite_sharing_db, migrate, target):
    config, peer = sqlite_sharing_db
    command.downgrade(config, "0069_batch_recovery")

    # A newer binary publishes its revision just before we acquire the writer.
    # Even -1 must be relative to the database revision, not the script head.
    def publish_revision(_conn, _cursor, statement, *_args):
        if statement == "BEGIN IMMEDIATE":
            peer.commit()

    with peer:
        peer.execute("UPDATE alembic_version SET version_num='9999_future'")
        event.listen(Engine, "before_cursor_execute", publish_revision)
        try:
            with pytest.raises(CommandError, match="9999_future"):
                migrate(config, target)
        finally:
            event.remove(Engine, "before_cursor_execute", publish_revision)
        assert not peer.in_transaction
    assert TABLES.isdisjoint(name for (name,) in peer.execute("SELECT name FROM sqlite_master WHERE type='table'"))


def test_sqlite_downgrade_reserves_writer_and_hides_partial_schema(sqlite_sharing_db):
    config, peer = sqlite_sharing_db
    dropping = set()

    def check_peer(table, _connection, **_kwargs):
        # A writer slipping in between revision lookup and DDL would invalidate
        # the migration's WAL snapshot. Readers still see both original tables.
        assert TABLES <= {name for (name,) in peer.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        with pytest.raises(sqlite3.OperationalError) as busy:
            peer.execute("BEGIN IMMEDIATE")
        assert busy.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        dropping.add(table.name)

    event.listen(Table, "before_drop", check_peer)
    try:
        command.downgrade(config, "-1")
    finally:
        event.remove(Table, "before_drop", check_peer)
    assert dropping == TABLES


@pytest.mark.parametrize("rejected_version", ["0069_batch_recovery", "0068_coordination_parent_thread"])
def test_sqlite_rolls_back_ddl_when_version_update_fails(sqlite_sharing_db, rejected_version):
    config, peer = sqlite_sharing_db
    # Fail after the initial table drops or after the next revision rebuilds
    # the batch tables. Neither failure should leave any schema changes.
    peer.execute(f"""
        CREATE TRIGGER reject_stamp BEFORE UPDATE ON alembic_version
        WHEN NEW.version_num = '{rejected_version}'
        BEGIN SELECT RAISE(ABORT, 'stamp rejected'); END
    """)
    schema = "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
    before = peer.execute(schema).fetchall()
    with pytest.raises(IntegrityError, match="stamp rejected"):
        command.downgrade(config, "-2")
    assert peer.execute("SELECT version_num FROM alembic_version").fetchall() == [("0070_group_shared_agents",)]
    assert peer.execute(schema).fetchall() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_upgrade_downgrade_and_schema(tmp_path, backend):
    schema = None
    if backend == "sqlite":
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'migration.db'}")
    else:
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI")
        schema = "group_share_migration_" + uuid.uuid4().hex
        engine = create_async_engine(asyncpg_test_url(uri), connect_args=build_asyncpg_connect_args(schema))
    config = bootstrap._get_alembic_config(engine, postgres_schema=schema or "")
    try:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await asyncio.to_thread(command.upgrade, config, "0069_batch_recovery")
        async with engine.begin() as conn:
            await conn.execute(AgentRow.__table__.insert().values(id="a1", user_id="alice", name="existing", config={}, soul="soul"))
        await asyncio.to_thread(command.upgrade, config, "0070_group_shared_agents")
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT soul FROM agents WHERE id='a1'"))).scalar_one() == "soul"

            def schema_diff(sync):
                context = MigrationContext.configure(sync, opts={"compare_type": True, "include_object": lambda obj, name, type_, reflected, compare_to: type_ != "table" or name in TABLES})
                return compare_metadata(context, Base.metadata)

            assert await conn.run_sync(schema_diff) == []
        await asyncio.to_thread(command.downgrade, config, "0069_batch_recovery")
        async with engine.connect() as conn:
            assert TABLES.isdisjoint(await conn.run_sync(lambda sync: inspect(sync).get_table_names()))
            assert (await conn.execute(text("SELECT soul FROM agents WHERE id='a1'"))).scalar_one() == "soul"
        await asyncio.to_thread(command.upgrade, config, "0070_group_shared_agents")
    finally:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
