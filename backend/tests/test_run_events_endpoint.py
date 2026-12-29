"""The /events route forwards task_id + after_seq to the store (#3779).

The subtask card pages through one subagent task's persisted steps via these
query params; this locks the wiring so a rename/typo can't silently drop them
(which would make reload backfill fetch the whole run again, or nothing).
"""

import asyncio
import hashlib
import multiprocessing
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from langchain_core.messages import HumanMessage

from deerflow.agents.middlewares.dynamic_context_middleware import DynamicContextMiddleware
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.journal import RunJournal


class _ModelRequestFake:
    """Minimal ModelRequest stand-in for the wrap_model_call hooks."""

    def __init__(self, messages, runtime):
        self.messages = list(messages)
        self.runtime = runtime

    def override(self, **kwargs):
        return _ModelRequestFake(kwargs.get("messages", self.messages), self.runtime)


@pytest.mark.anyio
async def test_list_run_events_forwards_task_id_and_after_seq():
    from app.gateway.routers.thread_runs import list_run_events

    calls: dict = {}

    class FakeStore:
        async def list_events(self, thread_id, run_id, *, event_types=None, task_id=None, limit=500, after_seq=None, user_id=None):
            calls.update(thread_id=thread_id, run_id=run_id, event_types=event_types, task_id=task_id, limit=limit, after_seq=after_seq, user_id=user_id)
            return [{"seq": 1, "event_type": "subagent.step"}]

    class FakeState:
        run_event_store = FakeStore()

    class FakeApp:
        state = FakeState()

    class FakeRequest:
        app = FakeApp()
        _deerflow_test_bypass_auth = True
        cookies: dict = {}

    query = dict(
        thread_id="t1",
        run_id="r1",
        request=FakeRequest(),
        event_types="subagent.start,subagent.step,subagent.end",
        task_id="task-A",
        limit=500,
        after_seq=7,
    )
    result = await list_run_events(**query)

    assert result == [{"seq": 1, "event_type": "subagent.step"}]
    assert calls["task_id"] == "task-A"
    assert calls["after_seq"] == 7
    assert calls["event_types"] == ["subagent.start", "subagent.step", "subagent.end"]
    assert calls["user_id"] is None

    calls.clear()
    with pytest.raises(HTTPException) as exc:
        await list_run_events(**query, dispatch_message_id="dispatch-a")
    assert exc.value.status_code == 501
    assert calls == {}


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["memory", "jsonl", "sqlite", "postgres"])
async def test_run_event_pages_do_not_mix_dispatches_that_share_call_zero(tmp_path, backend):
    from _router_auth_helpers import make_authed_test_app
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.schema import DropSchema
    from support.postgres import asyncpg_test_url

    from app.gateway.auth.models import User
    from app.gateway.routers import thread_runs
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
    from deerflow.runtime.events.store.db import DbRunEventStore
    from deerflow.runtime.events.store.jsonl import JsonlRunEventStore
    from deerflow.runtime.user_context import reset_current_user, set_current_user

    schema = None
    if backend == "postgres":
        uri = os.getenv("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI (run event filters on PostgreSQL)")
        schema = f"run_events_dispatch_{uuid4().hex}"
        await init_engine("postgres", url=asyncpg_test_url(uri), postgres_schema=schema)
    elif backend == "sqlite":
        await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'events.db'}", sqlite_dir=str(tmp_path))

    if backend == "memory":
        store = MemoryRunEventStore()
    elif backend == "jsonl":
        store = JsonlRunEventStore(tmp_path)
    else:
        store = DbRunEventStore(get_session_factory())

    user = User(id=uuid4(), email="dispatch-test@example.com", password_hash="x", system_role="user")
    app = make_authed_test_app(user_factory=lambda: user)
    app.include_router(thread_runs.router)
    app.state.run_event_store = store
    url = "/api/threads/t1/runs/r1/events"
    second_dispatch_id = "dispatch-b's + notes & review"
    token = set_current_user(user)
    try:
        for task_id, dispatch_id, step in [
            ("call_0", "dispatch-a", "first dispatch"),
            ("call_0", second_dispatch_id, "second dispatch, first step"),
            ("call_1", second_dispatch_id, "another call in the same dispatch"),
            ("call_0", "dispatch-a", "first dispatch, late step"),
            ("call_0", None, "legacy step"),
            ("call_0", second_dispatch_id, "second dispatch, second step"),
        ]:
            identity = {"task_id": task_id}
            if dispatch_id is not None:
                identity["dispatch_message_id"] = dispatch_id
            await store.put(
                thread_id="t1",
                run_id="r1",
                event_type="subagent.step",
                category="subagent",
                content={"text": step, **identity},
                metadata=identity,
            )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            params = {"task_id": "call_0", "event_types": "subagent.step"}
            dispatch_params = {**params, "dispatch_message_id": second_dispatch_id}
            first_page = (await client.get(url, params={**dispatch_params, "limit": 1})).raise_for_status().json()
            assert [event["content"]["text"] for event in first_page] == ["second dispatch, first step"]
            next_page = (await client.get(url, params={**dispatch_params, "after_seq": first_page[0]["seq"]})).raise_for_status().json()
            assert [event["content"]["text"] for event in next_page] == ["second dispatch, second step"]
            earlier = (await client.get(url, params={**params, "dispatch_message_id": "dispatch-a"})).raise_for_status().json()
            assert [event["content"]["text"] for event in earlier] == ["first dispatch", "first dispatch, late step"]
            unscoped = (await client.get(url, params=params)).raise_for_status().json()
            assert len(unscoped) == 5
            assert any(event["content"]["text"] == "legacy step" for event in unscoped)
    finally:
        reset_current_user(token)
        if backend in {"sqlite", "postgres"}:
            try:
                if schema is not None:
                    async with get_session_factory().begin() as session:
                        await session.execute(DropSchema(schema, cascade=True))
            finally:
                await close_engine()


