"""Recovery metadata upgrades preserve reports and cannot discard active fences."""

import asyncio
import os
import uuid
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.ext.asyncio import create_async_engine
from support.postgres import asyncpg_test_url

from deerflow.persistence import bootstrap
from deerflow.persistence.agents.model import AgentRow, AgentShareRow
from deerflow.persistence.postgres_schema import build_asyncpg_connect_args
from deerflow.persistence.user.model import UserGroupRow, UserRow

HEAD = "0074_subagent_checkpoint_writers"
RUN_FINAL_OUTPUT_REVISION = "0073_run_final_output"
CRON_CURSOR_REVISION = "0072_scheduled_cron_cursor"
BATCH_CLAIM_ORDER_REVISION = "0071_batch_claim_order_index"
GROUP_SHARED_AGENTS_REVISION = "0070_group_shared_agents"
RECOVERY_REVISION = "0069_batch_recovery"
UPSTREAM_HEAD = "0068_coordination_parent_thread"
PROVIDER_BACKOFF_REVISIONS = ("0067_batch_item_provider_backoff", UPSTREAM_HEAD)
RETRY_GENERATION_REVISIONS = ("0065_batch_item_retry_generation", *PROVIDER_BACKOFF_REVISIONS)
PROVIDER_DATA = sa.text("SELECT not_before, provider_retries FROM subagent_batch_items WHERE id='i'")
COORDINATION_DATA = sa.text("SELECT parent_thread_id, parent_run_id, title, wakeup_state FROM coord_tasks WHERE id='coord'")


async def assert_upstream_shape(conn):
    assert await conn.run_sync(lambda sync: sa.inspect(sync).has_table("thread_shares"))
    assert await conn.run_sync(lambda sync: sa.inspect(sync).has_table("mcp_oauth_attempts"))
    assert {"channel_origin", "run_settings", "parent_thread_id", "parent_run_id", "title", "wakeup_state"} <= await conn.run_sync(lambda sync: {col["name"] for col in sa.inspect(sync).get_columns("coord_tasks")})
    assert {"retry_generation", "not_before", "provider_retries"} <= await conn.run_sync(lambda sync: {col["name"] for col in sa.inspect(sync).get_columns("subagent_batch_items")})
    assert {"ix_coord_tasks_owner_created", "ix_coord_tasks_owner_parent_thread"} <= await conn.run_sync(lambda sync: {index["name"] for index in sa.inspect(sync).get_indexes("coord_tasks")})


async def assert_upstream_data(conn, provider, coordination):
    assert tuple((await conn.execute(PROVIDER_DATA)).one()) == provider
    row = (await conn.execute(COORDINATION_DATA)).one_or_none()
    assert (tuple(row) if row is not None else None) == coordination


async def assert_claim_order_index(conn, present):
    indexes = await conn.run_sync(lambda sync: {index["name"]: index["column_names"] for index in sa.inspect(sync).get_indexes("subagent_batches")})
    if present:
        assert indexes.get("ix_subagent_batches_claim_order") == ["created_at", "id"]
    else:
        assert "ix_subagent_batches_claim_order" not in indexes


