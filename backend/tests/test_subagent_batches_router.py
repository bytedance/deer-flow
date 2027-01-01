import asyncio
import json
import re
from datetime import UTC, datetime
from enum import Enum
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from _router_auth_helpers import make_authed_test_app
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event, update
from support.subagent_batches import RetrySession, create_batch, fail_first_item, finalize_item, item_state
from support.subagent_batches import batch_repository as batch_repository

from app.gateway.app import create_app
from app.gateway.auth_disabled import AUTH_SOURCE_SESSION
from app.gateway.routers import subagent_batches
from deerflow.config.database_config import DatabaseConfig
from deerflow.config.subagent_batches_config import SubagentBatchesConfig
from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
from deerflow.persistence.engine import close_engine, get_engine, get_session_factory, init_engine_from_config
from deerflow.persistence.subagent_batches import SubagentBatchRepository
from deerflow.persistence.subagent_batches.model import SubagentBatchItemRow
from deerflow.persistence.thread_meta import ThreadMetaRepository
from deerflow.subagents import batch_service


def _batch(**overrides):
    return {
        "id": "batch-1",
        "user_id": "user-1",
        "thread_id": "thread-1",
        "status": "running",
        "total_items": 2,
        "counts": {"running": 1, "pending": 1},
        **overrides,
    }


class Repository:
    def __init__(self) -> None:
        self.batch = _batch()

    async def get_batch(self, batch_id, *, user_id):
        if batch_id != self.batch["id"] or user_id != self.batch["user_id"]:
            return None
        return self.batch

    async def list_by_thread(self, thread_id, *, user_id, limit):
        assert (thread_id, user_id, limit) == ("thread-1", "user-1", 20)
        return [self.batch]


def _request(repo, *, available=True, service=None):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                subagent_batch_repo=repo,
                subagent_batch_service=service,
                subagent_batches_available=available,
            )
        )
    )


def test_gateway_mounts_subagent_batch_routes() -> None:
    paths = {route.path for route in create_app().routes}
    assert "/api/threads/{thread_id}/subagent-batches" in paths
    assert "/api/threads/{thread_id}/subagent-batches/{batch_id}/items" in paths
    assert "/api/threads/{thread_id}/subagent-batches/{batch_id}/items/{position}" in paths
    assert "/api/threads/{thread_id}/subagent-batches/{batch_id}/results.jsonl" in paths


def test_get_batch_item_rejects_position_beyond_sqlite_integer_range(monkeypatch) -> None:
    app = make_authed_test_app()
    app.include_router(subagent_batches.router)
    repo = AsyncMock()
    repo.get_batch = AsyncMock(return_value=None)
    app.state.subagent_batch_repo = repo
    app.state.subagent_batch_service = AsyncMock()
    monkeypatch.setattr(subagent_batches, "get_current_user", AsyncMock(return_value="user-1"))
    with TestClient(app) as client:
        at_limit = client.get("/api/threads/thread-1/subagent-batches/batch-1/items/9223372036854775807")
        beyond = client.get("/api/threads/thread-1/subagent-batches/batch-1/items/9223372036854775808")

    assert at_limit.status_code == 404
    assert beyond.status_code == 422


@pytest.mark.asyncio
async def test_list_and_detail_are_owner_scoped(monkeypatch) -> None:
    repo = Repository()
    request = _request(repo)
    monkeypatch.setattr(subagent_batches, "get_current_user", AsyncMock(return_value="user-1"))

    listed = await subagent_batches.list_batches.__wrapped__(thread_id="thread-1", request=request, limit=20)
    detail = await subagent_batches.get_batch.__wrapped__(thread_id="thread-1", batch_id="batch-1", request=request)

    assert listed == [repo.batch]
    assert detail == repo.batch

    with pytest.raises(HTTPException) as cross_thread:
        await subagent_batches.get_batch.__wrapped__(thread_id="thread-2", batch_id="batch-1", request=request)
    assert cross_thread.value.status_code == 404


