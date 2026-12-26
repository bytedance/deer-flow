"""Regression coverage for the runs/messages read endpoints' identity scoping (#5437).

Trusted internal callers are *authorized* as a synthetic internal user
(``system_role="internal"``) whose id is ``"default"`` or the
``make_safe_user_id``-normalized owner, while ``start_run`` stamps run rows
with the raw trusted-owner value. Filtering the reads by the authorization
identity therefore never matches the persisted rows. The read endpoints must
skip the per-user filter for internal callers — thread visibility is already
authorized by ``@require_permission(..., owner_check=True)`` — and keep it for
browser/API sessions.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import anyio
import pytest
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import MessagesState, StateGraph
from langgraph.store.memory import InMemoryStore
from starlette.middleware.base import BaseHTTPMiddleware

from app.gateway.auth.models import User
from app.gateway.auth_disabled import AUTH_SOURCE_INTERNAL, AUTH_SOURCE_SESSION
from app.gateway.authz import AuthContext, Permissions
from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME, get_internal_user
from app.gateway.routers import thread_runs
from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.run.sql import RunRepository
from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore
from deerflow.runtime.checkpoint_state import CheckpointStateAccessor
from deerflow.runtime.events.store.db import DbRunEventStore
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.runs.inputs import RunInputs
from deerflow.runtime.runs.manager import RunManager, RunStatus
from deerflow.runtime.runs.store.memory import MemoryRunStore
from deerflow.runtime.stream_bridge import MemoryStreamBridge
from deerflow.runtime.user_context import reset_current_user, set_current_user
from deerflow.workspace_changes.types import WORKSPACE_CHANGES_EVENT_TYPE

THREAD_ID = "thread-scope"
BROWSER_USER_ID = UUID("00000000-0000-0000-0000-00000000000a")
OTHER_BROWSER_USER_ID = UUID("00000000-0000-0000-0000-00000000000b")
# A lossy trusted-owner value: make_safe_user_id normalizes it to
# "feishu-owner-777-<digest>", which can never equal the raw value stamped on
# the run row — the exact mismatch class reported in #5437.
OWNER_RAW = "feishu:owner-777"
RUN_BROWSER = "run-browser-row"
RUN_OWNER = "run-owner-row"

_STUB_PERMISSIONS: list[str] = [
    Permissions.THREADS_READ,
    Permissions.RUNS_READ,
    Permissions.RUNS_CANCEL,
]


class _ScopeAuthMiddleware(BaseHTTPMiddleware):
    """Stamp the state trio and user ContextVar production ``AuthMiddleware`` sets.

    The ContextVar is what ``user_id=AUTO`` repository reads resolve against,
    so SQL-backed stores see the same identity they would in the Gateway.
    """

    def __init__(self, app, *, user, auth_source: str) -> None:
        super().__init__(app)
        self._user = user
        self._auth_source = auth_source

    async def dispatch(self, request: Request, call_next) -> Response:
        request.state.user = self._user
        request.state.auth_source = self._auth_source
        request.state.auth = AuthContext(user=self._user, permissions=list(_STUB_PERMISSIONS))
        token = set_current_user(self._user)
        try:
            return await call_next(request)
        finally:
            reset_current_user(token)


class _PermissiveThreadStore:
    """Stands in for the thread store behind ``owner_check=True``.

    The existing scope tests exercise the established-ownership path, so
    ``get`` reports an existing, owner-established meta row.
    """

    async def check_access(self, _thread_id: str, _user_id: str, *, require_existing: bool = False) -> bool:
        return True

    async def get(self, _thread_id: str, *, user_id: str | None | object = None) -> dict | None:
        return {"thread_id": THREAD_ID, "user_id": "established-owner"}


class _RecordingRunStore(MemoryRunStore):
    """Records the per-user filter identity each read resolves to.

    ``MemoryRunEventStore.list_messages`` ignores ``user_id`` (only the SQL
    backends honor it), so the runs store is where the resolved filter id is
    observable in-memory: hidden-run lookups and turn-duration injection both
    flow through ``list_by_thread``/``get`` with the endpoint's filter id.
    """

    def __init__(self) -> None:
        super().__init__()
        self.list_by_thread_user_ids: list[str | None] = []
        self.get_user_ids: list[str | None] = []
        self.successful_regenerate_user_ids: list[str | None] = []
        self.edit_visibility_user_ids: list[str | None] = []

    async def list_by_thread(self, thread_id, *, user_id=None, **kwargs):
        self.list_by_thread_user_ids.append(user_id)
        return await super().list_by_thread(thread_id, user_id=user_id, **kwargs)

    async def get(self, run_id, *, user_id=None, **kwargs):
        self.get_user_ids.append(user_id)
        return await super().get(run_id, user_id=user_id, **kwargs)

    async def list_successful_regenerate_sources(self, thread_id, *, user_id=None):
        self.successful_regenerate_user_ids.append(user_id)
        return await super().list_successful_regenerate_sources(thread_id, user_id=user_id)

    async def list_edit_regenerate_runs(self, thread_id, *, user_id=None):
        self.edit_visibility_user_ids.append(user_id)
        return await super().list_edit_regenerate_runs(thread_id, user_id=user_id)


class _RecordingFeedbackRepo:
    """Records the per-user identity the feedback queries are scoped with."""

    def __init__(self) -> None:
        self.list_by_thread_user_ids: list[str | None] = []
        self.list_by_run_ids_user_ids: list[str | None] = []

    async def list_by_thread_grouped(self, thread_id, *, user_id=None):
        self.list_by_thread_user_ids.append(user_id)
        return {}

    async def list_by_run_ids(self, thread_id, run_ids, *, user_id=None):
        self.list_by_run_ids_user_ids.append(user_id)
        return {}


def _browser_user(user_id: UUID = BROWSER_USER_ID) -> User:
    return User(id=user_id, email=f"scope-test-{user_id}@example.com", password_hash="x", system_role="user")


def _internal_user(owner_raw: str | None):
    # Mirrors AuthMiddleware + get_internal_user: the synthetic internal user
    # carries the safe-spelled owner id, or "default" without an owner header.
    return get_internal_user(owner_user_id=owner_raw)


def _seed_run(store: MemoryRunStore, run_id: str, *, user_id: str | None, status: str = "success") -> None:
    asyncio.run(store.put(run_id, thread_id=THREAD_ID, user_id=user_id, status=status))


def _seed_message(event_store: MemoryRunEventStore, run_id: str, message_id: str) -> None:
    asyncio.run(
        event_store.put(
            thread_id=THREAD_ID,
            run_id=run_id,
            event_type="llm.ai.response",
            category="message",
            content={"type": "ai", "id": message_id, "content": message_id, "additional_kwargs": {}},
            metadata={},
        )
    )


def _make_app(
    *,
    user,
    auth_source: str,
    run_store: MemoryRunStore,
    run_manager: RunManager | None = None,
    event_store: MemoryRunEventStore | None = None,
    feedback_repo: _RecordingFeedbackRepo | None = None,
    thread_store=None,
    stream_bridge: MemoryStreamBridge | None = None,
) -> TestClient:
    app = FastAPI()
    app.add_middleware(_ScopeAuthMiddleware, user=user, auth_source=auth_source)
    app.state.thread_store = thread_store if thread_store is not None else _PermissiveThreadStore()
    app.state.run_store = run_store
    app.state.run_manager = run_manager if run_manager is not None else RunManager(store=run_store)
    if event_store is not None:
        app.state.run_event_store = event_store
    if feedback_repo is not None:
        app.state.feedback_repo = feedback_repo
    if stream_bridge is not None:
        app.state.stream_bridge = stream_bridge
    app.include_router(thread_runs.router)
    return TestClient(app)


@pytest.fixture()
def mixed_owner_store() -> MemoryRunStore:
    store = MemoryRunStore()
    _seed_run(store, RUN_BROWSER, user_id=str(BROWSER_USER_ID))
    _seed_run(store, RUN_OWNER, user_id=OWNER_RAW)
    return store


def test_internal_caller_lists_owner_stamped_runs(mixed_owner_store: MemoryRunStore) -> None:
    client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=mixed_owner_store,
    )

    with client:
        response = client.get(
            f"/api/threads/{THREAD_ID}/runs",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )

    assert response.status_code == 200
    assert {row["run_id"] for row in response.json()} == {RUN_BROWSER, RUN_OWNER}


def test_internal_caller_get_run_owner_stamped(mixed_owner_store: MemoryRunStore) -> None:
    client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=mixed_owner_store,
    )

    with client:
        response = client.get(
            f"/api/threads/{THREAD_ID}/runs/{RUN_OWNER}",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )

    assert response.status_code == 200
    assert response.json()["run_id"] == RUN_OWNER


def test_internal_caller_runs_page_owner_stamped(mixed_owner_store: MemoryRunStore) -> None:
    client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=mixed_owner_store,
    )

    with client:
        response = client.get(
            f"/api/threads/{THREAD_ID}/runs/page",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )

    assert response.status_code == 200
    assert {row["run_id"] for row in response.json()["data"]} == {RUN_BROWSER, RUN_OWNER}
    assert response.json()["has_more"] is False


def test_internal_caller_without_owner_header_sees_authorized_thread_runs(mixed_owner_store: MemoryRunStore) -> None:
    """No owner header ⇒ synthetic id "default", which matches nothing either.

    The thread is authorized via owner_check, so its runs stay listable.
    """
    client = _make_app(
        user=_internal_user(None),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=mixed_owner_store,
    )

    with client:
        response = client.get(f"/api/threads/{THREAD_ID}/runs")

    assert response.status_code == 200
    assert {row["run_id"] for row in response.json()} == {RUN_BROWSER, RUN_OWNER}


def test_browser_session_keeps_per_user_filter(mixed_owner_store: MemoryRunStore) -> None:
    """Browser sessions keep filtering by their own data identity."""
    client = _make_app(
        user=_browser_user(),
        auth_source=AUTH_SOURCE_SESSION,
        run_store=mixed_owner_store,
    )

    with client:
        listed = client.get(f"/api/threads/{THREAD_ID}/runs")
        cross_user = client.get(f"/api/threads/{THREAD_ID}/runs/{RUN_OWNER}")

    assert listed.status_code == 200
    assert [row["run_id"] for row in listed.json()] == [RUN_BROWSER]
    assert cross_user.status_code == 404


def test_internal_caller_messages_skip_per_user_filter(mixed_owner_store: MemoryRunStore) -> None:
    """Internal callers read the authorized thread's messages unfiltered.

    The observable filter identity is what reaches the scoped queries — the
    runs store (hidden-run lookups, turn durations) and the feedback repo —
    ``None`` for internal callers.
    """
    event_store = MemoryRunEventStore()
    _seed_message(event_store, RUN_OWNER, "msg-owner")
    _seed_message(event_store, RUN_BROWSER, "msg-browser")
    run_store = _RecordingRunStore()
    for run_id, user_id in ((RUN_BROWSER, str(BROWSER_USER_ID)), (RUN_OWNER, OWNER_RAW)):
        _seed_run(run_store, run_id, user_id=user_id)
    feedback_repo = _RecordingFeedbackRepo()

    client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        event_store=event_store,
        feedback_repo=feedback_repo,
    )

    with client:
        response = client.get(
            f"/api/threads/{THREAD_ID}/messages",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )
        page = client.get(
            f"/api/threads/{THREAD_ID}/messages/page",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )

    assert response.status_code == 200
    assert {row["content"]["id"] for row in response.json()} == {"msg-owner", "msg-browser"}
    assert page.status_code == 200
    assert {row["content"]["id"] for row in page.json()["data"]} == {"msg-owner", "msg-browser"}
    assert run_store.list_by_thread_user_ids and all(uid is None for uid in run_store.list_by_thread_user_ids)
    assert feedback_repo.list_by_thread_user_ids == [None]
    assert feedback_repo.list_by_run_ids_user_ids == [None]


def test_browser_session_messages_keep_per_user_filter(mixed_owner_store: MemoryRunStore) -> None:
    """Browser sessions keep passing their own id to the messages pipeline."""
    event_store = MemoryRunEventStore()
    _seed_message(event_store, RUN_OWNER, "msg-owner")
    _seed_message(event_store, RUN_BROWSER, "msg-browser")
    run_store = _RecordingRunStore()
    for run_id, user_id in ((RUN_BROWSER, str(BROWSER_USER_ID)), (RUN_OWNER, OWNER_RAW)):
        _seed_run(run_store, run_id, user_id=user_id)
    feedback_repo = _RecordingFeedbackRepo()

    client = _make_app(
        user=_browser_user(),
        auth_source=AUTH_SOURCE_SESSION,
        run_store=run_store,
        event_store=event_store,
        feedback_repo=feedback_repo,
    )

    with client:
        response = client.get(f"/api/threads/{THREAD_ID}/messages")

    assert response.status_code == 200
    assert {row["content"]["id"] for row in response.json()} == {"msg-owner", "msg-browser"}
    assert run_store.list_by_thread_user_ids and all(uid == str(BROWSER_USER_ID) for uid in run_store.list_by_thread_user_ids)
    assert feedback_repo.list_by_thread_user_ids == [str(BROWSER_USER_ID)]


# ---------------------------------------------------------------------------
# owner isolation on threads without established metadata (#5448 review P1)
# ---------------------------------------------------------------------------


def test_missing_thread_meta_keeps_owner_isolation_for_internal_callers() -> None:
    """owner_check also authorizes missing-meta (legacy shared) threads.

    There, unfiltered reads would expose other users' persisted runs to the
    acting owner's internal caller, so the raw trusted owner stays the filter
    — the exact value ``start_run`` stamps on run rows (#5448 review P1).
    """
    thread_store = MemoryThreadMetaStore(InMemoryStore())  # no metadata row at all
    run_store = _RecordingRunStore()
    _seed_run(run_store, "run-other-user", user_id=str(BROWSER_USER_ID), status="success")

    client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        thread_store=thread_store,
    )

    with client:
        listed = client.get(
            f"/api/threads/{THREAD_ID}/runs",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )
        page = client.get(
            f"/api/threads/{THREAD_ID}/runs/page",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )
        single = client.get(
            f"/api/threads/{THREAD_ID}/runs/run-other-user",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )

    assert listed.status_code == 200
    assert listed.json() == []
    assert page.status_code == 200
    assert page.json()["data"] == []
    assert single.status_code == 404
    # The acting owner's own raw-stamped runs remain visible: seed one and
    # confirm it comes back through the same endpoints.
    owned_store = _RecordingRunStore()
    _seed_run(owned_store, "run-own-owner-stamp", user_id=OWNER_RAW, status="success")
    client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=owned_store,
        thread_store=thread_store,
    )
    with client:
        own = client.get(
            f"/api/threads/{THREAD_ID}/runs/run-own-owner-stamp",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )
    assert own.status_code == 200
    assert own.json()["run_id"] == "run-own-owner-stamp"


def test_null_owner_thread_meta_keeps_owner_isolation_for_internal_callers() -> None:
    """NULL-owner meta rows (shared/pre-auth data) isolate by raw owner too."""
    thread_store = MemoryThreadMetaStore(InMemoryStore())
    asyncio.run(
        thread_store.create(
            THREAD_ID,
            assistant_id=None,
            user_id=None,  # shared / pre-auth: meta row exists with NULL owner
        )
    )
    run_store = _RecordingRunStore()
    _seed_run(run_store, "run-other-user", user_id=str(BROWSER_USER_ID), status="success")

    client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        thread_store=thread_store,
    )

    with client:
        listed = client.get(
            f"/api/threads/{THREAD_ID}/runs",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )
        single = client.get(
            f"/api/threads/{THREAD_ID}/runs/run-other-user",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )

    assert listed.status_code == 200
    assert listed.json() == []
    assert single.status_code == 404


def test_established_ownership_still_reads_thread_runs_unfiltered(mixed_owner_store: MemoryRunStore) -> None:
    """Established meta ownership keeps the #5437 unfiltered-read behavior."""
    thread_store = MemoryThreadMetaStore(InMemoryStore())
    asyncio.run(thread_store.create(THREAD_ID, assistant_id=None, user_id=OWNER_RAW))
    run_store = _RecordingRunStore()
    _seed_run(run_store, RUN_OWNER, user_id=OWNER_RAW, status="success")
    _seed_run(run_store, "run-legacy-default", user_id="default", status="success")

    client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        thread_store=thread_store,
    )

    with client:
        response = client.get(
            f"/api/threads/{THREAD_ID}/runs",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )

    assert response.status_code == 200
    assert {row["run_id"] for row in response.json()} == {RUN_OWNER, "run-legacy-default"}


