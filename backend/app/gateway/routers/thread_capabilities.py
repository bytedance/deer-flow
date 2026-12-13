"""Per-thread session capability scope for ordinary chats.

The global enabled set stays the outer bound. This surface lets a thread persist
a narrower selection of Skills and MCP installations; lead-agent assembly
intersects it with the live catalog on every turn. The scope is stored in
thread metadata under a server-reserved key, so the generic thread create/patch
metadata routes cannot write it.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.gateway.authz import require_permission
from app.gateway.capabilities import list_installations
from app.gateway.deps import get_config, get_thread_store
from deerflow.capabilities.scope import (
    THREAD_CAPABILITY_SCOPE_METADATA_KEY,
    normalize_scope_selection,
    scope_from_thread_metadata,
)
from deerflow.config.app_config import AppConfig
from deerflow.utils.thread_id import ThreadId

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["threads"])


class CapabilityScopeRequest(BaseModel):
    """Full replacement of a thread's scope; null resets that category."""

    model_config = ConfigDict(extra="forbid")

    # ``None`` inherits the global/custom-agent set; an empty list selects none.
    skills: list[str] | None = Field(default=None, max_length=512)
    mcp_plugins: list[str] | None = Field(default=None, max_length=512)


class CapabilityScopeResponse(BaseModel):
    thread_id: str
    skills: list[str] | None = None
    mcp_plugins: list[str] | None = None


def _scope_response(thread_id: str, scope) -> CapabilityScopeResponse:
    if scope is None:
        return CapabilityScopeResponse(thread_id=thread_id)
    selection = scope.to_metadata()
    return CapabilityScopeResponse(thread_id=thread_id, skills=selection["skills"], mcp_plugins=selection["mcp_plugins"])


async def _validate_selection(request: Request, config: AppConfig, selection) -> None:
    """Reject entries outside the caller's current enabled, visible catalog.

    Stored selections are re-intersected at run time, so an entry disabled or
    revoked later simply stops applying instead of failing runs. Validating on
    write keeps the persisted value honest and gives the picker a clear 422.
    """
    if selection.skills is not None:
        catalog = await list_installations("skills", request, config, scope="deployment")
        enabled_skills = {item.reference for item in catalog.items if item.enabled is True}
        if not selection.skills <= enabled_skills:
            raise HTTPException(status_code=422, detail="The capability scope selects a skill that is not enabled or not visible to this user.")

    if selection.mcp_plugins is not None:
        catalog = await list_installations("mcp", request, config, scope="all")
        selectable = {item.id for item in catalog.items if item.enabled is True and item.selectable}
        if not selection.mcp_plugins <= selectable:
            raise HTTPException(status_code=422, detail="The capability scope selects an MCP installation that is not enabled or selectable for this user.")


@router.get("/threads/{thread_id}/capability-scope", response_model=CapabilityScopeResponse)
@require_permission("threads", "read", owner_check=True)
async def get_thread_capability_scope(thread_id: ThreadId, request: Request) -> CapabilityScopeResponse:
    """Return the thread's persisted scope; both null means "no narrowing"."""
    record = await get_thread_store(request).get(thread_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")
    scope = scope_from_thread_metadata(record.get("metadata"))
    return _scope_response(thread_id, scope)


@router.put("/threads/{thread_id}/capability-scope", response_model=CapabilityScopeResponse)
@require_permission("threads", "write", owner_check=True, require_existing=True)
async def set_thread_capability_scope(thread_id: ThreadId, body: CapabilityScopeRequest, request: Request) -> CapabilityScopeResponse:
    """Replace the thread's scope; it applies to the next assembly/turn.

    Store a setting, not conversation activity: keep ``updated_at`` intact so
    the thread does not jump to the top of recency-sorted lists.
    """
    try:
        selection = normalize_scope_selection(body.skills, body.mcp_plugins)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    await _validate_selection(request, get_config(), selection)
    thread_store = get_thread_store(request)
    try:
        await thread_store.update_metadata(
            thread_id,
            {THREAD_CAPABILITY_SCOPE_METADATA_KEY: selection.to_metadata()},
            touch=False,
        )
    except Exception:
        logger.exception("Failed to store capability scope for thread %s", thread_id)
        raise HTTPException(status_code=500, detail="Failed to update the capability scope") from None

    return _scope_response(thread_id, selection)
