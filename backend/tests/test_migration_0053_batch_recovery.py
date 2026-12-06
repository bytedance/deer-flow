"""Recovery metadata upgrades preserve reports and cannot discard active fences."""

import asyncio
import os
import uuid

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.ext.asyncio import create_async_engine
from support.postgres import asyncpg_test_url

from deerflow.persistence import bootstrap
from deerflow.persistence.postgres_schema import build_asyncpg_connect_args

UPSTREAM_HEAD = "0066_coord_task_list_index"
PREVIOUS_RECOVERY_HEAD = "0065_merge_batch_recovery"
RECOVERY_REVISIONS = ("0053_batch_recovery", "0056_merge_batch_recovery", "0059_merge_batch_recovery", "0061_merge_batch_recovery", PREVIOUS_RECOVERY_HEAD)
RETRY_GENERATION_REVISIONS = ("0065_batch_item_retry_generation", UPSTREAM_HEAD)


async def assert_upstream_shape(conn):
    assert await conn.run_sync(lambda sync: sa.inspect(sync).has_table("thread_shares"))
    assert await conn.run_sync(lambda sync: sa.inspect(sync).has_table("mcp_oauth_attempts"))
    assert {"channel_origin", "run_settings"} <= await conn.run_sync(lambda sync: {col["name"] for col in sa.inspect(sync).get_columns("coord_tasks")})
    assert "retry_generation" in await conn.run_sync(lambda sync: {col["name"] for col in sa.inspect(sync).get_columns("subagent_batch_items")})
    assert "ix_coord_tasks_owner_created" in await conn.run_sync(lambda sync: {index["name"] for index in sa.inspect(sync).get_indexes("coord_tasks")})


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("previous", ["0055_thread_shares", "0058_mcp_browser_oauth", "0060_coordination_run_settings", "0064_coordination_channel_origin", *RECOVERY_REVISIONS, *RETRY_GENERATION_REVISIONS])
async def test_batch_recovery_upgrade_preserves_legacy_rows_and_guards_downgrade(tmp_path, backend, previous):
    has_recovery = previous in RECOVERY_REVISIONS
    schema = None
    if backend == "postgres":
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI")
        schema = f"batch_recovery_{uuid.uuid4().hex}"
        engine = create_async_engine(asyncpg_test_url(uri), connect_args=build_asyncpg_connect_args(schema))
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'batch.db'}")
    cfg = bootstrap._get_alembic_config(engine, postgres_schema=schema or "")
    try:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        await asyncio.to_thread(bootstrap._upgrade, cfg, previous)
        async with engine.begin() as conn:
            await conn.execute(
                sa.text(
                    "INSERT INTO subagent_batches (id,user_id,thread_id,submission_key,title,subagent_type,status,total_items,max_live_items,max_running_items,max_attempts,execution_spec,created_at,updated_at) "
                    "VALUES ('b','u','t','k','title','general-purpose','completed',1,1,1,2,'{}',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
                )
            )
            await conn.execute(
                sa.text(
                    "INSERT INTO subagent_batch_items (id,batch_id,item_key,position,prompt,status,attempt,result,result_truncated,created_at,updated_at) "
                    "VALUES ('i','b','k',0,'p','succeeded',1,'old report',FALSE,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
                )
            )
            if has_recovery:
                await conn.execute(sa.text("UPDATE subagent_batch_items SET attempt_id='saved-attempt'"))
            if previous in RETRY_GENERATION_REVISIONS:
                await conn.execute(sa.text("UPDATE subagent_batch_items SET retry_generation=7"))
        await bootstrap.bootstrap_schema(engine, backend=backend, postgres_schema=schema or "")
        await bootstrap.bootstrap_schema(engine, backend=backend, postgres_schema=schema or "")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == bootstrap._get_head_revision()
            await assert_upstream_shape(conn)
            assert (await conn.execute(sa.text("SELECT recovery_policy FROM subagent_batches"))).scalar_one() is None
            expected_attempt = "saved-attempt" if has_recovery else None
            assert tuple((await conn.execute(sa.text("SELECT status,result,attempt_id,dispatch_started_at FROM subagent_batch_items"))).one()) == ("succeeded", "old report", expected_attempt, None)
            expected_generation = 7 if previous in RETRY_GENERATION_REVISIONS else None
            assert (await conn.execute(sa.text("SELECT retry_generation FROM subagent_batch_items"))).scalar_one() == expected_generation
        async with engine.begin() as conn:
            await conn.execute(sa.text("UPDATE subagent_batches SET recovery_policy='conservative', status='running'"))
            await conn.execute(sa.text("UPDATE subagent_batch_items SET status='outcome_unknown', attempt_id='attempt', dispatch_started_at=CURRENT_TIMESTAMP"))
        with pytest.raises(RuntimeError, match="conservative batches remain active"):
            await asyncio.to_thread(command.downgrade, cfg, "0052_batch_continuation")
        async with engine.begin() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == bootstrap._get_head_revision()
            await assert_upstream_shape(conn)
            assert (await conn.execute(sa.text("SELECT retry_generation FROM subagent_batch_items"))).scalar_one() == expected_generation
            await conn.execute(sa.text("UPDATE subagent_batches SET status='cancelled'"))
        remove_recovery = "0053_batch_recovery@0052_batch_continuation"
        with pytest.raises(RuntimeError, match="outcomes remain unknown"):
            await asyncio.to_thread(command.downgrade, cfg, remove_recovery)
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == bootstrap._get_head_revision()
            assert (await conn.execute(sa.text("SELECT status,attempt_id FROM subagent_batch_items"))).one() == ("outcome_unknown", "attempt")
            await assert_upstream_shape(conn)
            assert (await conn.execute(sa.text("SELECT retry_generation FROM subagent_batch_items"))).scalar_one() == expected_generation
        # Rolling back the other branch keeps the active recovery fence.
        await asyncio.to_thread(command.downgrade, cfg, "0055_thread_shares@0052_batch_continuation")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == "0053_batch_recovery"
            assert not await conn.run_sync(lambda sync: sa.inspect(sync).has_table("thread_shares"))
            assert (await conn.execute(sa.text("SELECT attempt_id FROM subagent_batch_items"))).scalar_one() == "attempt"
        await asyncio.to_thread(command.upgrade, cfg, "head")
        async with engine.begin() as conn:
            await conn.execute(sa.text("UPDATE subagent_batch_items SET status='cancelled', retry_generation=9"))
        await asyncio.to_thread(command.downgrade, cfg, remove_recovery)
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == UPSTREAM_HEAD
            await assert_upstream_shape(conn)
            columns = await conn.run_sync(lambda sync: {col["name"] for col in sa.inspect(sync).get_columns("subagent_batch_items")})
            assert not {"attempt_id", "dispatch_started_at"} & columns
            assert (await conn.execute(sa.text("SELECT result FROM subagent_batch_items"))).scalar_one() == "old report"
            assert (await conn.execute(sa.text("SELECT retry_generation FROM subagent_batch_items"))).scalar_one() == 9
        await bootstrap.bootstrap_schema(engine, backend=backend, postgres_schema=schema or "")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT attempt_id FROM subagent_batch_items"))).scalar_one() is None
            assert (await conn.execute(sa.text("SELECT retry_generation FROM subagent_batch_items"))).scalar_one() == 9
    finally:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