def test_ownerless_internal_caller_default_filter_on_missing_meta() -> None:
    """Without an owner header the synthetic "default" identity is the filter.

    Pins the owner-less fallback branch of ``_run_scope_user_id``: a run
    stamped with another owner's raw id stays hidden on missing-meta threads.
    """
    thread_store = MemoryThreadMetaStore(InMemoryStore())  # no meta row
    run_store = _RecordingRunStore()
    _seed_run(run_store, "run-owner-777", user_id=OWNER_RAW, status="success")

    client = _make_app(
        user=_internal_user(None),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        thread_store=thread_store,
    )

    with client:
        response = client.get(f"/api/threads/{THREAD_ID}/runs")

    assert response.status_code == 200
    assert response.json() == []


def test_subresource_reads_stay_owner_isolated_without_meta() -> None:
    """Run-scoped sub-resources must respect the acting owner's stamp.

    These reads query by ``(thread_id, run_id)`` with no per-user filter of
    their own; on missing-meta threads an internal caller acting for owner A
    could otherwise read owner B's run content by id (#5448 review P1
    follow-up).
    """
    thread_store = MemoryThreadMetaStore(InMemoryStore())  # no meta row
    run_store = _RecordingRunStore()
    _seed_run(run_store, "run-owner-777", user_id=OWNER_RAW, status="success")
    event_store = MemoryRunEventStore()
    _seed_message(event_store, "run-owner-777", "msg-owner-run")

    stranger_headers = {INTERNAL_OWNER_USER_ID_HEADER_NAME: "feishu:owner-999"}
    owner_headers = {INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW}
    base = f"/api/threads/{THREAD_ID}/runs/run-owner-777"

    stranger = _make_app(
        user=_internal_user("feishu:owner-999"),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        event_store=event_store,
        thread_store=thread_store,
    )
    owner_client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        event_store=event_store,
        thread_store=thread_store,
    )

    with stranger:
        assert stranger.get(base + "/messages", headers=stranger_headers).status_code == 404
        assert stranger.get(base + "/events", headers=stranger_headers).status_code == 404
        assert stranger.get(base + "/events", headers=stranger_headers, params={"dispatch_message_id": "msg-owner-run"}).status_code == 404
        assert stranger.get(base + "/workspace-changes", headers=stranger_headers).status_code == 404
        assert stranger.get(base + "/join", headers=stranger_headers).status_code == 404

    with owner_client:
        messages = owner_client.get(base + "/messages", headers=owner_headers)
        events = owner_client.get(base + "/events", headers=owner_headers)

    assert messages.status_code == 200
    assert [row["content"]["id"] for row in messages.json()["data"]] == ["msg-owner-run"]
    assert events.status_code == 200
    assert any(event.get("run_id") == "run-owner-777" for event in events.json())


