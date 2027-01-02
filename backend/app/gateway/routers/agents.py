"""CRUD API for custom agents."""

import asyncio
import logging
import re
from pathlib import Path
from typing import Literal, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.gateway.auth.user_provisioning import is_usable_group_name
from app.gateway.authz import require_permission
from app.gateway.deps import get_config, get_run_manager, require_admin_user
from app.gateway.persistent_writes import run_drained_write
from deerflow.agents.memory.manager import get_memory_manager
from deerflow.config.agents_api_config import get_agents_api_config
from deerflow.config.agents_config import (
    AgentConfig,
    AgentDefinition,
    AgentDisplayName,
    AgentModelSettings,
    list_agent_definitions,
    load_agent_definition,
    preserve_non_managed_fields,
    shared_agent_owner,
)
from deerflow.config.app_config import AppConfig, get_app_config
from deerflow.config.paths import get_paths
from deerflow.knowledge_scope import KnowledgeScope, canonicalize_knowledge_scope
from deerflow.persistence.agents import (
    AgentDeleteOutcome,
    AgentExistsError,
    AgentShare,
    AgentShareConflictError,
    AgentSharingUnsupportedError,
    AgentStore,
    get_agent_store,
)
from deerflow.persistence.agents.file import FileAgentStore
from deerflow.persistence.agents.sql import SqlAgentStore
from deerflow.runtime import AgentActiveRunsConflictError, AgentDeletionInProgressError, ConflictError, RunManager, RunRecord
from deerflow.runtime.user_context import get_effective_user_id
from deerflow.utils.file_io import await_drained
from deerflow.utils.host_paths import windows_incompatible_segment

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["agents"])


AGENT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9-]+$")

ReasoningEffort = Literal["low", "medium", "high"]

# Fields carrying a custom agent's per-agent model behavior (issue #4336),
# shared by the create/update request bodies and the response so the three
# stay in lockstep. ``model`` picks the profile; the rest layer on top of it.
_MODEL_BEHAVIOR_FIELDS = ("model", "model_settings", "thinking_enabled", "reasoning_effort")


class AgentResponse(BaseModel):
    """Response model for a custom agent."""

    name: str = Field(..., description="Agent name (hyphen-case)")
    display_name: AgentDisplayName | None = Field(default=None, description="Optional Unicode display name; name remains the stable identifier")
    description: str = Field(default="", description="Agent description")
    model: str | None = Field(default=None, description="Optional model override")
    tool_groups: list[str] | None = Field(default=None, description="Optional tool group whitelist")
    mcp_plugins: list[str] | None = Field(default=None, description="MCP installation selection (None=all, []=none)")
    knowledge_scope: KnowledgeScope | None = Field(default=None, description="Default RAGFlow scope for new turns; null inherits operator scope")
    skills: list[str] | None = Field(default=None, description="Optional skill whitelist (None=all, []=none)")
    allowed_subagents: list[str] | None = Field(default=None, description="Subagent allowlist (None=all enabled, []=none)")
    model_settings: AgentModelSettings | None = Field(default=None, description="Per-agent sampling overrides (temperature / max_tokens)")
    thinking_enabled: bool | None = Field(default=None, description="Per-agent thinking-mode default (None = runtime default)")
    reasoning_effort: ReasoningEffort | None = Field(default=None, description="Per-agent reasoning-effort default (None = runtime default)")
    soul: str | None = Field(default=None, description="SOUL.md content")
    shared: bool = Field(default=False, description="Whether an administrator shares this agent with one of the caller's groups; the caller cannot change it")


class AgentShareEntry(BaseModel):
    """One group an agent is shared with."""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(..., min_length=1, max_length=32, description="OIDC provider ID from auth.oidc.providers")
    group: str = Field(..., min_length=1, max_length=255, description="Group exactly as the provider's groups claim lists it")

    @field_validator("group")
    @classmethod
    def _usable_group(cls, group: str) -> str:
        if not is_usable_group_name(group):
            raise ValueError("no login can belong to a group of this name")
        return group


class AgentShares(BaseModel):
    """The groups whose members may use an agent."""

    model_config = ConfigDict(extra="forbid")

    shares: list[AgentShareEntry]


class AgentsListResponse(BaseModel):
    """Response model for listing all custom agents."""

    agents: list[AgentResponse]


class ToolGroupsResponse(BaseModel):
    """Configured tool groups safe to present in Agent settings."""

    tool_groups: list[str]


