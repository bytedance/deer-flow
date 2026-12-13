"""Owner-bound, write-only credentials for deployment MCP connections."""

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app.gateway.deps import get_current_user_from_request
from app.gateway.persistent_writes import run_drained_write
from app.gateway.routers.auth import require_session_source
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp.credential_store import McpCredentialStoreUnavailable, get_mcp_user_credential_store
from deerflow.mcp.headers import illegal_header_value_reason

router = APIRouter(prefix="/api/mcp/user-credentials", tags=["mcp"])


class CredentialStatus(BaseModel):
    server_key: str
    configured: bool


class Credentials(BaseModel):
    credentials: list[CredentialStatus]


async def _owner(request: Request) -> str:
    require_session_source(request)
    user = await get_current_user_from_request(request)
    return str(user.id)


async def _servers():
    def read():
        return {name: server for name, server in ExtensionsConfig.from_file().get_enabled_mcp_servers().items() if server.user_auth is not None and server.user_auth.enabled and server.user_auth.credential_source == "database"}

    try:
        return await asyncio.to_thread(read)
    except Exception:
        raise HTTPException(503, "MCP server configuration is unavailable.") from None


def _unavailable():
    return HTTPException(503, "MCP credential storage is unavailable.")


@router.get("", response_model=Credentials)
async def list_credentials(response: Response, owner: str = Depends(_owner)):
    servers = await _servers()

    def read():
        store = get_mcp_user_credential_store()
        return [CredentialStatus(server_key=name, configured=store.load(owner, name) is not None) for name in servers]

    try:
        credentials = await asyncio.to_thread(read)
    except McpCredentialStoreUnavailable:
        raise _unavailable() from None
    response.headers["Cache-Control"] = "no-store"
    return Credentials(credentials=credentials)


@router.put("/{server_key:path}", status_code=204)
async def save_credential(server_key: str, request: Request, owner: str = Depends(_owner)):
    server = (await _servers()).get(server_key)
    if server is None:
        raise HTTPException(404, "This MCP server does not use database credentials.")
    # Parse after authorization and bound the entire body. Fixed validation
    # responses never echo malformed credential input into clients or logs.
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 65536:
            raise HTTPException(413, "MCP credential request is too large.")
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(422, "Expected a credential string.") from None
    if not isinstance(payload, dict) or set(payload) != {"credential"}:
        raise HTTPException(422, "Expected a credential string.")
    value = payload["credential"]
    if not isinstance(value, str) or not value or len(value) > 16384 or "\0" in value:
        raise HTTPException(422, "Invalid MCP credential.")
    if server.type in ("http", "sse") and illegal_header_value_reason(value) is not None:
        raise HTTPException(422, "The credential cannot be sent as an HTTP header value.")
    try:
        await run_drained_write("Save MCP user credential", get_mcp_user_credential_store().save, (McpCredentialStoreUnavailable,), owner, server_key, value)
    except McpCredentialStoreUnavailable:
        raise _unavailable() from None
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.delete("/{server_key:path}", status_code=204)
async def revoke_credential(server_key: str, owner: str = Depends(_owner)):
    servers = await _servers()
    try:
        store = get_mcp_user_credential_store()
        # Removed connections remain revocable, without creating arbitrary rows.
        if server_key not in servers and server_key not in await asyncio.to_thread(store.revisions, owner):
            raise HTTPException(404, "MCP credential not found.")
        await run_drained_write("Revoke MCP user credential", store.revoke, (McpCredentialStoreUnavailable,), owner, server_key)
    except McpCredentialStoreUnavailable:
        raise _unavailable() from None
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