def test_null_owner_thread_gates_cancel_and_archive_for_internal_callers() -> None:
    """NULL-owner meta rows gate POST /cancel and the archive pair too.

    The round-2 findings: cancel resolved runs unscoped (an interrupt-vs-join
    inconsistency) and the archive manifest leaked the other owner's
    delivered-file count plus a 200-vs-409 delivery oracle on shared threads.
    """
    thread_store = MemoryThreadMetaStore(InMemoryStore())
    asyncio.run(thread_store.create(THREAD_ID, assistant_id=None, user_id=None))
    run_store = _RecordingRunStore()
    _seed_run(run_store, "run-owner-777", user_id=OWNER_RAW, status="success")
    event_store = MemoryRunEventStore()

    stranger_headers = {INTERNAL_OWNER_USER_ID_HEADER_NAME: "feishu:owner-999"}
    stranger = _make_app(
        user=_internal_user("feishu:owner-999"),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        event_store=event_store,
        thread_store=thread_store,
    )

    with stranger:
        cancel = stranger.post(
            f"/api/threads/{THREAD_ID}/runs/run-owner-777/cancel?action=interrupt",
            headers=stranger_headers,
        )
        manifest = stranger.get(
            f"/api/threads/{THREAD_ID}/runs/run-owner-777/artifacts/archive",
            headers=stranger_headers,
        )
        archive = stranger.post(
            f"/api/threads/{THREAD_ID}/runs/run-owner-777/artifacts/archive",
            headers=stranger_headers,
        )

    assert cancel.status_code == 404
    assert manifest.status_code == 404
    assert archive.status_code == 404


def test_null_owner_thread_matching_owner_cancels_and_reads_manifest() -> None:
    """The acting owner keeps cancel and archive access on shared threads."""
    thread_store = MemoryThreadMetaStore(InMemoryStore())
    asyncio.run(thread_store.create(THREAD_ID, assistant_id=None, user_id=None))
    run_store = _RecordingRunStore()
    _seed_run(run_store, "run-owner-777", user_id=OWNER_RAW, status="success")
    event_store = MemoryRunEventStore()
    asyncio.run(
        event_store.put(
            thread_id=THREAD_ID,
            run_id="run-owner-777",
            event_type="run.delivery",
            category="outputs",
            content={"presented": 2, "by_tool": {"present_files": ["/mnt/user-data/outputs/a.txt", "/mnt/user-data/outputs/b.txt"]}},
        )
    )

    owner_client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        event_store=event_store,
        thread_store=thread_store,
    )

    with owner_client:
        manifest = owner_client.get(
            f"/api/threads/{THREAD_ID}/runs/run-owner-777/artifacts/archive",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )
        cancel = owner_client.post(
            f"/api/threads/{THREAD_ID}/runs/run-owner-777/cancel?action=interrupt",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )

    assert manifest.status_code == 200
    assert manifest.json() == {"file_count": 2}
    # A terminal run cannot be cancelled again: the acting owner reaches the
    # real conflict path instead of a 404 anti-enumeration answer.
    assert cancel.status_code == 409


# edit/regenerate helper fallback paths (#5482)
# ---------------------------------------------------------------------------


def _helper_request(*, user, auth_source: str, run_store, event_store, owner_header: str | None = None):
    """Minimal Request stand-in: the helpers touch state, app.state and headers."""
    app_state = SimpleNamespace(run_manager=RunManager(store=run_store), run_event_store=event_store)
    headers = {INTERNAL_OWNER_USER_ID_HEADER_NAME: owner_header} if owner_header else {}
    return SimpleNamespace(
        state=SimpleNamespace(user=user, auth_source=auth_source),
        app=SimpleNamespace(state=app_state),
        headers=headers,
    )