@pytest.mark.asyncio
async def test_item_list_route_never_reads_full_results(monkeypatch, tmp_path) -> None:
    # The workspace polls this route every 2 s; only the JSONL export may pay
    # for full reports, evidence JSON and prompts.
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        repo = SubagentBatchRepository(get_session_factory())
        await repo.create_batch(
            batch_id="batch-1",
            user_id="user-1",
            thread_id="thread-1",
            run_id=None,
            tool_call_id=None,
            submission_key="submission-1",
            title="Research",
            subagent_type="general-purpose",
            items=[{"key": "one", "prompt": "private prompt"}],
            max_live_items=1,
            max_running_items=1,
            max_attempts=1,
            execution_spec={},
        )
        async with get_session_factory()() as session:
            await session.execute(update(SubagentBatchItemRow).where(SubagentBatchItemRow.batch_id == "batch-1").values(status="succeeded", result="full report", result_artifact={"knowledge_sources": {}}, result_preview="preview"))
            await session.commit()
        monkeypatch.setattr(subagent_batches, "get_current_user", AsyncMock(return_value="user-1"))
        statements = []
        sync_engine = get_engine().sync_engine
        listener = lambda *args, **kwargs: statements.append(args[2])  # noqa: E731
        event.listen(sync_engine, "before_cursor_execute", listener)
        try:
            items = await subagent_batches.list_batch_items.__wrapped__(thread_id="thread-1", batch_id="batch-1", request=_request(repo), offset=0, limit=100, status=None)
        finally:
            event.remove(sync_engine, "before_cursor_execute", listener)
    finally:
        await close_engine()

    assert [item["result_preview"] for item in items] == ["preview"]
    assert not {"prompt", "result", "result_artifact"} & items[0].keys()
    item_columns = set().union(*(re.findall(r"subagent_batch_items\.(\w+)", statement) for statement in statements if "FROM subagent_batch_items" in statement))
    assert "result_preview" in item_columns
    assert not {"prompt", "result", "result_artifact"} & item_columns


@pytest.mark.asyncio
async def test_selected_item_route_returns_service_projection_and_scopes_thread(monkeypatch) -> None:
    repo = Repository()
    service = AsyncMock()
    service.read_browser_batch_item.return_value = {
        "id": "item-1",
        "position": 0,
        "status": "succeeded",
        "report": "full report",
        "evidence": None,
    }
    monkeypatch.setattr(subagent_batches, "get_current_user", AsyncMock(return_value="user-1"))

    result = await subagent_batches.get_batch_item.__wrapped__(
        thread_id="thread-1",
        batch_id="batch-1",
        position=0,
        request=_request(repo, service=service),
    )

    assert result["report"] == "full report"
    service.read_browser_batch_item.assert_awaited_once_with(
        batch_id="batch-1",
        user_id="user-1",
        thread_id="thread-1",
        position=0,
    )

    service.read_browser_batch_item.return_value = None
    with pytest.raises(HTTPException) as missing:
        await subagent_batches.get_batch_item.__wrapped__(
            thread_id="thread-1",
            batch_id="batch-1",
            position=1,
            request=_request(repo, service=service),
        )
    assert missing.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(("continuation", "can_cancel"), [(None, False), ("pending", False), ("dispatched", False), ("dispatched", True)])
async def test_cancel_requires_running_worker_and_exact_owner(monkeypatch, continuation, can_cancel) -> None:
    from app.gateway.authz import AuthContext

    repo = Repository()
    repo.batch["continuation_status"] = continuation
    service = AsyncMock()
    service.cancel_batch.return_value = _batch(status="cancelled")
    monkeypatch.setattr(subagent_batches, "get_current_user", AsyncMock(return_value="user-1"))
    request = _request(repo, service=service)
    request.state = SimpleNamespace(auth_source="pat", auth=AuthContext(None, ["threads:write", *(["runs:cancel"] if can_cancel else [])]))
    if continuation and not can_cancel:
        with pytest.raises(HTTPException) as denied:
            await subagent_batches.cancel_batch.__wrapped__(thread_id="thread-1", batch_id="batch-1", request=request)
        assert denied.value.status_code == 403
        service.cancel_batch.assert_not_awaited()
        return

    result = await subagent_batches.cancel_batch.__wrapped__(
        thread_id="thread-1",
        batch_id="batch-1",
        request=request,
    )
    assert result["status"] == "cancelled"
    service.cancel_batch.assert_awaited_once_with(batch_id="batch-1", user_id="user-1")

    with pytest.raises(HTTPException) as unavailable:
        await subagent_batches.cancel_batch.__wrapped__(
            thread_id="thread-1",
            batch_id="batch-1",
            request=_request(repo, available=False, service=service),
        )
    assert unavailable.value.status_code == 503


