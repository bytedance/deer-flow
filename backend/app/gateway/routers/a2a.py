"""Agent2Agent (A2A) protocol endpoints.

Serves the public Agent Card at the standard well-known path and the JSON-RPC
binding at ``/api/a2a``.  All run work goes through the Gateway run services;
see :mod:`app.gateway.a2a.service`.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from app.gateway.a2a.service import get_agent_card, handle_jsonrpc

router = APIRouter(tags=["a2a"])


async def _agent_card_response(request: Request) -> JSONResponse:
    card = await get_agent_card(request)
    return JSONResponse(content=card, headers={"Cache-Control": "no-cache, no-transform"})


@router.get("/.well-known/agent-card.json", summary="A2A Agent Card")
async def agent_card_root(request: Request) -> JSONResponse:
    """Return the public A2A Agent Card for this Gateway."""
    return await _agent_card_response(request)


@router.get("/api/a2a/.well-known/agent-card.json", summary="A2A Agent Card (API path)")
async def agent_card_api(request: Request) -> JSONResponse:
    """Return the Agent Card when the Gateway is reached under ``/api``."""
    return await _agent_card_response(request)


@router.post("/api/a2a", summary="A2A JSON-RPC endpoint")
@router.post("/api/a2a/", include_in_schema=False)
async def a2a_jsonrpc(request: Request) -> Response:
    """Handle A2A JSON-RPC 2.0 requests (message/send, streaming, tasks/get, tasks/cancel)."""
    return await handle_jsonrpc(request)