def test_helper_fallback_paths_resolve_internal_caller_runs() -> None:
    """The edit/regenerate helper fallbacks must use the data identity (#5482)."""
    store = _RecordingRunStore()
    _seed_run(store, RUN_OWNER, user_id=OWNER_RAW, status="interrupted")
    _seed_run(store, RUN_BROWSER, user_id=str(BROWSER_USER_ID), status="success")
    request = _helper_request(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=store,
        event_store=MemoryRunEventStore(),
        owner_header=OWNER_RAW,
    )

    # The owner-stamped interrupted run resolves through the raw owner stamp.
    interrupted = asyncio.run(thread_runs._find_interrupted_target_run_id(THREAD_ID, {"additional_kwargs": {"run_id": RUN_OWNER}}, request))
    assert interrupted == RUN_OWNER
    assert store.get_user_ids[-1] == OWNER_RAW

    # Terminal runs (including interrupted ones) resolve through the raw owner stamp.
    record = asyncio.run(thread_runs._require_terminal_source_run(THREAD_ID, RUN_OWNER, request))
    assert record.run_id == RUN_OWNER
    assert store.get_user_ids[-1] == OWNER_RAW

    # Fallback scan without any event-store or kwargs anchors still scans the
    # authorized thread through the acting owner's raw-stamp scope (and 409s
    # on the miss).
    with pytest.raises(HTTPException) as exc2:
        asyncio.run(
            thread_runs._find_target_run_id(
                THREAD_ID,
                "missing-message",
                {"content": "unmatched"},
                {"additional_kwargs": {}},
                request,
            )
        )
    assert exc2.value.status_code == 409
    assert store.list_by_thread_user_ids and store.list_by_thread_user_ids[-1] == OWNER_RAW


@pytest.mark.no_auto_user
@pytest.mark.asyncio
@pytest.mark.parametrize("ownership", ["missing_meta", "null_owner"])
async def test_ownerless_internal_replay_resolves_legacy_runs_only_within_scope(ownership: str) -> None:
    store = MemoryRunStore()
    request = _helper_request(user=_internal_user(None), auth_source=AUTH_SOURCE_INTERNAL, run_store=store, event_store=MemoryRunEventStore())
    request.app.state.thread_store = MemoryThreadMetaStore(InMemoryStore())
    if ownership == "null_owner":
        await request.app.state.thread_store.create(THREAD_ID, assistant_id=None, user_id=None)
    manager = request.app.state.run_manager
    legacy = await manager.create(THREAD_ID, user_id=None)
    legacy.last_ai_message = "answer"
    await manager.set_status(legacy.run_id, RunStatus.success)
    await store.put("partial", thread_id=THREAD_ID, user_id=None, status="interrupted")
    await store.put(RUN_OWNER, thread_id=THREAD_ID, user_id=OWNER_RAW, status="success")

    assert await thread_runs._find_target_run_id(THREAD_ID, "ai", {"content": "answer"}, {}, request) == legacy.run_id
    source = await thread_runs._require_terminal_source_run(THREAD_ID, legacy.run_id, request)
    assert source.run_id == legacy.run_id
    assert await thread_runs._find_interrupted_target_run_id(THREAD_ID, {"additional_kwargs": {"run_id": "partial"}}, request) == "partial"
    with pytest.raises(HTTPException) as exc:
        await thread_runs._require_terminal_source_run(THREAD_ID, RUN_OWNER, request)
    assert exc.value.status_code == 409

    # An explicit owner named "default" has the same user id but no legacy access.
    request.headers[INTERNAL_OWNER_USER_ID_HEADER_NAME] = "default"
    with pytest.raises(HTTPException) as exc:
        await thread_runs._find_target_run_id(THREAD_ID, "ai", {"content": "answer"}, {}, request)
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        await thread_runs._require_terminal_source_run(THREAD_ID, legacy.run_id, request)
    assert exc.value.status_code == 409
    assert await thread_runs._find_interrupted_target_run_id(THREAD_ID, {"additional_kwargs": {"run_id": "partial"}}, request) is None


@pytest.mark.no_auto_user
@pytest.mark.asyncio
async def test_legacy_replay_still_rejects_steered_runs() -> None:
    store = MemoryRunStore()
    request = _helper_request(user=_internal_user(None), auth_source=AUTH_SOURCE_INTERNAL, run_store=store, event_store=MemoryRunEventStore())
    await store.put("steered", thread_id=THREAD_ID, user_id=None, status="running")
    await RunInputs(store, "steered", user_id=None).submit("extra", "change direction", "steer")
    with pytest.raises(HTTPException) as exc:
        await thread_runs._reject_multi_input_replay("steered", request, user_id="default")
    assert exc.value.status_code == 409
    request.headers[INTERNAL_OWNER_USER_ID_HEADER_NAME] = "default"
    await thread_runs._reject_multi_input_replay("steered", request, user_id="default")


def test_helper_fallback_paths_keep_per_user_filter_for_browser_sessions() -> None:
    """Browser sessions keep the per-user filter in the helper fallbacks."""
    store = _RecordingRunStore()
    _seed_run(store, RUN_OWNER, user_id=OWNER_RAW, status="interrupted")
    _seed_run(store, RUN_BROWSER, user_id=str(BROWSER_USER_ID), status="success")
    request = _helper_request(
        user=_browser_user(),
        auth_source=AUTH_SOURCE_SESSION,
        run_store=store,
        event_store=MemoryRunEventStore(),
    )

    # The owner-stamped run is invisible under the browser user's filter.
    assert asyncio.run(thread_runs._find_interrupted_target_run_id(THREAD_ID, {"additional_kwargs": {"run_id": RUN_OWNER}}, request)) is None
    assert store.get_user_ids[-1] == str(BROWSER_USER_ID)

    # Their own terminal run still resolves, and a cross-user one 409s.
    record = asyncio.run(thread_runs._require_terminal_source_run(THREAD_ID, RUN_BROWSER, request))
    assert record.run_id == RUN_BROWSER
    with pytest.raises(HTTPException) as exc:
        asyncio.run(thread_runs._require_terminal_source_run(THREAD_ID, RUN_OWNER, request))
    assert exc.value.status_code == 409
    assert store.get_user_ids[-1] == str(BROWSER_USER_ID)


def test_token_usage_isolated_without_meta_for_internal_callers() -> None:
    """Token-usage aggregate honors the acting owner's raw stamp (#5484 r4)."""
    thread_store = MemoryThreadMetaStore(InMemoryStore())  # no meta row
    run_store = _RecordingRunStore()
    _seed_run(run_store, "run-owner-777", user_id=OWNER_RAW, status="success")
    _seed_run(run_store, "run-other-user", user_id=str(BROWSER_USER_ID), status="success")
    run_store._runs["run-owner-777"]["token_usage_by_model"] = {"gpt-x": {"total_tokens": 111}}
    run_store._runs["run-owner-777"]["total_tokens"] = 111
    run_store._runs["run-other-user"]["token_usage_by_model"] = {"gpt-x": {"total_tokens": 999}}
    run_store._runs["run-other-user"]["total_tokens"] = 999

    client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        thread_store=thread_store,
    )

    with client:
        response = client.get(
            f"/api/threads/{THREAD_ID}/token-usage",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["total_tokens"] == 111
    assert body["total_runs"] == 1


def test_token_usage_narrowed_for_browser_sessions_without_meta() -> None:
    """Browser sessions on shared threads see only their own spend too."""
    thread_store = MemoryThreadMetaStore(InMemoryStore())  # no meta row
    run_store = _RecordingRunStore()
    _seed_run(run_store, "run-owner-777", user_id=OWNER_RAW, status="success")
    _seed_run(run_store, "run-browser", user_id=str(BROWSER_USER_ID), status="success")
    run_store._runs["run-owner-777"]["token_usage_by_model"] = {"gpt-x": {"total_tokens": 111}}
    run_store._runs["run-owner-777"]["total_tokens"] = 111
    run_store._runs["run-browser"]["token_usage_by_model"] = {"gpt-x": {"total_tokens": 222}}
    run_store._runs["run-browser"]["total_tokens"] = 222

    client = _make_app(
        user=_browser_user(),
        auth_source=AUTH_SOURCE_SESSION,
        run_store=run_store,
        thread_store=thread_store,
    )

    with client:
        response = client.get(f"/api/threads/{THREAD_ID}/token-usage")

    assert response.status_code == 200
    assert response.json()["total_tokens"] == 222


def test_token_usage_unfiltered_on_established_ownership_for_internal_callers() -> None:
    """Established meta ownership keeps the unfiltered aggregate.

    Pins the other half of the scoping contract: on an established thread the
    internal caller's aggregate folds runs stamped by different identities
    (the store must receive ``user_id=None``), mirroring
    ``test_established_ownership_still_reads_thread_runs_unfiltered``.
    """
    thread_store = MemoryThreadMetaStore(InMemoryStore())
    asyncio.run(thread_store.create(THREAD_ID, assistant_id=None, user_id=OWNER_RAW))
    run_store = _RecordingRunStore()
    _seed_run(run_store, "run-owner-777", user_id=OWNER_RAW, status="success")
    _seed_run(run_store, "run-legacy-default", user_id="default", status="success")
    run_store._runs["run-owner-777"]["token_usage_by_model"] = {"gpt-x": {"total_tokens": 111}}
    run_store._runs["run-owner-777"]["total_tokens"] = 111
    run_store._runs["run-legacy-default"]["token_usage_by_model"] = {"gpt-x": {"total_tokens": 55}}
    run_store._runs["run-legacy-default"]["total_tokens"] = 55

    client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        thread_store=thread_store,
    )

    with client:
        response = client.get(
            f"/api/threads/{THREAD_ID}/token-usage",
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["total_tokens"] == 166  # both stamps fold when ownership is established


# ---------------------------------------------------------------------------
# SQL-backed run-event reads
# ---------------------------------------------------------------------------
#
# ``MemoryRunEventStore`` ignores ``user_id``, so the identity mismatch only
# surfaces on the SQL store: ``start_run`` stamps run-event rows with the raw
# trusted owner, while an ``AUTO`` read filters by the internal user's
# ``make_safe_user_id``-normalized id and matches nothing.


@pytest.fixture()
def db_event_store(tmp_path):
    async def _init() -> DbRunEventStore:
        await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'run_events.db'}", sqlite_dir=str(tmp_path))
        return DbRunEventStore(get_session_factory())

    yield anyio.run(_init)
    anyio.run(close_engine)