class AgentCreateRequest(BaseModel):
    """Request body for creating a custom agent."""

    name: str = Field(..., description="Agent name (must match ^[A-Za-z0-9-]+$, stored as lowercase)")
    display_name: AgentDisplayName | None = None
    description: str = Field(default="", description="Agent description")
    model: str | None = Field(default=None, description="Optional model override")
    tool_groups: list[str] | None = Field(default=None, description="Optional tool group whitelist")
    mcp_plugins: list[str] | None = Field(default=None, description="MCP installation selection (None=all, []=none)")
    knowledge_scope: KnowledgeScope | None = Field(default=None, description="Default RAGFlow scope for new turns; null inherits operator scope")
    skills: list[str] | None = Field(default=None, description="Optional skill whitelist (None=all enabled, []=none)")
    allowed_subagents: list[str] | None = Field(default=None, description="Subagent allowlist (None=all enabled, []=none)")
    model_settings: AgentModelSettings | None = Field(default=None, description="Per-agent sampling overrides (temperature / max_tokens)")
    thinking_enabled: bool | None = Field(default=None, description="Per-agent thinking-mode default (None = runtime default)")
    reasoning_effort: ReasoningEffort | None = Field(default=None, description="Per-agent reasoning-effort default (None = runtime default)")
    soul: str = Field(default="", description="SOUL.md content — agent personality and behavioral guardrails")


class AgentUpdateRequest(BaseModel):
    """Request body for updating a custom agent."""

    display_name: AgentDisplayName | None = Field(default=None, description="Updated display name; null clears it")
    description: str | None = Field(default=None, description="Updated description; null resets it to empty")
    model: str | None = Field(default=None, description="Updated model override")
    tool_groups: list[str] | None = Field(default=None, description="Updated tool group whitelist")
    mcp_plugins: list[str] | None = Field(default=None, description="MCP installation selection (None=all, []=none)")
    knowledge_scope: KnowledgeScope | None = Field(default=None, description="Default RAGFlow scope for new turns; null inherits operator scope")
    skills: list[str] | None = Field(default=None, description="Updated skill whitelist (None=all, []=none)")
    allowed_subagents: list[str] | None = Field(default=None, description="Updated subagent allowlist (None=all, []=none)")
    model_settings: AgentModelSettings | None = Field(default=None, description="Updated per-agent sampling overrides")
    thinking_enabled: bool | None = Field(default=None, description="Updated per-agent thinking-mode default")
    reasoning_effort: ReasoningEffort | None = Field(default=None, description="Updated per-agent reasoning-effort default")
    soul: str | None = Field(default=None, description="Updated SOUL.md content")


class AgentPackageAgent(AgentCreateRequest):
    """Portable, user-authored portion of a custom agent definition.

    Deliberately excludes ``github`` because its installation binding belongs
    to the target deployment. Runtime memory, conversations, credentials, and
    other user state are not part of ``AgentConfig`` and are never read while
    building this document.
    """

    model_config = ConfigDict(extra="forbid")

    memory_enabled: bool = Field(default=True, description="Whether the imported agent may use memory")


class AgentPackage(BaseModel):
    """Versioned interchange document for one custom agent."""

    model_config = ConfigDict(extra="forbid")

    format: Literal["deerflow.custom-agent"]
    version: Literal[1]
    agent: AgentPackageAgent


def _validate_agent_name(name: str, *, for_creation: bool = False) -> None:
    """Validate agent name against allowed pattern.

    Args:
        name: The agent name to validate.
        for_creation: Also reject names that cannot be created as a host path
            component. Reads, updates and deletes of an existing legacy name
            leave this off so that agent stays reachable.

    Raises:
        HTTPException: 422 if the name is invalid.
    """
    if not AGENT_NAME_PATTERN.fullmatch(name):
        raise HTTPException(
            status_code=422,
            detail=f"Invalid agent name '{name}'. Must match ^[A-Za-z0-9-]+$ (letters, digits, and hyphens only).",
        )
    if for_creation:
        reason = windows_incompatible_segment(name)
        if reason is not None:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid agent name '{name}'. Contains a {reason}.",
            )


def _normalize_agent_name(name: str) -> str:
    """Normalize agent name to lowercase for filesystem storage."""
    return name.lower()


def _require_agents_api_enabled() -> None:
    """Reject access unless the custom-agent management API is explicitly enabled."""
    if not get_agents_api_config().enabled:
        raise HTTPException(
            status_code=403,
            detail=("Custom-agent management API is disabled. Set agents_api.enabled=true to expose agent and user-profile routes over HTTP."),
        )


def _validate_model_exists(model: str | None) -> None:
    """Reject an agent ``model`` that is not a configured profile.

    Mirrors the ``update_agent`` harness tool: without this, an unknown model
    silently falls back to the default at runtime and the user sees confusing
    repeated warnings on every later turn instead of an actionable error here.
    ``None``/empty means "use the global default" and is always allowed.

    Best-effort: if the app config cannot be loaded (e.g. no ``config.yaml`` on
    disk in a bare/test deployment), skip the check rather than failing the
    write — the runtime still falls back to the default for an unknown model.
    It reads the live config, so async routes call it through
    ``asyncio.to_thread``.
    """
    if not model:
        return
    try:
        app_config = get_app_config()
    except Exception:
        logger.warning("Could not load app config to validate agent model %r; skipping model existence check.", model)
        return
    if app_config.get_model_config(model) is None:
        raise HTTPException(status_code=422, detail=f"Unknown model '{model}'. Use a model name defined under `models:` in config.yaml.")