async def assert_sharing_preserved(conn):
    # Check before bootstrap can recreate empty tables and advance the version.
    assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalars().all() == [HEAD]
    await assert_claim_order_index(conn, True)
    assert (await conn.execute(sa.text("SELECT user_id, provider, group_name FROM user_groups"))).one() == ("u", "oidc", "team")
    assert (await conn.execute(sa.text("SELECT agent_id, provider, group_name, agent_name FROM agent_shares"))).one() == ("a", "oidc", "team", "helper")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_standard_single_step_downgrade_preserves_one_upstream_head(tmp_path, backend):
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
        await bootstrap.bootstrap_schema(engine, backend=backend, postgres_schema=schema or "")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalars().all() == [HEAD]
            await assert_upstream_shape(conn)
            await assert_claim_order_index(conn, True)
            assert await conn.run_sync(lambda sync: sa.inspect(sync).has_table("subagent_checkpoint_writers"))
        await asyncio.to_thread(command.downgrade, cfg, "-1")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalars().all() == [RUN_FINAL_OUTPUT_REVISION]
            tables = await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
            assert "subagent_checkpoint_writers" not in tables
            assert "final_output" in await conn.run_sync(lambda sync: {col["name"] for col in sa.inspect(sync).get_columns("runs")})
            assert {"user_groups", "agent_shares"} <= tables
        await asyncio.to_thread(command.downgrade, cfg, "-1")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalars().all() == [CRON_CURSOR_REVISION]
            assert "final_output" not in await conn.run_sync(lambda sync: {col["name"] for col in sa.inspect(sync).get_columns("runs")})
            assert "cron_cursor_local" in await conn.run_sync(lambda sync: {col["name"] for col in sa.inspect(sync).get_columns("scheduled_tasks")})
        await asyncio.to_thread(command.downgrade, cfg, "-1")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalars().all() == [BATCH_CLAIM_ORDER_REVISION]
            assert "cron_cursor_local" not in await conn.run_sync(lambda sync: {col["name"] for col in sa.inspect(sync).get_columns("scheduled_tasks")})
            await assert_claim_order_index(conn, True)
        await asyncio.to_thread(command.downgrade, cfg, "-1")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalars().all() == [GROUP_SHARED_AGENTS_REVISION]
            await assert_claim_order_index(conn, False)
            assert {"user_groups", "agent_shares"} <= await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
        await asyncio.to_thread(command.downgrade, cfg, "-1")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalars().all() == [RECOVERY_REVISION]
            assert not {"user_groups", "agent_shares"} & await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
            assert "recovery_policy" in await conn.run_sync(lambda sync: {col["name"] for col in sa.inspect(sync).get_columns("subagent_batches")})
        await asyncio.to_thread(command.downgrade, cfg, "-1")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalars().all() == [UPSTREAM_HEAD]
            await assert_upstream_shape(conn)
            await assert_claim_order_index(conn, False)
        await bootstrap.bootstrap_schema(engine, backend=backend, postgres_schema=schema or "")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalars().all() == [HEAD]
            await assert_upstream_shape(conn)
            await assert_claim_order_index(conn, True)
    finally:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
