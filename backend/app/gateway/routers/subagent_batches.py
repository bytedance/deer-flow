"""Owner-scoped progress and control API for durable subagent batches."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import StreamingResponse

from app.gateway.authz import require_cancel_permission_if, require_permission
from app.gateway.deps import (
    get_current_user,
    get_subagent_batch_repo,
    get_subagent_batch_service,
)
from app.gateway.routers.auth import require_session_source
from deerflow.utils.file_io import await_drained
from deerflow.utils.thread_id import ThreadId

router = APIRouter(prefix="/api/threads/{thread_id}/subagent-batches", tags=["subagent-batches"])
_ITEM_STATUSES = {"held", "pending", "queued", "leased", "running", "succeeded", "failed", "cancelled", "outcome_unknown"}
# A full row holds up to max_result_chars of report plus as much evidence JSON:
# 2M characters at the config ceiling. Export loads one page into memory (and
# decodes its JSON on the event loop) before streaming it, so keep pages small.
_RESULTS_EXPORT_PAGE_SIZE = 10


async def _user_id(request: Request) -> str:
    user_id = await get_current_user(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user_id


async def _owned_batch(request: Request, thread_id: str, batch_id: str) -> tuple[object, str, dict]:
    repo = get_subagent_batch_repo(request)
    user_id = await _user_id(request)
    batch = await repo.get_batch(batch_id, user_id=user_id)
    if batch is None or batch["thread_id"] != thread_id:
        raise HTTPException(status_code=404, detail="Subagent batch not found")
    return repo, user_id, batch


@router.get("")
@require_permission("threads", "read", owner_check=True)
async def list_batches(thread_id: ThreadId, request: Request, limit: int = Query(20, ge=1, le=100), before: Annotated[str | None, Query(min_length=1, max_length=128)] = None) -> list[dict]:
    repo = get_subagent_batch_repo(request)
    return await repo.list_by_thread(thread_id, user_id=await _user_id(request), limit=limit, before=before)


@router.get("/{batch_id}")
@require_permission("threads", "read", owner_check=True)
async def get_batch(thread_id: ThreadId, batch_id: str, request: Request) -> dict:
    _repo, _user_id_value, batch = await _owned_batch(request, thread_id, batch_id)
    return batch


@router.get("/{batch_id}/items")
@require_permission("threads", "read", owner_check=True)
async def list_batch_items(
    thread_id: ThreadId,
    batch_id: str,
    request: Request,
    offset: int = Query(0, ge=0, le=2**63 - 1),
    limit: int = Query(100, ge=1, le=500),
    status: str | None = Query(None),
) -> list[dict]:
    if status is not None and status not in _ITEM_STATUSES:
        raise HTTPException(status_code=422, detail="Unknown batch item status")
    repo, user_id, _batch = await _owned_batch(request, thread_id, batch_id)
    return await repo.list_items(batch_id, user_id=user_id, offset=offset, limit=limit, status=status) or []


@router.get("/{batch_id}/items/{position}")
@require_permission("threads", "read", owner_check=True)
async def get_batch_item(
    thread_id: ThreadId,
    batch_id: str,
    request: Request,
    position: int = Path(..., ge=0, le=2**63 - 1),
) -> dict:
    _repo, user_id, _batch = await _owned_batch(request, thread_id, batch_id)
    item = await get_subagent_batch_service(request).read_browser_batch_item(
        batch_id=batch_id,
        user_id=user_id,
        thread_id=thread_id,
        position=position,
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Subagent batch item not found")
    return item


@router.post("/{batch_id}/pause")
@require_permission("threads", "write", owner_check=True)
async def pause_batch(thread_id: ThreadId, batch_id: str, request: Request) -> dict:
    repo, user_id, _batch = await _owned_batch(request, thread_id, batch_id)
    return await repo.pause_batch(batch_id, user_id=user_id)


@router.post("/{batch_id}/resume")
@require_permission("threads", "write", owner_check=True)
async def resume_batch(thread_id: ThreadId, batch_id: str, request: Request) -> dict:
    repo, user_id, _batch = await _owned_batch(request, thread_id, batch_id)
    return await repo.resume_batch(batch_id, user_id=user_id)


@router.post("/{batch_id}/cancel")
@require_permission("threads", "write", owner_check=True)
async def cancel_batch(thread_id: ThreadId, batch_id: str, request: Request) -> dict:
    if not getattr(request.app.state, "subagent_batches_available", False):
        raise HTTPException(status_code=503, detail="Subagent batch worker is not running")
    _repo, user_id, _batch = await _owned_batch(request, thread_id, batch_id)
    require_cancel_permission_if(request, _batch.get("continuation_status") is not None)
    result = await get_subagent_batch_service(request).cancel_batch(batch_id=batch_id, user_id=user_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Subagent batch not found")
    return result


@router.post("/{batch_id}/approve-preview")
@require_permission("threads", "write", owner_check=True, require_existing=True)
async def approve_batch_preview(thread_id: ThreadId, batch_id: str, request: Request) -> dict:
    require_session_source(request)
    repo, user_id, _batch = await _owned_batch(request, thread_id, batch_id)
    if not getattr(request.app.state, "subagent_batches_available", False):
        raise HTTPException(status_code=503, detail="Subagent batch worker is not running")
    result = await await_drained(repo.approve_preview(batch_id, user_id=user_id))
    if result is None:
        raise HTTPException(status_code=409, detail="Approval requires a successful preview on the current thread and a batch that has not been cancelled")
    return result


@router.post("/{batch_id}/items/{item_id}/retry")
@require_permission("threads", "write", owner_check=True)
async def retry_batch_item(thread_id: ThreadId, batch_id: str, item_id: str, request: Request) -> dict:
    repo, user_id, _batch = await _owned_batch(request, thread_id, batch_id)
    item = await repo.retry_item(batch_id, item_id, user_id=user_id)
    if item is None:
        raise HTTPException(status_code=409, detail="Only failed items of a batch that is not cancelled can be retried")
    return item


@router.get("/{batch_id}/results.jsonl")
@require_permission("threads", "read", owner_check=True)
async def export_batch_results(thread_id: ThreadId, batch_id: str, request: Request) -> StreamingResponse:
    repo, user_id, _batch = await _owned_batch(request, thread_id, batch_id)

    async def lines() -> AsyncIterator[bytes]:
        after_position = None
        while True:
            page = await repo.list_export_page(
                batch_id,
                user_id=user_id,
                thread_id=thread_id,
                after_position=after_position,
                limit=_RESULTS_EXPORT_PAGE_SIZE,
            )
            if not page:
                break
            for item in page:
                yield (json.dumps(item, ensure_ascii=False, default=str) + "\n").encode()
            if len(page) < _RESULTS_EXPORT_PAGE_SIZE:
                break
            after_position = page[-1]["position"]

    return StreamingResponse(
        lines(),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": f'attachment; filename="{batch_id}-results.jsonl"'},
    )