def _as_owner(owner: str, write) -> None:
    """Run ``write`` under ``owner``'s user context, as ``start_run`` does."""

    async def _run() -> None:
        token = set_current_user(SimpleNamespace(id=owner))
        try:
            await write()
        finally:
            reset_current_user(token)

    anyio.run(_run)


def _seed_owner_stamped_message(event_store: DbRunEventStore, run_id: str, message_id: str, *, owner: str) -> None:
    _as_owner(
        owner,
        lambda: event_store.put(
            thread_id=THREAD_ID,
            run_id=run_id,
            event_type="llm.ai.response",
            category="message",
            content={"type": "ai", "id": message_id, "content": message_id, "additional_kwargs": {}},
            metadata={},
        ),
    )


@pytest.mark.parametrize("ownership", ["established", "missing_meta"])
def test_internal_caller_reads_raw_owner_stamped_run_events(db_event_store: DbRunEventStore, ownership: str) -> None:
    """Run messages/events resolve the same data identity as thread messages."""
    thread_store = _PermissiveThreadStore() if ownership == "established" else MemoryThreadMetaStore(InMemoryStore())
    run_store = _RecordingRunStore()
    _seed_run(run_store, RUN_OWNER, user_id=OWNER_RAW)
    _seed_owner_stamped_message(db_event_store, RUN_OWNER, "msg-owner", owner=OWNER_RAW)

    client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        event_store=db_event_store,
        thread_store=thread_store,
    )
    headers = {INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW}
    base = f"/api/threads/{THREAD_ID}/runs/{RUN_OWNER}"

    with client:
        messages = client.get(base + "/messages", headers=headers)
        events = client.get(base + "/events", headers=headers)

    assert messages.status_code == 200
    assert [row["content"]["id"] for row in messages.json()["data"]] == ["msg-owner"]
    assert events.status_code == 200
    assert [event["content"]["id"] for event in events.json()] == ["msg-owner"]


def test_browser_session_run_events_keep_per_user_filter(db_event_store: DbRunEventStore) -> None:
    """Browser sessions still read only rows stamped with their own id."""
    run_store = _RecordingRunStore()
    _seed_run(run_store, RUN_OWNER, user_id=OWNER_RAW)
    _seed_owner_stamped_message(db_event_store, RUN_OWNER, "msg-owner", owner=OWNER_RAW)
    _as_owner(
        OWNER_RAW,
        lambda: db_event_store.put(
            thread_id=THREAD_ID,
            run_id=RUN_OWNER,
            event_type="subagent.step",
            category="subagent",
            metadata={"task_id": "call_0", "dispatch_message_id": "msg-owner"},
        ),
    )

    client = _make_app(
        user=_browser_user(),
        auth_source=AUTH_SOURCE_SESSION,
        run_store=run_store,
        event_store=db_event_store,
    )
    base = f"/api/threads/{THREAD_ID}/runs/{RUN_OWNER}"

    with client:
        messages = client.get(base + "/messages")
        events = client.get(base + "/events")
        steps = client.get(base + "/events", params={"task_id": "call_0", "dispatch_message_id": "msg-owner"})

    assert messages.status_code == 200
    assert messages.json()["data"] == []
    assert events.status_code == 200
    assert events.json() == []
    assert steps.status_code == 200
    assert steps.json() == []


def test_regenerate_target_lookup_reads_raw_owner_stamped_events(db_event_store: DbRunEventStore) -> None:
    """The regenerate source-run scan finds the AI message by its raw stamp.

    The run store is empty, so only the event-store scan can resolve the run.
    """
    _seed_owner_stamped_message(db_event_store, RUN_OWNER, "msg-owner", owner=OWNER_RAW)
    user = _internal_user(OWNER_RAW)
    request = _helper_request(
        user=user,
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=_RecordingRunStore(),
        event_store=db_event_store,
        owner_header=OWNER_RAW,
    )
    request.app.state.thread_store = _PermissiveThreadStore()

    async def _lookup() -> str:
        token = set_current_user(user)
        try:
            return await thread_runs._find_target_run_id(
                THREAD_ID,
                "msg-owner",
                {"content": "msg-owner"},
                {"additional_kwargs": {}},
                request,
            )
        finally:
            reset_current_user(token)

    assert anyio.run(_lookup) == RUN_OWNER


@pytest.mark.parametrize("caller", ["internal", "established_internal", "browser", "internal_steered"])
def test_stopped_edit_prepare_keeps_run_visibility_and_journal_in_scope(db_event_store, monkeypatch, caller):
    store = _RecordingRunStore()
    internal = caller != "browser"
    user = _internal_user(OWNER_RAW) if internal else _browser_user()
    run_owner = OWNER_RAW if internal else str(BROWSER_USER_ID)
    _seed_run(store, RUN_OWNER, user_id=run_owner, status="interrupted")
    _seed_owner_stamped_message(db_event_store, RUN_OWNER, "ai-partial", owner=OWNER_RAW)
    if internal:
        _seed_owner_stamped_message(db_event_store, RUN_OWNER, "ai-browser-only", owner=str(BROWSER_USER_ID))
    if caller == "internal_steered":
        anyio.run(lambda: store.mutate_run_inputs(RUN_OWNER, lambda state, _: state["items"].append({"mode": "steer", "status": "delivered"})))
    request = _helper_request(
        user=user,
        auth_source=AUTH_SOURCE_INTERNAL if internal else AUTH_SOURCE_SESSION,
        run_store=store,
        event_store=db_event_store,
        owner_header=OWNER_RAW if internal else None,
    )
    if caller == "established_internal":
        request.app.state.thread_store = _PermissiveThreadStore()

    async def prepare():
        checkpointer = InMemorySaver()
        builder = StateGraph(MessagesState)
        builder.add_node("save", lambda state: {})
        builder.set_entry_point("save")
        builder.set_finish_point("save")
        graph = builder.compile(checkpointer=checkpointer)
        config = {"configurable": {"thread_id": THREAD_ID}}
        base = await graph.aupdate_state(config, {"messages": []}, as_node="save")
        human = HumanMessage(id="human-1", content="question", additional_kwargs={"run_id": RUN_OWNER})
        await graph.aupdate_state(base, {"messages": [human]}, as_node="save")
        accessor = CheckpointStateAccessor.bind(graph, checkpointer, mode="full")

        async def build_accessor(request, *, thread_id):
            return accessor, config

        monkeypatch.setattr(thread_runs, "build_thread_checkpoint_state_accessor", build_accessor)
        response = await thread_runs._prepare_edit_regenerate_payload(THREAD_ID, "human-1", "edited question", request)
        assert response.checkpoint["checkpoint_id"] == base["configurable"]["checkpoint_id"]
        return response

    if caller in {"internal", "established_internal"}:
        response = anyio.run(prepare)
        expected_message_id = "ai-partial" if caller == "internal" else "ai-browser-only"
        assert response.target_run_id == RUN_OWNER
        assert response.metadata["regenerate_from_message_id"] == expected_message_id
        assert response.source_message_ids == ["human-1", expected_message_id]
    else:
        with pytest.raises(HTTPException) as exc:
            anyio.run(prepare)
        assert exc.value.status_code == 409
        if caller == "internal_steered":
            assert exc.value.detail == "This Run was adjusted while working; send a new message instead of replaying part of it"
        else:
            assert exc.value.detail == "Only completed assistant text turns can be edited"

    expected_scope = None if caller == "established_internal" else run_owner
    # Successful journal resolution reaches both terminal validation and the
    # run-input check in addition to the interrupted source lookup.
    assert store.get_user_ids == [expected_scope] * (3 if internal else 1)
    assert store.successful_regenerate_user_ids == [expected_scope]
    assert store.edit_visibility_user_ids == [expected_scope]