def _merge_model_settings_update(value: AgentModelSettings, existing: AgentModelSettings | None) -> dict:
    """Merge an explicit ``model_settings`` update with existing sub-fields.

    The top-level ``model_settings`` key is optional in update requests:
    omitted means "preserve the current block", while explicit ``null`` means
    "clear the block". Inside the block, omitted sub-fields should behave the
    same way. This lets API callers update only ``temperature`` without
    accidentally clearing an existing ``max_tokens``.
    """
    merged = existing.model_dump(exclude_none=True) if existing is not None else {}
    for field in value.model_fields_set:
        field_value = getattr(value, field)
        if field_value is None:
            merged.pop(field, None)
        else:
            merged[field] = field_value
    return merged


def _apply_model_behavior(config_data: dict, source: BaseModel, existing: AgentConfig | None = None) -> None:
    """Write the model-behavior fields (issue #4336) onto ``config_data``.

    Only fields explicitly set on ``source`` (``model_fields_set``) are taken
    from it; the rest fall back to ``existing`` (on update) so an omitted field
    is preserved rather than cleared. A resulting ``None`` is dropped so the
    persisted YAML stays minimal and "unset" round-trips cleanly.
    """
    for field in _MODEL_BEHAVIOR_FIELDS:
        if field in source.model_fields_set:
            value = getattr(source, field)
        else:
            value = getattr(existing, field, None) if existing is not None else None
        if value is None:
            continue
        if field == "model_settings" and isinstance(value, AgentModelSettings):
            dumped_settings = _merge_model_settings_update(value, existing.model_settings if existing is not None else None)
            if dumped_settings:
                config_data[field] = dumped_settings
            continue
        config_data[field] = value.model_dump(exclude_none=True) if isinstance(value, BaseModel) else value


def _agent_to_response(agent: AgentDefinition) -> AgentResponse:
    """Convert a resolved agent to AgentResponse."""
    agent_cfg = agent.config
    return AgentResponse(
        name=agent_cfg.name,
        display_name=agent_cfg.display_name,
        description=agent_cfg.description,
        model=agent_cfg.model,
        tool_groups=agent_cfg.tool_groups,
        skills=agent_cfg.skills,
        mcp_plugins=agent_cfg.mcp_plugins,
        knowledge_scope=agent_cfg.knowledge_scope,
        allowed_subagents=agent_cfg.allowed_subagents,
        model_settings=agent_cfg.model_settings,
        thinking_enabled=agent_cfg.thinking_enabled,
        reasoning_effort=agent_cfg.reasoning_effort,
        soul=agent.soul or "",
        shared=agent.shared,
    )


def _build_agent_config(body: AgentCreateRequest, normalized_name: str, *, memory_enabled: bool = True) -> dict:
    """Build the persisted config shared by ordinary creation and import."""
    config_data: dict = {"name": normalized_name}
    if body.display_name:
        config_data["display_name"] = body.display_name
    if body.description:
        config_data["description"] = body.description
    if body.tool_groups is not None:
        config_data["tool_groups"] = body.tool_groups
    if body.knowledge_scope is not None:
        config_data["knowledge_scope"] = canonicalize_knowledge_scope(body.knowledge_scope)
    if body.mcp_plugins is not None:
        config_data["mcp_plugins"] = body.mcp_plugins
    if body.skills is not None:
        config_data["skills"] = body.skills
    if body.allowed_subagents is not None:
        config_data["allowed_subagents"] = body.allowed_subagents
    if not memory_enabled:
        config_data["memory_enabled"] = False
    _apply_model_behavior(config_data, body)
    return config_data


def _configured_tool_group_names(config: AppConfig) -> list[str]:
    """Project configured group names without exposing tool definitions."""
    return list(dict.fromkeys(group.name for group in config.tool_groups))


async def _reject_shared_agent(name: str, user_id: str) -> None:
    """Refuse a change to an agent the caller only has through a group."""
    if await asyncio.to_thread(shared_agent_owner, name, user_id=user_id) is not None:
        raise HTTPException(status_code=403, detail=f"Agent '{name}' is shared with you by an administrator and can only be changed by its owner")


async def _raise_not_owned(name: str, user_id: str) -> NoReturn:
    """Say why an edit found no agent of the caller: it is shared with them, or there is none."""
    await _reject_shared_agent(name, user_id)
    raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")


async def _persist_new_agent(body: AgentCreateRequest, normalized_name: str, user_id: str, *, memory_enabled: bool = True) -> AgentResponse:
    """Atomically create and reload one user-scoped agent."""
    config_data = _build_agent_config(body, normalized_name, memory_enabled=memory_enabled)

    def _create_agent() -> AgentResponse:
        store = get_agent_store()
        store.create(normalized_name, config_data, body.soul, user_id=user_id)
        logger.info("Created agent '%s'", normalized_name)
        return _agent_to_response(store.get_definition(normalized_name, user_id=user_id))

    return await run_drained_write("Create agent", _create_agent, (AgentExistsError,))


