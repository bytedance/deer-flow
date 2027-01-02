"""Shared SQL fixtures and synchronization for batch retry tests."""

import os
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from deerflow.config.database_config import DatabaseConfig
from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY
from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
from deerflow.persistence.subagent_batches import SubagentBatchRepository
from deerflow.persistence.subagent_batches.model import SubagentBatchItemRow
from deerflow.persistence.thread_meta import ThreadMetaRepository
from support.postgres import asyncpg_test_url


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def batch_repository(tmp_path, request):
    schema = None
    if request.param == "postgres":
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI")
        schema = f"batch_retry_{uuid.uuid4().hex}"
        config = DatabaseConfig(backend="postgres", postgres_url=asyncpg_test_url(uri), postgres_schema=schema)
    else:
        config = DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path))
    try:
        await init_engine_from_config(config)
        if schema:
            async with get_session_factory()() as session:
                assert await session.scalar(text("SELECT current_schema()")) == schema
        yield SubagentBatchRepository(get_session_factory())
    finally:
        await close_engine()
        if schema:
            engine = create_async_engine(config.app_sqlalchemy_url)
            try:
                async with engine.begin() as connection:
                    await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            finally:
                await engine.dispose()


async def create_batch(repo, *, count=4, max_live=2, max_running=1, max_attempts=2, continuation=None, preview_count=None, recovery_policy="retry", batch_id="batch-1"):
    execution_spec = {
        "subagent_config": {"name": "general-purpose", "description": "test", "system_prompt": "private instructions"},
        "authz_attributes": {"tenant": "private-tenant"},
    }
    if preview_count is not None:
        threads = ThreadMetaRepository(repo._sf)
        thread = await threads.get("thread-1", user_id="user-1")
        if thread is None:
            thread = await threads.create("thread-1", user_id="user-1")
        execution_spec[THREAD_INCARNATION_CONTEXT_KEY] = thread["incarnation"]
    return await repo.create_batch(
        batch_id=batch_id,
        user_id="user-1",
        thread_id="thread-1",
        run_id="run-1",
        tool_call_id="call-1",
        submission_key="run-1:call-1" if batch_id == "batch-1" else f"run-1:call-1:{batch_id}",
        title="Research records",
        subagent_type="general-purpose",
        items=[{"key": f"item-{i}", "prompt": f"Process {i}"} for i in range(count)],
        max_live_items=max_live,
        max_running_items=max_running,
        max_attempts=max_attempts,
        execution_spec=execution_spec,
        continuation=continuation,
        recovery_policy=recovery_policy,
        **({"preview_count": preview_count} if preview_count is not None else {}),
    )


async def finalize_item(repo, item_id, *, owner, succeeded=False, at=None, error="permanent", token_usage=None, missing_usage=None):
    return await repo.finalize_item(
        item_id,
        lease_owner=owner,
        succeeded=succeeded,
        result="done" if succeeded else None,
        result_preview="done" if succeeded else None,
        result_truncated=False,
        error=None if succeeded else error,
        stop_reason=None,
        token_usage=token_usage,
        missing_usage=missing_usage,
        model_name="model-a",
        completed_at=at or datetime.now(UTC),
    )


async def fail_first_item(repo, now):
    item = (await repo.claim_items(now=now, lease_owner="worker-1", lease_seconds=60, limit=1))[0]
    assert await finalize_item(repo, item["id"], owner="worker-1", at=now)
    return item


async def item_state(sessions, item_id):
    async with sessions() as session:
        return dict((await session.execute(select(SubagentBatchItemRow.__table__).where(SubagentBatchItemRow.id == item_id))).mappings().one())


class RetrySession:
    """Run a callback at the real item read or conditional update."""

    def __init__(self, session, after_read=None, after_write=None):
        self._session = session
        self._after_read = after_read
        self._after_write = after_write

    def __getattr__(self, name):
        return getattr(self._session, name)

    async def __aenter__(self):
        await self._session.__aenter__()
        return self

    async def __aexit__(self, *exc_info):
        return await self._session.__aexit__(*exc_info)

    async def get(self, entity, ident, **kwargs):
        row = await self._session.get(entity, ident, **kwargs)
        if entity is SubagentBatchItemRow and self._after_read is not None:
            await self._after_read()
        return row

    async def execute(self, statement, *args, **kwargs):
        result = await self._session.execute(statement, *args, **kwargs)
        if self._after_write is not None and getattr(statement, "is_update", False) and statement.table.name == "subagent_batch_items":
            assert result.rowcount == 1
            await self._after_write()
        return result
