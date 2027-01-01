"""Stateless runs endpoints -- stream and wait without a pre-existing thread.

These endpoints auto-create a temporary thread when no ``thread_id`` is
supplied in the request body.  When a ``thread_id`` **is** provided, it
is reused so that conversation history is preserved across calls.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.gateway.authz import require_permission
from app.gateway.deps import get_feedback_repo, get_run_event_store, get_run_manager, get_run_store, get_stream_bridge
from app.gateway.pagination import trim_run_message_page
from app.gateway.run_models import RunCreateRequest
from app.gateway.services import (
    _refresh_store_backed_run,
    read_wait_run_result,
    serialize_wait_run_status,
    sse_consumer,
    start_run_reporting_reuse,
    wait_for_run_completion,
)
from app.gateway.sse_headers import sse_response_headers
from deerflow.constants import MAX_EVENT_SEQ
from deerflow.runtime import RunRecord
from deerflow.utils.thread_id import resolve_thread_id

router = APIRouter(prefix="/api/runs", tags=["runs"])


def _resolve_thread_id(body: RunCreateRequest) -> str:
    """Return the thread_id from the request body, or generate a new one."""
    thread_id = ((body.config or {}).get("configurable") or {}).get("thread_id")
    return resolve_thread_id(thread_id)


@router.post("/stream")
@require_permission("runs", "create")
async def stateless_stream(body: RunCreateRequest, request: Request) -> StreamingResponse:
    """Create a run and stream events via SSE.

    If ``config.configurable.thread_id`` is provided, the run is created
    on the given thread so that conversation history is preserved.
    Otherwise a new temporary thread is created.
    """
    thread_id = _resolve_thread_id(body)
    bridge = get_stream_bridge(request)
    run_mgr = get_run_manager(request)
    started = await start_run_reporting_reuse(body, thread_id, request)
    record = started.record

    return StreamingResponse(
        sse_consumer(bridge, record, request, run_mgr, apply_on_disconnect=started.created),
        media_type="text/event-stream",
        headers=sse_response_headers(content_location=f"/api/threads/{thread_id}/runs/{record.run_id}"),
    )


@router.post("/wait", response_model=dict)
@require_permission("runs", "create")
async def stateless_wait(body: RunCreateRequest, request: Request) -> dict:
    """Create a run and block until completion.

    If ``config.configurable.thread_id`` is provided, the run is created
    on the given thread so that conversation history is preserved.
    Otherwise a new temporary thread is created.
    """
    thread_id = _resolve_thread_id(body)
    bridge = get_stream_bridge(request)
    run_mgr = get_run_manager(request)
    started = await start_run_reporting_reuse(body, thread_id, request)
    record, reused = started.record, started.reused

    if getattr(record, "store_only", False) and not getattr(bridge, "supports_cross_process", False):
        record = await _refresh_store_backed_run(run_mgr, record)
        return serialize_wait_run_status(record)

    if record.task is not None or getattr(record, "store_only", False):
        completed = await wait_for_run_completion(bridge, record, request, run_mgr, apply_on_disconnect=started.created)
    else:
        completed = True

    if completed:
        record = completed if isinstance(completed, RunRecord) else await _refresh_store_backed_run(run_mgr, record)
        if not reused:
            return await read_wait_run_result(request, record)

    return serialize_wait_run_status(record)


# ---------------------------------------------------------------------------
# Run-scoped read endpoints
# ---------------------------------------------------------------------------


async def _resolve_run(run_id: str, request: Request) -> dict:
    """Fetch run by run_id with user ownership check. Raises 404 if not found."""
    run_store = get_run_store(request)
    record = await run_store.get(run_id)  # user_id=AUTO filters by contextvar
    if record is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return record


# `run_events.seq` maps to a 32-bit INTEGER on PostgreSQL, so cursor values
# above MAX_EVENT_SEQ fail at the driver instead of returning an empty page.
@router.get("/{run_id}/messages")
@require_permission("runs", "read")
async def run_messages(
    run_id: str,
    request: Request,
    limit: int = Query(default=50, le=200, ge=1),
    before_seq: int | None = Query(default=None, ge=1, le=MAX_EVENT_SEQ),
    after_seq: int | None = Query(default=None, ge=1, le=MAX_EVENT_SEQ),
) -> dict:
    """Return paginated messages for a run (cursor-based).

    Pagination:
    - after_seq: messages with seq > after_seq (forward)
    - before_seq: messages with seq < before_seq (backward)
    - neither: latest messages

    Response: { data: [...], has_more: bool }
    """
    run = await _resolve_run(run_id, request)
    event_store = get_run_event_store(request)
    rows = await event_store.list_messages_by_run(
        run["thread_id"],
        run_id,
        limit=limit + 1,
        before_seq=before_seq,
        after_seq=after_seq,
    )
    data, has_more = trim_run_message_page(rows, limit=limit, after_seq=after_seq)
    return {"data": data, "has_more": has_more}


@router.get("/{run_id}/feedback")
@require_permission("runs", "read")
async def run_feedback(run_id: str, request: Request) -> list[dict]:
    """Return all feedback for a run."""
    run = await _resolve_run(run_id, request)
    feedback_repo = get_feedback_repo(request)
    return await feedback_repo.list_by_run(run["thread_id"], run_id)