@router.get(
    "/agents",
    response_model=AgentsListResponse,
    summary="List Custom Agents",
    description="List all custom agents available in the agents directory, including their soul content.",
)
@require_permission("agents", "read")
async def list_agents(request: Request) -> AgentsListResponse:
    """List all custom agents.

    Returns:
        List of all custom agents with their metadata and soul content.
    """
    _require_agents_api_enabled()

    user_id = get_effective_user_id()

    def _list() -> AgentsListResponse:
        # Worker thread: the store reads are filesystem IO (file backend) or DB
        # round trips (db backend) and must stay off the event loop.
        return AgentsListResponse(agents=[_agent_to_response(agent) for agent in list_agent_definitions(user_id=user_id)])

    try:
        return await asyncio.to_thread(_list)
    except Exception as e:
        logger.error(f"Failed to list agents: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list agents")


@router.get(
    "/agent-tool-groups",
    response_model=ToolGroupsResponse,
    summary="List Agent Tool Groups",
    description="List configured tool-group names available for custom-agent allowlists.",
)
@require_permission("agents", "read")
async def list_agent_tool_groups(
    request: Request,
    config: AppConfig = Depends(get_config),
) -> ToolGroupsResponse:
    """Return names only; tool implementations and configuration stay private."""
    _require_agents_api_enabled()
    return ToolGroupsResponse(tool_groups=_configured_tool_group_names(config))


@router.get(
    "/agents/check",
    summary="Check Agent Name",
    description="Validate an agent name and check if it is available (case-insensitive).",
)
@require_permission("agents", "read")
async def check_agent_name(name: str, request: Request) -> dict:
    """Check whether an agent name is valid and not yet taken.

    Args:
        name: The agent name to check.

    Returns:
        ``{"available": true/false, "name": "<normalized>"}``

    Raises:
        HTTPException: 422 if the name is invalid.
    """
    _require_agents_api_enabled()
    _validate_agent_name(name, for_creation=True)
    normalized = _normalize_agent_name(name)
    user_id = get_effective_user_id()

    # Availability is defined by the active backend and stays consistent with
    # create()'s conflict rule (file: per-user or legacy dir; db: a row). The
    # exists() probe is filesystem IO / a DB round trip, so keep it off the loop.
    def _exists() -> bool:
        return get_agent_store().exists(normalized, user_id=user_id)

    exists = await asyncio.to_thread(_exists)
    return {"available": not exists, "name": normalized}