@asynccontextmanager
async def _replay_gateway(tmp_path):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.gateway import deps
    from app.gateway.auth import AuthConfig
    from app.gateway.auth_middleware import AuthMiddleware
    from app.gateway.routers import auth, thread_runs
    from deerflow.config import paths
    from deerflow.config.app_config import AppConfig, pop_current_app_config, push_current_app_config
    from deerflow.config.authorization_config import AuthorizationConfig, AuthorizationProviderConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.persistence import engine
    from deerflow.persistence.run import RunRepository
    from deerflow.persistence.thread_meta.sql import ThreadMetaRepository
    from deerflow.runtime.events.store.db import DbRunEventStore
    from deerflow.runtime.runs.manager import RunManager

    # Dropping the persisted role on reopen would grant the default user access again.
    roles = {
        "user": {"routes": {"allow": ["threads:read", "runs:read"]}},
        "thread_reader": {"routes": {"allow": ["threads:read"]}},
    }
    provider = AuthorizationProviderConfig(use="deerflow.authz.rbac:RbacAuthorizationProvider", config={"roles": roles})
    config = AppConfig(sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"), authorization=AuthorizationConfig(enabled=True, provider=provider))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DEER_FLOW_HOME", str(tmp_path))
        patch.setattr(paths, "_paths", None)
        patch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
        patch.setattr("app.gateway.auth.config._auth_config", AuthConfig(jwt_secret="test-only-run-event-replay-session-key"))
        patch.setattr("app.gateway.authz._route_provider_entry", None)
        patch.setattr(deps, "_cached_repo", None)
        patch.setattr(deps, "_cached_local_provider", None)
        patch.setattr(engine, "_engine", None)
        patch.setattr(engine, "_session_factory", None)
        push_current_app_config(config)
        try:
            await engine.init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'events.db'}", sqlite_dir=str(tmp_path))
            sf = engine.get_session_factory()
            app = FastAPI()
            app.add_middleware(AuthMiddleware)
            app.include_router(auth.router)
            app.include_router(thread_runs.router)
            app.state.thread_store = ThreadMetaRepository(sf)
            app.state.run_manager = RunManager(store=RunRepository(sf))
            app.state.run_event_store = DbRunEventStore(sf)
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                yield client, app.state, deps.get_user_repository()
        finally:
            pop_current_app_config()
            await engine.close_engine()