# One start per distinct set of stored columns. Upgrading from 0052 already runs
# every later revision, and the skipped starts hold the same batch data.
@pytest.mark.parametrize("previous", ["0052_batch_continuation", *RETRY_GENERATION_REVISIONS, GROUP_SHARED_AGENTS_REVISION])
async def test_batch_recovery_upgrade_preserves_legacy_rows_and_guards_downgrade(tmp_path, backend, previous):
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
        expected_provider = (None, 0)
        expected_coordination = None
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
            if previous in RETRY_GENERATION_REVISIONS:
                await conn.execute(sa.text("UPDATE subagent_batch_items SET retry_generation=7"))
            if previous in PROVIDER_BACKOFF_REVISIONS:
                await conn.execute(sa.text("UPDATE subagent_batch_items SET not_before=CURRENT_TIMESTAMP, provider_retries=4"))
                expected_provider = tuple((await conn.execute(PROVIDER_DATA)).one())
            if previous == UPSTREAM_HEAD:
                table = await conn.run_sync(lambda sync: sa.Table("coord_tasks", sa.MetaData(), autoload_with=sync))
                now = datetime.now(UTC)
                await conn.execute(
                    sa.insert(table).values(
                        id="coord",
                        owner_id="u",
                        request_id="request",
                        root_id="coord",
                        depends_on=[],
                        objective="Preserve existing coordination work",
                        status="succeeded",
                        revision=3,
                        execution_epoch=2,
                        latest_input_seq=1,
                        parent_thread_id="parent-thread",
                        parent_run_id="parent-run",
                        title="Existing worker",
                        wakeup_state={"pending": ["wake-1"]},
                        created_at=now,
                        updated_at=now,
                    )
                )
                expected_coordination = tuple((await conn.execute(COORDINATION_DATA)).one())
        await bootstrap.bootstrap_schema(engine, backend=backend, postgres_schema=schema or "")
        await bootstrap.bootstrap_schema(engine, backend=backend, postgres_schema=schema or "")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalars().all() == [HEAD]
            await assert_upstream_shape(conn)
            await assert_claim_order_index(conn, True)
            await assert_upstream_data(conn, expected_provider, expected_coordination)
            assert (await conn.execute(sa.text("SELECT recovery_policy FROM subagent_batches"))).scalar_one() is None
            assert tuple((await conn.execute(sa.text("SELECT status,result,attempt_id,dispatch_started_at FROM subagent_batch_items"))).one()) == ("succeeded", "old report", None, None)
            expected_generation = 7 if previous in RETRY_GENERATION_REVISIONS else None
            assert (await conn.execute(sa.text("SELECT retry_generation FROM subagent_batch_items"))).scalar_one() == expected_generation
        async with engine.begin() as conn:
            await conn.execute(UserRow.__table__.insert().values(id="u", email="user@example.com"))
            await conn.execute(AgentRow.__table__.insert().values(id="a", user_id="u", name="helper"))
            await conn.execute(UserGroupRow.__table__.insert().values(user_id="u", provider="oidc", group_name="team"))
            await conn.execute(AgentShareRow.__table__.insert().values(agent_id="a", provider="oidc", group_name="team", agent_name="helper"))
            await conn.execute(sa.text("UPDATE subagent_batches SET recovery_policy='conservative', status='running'"))
            await conn.execute(sa.text("UPDATE subagent_batch_items SET status='outcome_unknown', attempt_id='attempt', dispatch_started_at=CURRENT_TIMESTAMP"))
        for target in (UPSTREAM_HEAD, "0052_batch_continuation"):
            with pytest.raises(RuntimeError, match="conservative batches remain active"):
                await asyncio.to_thread(command.downgrade, cfg, target)
            async with engine.connect() as conn:
                await assert_sharing_preserved(conn)
            await bootstrap.bootstrap_schema(engine, backend=backend, postgres_schema=schema or "")
        async with engine.begin() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == bootstrap._get_head_revision()
            await assert_upstream_shape(conn)
            await assert_claim_order_index(conn, True)
            await assert_upstream_data(conn, expected_provider, expected_coordination)
            assert (await conn.execute(sa.text("SELECT retry_generation FROM subagent_batch_items"))).scalar_one() == expected_generation
            await conn.execute(sa.text("UPDATE subagent_batches SET status='cancelled'"))
        with pytest.raises(RuntimeError, match="outcomes remain unknown"):
            await asyncio.to_thread(command.downgrade, cfg, UPSTREAM_HEAD)
        async with engine.connect() as conn:
            await assert_sharing_preserved(conn)
        # An explicit downgrade to the guarded revision can still commit.
        await asyncio.to_thread(command.downgrade, cfg, RECOVERY_REVISION)
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == RECOVERY_REVISION
            await assert_claim_order_index(conn, False)
        remove_recovery = "-1"
        with pytest.raises(RuntimeError, match="outcomes remain unknown"):
            await asyncio.to_thread(command.downgrade, cfg, remove_recovery)
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == RECOVERY_REVISION
            await assert_claim_order_index(conn, False)
            assert (await conn.execute(sa.text("SELECT status,attempt_id FROM subagent_batch_items"))).one() == ("outcome_unknown", "attempt")
            await assert_upstream_shape(conn)
            await assert_upstream_data(conn, expected_provider, expected_coordination)
            assert (await conn.execute(sa.text("SELECT retry_generation FROM subagent_batch_items"))).scalar_one() == expected_generation
        await bootstrap.bootstrap_schema(engine, backend=backend, postgres_schema=schema or "")
        async with engine.begin() as conn:
            await conn.execute(sa.text("UPDATE subagent_batch_items SET status='cancelled', retry_generation=9"))
        await asyncio.to_thread(command.downgrade, cfg, UPSTREAM_HEAD)
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == UPSTREAM_HEAD
            await assert_upstream_shape(conn)
            await assert_claim_order_index(conn, False)
            await assert_upstream_data(conn, expected_provider, expected_coordination)
            columns = await conn.run_sync(lambda sync: {col["name"] for col in sa.inspect(sync).get_columns("subagent_batch_items")})
            assert not {"attempt_id", "dispatch_started_at"} & columns
            assert "recovery_policy" not in await conn.run_sync(lambda sync: {col["name"] for col in sa.inspect(sync).get_columns("subagent_batches")})
            assert (await conn.execute(sa.text("SELECT result FROM subagent_batch_items"))).scalar_one() == "old report"
            assert (await conn.execute(sa.text("SELECT retry_generation FROM subagent_batch_items"))).scalar_one() == 9
        await bootstrap.bootstrap_schema(engine, backend=backend, postgres_schema=schema or "")
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalars().all() == [HEAD]
            await assert_upstream_shape(conn)
            await assert_claim_order_index(conn, True)
            await assert_upstream_data(conn, expected_provider, expected_coordination)
            assert (await conn.execute(sa.text("SELECT attempt_id FROM subagent_batch_items"))).scalar_one() is None
            assert (await conn.execute(sa.text("SELECT retry_generation FROM subagent_batch_items"))).scalar_one() == 9
    finally:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