@router.post(
    "/agents/import",
    response_model=AgentResponse,
    status_code=201,
    summary="Import Custom Agent",
    description="Create a user-scoped custom agent from a versioned DeerFlow agent package without importing runtime state.",
)
@require_permission("agents", "write")
async def import_agent_package(body: AgentPackage, request: Request, name: str | None = None) -> AgentResponse:
    """Import a portable definition, optionally under a different name."""
    _require_agents_api_enabled()
    target_name = name or body.agent.name
    _validate_agent_name(target_name, for_creation=True)
    await asyncio.to_thread(_validate_model_exists, body.agent.model)
    normalized_name = _normalize_agent_name(target_name)
    user_id = get_effective_user_id()

    try:
        return await _persist_new_agent(
            body.agent,
            normalized_name,
            user_id,
            memory_enabled=body.agent.memory_enabled,
        )
    except AgentExistsError:
        raise HTTPException(status_code=409, detail=f"Agent '{normalized_name}' already exists")
    except Exception as e:
        logger.error("Failed to import agent '%s' (%s)", normalized_name, type(e).__name__, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to import agent")


@router.get(
    "/agents/{name}/export",
    response_model=AgentPackage,
    response_model_exclude_none=True,
    summary="Export Custom Agent",
    description="Export a versioned custom-agent definition and SOUL without memory, conversations, credentials, or deployment bindings.",
)
@require_permission("agents", "read")
async def export_agent_package(name: str, request: Request, response: Response) -> AgentPackage:
    """Export the portable portion of a caller-owned custom agent."""
    _require_agents_api_enabled()
    _validate_agent_name(name)
    normalized_name = _normalize_agent_name(name)
    user_id = get_effective_user_id()

    def _export() -> AgentPackage:
        agent = load_agent_definition(normalized_name, user_id=user_id)
        agent_cfg = agent.config
        return AgentPackage(
            format="deerflow.custom-agent",
            version=1,
            agent=AgentPackageAgent(
                name=agent_cfg.name,
                display_name=agent_cfg.display_name,
                description=agent_cfg.description,
                model=agent_cfg.model,
                tool_groups=agent_cfg.tool_groups,
                mcp_plugins=agent_cfg.mcp_plugins,
                knowledge_scope=agent_cfg.knowledge_scope,
                skills=agent_cfg.skills,
                allowed_subagents=agent_cfg.allowed_subagents,
                model_settings=agent_cfg.model_settings,
                thinking_enabled=agent_cfg.thinking_enabled,
                reasoning_effort=agent_cfg.reasoning_effort,
                memory_enabled=agent_cfg.memory_enabled,
                soul=agent.soul or "",
            ),
        )

    try:
        package = await asyncio.to_thread(_export)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Agent '{normalized_name}' not found")
    except Exception as e:
        logger.error("Failed to export agent '%s' (%s)", normalized_name, type(e).__name__, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to export agent")

    response.headers["Content-Disposition"] = f'attachment; filename="{normalized_name}.deerflow-agent.json"'
    return package


@router.get(
    "/agents/{name}",
    response_model=AgentResponse,
    summary="Get Custom Agent",
    description="Retrieve details and SOUL.md content for a specific custom agent.",
)
@require_permission("agents", "read")
async def get_agent(name: str, request: Request) -> AgentResponse:
    """Get a specific custom agent by name.

    Args:
        name: The agent name.

    Returns:
        Agent details including SOUL.md content.

    Raises:
        HTTPException: 404 if agent not found.
    """
    _require_agents_api_enabled()
    _validate_agent_name(name)
    name = _normalize_agent_name(name)
    user_id = get_effective_user_id()

    def _get() -> AgentResponse:
        # Worker thread: config read + SOUL read must stay off the event loop.
        return _agent_to_response(load_agent_definition(name, user_id=user_id))

    try:
        return await asyncio.to_thread(_get)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    except Exception as e:
        logger.error(f"Failed to get agent '{name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get agent")


@router.post(
    "/agents",
    response_model=AgentResponse,
    status_code=201,
    summary="Create Custom Agent",
    description="Create a new custom agent with its config and SOUL.md.",
)
@require_permission("agents", "write")
async def create_agent_endpoint(body: AgentCreateRequest, request: Request) -> AgentResponse:
    """Create a new custom agent.

    Args:
        body: The agent creation request.
        request: The FastAPI request (used by the permission decorator).

    Returns:
        The created agent details.

    Raises:
        HTTPException: 409 if agent already exists, 422 if name is invalid.
    """
    _require_agents_api_enabled()
    _validate_agent_name(body.name, for_creation=True)
    await asyncio.to_thread(_validate_model_exists, body.model)
    normalized_name = _normalize_agent_name(body.name)
    user_id = get_effective_user_id()

    try:
        return await _persist_new_agent(body, normalized_name, user_id)
    except AgentExistsError:
        raise HTTPException(status_code=409, detail=f"Agent '{normalized_name}' already exists")
    except Exception as e:
        logger.error(f"Failed to create agent '{body.name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create agent")


@router.put(
    "/agents/{name}",
    response_model=AgentResponse,
    summary="Update Custom Agent",
    description="Update an existing custom agent's config and/or SOUL.md.",
)
@require_permission("agents", "write")
async def update_agent(name: str, body: AgentUpdateRequest, request: Request) -> AgentResponse:
    """Update an existing custom agent.

    Args:
        name: The agent name.
        body: The update request (all fields optional).
        request: The FastAPI request (used by the permission decorator).

    Returns:
        The updated agent details.

    Raises:
        HTTPException: 404 if agent not found.
    """
    _require_agents_api_enabled()
    _validate_agent_name(name)
    name = _normalize_agent_name(name)
    user_id = get_effective_user_id()

    try:
        # Only the caller's own agent: the loaders would also return a shared one.
        agent_cfg = await asyncio.to_thread(lambda: get_agent_store().get(name, user_id=user_id))
    except FileNotFoundError:
        await _raise_not_owned(name, user_id)
    except Exception as e:
        logger.error(f"Failed to update agent '{name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update agent")

    def _is_legacy_only_layout() -> bool:
        # The DB importer retains legacy source files for rollback. They say
        # nothing about the ownership of the active SQL definition.
        if not isinstance(get_agent_store(), FileAgentStore):
            return False
        # Require config.yaml, not bare directory existence — a per-user agent
        # directory can exist containing only memory.json (written the first
        # time this user chats with a legacy shared agent, before this route
        # is ever called). Bare .exists() would miss that case and let this
        # fall through to a silent fork of a brand-new config.yaml/SOUL.md
        # into the memory-only directory instead of blocking (mirrors
        # resolve_agent_dir's guard, see #3390). Store resolution and the
        # filesystem probes both run off the event loop.
        paths = get_paths()
        agent_dir = paths.user_agent_dir(user_id, name)
        legacy_dir = paths.agent_dir(name)
        return not (agent_dir / "config.yaml").exists() and (legacy_dir / "config.yaml").exists()

    if await asyncio.to_thread(_is_legacy_only_layout):
        raise HTTPException(
            status_code=409,
            detail=(f"Agent '{name}' only exists in the legacy shared layout and is not scoped to a user. Run scripts/migrate_user_isolation.py to move legacy agents into the per-user layout before updating."),
        )

    if "model" in body.model_fields_set:
        await asyncio.to_thread(_validate_model_exists, body.model)

    try:
        # Update config if any config fields changed
        # Use model_fields_set to distinguish "field omitted" from "explicitly set to null".
        # This is critical for skills where None means "inherit all" (not "don't change").
        fields_set = body.model_fields_set
        config_changed = bool(fields_set & ({"display_name", "description", "tool_groups", "skills", "mcp_plugins", "knowledge_scope", "allowed_subagents"} | set(_MODEL_BEHAVIOR_FIELDS)))

        updated: dict | None = None
        if config_changed:
            updated = {
                "name": agent_cfg.name,
                # Explicit null resets to the AgentConfig default; storing None
                # would make every later load of this agent fail validation.
                "description": (body.description or "") if "description" in fields_set else agent_cfg.description,
            }
            if "display_name" in fields_set:
                updated["display_name"] = body.display_name or None

            new_tool_groups = body.tool_groups if "tool_groups" in fields_set else agent_cfg.tool_groups
            if new_tool_groups is not None:
                updated["tool_groups"] = new_tool_groups

            if "knowledge_scope" in fields_set:
                updated["knowledge_scope"] = canonicalize_knowledge_scope(body.knowledge_scope) if body.knowledge_scope is not None else None

            if "mcp_plugins" in fields_set:
                updated["mcp_plugins"] = body.mcp_plugins

            # skills: None = inherit all, [] = no skills, ["a","b"] = whitelist
            if "skills" in fields_set:
                new_skills = body.skills
            else:
                new_skills = agent_cfg.skills
            if new_skills is not None:
                updated["skills"] = new_skills

            # allowed_subagents: None = all, [] = hard deny, list = whitelist.
            new_allowed_subagents = body.allowed_subagents if "allowed_subagents" in fields_set else agent_cfg.allowed_subagents
            if new_allowed_subagents is not None:
                updated["allowed_subagents"] = new_allowed_subagents

            # model / model_settings / thinking_enabled / reasoning_effort:
            # take explicitly-set request fields, else preserve the existing
            # value (issue #4336).
            _apply_model_behavior(updated, body, existing=agent_cfg)

            # Carry forward every top-level AgentConfig field this route does
            # not manage (currently ``github:``, plus any future field added
            # to :class:`AgentConfig`). The harness ``update_agent`` tool uses
            # the same helper, so an operator editing the agent description
            # from the Web UI does not silently strip a hand-authored
            # ``github:`` binding — which would otherwise leave the next
            # webhook delivery unable to find the agent in the registry and
            # silently no-op.
            for key, value in preserve_non_managed_fields(agent_cfg, new_tool_groups=new_tool_groups).items():
                updated.setdefault(key, value)

        # Persist config (when changed) and/or soul (when provided) off the
        # event loop. A no-change PATCH commits nothing and re-reads current state.
        if updated is not None or body.soul is not None:

            def _update_agent() -> None:
                get_agent_store().update(name, updated, body.soul, user_id=user_id, must_exist=True)

            await run_drained_write("Update agent", _update_agent, (FileNotFoundError,))

        logger.info(f"Updated agent '{name}'")

        def _refresh() -> AgentResponse:
            # Worker thread: re-read config + SOUL off the event loop.
            return _agent_to_response(get_agent_store().get_definition(name, user_id=user_id))

        return await asyncio.to_thread(_refresh)

    except HTTPException:
        raise
    except FileNotFoundError:
        # Deleted since the read above.
        await _raise_not_owned(name, user_id)
    except Exception as e:
        logger.error(f"Failed to update agent '{name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update agent")


_SHARES_ADMIN_REQUIRED = "Admin privileges are required to share agents."
_SHARES_NEED_DB = "Sharing agents requires agent_storage.backend: db"


@router.get(
    "/agents/{name}/shares",
    response_model=AgentShares,
    summary="List Agent Shares",
    description="List the groups whose members may use one of the caller's own agents. Administrators only.",
)
@require_permission("agents", "read")
async def get_agent_shares(name: str, request: Request) -> AgentShares:
    """Return the groups the caller's agent is shared with."""
    await require_admin_user(request, detail=_SHARES_ADMIN_REQUIRED)
    _require_agents_api_enabled()
    _validate_agent_name(name)
    name = _normalize_agent_name(name)
    user_id = get_effective_user_id()

    try:
        shares = await asyncio.to_thread(lambda: get_agent_store().get_shares(name, user_id=user_id))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    except AgentSharingUnsupportedError:
        raise HTTPException(status_code=409, detail=_SHARES_NEED_DB)
    return AgentShares(shares=[AgentShareEntry(provider=share.provider, group=share.group) for share in shares])


@router.put(
    "/agents/{name}/shares",
    response_model=AgentShares,
    summary="Share Agent With Groups",
    description="Replace the groups whose members may use, but not change, one of the caller's own agents. Administrators only.",
)
@require_permission("agents", "write")
async def set_agent_shares(name: str, body: AgentShares, request: Request, config: AppConfig = Depends(get_config)) -> AgentShares:
    """Share the caller's agent with exactly the given groups; an empty list stops sharing."""
    await require_admin_user(request, detail=_SHARES_ADMIN_REQUIRED)
    _require_agents_api_enabled()
    _validate_agent_name(name)
    name = _normalize_agent_name(name)
    user_id = get_effective_user_id()

    for share in body.shares:
        provider = config.auth.oidc.providers.get(share.provider)
        if provider is None or provider.groups_claim is None:
            raise HTTPException(status_code=422, detail=f"OIDC provider '{share.provider}' is not configured with a groups_claim")

    wanted = sorted({AgentShare(share.provider, share.group) for share in body.shares})
    try:
        await run_drained_write(
            "Share agent",
            lambda: get_agent_store().set_shares(name, wanted, user_id=user_id),
            (FileNotFoundError, AgentShareConflictError, AgentSharingUnsupportedError),
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    except AgentShareConflictError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except AgentSharingUnsupportedError:
        raise HTTPException(status_code=409, detail=_SHARES_NEED_DB)
    logger.info("Admin %s shares agent '%s' with %d group(s)", user_id, name, len(wanted))
    return AgentShares(shares=[AgentShareEntry(provider=share.provider, group=share.group) for share in wanted])


class UserProfileResponse(BaseModel):
    """Response model for the user-scoped profile (USER.md)."""

    content: str | None = Field(default=None, description="USER.md content, or null if not yet created")


class UserProfileUpdateRequest(BaseModel):
    """Request body for setting the user-scoped profile."""

    content: str = Field(default="", description="USER.md content — describes the user's background and preferences")


@router.get(
    "/user-profile",
    response_model=UserProfileResponse,
    summary="Get User Profile",
    description="Read the caller's per-user USER.md file.",
)
@require_permission("agents", "read")
async def get_user_profile(request: Request) -> UserProfileResponse:
    """Return the current user's USER.md content.

    The file is scoped to the caller's user bucket
    (``{base_dir}/users/{user_id}/USER.md``), so one user can never read or
    write the prompt context of another.

    Returns:
        UserProfileResponse with content=None if USER.md does not exist yet.
    """
    _require_agents_api_enabled()
    user_id = get_effective_user_id()

    # Path resolution (``get_paths()`` lazily builds absolute paths) and the
    # stat/read are filesystem work; keep them off the event loop like every
    # other handler in this router.
    def _read_profile() -> str | None:
        user_md_path = get_paths().user_md_file(user_id)
        if not user_md_path.exists():
            return None
        return user_md_path.read_text(encoding="utf-8").strip()

    try:
        raw = await asyncio.to_thread(_read_profile)
        return UserProfileResponse(content=raw or None)
    except Exception as e:
        logger.error(f"Failed to read user profile: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to read user profile")


@router.put(
    "/user-profile",
    response_model=UserProfileResponse,
    summary="Update User Profile",
    description="Write the caller's per-user USER.md file.",
)
@require_permission("agents", "write")
async def update_user_profile(body: UserProfileUpdateRequest, request: Request) -> UserProfileResponse:
    """Create or overwrite the current user's USER.md.

    The write targets the caller's own user bucket, so one user can never
    write the profile of another. (Storage and retrieval only — nothing at
    this head consumes USER.md for prompt injection; this route and the GET
    above are its only readers/writers.)

    Args:
        body: The update request with the new USER.md content.
        request: The FastAPI request (used by the permission decorator).

    Returns:
        UserProfileResponse with the saved content.
    """
    _require_agents_api_enabled()
    user_id = get_effective_user_id()

    def _write_profile() -> Path:
        user_md_path = get_paths().user_md_file(user_id)
        user_md_path.parent.mkdir(parents=True, exist_ok=True)
        # newline="" stores the submitted text verbatim; a default text write
        # would turn its LF into CRLF on Windows, so the bytes on disk no longer
        # matched the content this endpoint accepts and returns.
        user_md_path.write_text(body.content, encoding="utf-8", newline="")
        return user_md_path

    try:
        user_md_path = await run_drained_write("Update user profile", _write_profile)
        logger.info(f"Updated USER.md at {user_md_path}")
        return UserProfileResponse(content=body.content or None)
    except Exception as e:
        logger.error(f"Failed to update user profile: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update user profile")


@router.delete(
    "/agents/{name}",
    status_code=204,
    summary="Delete Custom Agent",
    description="Delete a custom agent and all its files (config, SOUL.md, memory).",
)
@require_permission("agents", "write")
async def delete_agent(name: str, request: Request) -> None:
    """Delete a custom agent.

    Args:
        name: The agent name.

    Raises:
        HTTPException: 404 if no per-user copy exists; 409 if the agent has
            active runs, is already being deleted, or only exists as a legacy
            shared copy.
    """
    _require_agents_api_enabled()
    _validate_agent_name(name)
    name = _normalize_agent_name(name)
    user_id = get_effective_user_id()

    await _reject_shared_agent(name, user_id)

    run_manager = get_run_manager(request)
    outcome: AgentDeleteOutcome | None = None
    completed_outcome: list[AgentDeleteOutcome] = []
    try:
        async with run_manager.reserve_agent_deletion(name, owner_user_id=user_id) as reservation:
            if not await run_manager.owns_active_admission(reservation):
                raise ConflictError(f"Agent '{name}' deletion reservation lease was lost")
            # Drained: a client disconnect or a lost lease cancels this task, and
            # ``completed_outcome`` then still reports a delete that committed.
            outcome = await await_drained(_delete_reserved_agent(run_manager, reservation, name, user_id, completed_outcome))
    except AgentActiveRunsConflictError:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "agent_has_active_runs",
                "message": f"Agent '{name}' is currently running. Stop the active run or wait for it to finish before deleting.",
            },
        ) from None
    except AgentDeletionInProgressError:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "agent_deletion_in_progress",
                "message": f"Agent '{name}' is already being deleted.",
            },
        ) from None
    except ConflictError:
        # Lease loss cancels the request task; ``await_drained`` runs the
        # in-flight delete to completion before re-raising CancelledError, so
        # ``outcome`` is never assigned directly. Check ``completed_outcome`` so
        # an already-completed delete reports its real outcome rather than 409.
        if completed_outcome:
            outcome = completed_outcome[-1]
        if outcome is None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "agent_delete_conflict",
                    "message": f"Agent '{name}' could not be deleted because a conflicting operation is in progress.",
                },
            ) from None
    except Exception as e:
        logger.error(f"Failed to delete agent '{name}': {e}", exc_info=True)
        if not completed_outcome:
            raise HTTPException(status_code=500, detail="Failed to delete agent")
        outcome = completed_outcome[-1]

    if outcome == "legacy":
        raise HTTPException(
            status_code=409,
            detail=(f"Agent '{name}' only exists in the legacy shared layout and is not scoped to a user. Run scripts/migrate_user_isolation.py to move legacy agents into the per-user layout before deleting."),
        )
    if outcome == "missing":
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    if outcome == "not-custom-agent":
        raise HTTPException(
            status_code=409,
            detail=(f"Directory for '{name}' contains memory data but is not a custom agent because config.yaml is missing; it was preserved."),
        )

    logger.info(f"Deleted agent '{name}'")