async def _run_interleaved_steps(state, user):
    from langchain_core.messages import AIMessage
    from langgraph.config import get_stream_writer
    from langgraph.graph import START, MessagesState, StateGraph

    from deerflow.config.app_config import get_app_config
    from deerflow.extensions.registry import EMPTY_EXTENSIONS
    from deerflow.runtime.runs.schemas import RunStatus
    from deerflow.runtime.runs.worker import RunContext, run_agent
    from deerflow.runtime.stream_bridge import MemoryStreamBridge
    from deerflow.runtime.user_context import reset_current_user, set_current_user

    async def steps(_state):
        write = get_stream_writer()
        for dispatch, index, text in [("d1", 0, "first"), ("d2", 0, "other dispatch"), ("d1", 1, "second")]:
            write({"type": "task_running", "task_id": "call_0", "dispatch_message_id": dispatch, "message_index": index, "message": {"type": "ai", "content": text}})
        return {"messages": [AIMessage(content="done")]}

    graph = StateGraph(MessagesState).add_node("steps", steps).add_edge(START, "steps").compile()
    token = set_current_user(user)
    try:
        await state.thread_store.create("t1", user_id=str(user.id))
        run = await state.run_manager.create_or_reject("t1", user_id=str(user.id))
        await run_agent(
            MemoryStreamBridge(),
            state.run_manager,
            run,
            ctx=RunContext(checkpointer=None, event_store=state.run_event_store, app_config=get_app_config(), extensions=EMPTY_EXTENSIONS),
            agent_factory=lambda **kwargs: graph,
            graph_input={"messages": []},
            config={},
            stream_modes=["custom", "values"],
        )
        assert run.status == RunStatus.success
        return run.run_id
    finally:
        reset_current_user(token)


async def _check_revoked_cursor(client, state, users, uid, url, params, expected):
    store = state.run_event_store
    with mock.patch.object(store, "list_events", autospec=True, side_effect=store.list_events) as reads:
        assert (await client.get(url, params=params)).status_code == 403
        reads.assert_not_called()
    me = (await client.get("/api/v1/auth/me")).raise_for_status().json()
    assert me["id"] == uid and me["system_role"] == "thread_reader"
    assert me["permissions"] == ["threads:read"]

    await users.update_system_role(uid, "user")
    page = (await client.get(url, params=params)).raise_for_status().json()
    assert page == [expected]
    tail = (await client.get(url, params={**params, "after_seq": expected["seq"]})).raise_for_status().json()
    assert tail == []


def _reopen_replay(tmp_path, cookie, uid, url, params, expected):
    async def check():
        async with _replay_gateway(tmp_path) as (client, state, users):
            client.cookies.set("access_token", cookie)
            await _check_revoked_cursor(client, state, users, uid, url, params, expected)
            run = await state.run_manager.get(expected["run_id"], user_id=uid)
            assert run is not None and run.user_id == uid

    asyncio.run(check())


@pytest.mark.anyio
@pytest.mark.no_auto_user
async def test_run_event_cursor_rechecks_read_permission_after_revocation_and_reopen(tmp_path):
    from app.gateway.auth import User, create_access_token

    async with _replay_gateway(tmp_path) as (client, state, users):
        user = await users.create_user(User(email="reader@example.com", system_role="user"))
        uid = str(user.id)
        run_id = await _run_interleaved_steps(state, user)
        url = f"/api/threads/t1/runs/{run_id}/events"
        cookie = create_access_token(uid, token_version=user.token_version)
        client.cookies.set("access_token", cookie)
        filters = {"event_types": "subagent.step", "task_id": "call_0"}
        events = (await client.get(url, params=filters)).raise_for_status().json()
        assert [(e["metadata"]["dispatch_message_id"], e["content"]["text"]) for e in events] == [
            ("d1", "first"),
            ("d2", "other dispatch"),
            ("d1", "second"),
        ]

        params = {**filters, "dispatch_message_id": "d1", "limit": 1}
        first = (await client.get(url, params=params)).raise_for_status().json()
        assert first == events[:1]
        next_page = {**params, "after_seq": first[0]["seq"]}
        await users.update_system_role(uid, "thread_reader")
        await _check_revoked_cursor(client, state, users, uid, url, next_page, events[2])
        await users.update_system_role(uid, "thread_reader")

    # Spawn so the reader cannot inherit the writer's user, policy cache or DB connections.
    process = multiprocessing.get_context("spawn").Process(target=_reopen_replay, args=(tmp_path, cookie, uid, url, next_page, events[2]))
    process.start()
    try:
        await asyncio.to_thread(process.join, 45)
        assert not process.is_alive(), "Timed out reopening the event store"
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
            await asyncio.to_thread(process.join)
        process.close()


