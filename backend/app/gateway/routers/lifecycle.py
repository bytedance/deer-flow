"""Administrative control of local Gateway admission."""

from __future__ import annotations

import logging
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.gateway.auth_disabled import AUTH_SOURCE_INTERNAL, AUTH_SOURCE_SESSION
from app.gateway.deps import get_gateway_lifecycle, require_admin_user
from app.gateway.lifecycle import DrainOutcome, DrainResult, DrainStatus, GatewayLifecycle
from deerflow.runtime.runs.manager import AdmissionState

logger = logging.getLogger(__name__)
_ADMIN_REQUIRED = "Gateway lifecycle control requires an administrator session or internal credential"


async def _authorize(request: Request) -> None:
    source = getattr(request.state, "auth_source", None)
    if source == AUTH_SOURCE_INTERNAL:
        return
    if source is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    if source != AUTH_SOURCE_SESSION:
        raise HTTPException(status_code=403, detail=_ADMIN_REQUIRED)
    await require_admin_user(request, detail=_ADMIN_REQUIRED)


router = APIRouter(prefix="/api/lifecycle", tags=["lifecycle"], dependencies=[Depends(_authorize)])


class WaitDrainedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timeout: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    flush_memory: bool = True


@contextmanager
def _control_errors():
    try:
        yield
    except Exception as exc:
        logger.exception("Gateway drain failed")
        raise HTTPException(status_code=500, detail="Gateway drain failed") from exc


@router.post("/drain")
async def begin_drain(lifecycle: GatewayLifecycle = Depends(get_gateway_lifecycle)) -> DrainStatus:
    with _control_errors():
        return lifecycle.begin_drain()


@router.get("/drain")
async def drain_status(response: Response, lifecycle: GatewayLifecycle = Depends(get_gateway_lifecycle)) -> DrainStatus:
    response.headers["Cache-Control"] = "private, no-store"
    with _control_errors():
        return lifecycle.drain_status()


@router.post("/wait-drained", responses={409: {"description": "Drain has not started"}, 501: {"model": DrainResult}, 503: {"model": DrainResult}, 504: {"model": DrainResult}})
async def wait_drained(response: Response, body: WaitDrainedRequest | None = None, lifecycle: GatewayLifecycle = Depends(get_gateway_lifecycle)) -> DrainResult:
    if lifecycle.admission == AdmissionState.open:
        raise HTTPException(status_code=409, detail="Begin drain before waiting")
    options = body or WaitDrainedRequest()
    with _control_errors():
        result = await lifecycle.wait_drained(timeout=options.timeout, flush_memory=options.flush_memory)
    if result.outcome == DrainOutcome.MEMORY_FLUSH_FAILED:
        response.status_code = 503
    elif result.outcome == DrainOutcome.MEMORY_FLUSH_UNSUPPORTED:
        response.status_code = 501
    elif result.outcome != DrainOutcome.DRAINED:
        response.status_code = 504
    return result