async def _delete_reserved_agent(
    run_manager: RunManager,
    reservation: RunRecord,
    name: str,
    user_id: str,
    completed_outcome: list[AgentDeleteOutcome],
) -> AgentDeleteOutcome:
    """Delete the agent while ``reservation`` is fenced against a peer's reclaim.

    Memory cancellation can be slow, so it runs before the fence, which then
    rejects the delete if the reservation lease expired meanwhile. Pre-delete
    cancel closes the debounce-timer race during rmtree; post-success cancel
    covers work enqueued mid-delete.
    """
    store, outcome = await asyncio.to_thread(_prepare_agent_delete, name, user_id)
    if outcome is None:
        async with run_manager.fence_agent_deletion(reservation) as session:
            if session is not None and isinstance(store, SqlAgentStore):
                # The store's own connection would wait for the fence on SQLite.
                row_deleted = await session.run_sync(store.delete_row, name, user_id=user_id)
                outcome = await run_drained_write("Delete agent", store.delete_files, (), name, user_id=user_id, row_deleted=row_deleted)
            else:
                outcome = await run_drained_write("Delete agent", store.delete, (), name, user_id=user_id)
                # Final already: a failing fence commit cannot bring the files back.
                completed_outcome.append(outcome)
    if not completed_outcome:
        completed_outcome.append(outcome)
    if outcome == "deleted":
        await asyncio.to_thread(_cancel_pending_memory_for_agent, name, user_id)
    return outcome