@pytest.mark.asyncio
async def test_jsonl_export_reads_full_results_in_small_pages(monkeypatch, batch_repository) -> None:
    repo = batch_repository
    await create_batch(repo, count=25)
    async with get_session_factory().begin() as session:
        await session.execute(update(SubagentBatchItemRow).values(result="done", status="succeeded"))
        # A gap across the page boundary must not skip or duplicate rows.
        await session.execute(update(SubagentBatchItemRow).where(SubagentBatchItemRow.position >= 9).values(position=SubagentBatchItemRow.position + 100))
    monkeypatch.setattr(subagent_batches, "get_current_user", AsyncMock(return_value="user-1"))
    response = await subagent_batches.export_batch_results.__wrapped__(thread_id="thread-1", batch_id="batch-1", request=_request(repo))
    queries = []

    def record_query(conn, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", record_query)
    try:
        rows = []
        async for line in response.body_iterator:
            # A row can hold 2M characters. Fetch ten at a time, one query per page.
            assert len(queries) == len(rows) // 10 + 1
            rows.append(json.loads(line))
    finally:
        event.remove(engine, "before_cursor_execute", record_query)

    assert [row["position"] for row in rows] == [*range(9), *range(109, 125)]
    assert all(row["result"] == "done" and "prompt" not in row for row in rows)
    assert len(queries) == 3


@pytest.mark.asyncio
async def test_export_page_checks_owner_and_thread(batch_repository):
    await create_batch(batch_repository)
    for user, thread in [("other", "thread-1"), ("user-1", "other")]:
        assert await batch_repository.list_export_page("batch-1", user_id=user, thread_id=thread, after_position=0, limit=10) == []


class _RetryStatus(Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self):
        return self is not _RetryStatus.RUNNING


@pytest_asyncio.fixture
async def retry_api(batch_repository, tmp_path, monkeypatch):
    repo = batch_repository
    user = SimpleNamespace(id="user-1", system_role="user")
    app = make_authed_test_app(user_factory=lambda: user, bind_current_user=True)
    app.include_router(subagent_batches.router)

    @app.middleware("http")
    async def session_source(request, call_next):
        request.state.auth_source = AUTH_SOURCE_SESSION
        return await call_next(request)

    state = SimpleNamespace(app=app, repo=repo, results={}, starts=0, output=tmp_path / "executions.txt")

    class Executor:
        def __init__(self, **kwargs):
            pass

        def execute_async(self, prompt, task_id=None):
            state.starts += 1
            # One append per launch exposes an unintended extra execution.
            with state.output.open("a", encoding="utf-8") as stream:
                stream.write("fixed-work\n")
            execution_id = f"{task_id}:{state.starts}"
            state.results[execution_id] = SimpleNamespace(status=_RetryStatus.RUNNING, result="fixed report", error=None, stop_reason=None, token_usage_records=[], bash_executions=[])
            return execution_id

    def cancel(execution_id):
        state.results[execution_id].status = _RetryStatus.CANCELLED

    monkeypatch.setattr(batch_service, "SubagentExecutor", Executor)
    monkeypatch.setattr(batch_service, "SubagentStatus", _RetryStatus)
    monkeypatch.setattr(batch_service, "get_background_task_result", state.results.get)
    monkeypatch.setattr(batch_service, "cleanup_background_task", lambda _: None)
    monkeypatch.setattr(batch_service, "request_cancel_background_task", cancel)
    monkeypatch.setattr(batch_service, "resolve_subagent_model_name", lambda *args, **kwargs: "fixed-model")
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **kwargs: [])
    state.service = batch_service.SubagentBatchService(
        repository=repo,
        config=SubagentBatchesConfig(lease_seconds=30, poll_interval_seconds=0.1),
        runtime_config=SubagentRuntimeConfig(),
        app_config=SimpleNamespace(),
    )
    app.state.subagent_batch_repo = repo
    app.state.subagent_batch_service = state.service
    app.state.subagent_batches_available = True
    app.state.thread_store = ThreadMetaRepository(repo._sf)
    try:
        await app.state.thread_store.create("thread-1", user_id="user-1")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            state.client = client
            yield state
    finally:
        await state.service.stop()


