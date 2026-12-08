"""Owner-only MCP configuration. Deployment MCP routes remain admin-only."""

import asyncio
import errno
import logging
import os
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError

from app.gateway.deps import get_current_user_from_request, is_admin_user
from app.gateway.mcp_oauth_tokens import forget_unconfigured_mcp_oauth_tokens
from app.gateway.routers import mcp
from deerflow.capabilities.runtime import ambiguous_installation_ids
from deerflow.config.extensions_config import ExtensionsConfig, ExtensionsConfigWriteUncertainError, atomic_write_extensions_config, extensions_config_file_lock, extensions_config_write_lock, read_written_extensions_config_signature
from deerflow.mcp.user_config import personal_server_name_variants, read_user_mcp_config, user_mcp_config_path
from deerflow.utils.file_io import await_drained

logger = logging.getLogger(__name__)

_MUTATION_ERROR_DETAILS = {
    "create": "Failed to add personal MCP servers",
    "update": "Failed to update personal MCP server",
    "delete": "Failed to delete personal MCP server",
    "state": "Failed to update personal MCP server state",
}

router = APIRouter(prefix="/api/mcp/personal/config", tags=["mcp"])


async def _owner(request: Request) -> str:
    user = await get_current_user_from_request(request)
    return str(user.id)


def _response(raw: dict) -> mcp.McpConfigResponse:
    return mcp.McpConfigResponse(mcp_servers={name: mcp._mask_server_config(server) for name, server in mcp._mcp_server_responses_from_raw(raw, key="mcpServers").items()})


def _read_personal_config(user_id: str, *, locked_path: Path | None = None) -> dict:
    try:
        return read_user_mcp_config(user_id, locked_path=locked_path)
    except ValueError as exc:
        mcp._raise_invalid_mcp_configuration(str(exc), cause=exc)


def _validate_personal_server(server: mcp.McpServerConfigResponse, *, admin: bool) -> None:
    if server.agent_auth:
        raise HTTPException(422, "agent_auth is available only for deployment MCP servers")
    if server.type == "stdio" and server.user_auth is not None and server.user_auth.env_var:
        raise HTTPException(422, "stdio user_auth.env_var is available only for deployment MCP servers")
    delegated = (server.model_extra or {}).get("user_oauth")
    if delegated is not None:
        raise HTTPException(422, "user_oauth is available only for deployment MCP servers")
    # A personal store must not grant ordinary users the deployment operator's
    # ability to launch arbitrary host packages or query internal services.
    if not admin:
        from deerflow.capabilities.business import is_bundled_connection

        # The response model does not declare `cwd`; a supplied one is an extra.
        cwd = (server.model_extra or {}).get("cwd")
        bundled = server.type == "stdio" and is_bundled_connection(server.command, server.args, server.env) and not cwd
        if (server.type not in {"http", "sse"} and not bundled) or server.oauth is not None:
            raise HTTPException(403, "Only an administrator may configure host commands or OAuth token endpoints")
        from deerflow.community.url_safety import validate_public_http_url

        if not bundled and (not server.url or validate_public_http_url(server.url, action="connect to")):
            raise HTTPException(400, "Personal MCP connections require a public HTTP(S) endpoint")
    mcp._validate_mcp_update_request(mcp.McpConfigUpdateRequest(mcp_servers={"personal": server}))