def _prepare_agent_delete(name: str, user_id: str) -> tuple[AgentStore, AgentDeleteOutcome | None]:
    """Resolve the store and cancel buffered memory, or return why nothing is deletable.

    Non-deletable layouts (legacy shared-layout file agents and memory-only
    directories without a backing custom-agent definition) return before
    touching buffered memory so an active legacy run or preserved memory
    directory never loses queued extraction updates.
    """
    store = get_agent_store()
    if isinstance(store, FileAgentStore):
        paths = get_paths()
        agent_dir = paths.user_agent_dir(user_id, name)
        if not agent_dir.exists():
            if paths.agent_dir(name).exists():
                return store, "legacy"
        elif not (agent_dir / "config.yaml").is_file():
            return store, "not-custom-agent"
    elif isinstance(store, SqlAgentStore):
        if not store.exists(name, user_id=user_id) and get_paths().user_agent_dir(user_id, name).exists():
            return store, "not-custom-agent"
    _cancel_pending_memory_for_agent(name, user_id)
    return store, None


def _cancel_pending_memory_for_agent(name: str, user_id: str | None) -> None:
    """Best-effort cancel of buffered memory extraction for one agent scope.

    Always attempts cancellation even if memory is currently disabled: settings
    are hot-reloadable and disabling does not destroy an already-live queue.
    Failure must never fail agent deletion: a dropped update is re-fed on the
    next conversation turn per the queue contract.

    Callers must run this off the event loop (blocking config/manager I/O).
    """
    try:
        cancelled = get_memory_manager().cancel_by_agent(name, user_id=user_id)
        if cancelled:
            logger.info(
                "Cancelled %d pending memory update(s) for agent '%s'",
                cancelled,
                name,
            )
    except Exception:
        logger.warning(
            "Failed to cancel pending memory updates for agent '%s' (non-fatal)",
            name,
            exc_info=True,
        )
