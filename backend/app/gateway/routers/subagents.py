"""Catalog and administrator CRUD API for subagent definitions."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, ValidationError

from app.gateway import deps
from app.gateway.deps import is_admin_user, require_admin_user
from app.gateway.persistent_writes import run_drained_write
from deerflow.capabilities.runtime import McpCatalog
from deerflow.config.app_config import get_app_config
from deerflow.config.subagents_config import INDEPENDENT_MCP_DISABLED, McpSelection, independent_mcp_enabled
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


def _validation_detail(exc: ValidationError | RequestValidationError) -> list[dict[str, Any]]:
    # The merged definition can include prompts and another user's bindings.
    return [{key: error[key] for key in ("loc", "type", "msg")} for error in exc.errors()]


class _SubagentRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await original(request)
            except RequestValidationError as exc:
                raise HTTPException(422, _validation_detail(exc)) from None

        return handler


router = APIRouter(prefix="/api/subagents", tags=["subagents"], route_class=_SubagentRoute)
_ADMIN_REQUIRED_DETAIL = "Admin privileges are required to manage subagents."


class SubagentResponse(BaseModel):
    name: str
    display_name: str | None = None
    description: str
    system_prompt: str | None = None
    tools: list[str] | None = None
    mcp_plugins: McpSelection = None
    disallowed_tools: list[str] | None = None
    skills: list[str] | None = None
    model: str = "inherit"
    thinking_enabled: bool | None = None
    reasoning_effort: str | None = None
    max_turns: int = 50
    timeout_seconds: int = 900
    enabled: bool = True
    source: Literal["builtin", "config", "managed"]
    editable: bool = False
    mcp_plugins_hidden: bool = False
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
    mcp_plugins: McpSelection = None
    disallowed_tools: list[str] | None = None
    skills: list[str] | None = None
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
    mcp_plugins: McpSelection = None
    disallowed_tools: list[str] | None = None
    skills: list[str] | None = None
    model: str | None = None
    thinking_enabled: bool | None = None
    reasoning_effort: str | None = None
    max_turns: int | None = Field(default=None, ge=1)
    timeout_seconds: int | None = Field(default=None, ge=1)
    enabled: bool | None = None


async def _request_owner(request: Request) -> str | None:
    user = getattr(request.state, "user", None)
    if user is None:
        user = await deps.get_current_user_from_request(request)
    user_id = getattr(user, "id", None)
    return str(user_id) if user_id else None


def _binding_owners(selection: list[str] | None, owner: str | None, app_config) -> dict[str, str]:
    if selection is not None and not independent_mcp_enabled(app_config):
        raise HTTPException(422, [{"loc": ["mcp_plugins"], "type": "value_error", "msg": INDEPENDENT_MCP_DISABLED}])
    if not selection:
        return {}
    try:
        catalog = McpCatalog.load(owner)
    except Exception:
        raise HTTPException(503, "MCP catalog unavailable") from None
    if any(key not in catalog.installations for key in selection):
        raise HTTPException(422, [{"loc": ["mcp_plugins"], "type": "value_error", "msg": "Select unique, enabled MCP installations available to subagents"}])
    return {key: owner for key in selection if owner and catalog.installations[key][0] == "personal"}


def _managed_fields(definition: ManagedSubagentDefinition, owner: str | None, *, admin: bool = True) -> dict[str, Any]:
    fields = definition.model_dump(exclude={"system_prompt", "mcp_personal_owners"})
    if definition.mcp_plugins is not None:
        fields["mcp_plugins"] = [key for key in definition.mcp_plugins if key not in definition.mcp_personal_owners or definition.mcp_personal_owners[key] == owner]
    fields["mcp_plugins_hidden"] = admin and any(bound != owner for bound in definition.mcp_personal_owners.values())
    return fields


def _validate_model(model: str, app_config) -> None:
    if model == "inherit":
        return
    if app_config.get_model_config(model) is None:
        raise HTTPException(422, [{"loc": ["model"], "type": "value_error", "msg": "Unknown model. Use 'inherit' or a configured model name."}])


def _validate_path_name(name: str, *, for_creation: bool = False) -> str:
    try:
        return normalize_managed_subagent_name(name, for_creation=for_creation)
    except ValueError:
        reason = "Invalid subagent name. Use letters, digits and hyphens."
        if for_creation and MANAGED_SUBAGENT_NAME_PATTERN.fullmatch(name):
            reason = "The subagent name is a reserved Windows device name."
        raise HTTPException(422, [{"loc": ["name"], "type": "value_error", "msg": reason}]) from None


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


def _catalog(include_system_prompt: bool, owner: str | None = None) -> SubagentsListResponse:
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
                mcp_plugins=definition.mcp_plugins,
                disallowed_tools=definition.disallowed_tools,
                skills=definition.skills,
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
                mcp_plugins=definition.mcp_plugins,
                disallowed_tools=definition.disallowed_tools,
                skills=definition.skills,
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
                **_managed_fields(definition, owner, admin=include_system_prompt),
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
    return await asyncio.to_thread(_catalog, include_system_prompt, await _request_owner(request))


@router.post("", response_model=SubagentResponse, status_code=201, summary="Create Managed Subagent")
async def create_managed_subagent(request: Request, body: ManagedSubagentCreateRequest) -> SubagentResponse:
    await require_admin_user(request, detail=_ADMIN_REQUIRED_DETAIL, pat_scope="subagents:write")
    _validate_path_name(body.name, for_creation=True)
    owner = await _request_owner(request)
    app_config = await asyncio.to_thread(get_app_config)
    try:
        owners = await asyncio.to_thread(_binding_owners, body.mcp_plugins, owner, app_config)
        definition = ManagedSubagentDefinition(**body.model_dump(exclude_none=True), mcp_personal_owners=owners)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=_validation_detail(exc)) from None
    _validate_model(definition.model, app_config)
    if definition.name in BUILTIN_SUBAGENTS or definition.name in app_config.subagents.custom_agents:
        raise HTTPException(status_code=409, detail=f"Subagent name '{definition.name}' is reserved by a built-in or config.yaml definition.")
    store = await asyncio.to_thread(get_managed_subagent_store, app_config)
    try:
        await run_drained_write("Create managed subagent", store.create, (ManagedSubagentExistsError,), definition)
    except ManagedSubagentExistsError:
        raise HTTPException(status_code=409, detail=f"Managed subagent '{definition.name}' already exists")
    return SubagentResponse(
        **_managed_fields(definition, owner),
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
    store = await asyncio.to_thread(get_managed_subagent_store, app_config)
    owner = await _request_owner(request)
    changes = body.model_dump(exclude_unset=True)
    # Catalog I/O must not hold SQLite's database-wide writer lock. Defer
    # validation errors until the locked row establishes existence and visibility.
    binding_error = None
    if "mcp_plugins" in changes:
        try:
            changes["mcp_personal_owners"] = await asyncio.to_thread(_binding_owners, body.mcp_plugins, owner, app_config)
        except HTTPException as exc:
            binding_error = exc

    def apply_changes(existing: ManagedSubagentDefinition) -> ManagedSubagentDefinition:
        if "mcp_plugins" in changes:
            if any(bound != owner for bound in existing.mcp_personal_owners.values()):
                raise HTTPException(409, "The MCP selection contains hidden bindings. Omit mcp_plugins to edit other fields.")
            if binding_error is not None:
                raise binding_error
        try:
            updated = ManagedSubagentDefinition.model_validate({**existing.model_dump(), **changes})
        except ValidationError as exc:
            raise HTTPException(422, _validation_detail(exc)) from None
        _validate_model(updated.model, app_config)
        return updated

    try:
        updated = await run_drained_write("Update managed subagent", store.update_with, (FileNotFoundError, HTTPException), name, apply_changes)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Managed subagent '{name}' not found") from None
    conflict = updated.name in BUILTIN_SUBAGENTS or updated.name in app_config.subagents.custom_agents
    return SubagentResponse(
        **_managed_fields(updated, owner),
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
    store = await asyncio.to_thread(get_managed_subagent_store, app_config)
    if not await run_drained_write("Delete managed subagent", store.delete, (), name):
        raise HTTPException(status_code=404, detail=f"Managed subagent '{name}' not found")