@pytest.mark.asyncio
async def test_resume_ready_dependents_through_owner_route(retry_api):
    repo = retry_api.repo
    await repo.create_batch(
        batch_id="batch-1",
        user_id="user-1",
        thread_id="thread-1",
        run_id="run",
        tool_call_id="call",
        submission_key="run:call",
        title="Fan-out",
        subagent_type="general-purpose",
        max_live_items=2,
        max_running_items=1,
        max_attempts=1,
        execution_spec={},
        items=[{"key": "a", "prompt": "Read"}, *[{"key": str(i), "prompt": "Use A", "depends_on": ["a"]} for i in range(100)]],
    )
    now = datetime.now(UTC)
    source = (await fail_first_item(repo, now))["id"]

    async def claim():
        return await repo.claim_items(now=datetime.now(UTC), lease_owner="worker", lease_seconds=60, limit=10)

    assert await claim() == []
    url = f"/api/threads/thread-1/subagent-batches/batch-1/items/{source}"
    endpoint = f"{url}/resume-dependents"
    assert (await retry_api.client.post(endpoint)).status_code == 409
    assert (await retry_api.client.post(f"{url}/retry")).status_code == 200
    (retry,) = await claim()
    assert retry["id"] == source
    assert await finalize_item(repo, source, owner="worker", succeeded=True)
    before = await item_state(repo._sf, source)
    assert await repo.resume_dependents("batch-1", source, thread_id="thread-1", user_id="other") is None
    assert await repo.resume_dependents("batch-1", source, thread_id="other", user_id="user-1") is None
    assert (await retry_api.client.post(endpoint.replace("batch-1", "missing"))).status_code == 404
    assert (await retry_api.client.post(endpoint.replace(source, "missing"))).status_code == 409
    assert (await retry_api.client.post(endpoint)).json() == {"resumed": 100}
    assert (await retry_api.client.post(endpoint)).json() == {"resumed": 0}
    assert await item_state(repo._sf, source) == before
    (child,) = await claim()
    assert child["attempt"] == 1
    assert await finalize_item(repo, child["id"], owner="worker", error="A prerequisite did not complete successfully")
    assert (await retry_api.client.post(endpoint)).json() == {"resumed": 0}
    assert (await item_state(repo._sf, child["id"]))["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_repository", ["sqlite"], indirect=True)
async def test_stale_retry_returns_conflict_and_only_fresh_retry_launches_again(retry_api, monkeypatch):
    api = retry_api
    await create_batch(api.repo, count=1, max_attempts=1)
    item = await fail_first_item(api.repo, datetime.now(UTC))
    url = f"/api/threads/thread-1/subagent-batches/batch-1/items/{item['id']}/retry"
    before = {}

    async def execute(*, succeeded):
        await api.service.run_once(now=datetime.now(UTC))
        async with asyncio.timeout(10):
            while (await item_state(api.repo._sf, item["id"]))["status"] != "running":
                await asyncio.sleep(0)
        for execution_id in api.service._execution_ids.values():
            result = api.results[execution_id]
            result.status = _RetryStatus.COMPLETED if succeeded else _RetryStatus.FAILED
            result.error = None if succeeded else "new execution failure"
        await asyncio.wait_for(asyncio.gather(*list(api.service._executions.values())), 10)

    async def advance_winner():
        monkeypatch.setattr(api.app.state, "subagent_batch_repo", api.repo)
        assert (await api.client.post(url)).status_code == 200
        await execute(succeeded=False)
        before.update(await item_state(api.repo._sf, item["id"]))
        assert before["status"] == "failed" and before["error"] == "new execution failure"

    stale = SubagentBatchRepository(lambda: RetrySession(api.repo._sf(), after_read=advance_winner))
    monkeypatch.setattr(api.app.state, "subagent_batch_repo", stale)
    response = await api.client.post(url)
    assert response.status_code == 409
    assert response.json()["detail"] == "Only failed items of a batch that is not cancelled can be retried"
    assert await item_state(api.repo._sf, item["id"]) == before
    assert api.starts == 1
    assert api.output.read_text(encoding="utf-8") == "fixed-work\n"

    assert (await api.client.post(url)).status_code == 200
    await execute(succeeded=True)
    assert api.starts == 2
    assert api.output.read_text(encoding="utf-8") == "fixed-work\n" * 2
    exported = await api.client.get("/api/threads/thread-1/subagent-batches/batch-1/results.jsonl")
    assert exported.status_code == 200
    assert [(row["status"], row["result"]) for row in map(json.loads, exported.text.splitlines())] == [("succeeded", "fixed report")]