@pytest.mark.anyio
async def test_list_run_events_redacts_historical_run_start_metadata():
    from app.gateway.routers.thread_runs import list_run_events

    stored_row = {
        "seq": 1,
        "event_type": "run.start",
        "metadata": {
            "caller": "lead_agent",
            "auth_token": "legacy-secret",
            "token_usage": 7,
        },
    }

    class FakeStore:
        async def list_events(self, thread_id, run_id, *, event_types=None, task_id=None, limit=500, after_seq=None, user_id=None):
            return [stored_row]

    class FakeState:
        run_event_store = FakeStore()

    class FakeApp:
        state = FakeState()

    class FakeRequest:
        app = FakeApp()
        _deerflow_test_bypass_auth = True
        cookies: dict = {}

    events = await list_run_events(
        thread_id="legacy-thread",
        run_id="legacy-run",
        request=FakeRequest(),
        event_types=None,
        task_id=None,
        limit=500,
        after_seq=None,
    )

    assert events[0]["metadata"] == {
        "caller": "lead_agent",
        "token_usage": 7,
    }
    assert stored_row["metadata"]["auth_token"] == "legacy-secret"
    assert events[0] is not stored_row


@pytest.mark.parametrize("run_id", ["run.1", "a%20b", "%2e%2e"])
@pytest.mark.parametrize("route", ["events", "messages", "workspace-changes"])
def test_run_scoped_reads_of_a_noncanonical_run_id_on_jsonl_match_the_memory_store(tmp_path, route, run_id):
    """The URL's run_id reaches the event store unvalidated; JSONL must answer it as an unknown run, not a 500."""
    from _router_auth_helpers import make_authed_test_app
    from fastapi.testclient import TestClient

    from app.gateway.routers import thread_runs
    from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

    def get(store):
        app = make_authed_test_app()
        app.include_router(thread_runs.router)
        app.state.run_event_store = store
        with TestClient(app, raise_server_exceptions=False) as client:
            return client.get(f"/api/threads/t1/runs/{run_id}/{route}")

    jsonl = get(JsonlRunEventStore(tmp_path))
    memory = get(MemoryRunEventStore())

    assert (jsonl.status_code, jsonl.json()) == (200, memory.json())


@pytest.mark.anyio
async def test_effective_memory_flows_from_injection_to_the_existing_debug_api():
    """The production run-events route is the field-level consumer for M1.

    The event fires at the first model-request assembly (wrap_model_call),
    once injection results are known.
    """
    from app.gateway.routers.thread_runs import list_run_events

    store = MemoryRunEventStore()
    journal = RunJournal("r1", "t1", store, flush_threshold=100)
    runtime = SimpleNamespace(context={"__run_journal": journal})
    memory = "<memory>\nUser prefers Python.\n</memory>\n"
    mw = DynamicContextMiddleware()

    with (
        mock.patch("deerflow.agents.lead_agent.prompt._get_memory_context", return_value=memory),
        mock.patch("deerflow.agents.middlewares.dynamic_context_middleware.datetime") as mock_dt,
    ):
        mock_dt.now.return_value.strftime.return_value = "2026-05-08, Friday"
        update = mw.before_agent(
            {"messages": [HumanMessage(content="Hi", id="msg-1")]},
            runtime,
        )

    from langgraph.graph.message import add_messages

    assembled = add_messages([HumanMessage(content="Hi", id="msg-1")], update["messages"])

    mw.wrap_model_call(_ModelRequestFake(assembled, runtime), lambda _request: "response")
    await journal.flush()

    class FakeState:
        run_event_store = store

    class FakeApp:
        state = FakeState()

    class FakeRequest_:
        app = FakeApp()
        _deerflow_test_bypass_auth = True
        cookies: dict = {}

    events = await list_run_events(
        thread_id="t1",
        run_id="r1",
        request=FakeRequest_(),
        event_types="context:memory",
        task_id=None,
        limit=500,
        after_seq=None,
    )

    effective_content = update["messages"][1].content
    assert events[0]["content"] == {
        "content_sha256": hashlib.sha256(effective_content.encode("utf-8")).hexdigest(),
        "project_context_revision": None,
        "project_shelf_revision": None,
    }


