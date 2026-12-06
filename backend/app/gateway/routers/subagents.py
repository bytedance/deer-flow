"""Catalog and administrator CRUD API for subagent definitions."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from app.gateway.deps import is_admin_user, require_admin_user
from app.gateway.persistent_writes import run_drained_write
from deerflow.capabilities.runtime import installation_id, unambiguous_mcp_installation_ids
from deerflow.config.app_config import get_app_config
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.persistence.managed_subagents import (
    ManagedSubagentDefinition,
    ManagedSubagentExistsError,
    get_managed_subagent_store,
)
from deerflow.persistence.managed_subagents.base import (
    MANAGED_SUBAGENT_NAME_PATTERN,
    normalize_managed_subagent_name,
)
from deerflow.subagents.builtins import BUILTIN_SUBAGENTS

router = APIRouter(prefix="/api/subagents", tags=["subagents"])
_ADMIN_REQUIRED_DETAIL = "Admin privileges are required to manage subagents."


class SubagentResponse(BaseModel):
    name: str
    display_name: str | None = None
    description: str
    system_prompt: str | None = None
    tools: list[str] | None = None
    disallowed_tools: list[str] | None = None
    skills: list[str] | None = None
    mcp_plugins: list[str] | None = None
    model: str = "inherit"
    thinking_enabled: bool | None = None
    reasoning_effort: str | None = None
    max_turns: int = 50
    timeout_seconds: int = 900
    enabled: bool = True
    source: Literal["builtin", "config", "managed"]
    editable: bool = False
    conflict: bool = False
    config_overrides: dict[str, Any] = Field(default_factory=dict)


class SubagentsListResponse(BaseModel):
    subagents: list[SubagentResponse]


class ManagedSubagentCreateRequest(BaseModel):
    name: str = Field(pattern=MANAGED_SUBAGENT_NAME_PATTERN.pattern)
    display_name: str | None = None
    description: str = Field(min_length=1)
    system_prompt: str = Field(min_length=1)
    tools: list[str] | None = None
    disallowed_tools: list[str] | None = None
    skills: list[str] | None = None
    mcp_plugins: list[str] | None = None
    model: str = "inherit"
    thinking_enabled: bool | None = None
    reasoning_effort: str | None = None
    max_turns: int = Field(default=50, ge=1)
    timeout_seconds: int = Field(default=900, ge=1)
    enabled: bool = True


class ManagedSubagentUpdateRequest(BaseModel):
    display_name: str | None = None
    description: str | None = Field(default=None, min_length=1)
    system_prompt: str | None = Field(default=None, min_length=1)
    tools: list[str] | None = None
    disallowed_tools: list[str] | None = None
    skills: list[str] | None = None
    mcp_plugins: list[str] | None = None
    model: str | None = None
    thinking_enabled: bool | None = None
    reasoning_effort: str | None = None
    max_turns: int | None = Field(default=None, ge=1)
    timeout_seconds: int | None = Field(default=None, ge=1)
    enabled: bool | None = None


def _validate_model(model: str, app_config) -> None:
    if model == "inherit":
        return
    if app_config.get_model_config(model) is None:
        raise HTTPException(status_code=422, detail=f"Unknown model '{model}'. Use 'inherit' or a configured model name.")


async def _validate_mcp_plugins(selection: list[str] | None) -> None:
    if not selection:
        return
    # Use the deployment runtime's parsed config, including environment-backed
    # values. The admin editing projection retains the unresolved JSON.
    try:
        config = await asyncio.to_thread(ExtensionsConfig.from_file)
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid deployment MCP configuration") from None
    ids = unambiguous_mcp_installation_ids(config)
    selectable = {}
    for name, server in config.mcp_servers.items():
        identity = installation_id(name, server.model_dump())
        if identity in ids[name]:
            selectable[identity] = server
    requested = set(selection)
    unknown = sorted(requested - selectable.keys())
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown or ambiguous MCP installation IDs: {', '.join(unknown)}")
    unsupported = [f"{identity} (browser OAuth is available only to the lead agent)" for identity in sorted(requested) if selectable[identity].uses_browser_oauth]
    if unsupported:
        raise HTTPException(status_code=422, detail=f"MCP installations unavailable to subagents: {', '.join(unsupported)}")


def _validate_path_name(name: str, *, for_creation: bool = False) -> str:
    try:
        return normalize_managed_subagent_name(name, for_creation=for_creation)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _explicit_overrides(name: str, app_config) -> dict[str, Any]:
    override = app_config.subagents.agents.get(name)
    if override is None:
        return {}
    result: dict[str, Any] = {}
    for field in ("timeout_seconds", "max_turns", "model", "thinking_enabled", "reasoning_effort", "skills", "mcp_plugins"):
        if field not in override.model_fields_set:
            continue
        value = getattr(override, field)
        if value is not None or field == "mcp_plugins":
            result[field] = value
    return result


def _catalog(include_system_prompt: bool) -> SubagentsListResponse:
    app_config = get_app_config()
    config_names = set(app_config.subagents.custom_agents)
    reserved_names = set(BUILTIN_SUBAGENTS) | config_names
    items: list[SubagentResponse] = []

    for name, definition in BUILTIN_SUBAGENTS.items():
        items.append(
            SubagentResponse(
                name=name,
                description=definition.description,
                system_prompt=definition.system_prompt if include_system_prompt else None,
                tools=definition.tools,
                disallowed_tools=definition.disallowed_tools,
                skills=definition.skills,
                mcp_plugins=definition.mcp_plugins,
                model=definition.model,
                thinking_enabled=definition.thinking_enabled,
                reasoning_effort=definition.reasoning_effort,
                max_turns=definition.max_turns,
                timeout_seconds=definition.timeout_seconds,
                source="builtin",
                config_overrides=_explicit_overrides(name, app_config),
            )
        )

    for name, definition in app_config.subagents.custom_agents.items():
        items.append(
            SubagentResponse(
                name=name,
                description=definition.description,
                system_prompt=definition.system_prompt if include_system_prompt else None,
                tools=definition.tools,
                disallowed_tools=definition.disallowed_tools,
                skills=definition.skills,
                mcp_plugins=definition.mcp_plugins,
                model=definition.model,
                thinking_enabled=definition.thinking_enabled,
                reasoning_effort=definition.reasoning_effort,
                max_turns=definition.max_turns,
                timeout_seconds=definition.timeout_seconds,
                source="config",
                conflict=name in BUILTIN_SUBAGENTS,
                config_overrides=_explicit_overrides(name, app_config),
            )
        )

    store = get_managed_subagent_store(app_config)
    for definition in store.list():
        items.append(
            SubagentResponse(
                **definition.model_dump(exclude={"system_prompt"}),
                system_prompt=definition.system_prompt if include_system_prompt else None,
                source="managed",
                editable=True,
                conflict=definition.name in reserved_names,
                config_overrides=_explicit_overrides(definition.name, app_config),
            )
        )
    source_order = {"builtin": 0, "config": 1, "managed": 2}
    items.sort(key=lambda item: (item.name, source_order[item.source]))
    return SubagentsListResponse(subagents=items)


@router.get("", response_model=SubagentsListResponse, summary="List Subagents")
async def list_subagents(request: Request) -> SubagentsListResponse:
    """List the runtime catalog; prompts remain visible only to admins."""
    include_system_prompt = await is_admin_user(request)
    return await asyncio.to_thread(_catalog, include_system_prompt)


@router.post("", response_model=SubagentResponse, status_code=201, summary="Create Managed Subagent")
async def create_managed_subagent(request: Request, body: ManagedSubagentCreateRequest) -> SubagentResponse:
    await require_admin_user(request, detail=_ADMIN_REQUIRED_DETAIL, pat_scope="subagents:write")
    _validate_path_name(body.name, for_creation=True)
    try:
        definition = ManagedSubagentDefinition(**body.model_dump(exclude_none=True))
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc
    app_config = await asyncio.to_thread(get_app_config)
    _validate_model(definition.model, app_config)
    await _validate_mcp_plugins(definition.mcp_plugins)
    if definition.name in BUILTIN_SUBAGENTS or definition.name in app_config.subagents.custom_agents:
        raise HTTPException(status_code=409, detail=f"Subagent name '{definition.name}' is reserved by a built-in or config.yaml definition.")
    store = get_managed_subagent_store(app_config)
    try:
        await run_drained_write("Create managed subagent", store.create, (ManagedSubagentExistsError,), definition)
    except ManagedSubagentExistsError:
        raise HTTPException(status_code=409, detail=f"Managed subagent '{definition.name}' already exists")
    return SubagentResponse(
        **definition.model_dump(exclude={"system_prompt"}),
        system_prompt=definition.system_prompt,
        source="managed",
        editable=True,
        config_overrides=_explicit_overrides(definition.name, app_config),
    )


@router.put("/{name}", response_model=SubagentResponse, summary="Update Managed Subagent")
async def update_managed_subagent(name: str, request: Request, body: ManagedSubagentUpdateRequest) -> SubagentResponse:
    await require_admin_user(request, detail=_ADMIN_REQUIRED_DETAIL, pat_scope="subagents:write")
    name = _validate_path_name(name)
    app_config = await asyncio.to_thread(get_app_config)
    store = get_managed_subagent_store(app_config)
    changes = body.model_dump(exclude_unset=True)

    def apply_changes(existing: ManagedSubagentDefinition) -> ManagedSubagentDefinition:
        try:
            updated = ManagedSubagentDefinition.model_validate({**existing.model_dump(), **changes})
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc
        _validate_model(updated.model, app_config)
        return updated

    try:
        if changes.get("mcp_plugins"):
            # Preserve the missing-definition response before looking up installations.
            await asyncio.to_thread(store.get, name)
            await _validate_mcp_plugins(body.mcp_plugins)
        updated = await run_drained_write("Update managed subagent", store.update_with, (FileNotFoundError, HTTPException), name, apply_changes)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Managed subagent '{name}' not found")
    conflict = updated.name in BUILTIN_SUBAGENTS or updated.name in app_config.subagents.custom_agents
    return SubagentResponse(
        **updated.model_dump(exclude={"system_prompt"}),
        system_prompt=updated.system_prompt,
        source="managed",
        editable=True,
        conflict=conflict,
        config_overrides=_explicit_overrides(updated.name, app_config),
    )


@router.delete("/{name}", status_code=204, summary="Delete Managed Subagent")
async def delete_managed_subagent(name: str, request: Request) -> None:
    await require_admin_user(request, detail=_ADMIN_REQUIRED_DETAIL, pat_scope="subagents:write")
    name = _validate_path_name(name)
    app_config = await asyncio.to_thread(get_app_config)
    store = get_managed_subagent_store(app_config)
    if not await run_drained_write("Delete managed subagent", store.delete, (), name):
        raise HTTPException(status_code=404, detail=f"Managed subagent '{name}' not found")