def _mutate(user_id: str, operation: Literal["create", "update", "delete", "state"], body, *, admin: bool) -> dict:
    path = user_mcp_config_path(user_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with extensions_config_write_lock, extensions_config_file_lock(path) as target:
        raw = _read_personal_config(user_id, locked_path=target)
        servers = mcp._raw_mcp_servers(raw, key="mcpServers")
        if operation == "create":
            for name, incoming in body.mcp_servers.items():
                if name in servers:
                    raise HTTPException(409, f"MCP server '{name}' already exists")
                mcp._ensure_no_masked_secrets(incoming)
                _validate_personal_server(incoming, admin=admin)
                definition = incoming.model_dump()
                metadata = definition.get("capability")
                definition["capability"] = {**(metadata if isinstance(metadata, dict) else {}), "id": str(uuid4())}
                definition["personal_public_network"] = not admin
                servers[name] = definition
        else:
            name = body if operation == "delete" else body.server_name
            if name not in servers:
                raise HTTPException(404, "MCP server not found")
            if operation == "delete":
                del servers[name]
            elif operation == "update":
                merged = mcp._merge_preserving_secrets(body.server, mcp._mcp_server_response_from_raw(name, servers[name]), preserve_omitted_fields=False)
                _validate_personal_server(merged, admin=admin)
                servers[name] = {**merged.model_dump(), "personal_public_network": not admin}
            else:
                if body.enabled:
                    _validate_personal_server(mcp._mcp_server_response_from_raw(name, servers[name]), admin=admin)
                    servers[name]["personal_public_network"] = not admin
                servers[name]["enabled"] = body.enabled
        candidate = {"mcpServers": servers}
        try:
            # No environment expansion: these are caller-owned literal values.
            ExtensionsConfig.model_validate(candidate)
        except ValidationError:
            raise HTTPException(400, "Invalid personal MCP configuration") from None
        if ambiguous_installation_ids(servers):
            raise HTTPException(400, "Duplicate MCP installation IDs")
        if os.fspath(path.resolve()) != os.fspath(target):
            raise HTTPException(409, "Personal MCP config moved during the update. Retry against the current file.")
        post_write_error = None
        try:
            atomic_write_extensions_config(target, candidate, follow_symlinks=False)
        except ExtensionsConfigWriteUncertainError as exc:
            post_write_error = exc
        except OSError as exc:
            if exc.errno == errno.ESTALE:
                raise HTTPException(409, "Personal MCP config moved during the update. Retry against the current file.") from exc
            raise
        try:
            signature = read_written_extensions_config_signature(target, candidate)
        except (OSError, ValueError) as exc:
            # Recheck before pruning after a failed read, as the deployment API does.
            if post_write_error is not None:
                raise post_write_error from exc
            post_write_error = exc
            signature = read_written_extensions_config_signature(target, candidate)
        if os.fspath(path.resolve()) != os.fspath(target):
            raise HTTPException(409, "Personal MCP config moved during the update. Retry against the current file.")
        if signature is None:
            if post_write_error is not None:
                raise post_write_error
            raise HTTPException(409, "Personal MCP config changed during the update. Retry against the current file.")
        try:
            target.chmod(0o600)
        finally:
            # Disabled connections keep their token rows because re-enabling them
            # can restore the earlier runtime name.
            forget_unconfigured_mcp_oauth_tokens(user_id, {runtime_name for name, definition in servers.items() for runtime_name in personal_server_name_variants(user_id, name, definition)})
        if post_write_error is not None:
            raise post_write_error
        if operation == "create":
            affected_names = [name for name in body.mcp_servers if name in servers]
        elif operation == "update":
            affected_names = [body.server_name]
        elif operation == "state" and body.enabled:
            affected_names = [body.server_name]
        else:
            affected_names = []
        affected = {name: mcp._mcp_server_response_from_raw(name, servers[name]) for name in affected_names if name in servers}

    if affected:
        from app.gateway.computer_capability import warn_raw_cua_driver_mcp

        warn_raw_cua_driver_mcp(affected, source="personal_api")
    return candidate


@router.get("", response_model=mcp.McpConfigResponse)
async def get_configuration(request: Request):
    owner = await _owner(request)
    return _response(await asyncio.to_thread(_read_personal_config, owner))


async def _write(request: Request, operation: str, body):
    owner = await _owner(request)
    admin = await is_admin_user(request)
    try:
        raw = await await_drained(asyncio.to_thread(_mutate, owner, operation, body, admin=admin))
        return _response(raw)
    except HTTPException:
        raise
    except Exception:
        detail = _MUTATION_ERROR_DETAILS[operation]
        logger.exception("%s", detail)
        raise HTTPException(status_code=500, detail=detail) from None


@router.post("/servers", response_model=mcp.McpConfigResponse)
async def create_servers(request: Request, body: mcp.McpConfigUpdateRequest):
    return await _write(request, "create", body)


@router.put("/server", response_model=mcp.McpConfigResponse)
async def update_server(request: Request, body: mcp.McpServerConfigUpdateRequest):
    return await _write(request, "update", body)


@router.patch("", response_model=mcp.McpConfigResponse)
async def update_state(request: Request, body: mcp.McpServerStateUpdateRequest):
    return await _write(request, "state", body)


@router.delete("/servers/{server_name:path}", response_model=mcp.McpConfigResponse)
async def delete_server(request: Request, server_name: str):
    return await _write(request, "delete", server_name)