@pytest.mark.parametrize("ownership", ["established", "null_owner"])
def test_internal_caller_reads_raw_owner_stamped_run_outputs(db_event_store: DbRunEventStore, ownership: str) -> None:
    """Workspace changes and the archive manifest resolve the raw owner stamp.

    Both read SQL rows stamped by ``start_run``: the archive manifest also
    looks the run row up itself, so it needs the SQL run store here.
    """
    if ownership == "established":
        thread_store = _PermissiveThreadStore()
    else:
        thread_store = MemoryThreadMetaStore(InMemoryStore())
        asyncio.run(thread_store.create(THREAD_ID, assistant_id=None, user_id=None))
    run_store = RunRepository(get_session_factory())

    async def _seed() -> None:
        await run_store.put(RUN_OWNER, thread_id=THREAD_ID, status="success")
        await db_event_store.put(
            thread_id=THREAD_ID,
            run_id=RUN_OWNER,
            event_type="run.delivery",
            category="outputs",
            content={"presented": 1, "by_tool": {"present_files": ["/mnt/user-data/outputs/a.txt"]}},
        )
        await db_event_store.put(
            thread_id=THREAD_ID,
            run_id=RUN_OWNER,
            event_type=WORKSPACE_CHANGES_EVENT_TYPE,
            category="outputs",
            content={"summary": {"created": 1}, "files": []},
        )

    _as_owner(OWNER_RAW, _seed)

    client = _make_app(
        user=_internal_user(OWNER_RAW),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        event_store=db_event_store,
        thread_store=thread_store,
    )
    headers = {INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW}
    base = f"/api/threads/{THREAD_ID}/runs/{RUN_OWNER}"

    with client:
        changes = client.get(base + "/workspace-changes", headers=headers)
        manifest = client.get(base + "/artifacts/archive", headers=headers)

    assert changes.status_code == 200
    assert changes.json()["available"] is True
    assert changes.json()["summary"]["created"] == 1
    assert manifest.status_code == 200, manifest.text
    assert manifest.json()["file_count"] == 1


# ---------------------------------------------------------------------------
# In-memory run isolation and non-internal run-scoped gating
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ownership", ["missing_meta", "null_owner"])
def test_live_in_memory_runs_stay_owner_isolated_on_shared_threads(ownership: str) -> None:
    """Active in-memory runs in RunManager must obey per-user isolation."""
    thread_store = MemoryThreadMetaStore(InMemoryStore())
    if ownership == "null_owner":
        asyncio.run(thread_store.create(THREAD_ID, assistant_id=None, user_id=None))
    run_store = _RecordingRunStore()
    run_manager = RunManager(store=run_store)
    owner_run = asyncio.run(run_manager.create(THREAD_ID, user_id=OWNER_RAW))
    browser_run = asyncio.run(run_manager.create(THREAD_ID, user_id=str(BROWSER_USER_ID)))

    browser_client = _make_app(
        user=_browser_user(),
        auth_source=AUTH_SOURCE_SESSION,
        run_store=run_store,
        run_manager=run_manager,
        thread_store=thread_store,
    )
    stranger_internal = _make_app(
        user=_internal_user("feishu:owner-999"),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        run_manager=run_manager,
        thread_store=thread_store,
    )
    stranger_headers = {INTERNAL_OWNER_USER_ID_HEADER_NAME: "feishu:owner-999"}

    with browser_client:
        listed = browser_client.get(f"/api/threads/{THREAD_ID}/runs")
        paged = browser_client.get(f"/api/threads/{THREAD_ID}/runs/page")
        other_get = browser_client.get(f"/api/threads/{THREAD_ID}/runs/{owner_run.run_id}")
        own_get = browser_client.get(f"/api/threads/{THREAD_ID}/runs/{browser_run.run_id}")

    assert listed.status_code == 200
    assert [row["run_id"] for row in listed.json()] == [browser_run.run_id]
    assert paged.status_code == 200
    assert [row["run_id"] for row in paged.json()["data"]] == [browser_run.run_id]
    assert other_get.status_code == 404
    assert own_get.status_code == 200
    assert own_get.json()["run_id"] == browser_run.run_id

    with stranger_internal:
        internal_listed = stranger_internal.get(f"/api/threads/{THREAD_ID}/runs", headers=stranger_headers)
        internal_paged = stranger_internal.get(f"/api/threads/{THREAD_ID}/runs/page", headers=stranger_headers)
        internal_get = stranger_internal.get(f"/api/threads/{THREAD_ID}/runs/{owner_run.run_id}", headers=stranger_headers)

    assert internal_listed.status_code == 200
    assert internal_listed.json() == []
    assert internal_paged.status_code == 200
    assert internal_paged.json()["data"] == []
    assert internal_get.status_code == 404