@pytest.mark.parametrize("count", [100, 101])
@pytest.mark.anyio
async def test_list_run_events_bounds_event_type_filter_cardinality(count: int) -> None:
    from fastapi import HTTPException

    from app.gateway.routers.thread_runs import MAX_EVENT_TYPE_FILTERS, list_run_events

    calls: dict = {}

    class FakeStore:
        async def list_events(
            self,
            thread_id,
            run_id,
            *,
            event_types=None,
            task_id=None,
            limit=500,
            after_seq=None,
            user_id=None,
        ):
            calls["event_types"] = event_types
            return []

    class FakeState:
        run_event_store = FakeStore()

    class FakeApp:
        state = FakeState()

    class FakeRequest:
        app = FakeApp()
        _deerflow_test_bypass_auth = True
        cookies: dict = {}

    event_types = ",".join(f"type-{i}" for i in range(count))
    kwargs = {
        "thread_id": "t1",
        "run_id": "r1",
        "request": FakeRequest(),
        "event_types": event_types,
        "task_id": None,
        "limit": 500,
        "after_seq": None,
    }

    if count > MAX_EVENT_TYPE_FILTERS:
        with pytest.raises(HTTPException) as exc_info:
            await list_run_events(**kwargs)
        assert exc_info.value.status_code == 422
        assert str(MAX_EVENT_TYPE_FILTERS) in exc_info.value.detail
        assert calls == {}
    else:
        assert await list_run_events(**kwargs) == []
        assert len(calls["event_types"]) == MAX_EVENT_TYPE_FILTERS


async def _event_type_filter_reaches_store(event_types: str | None) -> object:
    """Call the route with *event_types* and return what the store received."""

    from app.gateway.routers.thread_runs import list_run_events

    calls: dict = {}

    class FakeStore:
        async def list_events(self, thread_id, run_id, *, event_types=None, task_id=None, limit=500, after_seq=None, user_id=None):
            calls["event_types"] = event_types
            return []

    class FakeState:
        run_event_store = FakeStore()

    class FakeApp:
        state = FakeState()

    class FakeRequest:
        app = FakeApp()
        _deerflow_test_bypass_auth = True
        cookies: dict = {}

    await list_run_events(
        thread_id="t1",
        run_id="r1",
        request=FakeRequest(),
        event_types=event_types,
        task_id=None,
        limit=500,
        after_seq=None,
    )
    return calls["event_types"]


@pytest.mark.parametrize("raw", ["message, tool", " message ,tool ", "message,\ttool\n"])
@pytest.mark.anyio
async def test_event_type_filter_entries_are_trimmed_before_reaching_the_store(raw: str) -> None:
    """A padded filter must not silently match nothing.

    The entries are handed to a SQL ``IN``, so ``" tool"`` (leading space, the
    natural result of ``?event_types=message, tool``) matched no row and the
    endpoint returned 200 with a truncated audit trail.
    """
    assert await _event_type_filter_reaches_store(raw) == ["message", "tool"]


@pytest.mark.parametrize("raw, expected", [("message,,tool", ["message", "tool"]), (" , ", None), (",", None), ("", None)])
@pytest.mark.anyio
async def test_event_type_filter_drops_blank_entries(raw: str, expected) -> None:
    assert await _event_type_filter_reaches_store(raw) == expected
