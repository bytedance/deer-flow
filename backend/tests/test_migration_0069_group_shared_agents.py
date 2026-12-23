"""The revision builds the ORM's tables, keeps existing agents, and reverses."""

import asyncio
import os
import uuid

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from support.postgres import asyncpg_test_url

from deerflow.persistence import bootstrap
from deerflow.persistence.agents.model import AgentRow
from deerflow.persistence.base import Base
from deerflow.persistence.postgres_schema import build_asyncpg_connect_args

TABLES = {"user_groups", "agent_shares"}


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
        await asyncio.to_thread(command.upgrade, config, "0068_coordination_parent_thread")
        async with engine.begin() as conn:
            await conn.execute(AgentRow.__table__.insert().values(id="a1", user_id="alice", name="existing", config={}, soul="soul"))
        await asyncio.to_thread(command.upgrade, config, "0069_group_shared_agents")
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT soul FROM agents WHERE id='a1'"))).scalar_one() == "soul"

            def schema_diff(sync):
                context = MigrationContext.configure(sync, opts={"compare_type": True, "include_object": lambda obj, name, type_, reflected, compare_to: type_ != "table" or name in TABLES})
                return compare_metadata(context, Base.metadata)

            assert await conn.run_sync(schema_diff) == []
        await asyncio.to_thread(command.downgrade, config, "0068_coordination_parent_thread")
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT soul FROM agents WHERE id='a1'"))).scalar_one() == "soul"
        await asyncio.to_thread(command.upgrade, config, "0069_group_shared_agents")
    finally:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