@pytest.mark.parametrize("ownership", ["missing_meta", "null_owner"])
def test_browser_session_run_subresources_and_mutations_isolated_on_shared_threads(ownership: str) -> None:
    """Browser users cannot read, join, stream, or cancel another user's run on shared threads."""
    thread_store = MemoryThreadMetaStore(InMemoryStore())
    if ownership == "null_owner":
        asyncio.run(thread_store.create(THREAD_ID, assistant_id=None, user_id=None))
    run_store = _RecordingRunStore()
    run_manager = RunManager(store=run_store)
    owner_run = asyncio.run(run_manager.create(THREAD_ID, user_id=str(BROWSER_USER_ID)))
    asyncio.run(run_manager.set_status(owner_run.run_id, RunStatus.running))

    event_store = MemoryRunEventStore()
    _seed_message(event_store, owner_run.run_id, "msg-user-a")
    asyncio.run(
        event_store.put(
            thread_id=THREAD_ID,
            run_id=owner_run.run_id,
            event_type=WORKSPACE_CHANGES_EVENT_TYPE,
            category="outputs",
            content={"summary": {"created": 1}, "files": []},
        )
    )
    asyncio.run(
        event_store.put(
            thread_id=THREAD_ID,
            run_id=owner_run.run_id,
            event_type="run.delivery",
            category="outputs",
            content={"presented": 1, "by_tool": {"present_files": ["/mnt/user-data/outputs/a.txt"]}},
        )
    )

    stream_bridge = MemoryStreamBridge()
    asyncio.run(stream_bridge.publish_end(owner_run.run_id))

    stranger = _make_app(
        user=_browser_user(OTHER_BROWSER_USER_ID),
        auth_source=AUTH_SOURCE_SESSION,
        run_store=run_store,
        run_manager=run_manager,
        event_store=event_store,
        thread_store=thread_store,
        stream_bridge=stream_bridge,
    )
    owner_client = _make_app(
        user=_browser_user(BROWSER_USER_ID),
        auth_source=AUTH_SOURCE_SESSION,
        run_store=run_store,
        run_manager=run_manager,
        event_store=event_store,
        thread_store=thread_store,
        stream_bridge=stream_bridge,
    )
    base = f"/api/threads/{THREAD_ID}/runs/{owner_run.run_id}"

    with stranger:
        assert stranger.get(base).status_code == 404
        assert stranger.get(base + "/messages").status_code == 404
        assert stranger.get(base + "/events").status_code == 404
        assert stranger.get(base + "/workspace-changes").status_code == 404
        assert stranger.get(base + "/join").status_code == 404
        assert stranger.get(base + "/stream").status_code == 404
        assert stranger.post(base + "/stream?action=interrupt").status_code == 404
        assert stranger.post(base + "/cancel?action=interrupt").status_code == 404
        assert stranger.get(base + "/artifacts/archive").status_code == 404
        assert stranger.post(base + "/artifacts/archive").status_code == 404

    assert owner_run.status == RunStatus.running

    with owner_client:
        assert owner_client.get(base).status_code == 200
        messages = owner_client.get(base + "/messages")
        events = owner_client.get(base + "/events")
        changes = owner_client.get(base + "/workspace-changes")
        assert messages.status_code == 200
        assert [row["content"]["id"] for row in messages.json()["data"]] == ["msg-user-a"]
        assert events.status_code == 200
        assert any(event.get("run_id") == owner_run.run_id for event in events.json())
        assert changes.status_code == 200
        assert changes.json()["available"] is True
        if ownership == "null_owner":
            cancel = owner_client.post(base + "/cancel?action=interrupt")
            assert cancel.status_code == 202
        else:
            cancel = owner_client.post(base + "/stream?action=interrupt&wait=1")
            assert cancel.status_code == 200

    assert owner_run.status == RunStatus.interrupted


def test_browser_session_cannot_cancel_or_stream_other_users_run_on_established_thread() -> None:
    """Even on established-ownership threads, cancel/join/stream honor the run's owner scope."""
    run_store = _RecordingRunStore()
    run_manager = RunManager(store=run_store)
    other_run = asyncio.run(run_manager.create(THREAD_ID, user_id=OWNER_RAW))
    asyncio.run(run_manager.set_status(other_run.run_id, RunStatus.running))

    stream_bridge = MemoryStreamBridge()
    asyncio.run(stream_bridge.publish_end(other_run.run_id))

    client = _make_app(
        user=_browser_user(),
        auth_source=AUTH_SOURCE_SESSION,
        run_store=run_store,
        run_manager=run_manager,
        stream_bridge=stream_bridge,
    )
    base = f"/api/threads/{THREAD_ID}/runs/{other_run.run_id}"

    with client:
        assert client.post(base + "/cancel?action=interrupt").status_code == 404
        assert client.get(base + "/join").status_code == 404
        assert client.get(base + "/stream").status_code == 404
        assert client.post(base + "/stream?action=interrupt").status_code == 404

    assert other_run.status == RunStatus.running


@pytest.mark.no_auto_user
@pytest.mark.parametrize("ownership", ["missing_meta", "null_owner"])
def test_ownerless_internal_caller_controls_legacy_null_owner_run_on_shared_threads(ownership: str) -> None:
    """Ownerless internal callers keep join/stream/cancel access to legacy NULL-owner runs."""
    thread_store = MemoryThreadMetaStore(InMemoryStore())
    if ownership == "null_owner":
        asyncio.run(thread_store.create(THREAD_ID, assistant_id=None, user_id=None))
    run_store = _RecordingRunStore()
    run_manager = RunManager(store=run_store)
    legacy_run = asyncio.run(run_manager.create(THREAD_ID, user_id=None))
    assert legacy_run.user_id is None
    asyncio.run(run_manager.set_status(legacy_run.run_id, RunStatus.running))
    _seed_run(run_store, "run-legacy-store-null", user_id=None, status="success")
    other_run = asyncio.run(run_manager.create(THREAD_ID, user_id=OWNER_RAW))
    asyncio.run(run_manager.set_status(other_run.run_id, RunStatus.running))

    stream_bridge = MemoryStreamBridge()
    asyncio.run(stream_bridge.publish_end(legacy_run.run_id))
    asyncio.run(stream_bridge.publish_end(other_run.run_id))

    client = _make_app(
        user=_internal_user(None),
        auth_source=AUTH_SOURCE_INTERNAL,
        run_store=run_store,
        run_manager=run_manager,
        thread_store=thread_store,
        stream_bridge=stream_bridge,
    )
    legacy_base = f"/api/threads/{THREAD_ID}/runs/{legacy_run.run_id}"
    other_base = f"/api/threads/{THREAD_ID}/runs/{other_run.run_id}"

    with client:
        assert client.get(legacy_base + "/join").status_code == 200
        assert client.get(legacy_base + "/stream").status_code == 200
        if ownership == "null_owner":
            assert client.post(legacy_base + "/cancel?action=interrupt").status_code == 202
            # Store-only legacy NULL-owner terminal run also resolves to 409 (not 404).
            assert client.post(f"/api/threads/{THREAD_ID}/runs/run-legacy-store-null/cancel?action=interrupt").status_code == 409
        else:
            assert client.post(legacy_base + "/stream?action=interrupt").status_code == 200

        # Non-default runs owned by another user remain hidden from ownerless internal callers.
        assert client.get(other_base + "/join").status_code == 404
        assert client.get(other_base + "/stream").status_code == 404
        assert client.post(other_base + "/stream?action=interrupt").status_code == 404
        assert client.post(other_base + "/cancel?action=interrupt").status_code == 404

    assert legacy_run.status == RunStatus.interrupted
    assert other_run.status == RunStatus.running


@pytest.mark.no_auto_user
@pytest.mark.parametrize("ownership", ["missing_meta", "null_owner"])
def test_ownerless_internal_caller_reads_and_paginates_legacy_null_owner_runs(ownership: str) -> None:
    """Ownerless internal callers see legacy NULL-owner runs in detail, list, and paged history."""
    thread_store = MemoryThreadMetaStore(InMemoryStore())
    if ownership == "null_owner":
        asyncio.run(thread_store.create(THREAD_ID, assistant_id=None, user_id=None))
    run_store = _RecordingRunStore()
    run_manager = RunManager(store=run_store)
    base_time = datetime(2026, 1, 1, tzinfo=UTC)

    def _stamp(run_id: str, offset: int, record=None) -> None:
        ts = (base_time + timedelta(seconds=offset)).isoformat()
        run_store._runs[run_id]["created_at"] = run_store._runs[run_id]["updated_at"] = ts
        if record is not None:
            record.created_at = record.updated_at = ts

    def _seed_at(run_id: str, user_id: str | None, offset: int) -> None:
        _seed_run(run_store, run_id, user_id=user_id)
        _stamp(run_id, offset)

    # Interleave >50 non-default runs before and between default-scope rows to exercise multi-batch paging.
    _seed_at("run-legacy-store-oldest", None, 1)
    for i in range(55):
        _seed_at(f"run-owner-old-{i:02d}", OWNER_RAW, 2 + i)
    _seed_at("run-default-store-mid", "default", 57)

    live_legacy = asyncio.run(run_manager.create(THREAD_ID, user_id=None))
    assert live_legacy.user_id is None
    _stamp(live_legacy.run_id, 58, live_legacy)

    for i in range(55):
        _seed_at(f"run-owner-new-{i:02d}", OWNER_RAW, 59 + i)

    browser_live = asyncio.run(run_manager.create(THREAD_ID, user_id=str(BROWSER_USER_ID)))
    _stamp(browser_live.run_id, 114, browser_live)
    other_thread_legacy = asyncio.run(run_manager.create("other-thread", user_id=None))

    ownerless = _make_app(user=_internal_user(None), auth_source=AUTH_SOURCE_INTERNAL, run_store=run_store, run_manager=run_manager, thread_store=thread_store)
    browser = _make_app(user=_browser_user(), auth_source=AUTH_SOURCE_SESSION, run_store=run_store, run_manager=run_manager, thread_store=thread_store)
    explicit = _make_app(user=_internal_user(OWNER_RAW), auth_source=AUTH_SOURCE_INTERNAL, run_store=run_store, run_manager=run_manager, thread_store=thread_store)
    owner_headers = {INTERNAL_OWNER_USER_ID_HEADER_NAME: OWNER_RAW}
    expected_ids = [live_legacy.run_id, "run-default-store-mid", "run-legacy-store-oldest"]

    with ownerless:
        for run_id in expected_ids:
            assert ownerless.get(f"/api/threads/{THREAD_ID}/runs/{run_id}").status_code == 200
        for hidden_id in ("run-owner-new-00", browser_live.run_id, other_thread_legacy.run_id):
            assert ownerless.get(f"/api/threads/{THREAD_ID}/runs/{hidden_id}").status_code == 404

        assert [r["run_id"] for r in ownerless.get(f"/api/threads/{THREAD_ID}/runs").json()] == expected_ids

        p1 = ownerless.get(f"/api/threads/{THREAD_ID}/runs/page", params={"limit": 2}).json()
        assert [r["run_id"] for r in p1["data"]] == expected_ids[:2]
        assert p1["has_more"] is True and p1["next_before_run_id"] == "run-default-store-mid"

        p2 = ownerless.get(
            f"/api/threads/{THREAD_ID}/runs/page",
            params={"limit": 2, "before_created_at": p1["next_before_created_at"], "before_run_id": p1["next_before_run_id"]},
        ).json()
        assert [r["run_id"] for r in p2["data"]] == [expected_ids[2]]
        assert p2["has_more"] is False and p2["next_before_run_id"] is None

    # Browser and explicit-owner callers still stay strictly isolated from legacy NULL-owner runs.
    with browser:
        assert browser.get(f"/api/threads/{THREAD_ID}/runs/{live_legacy.run_id}").status_code == 404
        assert [r["run_id"] for r in browser.get(f"/api/threads/{THREAD_ID}/runs").json()] == [browser_live.run_id]
        assert [r["run_id"] for r in browser.get(f"/api/threads/{THREAD_ID}/runs/page").json()["data"]] == [browser_live.run_id]

    with explicit:
        for run_id in expected_ids:
            assert explicit.get(f"/api/threads/{THREAD_ID}/runs/{run_id}", headers=owner_headers).status_code == 404
        listed_ids = {r["run_id"] for r in explicit.get(f"/api/threads/{THREAD_ID}/runs", headers=owner_headers).json()}
        assert listed_ids.isdisjoint({*expected_ids, browser_live.run_id})


@pytest.mark.no_auto_user
def test_ownerless_internal_caller_reads_and_paginates_legacy_null_owner_runs_sql(db_event_store: DbRunEventStore) -> None:
    """SQL RunRepository filters legacy/default ownership before pagination, unaffected by other users' unreadable rows."""
    from sqlalchemy import update

    thread_store = MemoryThreadMetaStore(InMemoryStore())
    asyncio.run(thread_store.create(THREAD_ID, assistant_id=None, user_id=None))
    run_store = RunRepository(get_session_factory())

    async def _seed() -> None:
        await run_store.put("run-sql-legacy-null-old", thread_id=THREAD_ID, user_id=None, status="success")
        await asyncio.sleep(0.02)
        await run_store.put("run-sql-default", thread_id=THREAD_ID, user_id="default", status="success")
        await asyncio.sleep(0.02)
        await run_store.put("run-sql-legacy-null-new", thread_id=THREAD_ID, user_id=None, status="success")
        await asyncio.sleep(0.02)
        # Put >50 newer non-default runs ahead of the default/NULL rows, including one
        # unreadable historical row in the first unfiltered batch.
        for i in range(55):
            await run_store.put(f"run-sql-owner-{i:02d}", thread_id=THREAD_ID, user_id=OWNER_RAW, status="success")
        async with get_session_factory()() as session:
            await session.execute(update(RunRow).where(RunRow.run_id == "run-sql-owner-54").values(status="corrupt-status"))
            await session.commit()

    anyio.run(_seed)

    client = _make_app(user=_internal_user(None), auth_source=AUTH_SOURCE_INTERNAL, run_store=run_store, event_store=db_event_store, thread_store=thread_store)
    expected_ids = ["run-sql-legacy-null-new", "run-sql-default", "run-sql-legacy-null-old"]

    with client:
        for run_id in expected_ids:
            assert client.get(f"/api/threads/{THREAD_ID}/runs/{run_id}").status_code == 200
        assert client.get(f"/api/threads/{THREAD_ID}/runs/run-sql-owner-00").status_code == 404
        assert [r["run_id"] for r in client.get(f"/api/threads/{THREAD_ID}/runs").json()] == expected_ids

        p1 = client.get(f"/api/threads/{THREAD_ID}/runs/page", params={"limit": 2}).json()
        assert [r["run_id"] for r in p1["data"]] == expected_ids[:2] and p1["has_more"] is True
        p2 = client.get(
            f"/api/threads/{THREAD_ID}/runs/page",
            params={"limit": 2, "before_created_at": p1["next_before_created_at"], "before_run_id": p1["next_before_run_id"]},
        ).json()
        assert [r["run_id"] for r in p2["data"]] == [expected_ids[2]] and p2["has_more"] is False


@pytest.mark.no_auto_user
def test_ownerless_internal_caller_pages_past_unreadable_default_owned_sql_row(db_event_store: DbRunEventStore) -> None:
    """An unreadable in-scope row must not shorten the lookahead and drop older default/legacy runs."""
    from sqlalchemy import update

    thread_store = MemoryThreadMetaStore(InMemoryStore())
    asyncio.run(thread_store.create(THREAD_ID, assistant_id=None, user_id=None))
    run_store = RunRepository(get_session_factory())

    async def _seed() -> None:
        await run_store.put("run-sql-legacy-3", thread_id=THREAD_ID, user_id=None, status="success")
        await asyncio.sleep(0.02)
        await run_store.put("run-sql-default-2", thread_id=THREAD_ID, user_id="default", status="success")
        await asyncio.sleep(0.02)
        await run_store.put("run-sql-legacy-1", thread_id=THREAD_ID, user_id=None, status="success")
        await asyncio.sleep(0.02)
        await run_store.put("run-sql-default-corrupt", thread_id=THREAD_ID, user_id="default", status="success")
        async with get_session_factory()() as session:
            await session.execute(update(RunRow).where(RunRow.run_id == "run-sql-default-corrupt").values(status="corrupt-status"))
            await session.commit()

    anyio.run(_seed)

    client = _make_app(user=_internal_user(None), auth_source=AUTH_SOURCE_INTERNAL, run_store=run_store, event_store=db_event_store, thread_store=thread_store)
    expected_ids = ["run-sql-legacy-1", "run-sql-default-2", "run-sql-legacy-3"]

    with client:
        assert [r["run_id"] for r in client.get(f"/api/threads/{THREAD_ID}/runs").json()] == expected_ids

        p1 = client.get(f"/api/threads/{THREAD_ID}/runs/page", params={"limit": 2}).json()
        assert [r["run_id"] for r in p1["data"]] == expected_ids[:2]
        assert p1["has_more"] is True and p1["next_before_run_id"] == "run-sql-default-2"

        p2 = client.get(
            f"/api/threads/{THREAD_ID}/runs/page",
            params={"limit": 2, "before_created_at": p1["next_before_created_at"], "before_run_id": p1["next_before_run_id"]},
        ).json()
        assert [r["run_id"] for r in p2["data"]] == [expected_ids[2]]
        assert p2["has_more"] is False and p2["next_before_run_id"] is None
