"""CRUD API for projects (Phase 1: organization only — no documents/trash)."""

import asyncio
import logging
from datetime import date
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.gateway.authz import require_permission
from app.gateway.deps import get_config, get_project_repo, get_thread_store
from app.gateway.persistent_writes import run_drained_write
from app.gateway.project_rules import ProjectRuleSources, can_read_rule_sources, visible_rule_quotes
from deerflow.config.app_config import AppConfig, get_app_config
from deerflow.config.projects_config import ProjectsConfig
from deerflow.constants import MAX_EVENT_SEQ
from deerflow.persistence.projects import ProjectInstructionsConflictError
from deerflow.projects.memory import MAX_FACT_LENGTH, MAX_FACTS, get_project_memory_repository
from deerflow.projects.rules import RULE_PROPOSALS, RULE_VERSIONS, ordinary_project_facts
from deerflow.runtime.secret_context import redact_metadata_secrets
from deerflow.runtime.user_context import get_effective_user_id
from deerflow.utils.thread_id import ThreadId
from deerflow.utils.time import coerce_iso

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/projects", tags=["projects"])

ProjectStatus = Literal["active", "archived"]


class ProjectResponse(BaseModel):
    id: str
    name: str
    instructions: str
    presentation: dict
    status: str
    created_at: str
    updated_at: str


class ProjectCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    instructions: str = ""
    presentation: dict = Field(default_factory=dict)


class ProjectPatchRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    instructions: str | None = None
    expected_instructions: str | None = None
    presentation: dict | None = None


class ProjectListResponse(BaseModel):
    projects: list[ProjectResponse]


class ProjectMemoryFactResponse(BaseModel):
    id: str
    content: str
    source_thread_id: str
    created_at: str


class ProjectMemoryResponse(BaseModel):
    enabled: bool
    facts: list[ProjectMemoryFactResponse]
    max_facts: int = MAX_FACTS

    @classmethod
    def from_state(cls, state: dict, **fields: Any) -> Self:
        return cls(enabled=state["enabled"], facts=ordinary_project_facts(state["facts"], state.get(RULE_VERSIONS, {})), **fields)


class RetainedProjectRule(BaseModel):
    id: str
    state: Literal["active", "withdrawn", "superseded"]
    content: str | None
    effective_on: date | None
    retired_on: date | None
    successor_fact_id: str | None


class PendingProjectRuleChange(BaseModel):
    id: str
    fact_id: str
    old_content: str
    source_thread_id: str
    source_message_seq: int
    source_quote: str
    suggested_text: str | None
    effective_on: date | None


class ProjectMemoryReadResponse(ProjectMemoryResponse):
    retained_rules: list[RetainedProjectRule] = Field(default_factory=list)
    next_rules_offset: int | None = None
    pending_rule_changes: list[PendingProjectRuleChange] = Field(default_factory=list)
    next_proposals_offset: int | None = None
    can_manage_rules: bool = False


class ProjectMemoryPatch(BaseModel):
    enabled: bool


class ProjectMemoryPromotion(BaseModel):
    expected_instructions: str


class ProjectMemoryPromotionResponse(BaseModel):
    instructions: str
    memory: ProjectMemoryResponse


async def _memory_call(method: str, project_id: str, *args, **kwargs):
    user_id = get_effective_user_id()

    def call():
        return getattr(get_project_memory_repository(), method)(project_id, user_id, *args, **kwargs)

    result = await asyncio.to_thread(call) if method == "get" else await run_drained_write("Project memory update", call, (ValueError,))
    if result is None:
        raise _not_found()
    return result


async def _visible_active_rule(sources: ProjectRuleSources, version: dict | None) -> bool:
    if not version or version.get("retirement"):
        return False
    introduction = version.get("introduction")
    return await visible_rule_quotes(sources, [version], [introduction] if introduction else []) is not None


@router.get("/{project_id}/memory", response_model=ProjectMemoryReadResponse)
@require_permission("projects", "read")
async def get_project_memory(
    project_id: str,
    request: Request,
    rules_limit: Annotated[int, Query(ge=1, le=100)] = 30,
    rules_offset: Annotated[int, Query(ge=0)] = 0,
) -> ProjectMemoryReadResponse:
    memory = await _memory_call("get", project_id)
    result = ProjectMemoryReadResponse.from_state(memory)
    versions = memory.get(RULE_VERSIONS, {})
    user_id = get_effective_user_id()
    if not can_read_rule_sources(request, user_id):
        return result
    result.can_manage_rules = request.state.auth.has_permission("projects", "write")
    if not versions:
        return result

    ordered = sorted(versions, key=lambda key: (bool(versions[key].get("retirement")), key))
    end = rules_offset + rules_limit
    if end < len(ordered):
        result.next_rules_offset = end
    sources = ProjectRuleSources(request, project_id, user_id)
    proposals = memory.get(RULE_PROPOSALS, {})
    if end < len(proposals):
        result.next_proposals_offset = end
    if rules_offset < len(proposals):
        page = {key: proposals[key] for key in sorted(proposals)[rules_offset:end]}
        for key, seq in (await sources.proposal_sequences(page)).items():
            proposal = proposals[key]
            old = versions.get(proposal["fact_id"])
            try:
                if not await _visible_active_rule(sources, old) or not await sources.bind_proposal(proposal, seq):
                    continue
                result.pending_rule_changes.append(
                    PendingProjectRuleChange(
                        id=key,
                        fact_id=proposal["fact_id"],
                        old_content=old["content"],
                        source_thread_id=proposal["source_thread_id"],
                        source_message_seq=seq,
                        source_quote=proposal["source_quote"],
                        suggested_text=proposal["successor_text"],
                        effective_on=proposal["effective_on"],
                    )
                )
            except Exception as exc:
                logger.warning("Could not read project rule proposal sources (%s)", type(exc).__name__)
    for key in ordered[rules_offset:end]:
        version = versions[key]
        retirement = version.get("retirement") or {}
        successor = retirement.get("successor_id")
        state = "active"
        if retirement:
            state = "superseded" if successor is not None else "withdrawn"
        references = [ref for ref in (version.get("introduction"), retirement.get("evidence")) if ref is not None]
        content = None
        try:
            if await visible_rule_quotes(sources, [version], references) is not None:
                content = version["content"]
        except Exception as exc:
            logger.warning("Could not read retained rule sources (%s)", type(exc).__name__)
        result.retained_rules.append(
            RetainedProjectRule(
                id=key,
                state=state,
                content=content,
                effective_on=version.get("starts_on"),
                retired_on=retirement.get("on"),
                successor_fact_id=successor,
            )
        )
    return result


@router.patch("/{project_id}/memory", response_model=ProjectMemoryResponse)
@require_permission("projects", "write")
async def patch_project_memory(project_id: str, body: ProjectMemoryPatch, request: Request) -> ProjectMemoryResponse:
    return ProjectMemoryResponse.from_state(await _memory_call("set_enabled", project_id, body.enabled))


@router.delete("/{project_id}/memory/{fact_id}", response_model=ProjectMemoryResponse)
@require_permission("projects", "write")
async def delete_project_memory(project_id: str, fact_id: str, request: Request) -> ProjectMemoryResponse:
    try:
        return ProjectMemoryResponse.from_state(await _memory_call("delete", project_id, fact_id))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{project_id}/memory/{fact_id}/promote", response_model=ProjectMemoryPromotionResponse)
@require_permission("projects", "write")
async def promote_project_memory(project_id: str, fact_id: str, body: ProjectMemoryPromotion, request: Request) -> ProjectMemoryPromotionResponse:
    try:
        max_bytes = (await asyncio.to_thread(_projects_config)).instructions_max_bytes
        result = await _memory_call("promote", project_id, fact_id, max_bytes=max_bytes, expected_instructions=body.expected_instructions)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ProjectMemoryPromotionResponse(instructions=result["instructions"], memory=ProjectMemoryResponse.from_state(result["memory"]))


class TrackProjectRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["track"]
    effective_on: date | None = None


class ProjectRuleRetirement(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    operation: Literal["retire"]
    effective_on: date
    source_thread_id: ThreadId
    # run_events.seq is a 32-bit INTEGER on PostgreSQL; larger values fail in the store.
    source_message_seq: int = Field(gt=0, le=MAX_EVENT_SEQ, strict=True)
    source_quote: str = Field(min_length=1, max_length=400)
    successor_fact_id: str | None = Field(default=None, min_length=1, max_length=128)
    successor_text: str | None = Field(default=None, min_length=1, max_length=MAX_FACT_LENGTH)
    proposal_id: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_successor(self) -> Self:
        if self.successor_text is not None:
            if self.successor_fact_id is not None:
                raise ValueError("Choose one successor.")
            if self.successor_text not in self.source_quote:
                raise ValueError("The successor text must appear in the decision quote.")
        return self


class ProjectRuleLifecycleResponse(ProjectMemoryResponse):
    successor_fact_id: str | None = None


@router.put("/{project_id}/memory/{fact_id}/lifecycle", response_model=ProjectRuleLifecycleResponse)
@require_permission("projects", "write")
async def update_project_rule(project_id: str, fact_id: str, body: TrackProjectRule | ProjectRuleRetirement, request: Request) -> ProjectRuleLifecycleResponse:
    user_id = get_effective_user_id()
    if not can_read_rule_sources(request, user_id):
        raise HTTPException(status_code=403, detail="Permission denied: runs:read")
    try:
        if isinstance(body, TrackProjectRule):
            state = await _memory_call("track_rule", project_id, fact_id, effective_on=body.effective_on)
        else:
            sources = ProjectRuleSources(request, project_id, user_id)
            if body.proposal_id is not None:
                snapshot = await _memory_call("get", project_id)
                proposal = snapshot.get(RULE_PROPOSALS, {}).get(body.proposal_id)
                old = snapshot.get(RULE_VERSIONS, {}).get(fact_id)
                if proposal is not None:
                    if (proposal["fact_id"], proposal["source_thread_id"], proposal["source_quote"]) != (fact_id, body.source_thread_id, body.source_quote):
                        raise ValueError("The rule change does not match its source.")
                    if not await _visible_active_rule(sources, old):
                        raise HTTPException(status_code=404, detail="Project rule evidence not found")
                    evidence = await sources.bind_proposal(proposal, body.source_message_seq)
                elif ((old or {}).get("retirement") or {}).get("proposal_id") == body.proposal_id:
                    # A retry after the decision committed still verifies the original evidence.
                    evidence = await sources.bind(body.source_thread_id, body.source_message_seq, body.source_quote)
                else:
                    raise ValueError("The rule change is no longer pending.")
            else:
                evidence = await sources.bind(body.source_thread_id, body.source_message_seq, body.source_quote)
            if evidence is None:
                raise HTTPException(status_code=404, detail="Project rule evidence not found")
            state = await _memory_call(
                "retire_rule",
                project_id,
                fact_id,
                effective_on=body.effective_on,
                evidence=evidence,
                successor_id=body.successor_fact_id,
                successor_text=body.successor_text,
                proposal_id=body.proposal_id,
            )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    retirement = state[RULE_VERSIONS][fact_id].get("retirement") or {}
    return ProjectRuleLifecycleResponse.from_state(state, successor_fact_id=retirement.get("successor_id"))


@router.delete("/{project_id}/memory/rule-proposals/{proposal_id}", status_code=204)
@require_permission("projects", "write")
async def ignore_project_rule_change(project_id: str, proposal_id: str, request: Request) -> Response:
    if not can_read_rule_sources(request, get_effective_user_id()):
        raise HTTPException(status_code=403, detail="Permission denied: runs:read")
    try:
        await _memory_call("dismiss_rule_proposal", project_id, proposal_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(status_code=204)


class ProjectsConfigResponse(BaseModel):
    """The projects-block knobs the UI needs before it can validate client-side."""

    instructions_max_bytes: int
    trash_retention_days: int


class ProjectThreadResponse(BaseModel):
    """A thread row from ``GET /api/projects/{id}/threads``.

    Deliberately narrow — only the fields ``ProjectThread`` declares in
    ``frontend/src/core/projects/types.ts``. Store rows carry ownership
    columns (``user_id``, ``assistant_id``) and ``ThreadMetaRow`` may grow;
    without this model those would leak onto the wire and the route's
    OpenAPI schema stays empty. Metadata is redacted here exactly as the
    surrounding thread endpoints redact it via ``_MetadataRedactingResponse``.
    """

    thread_id: str
    display_name: str | None = None
    created_at: str = ""
    updated_at: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("metadata", mode="before", check_fields=False)
    @classmethod
    def _redact_metadata_secrets(cls, value: Any) -> Any:
        return redact_metadata_secrets(value)


def _to_response(row: dict) -> ProjectResponse:
    return ProjectResponse(
        id=row["id"],
        name=row["name"],
        instructions=row.get("instructions", ""),
        presentation=row.get("presentation") or {},
        status=row["status"],
        created_at=row.get("created_at", ""),
        updated_at=row.get("updated_at", ""),
    )


def _not_found() -> HTTPException:
    # Fail closed: foreign projects are indistinguishable from missing ones.
    return HTTPException(status_code=404, detail="Project not found")


def _projects_config() -> ProjectsConfig:
    """Projects config, falling back to defaults when the app config is unavailable.

    It reads the live config, so async routes call it, and the validator below
    that uses it, through ``asyncio.to_thread``.
    """
    try:
        return get_app_config().projects
    except (FileNotFoundError, RuntimeError):
        return ProjectsConfig()


def _validate_instructions_length(instructions: str | None) -> None:
    """Reject oversized instructions with 422 — never truncate (spec §6.5/§11).

    The cap counts UTF-8 bytes, so multi-byte characters cost their encoded
    length rather than one character each.
    """
    if instructions is None:
        return
    max_bytes = _projects_config().instructions_max_bytes
    if len(instructions.encode("utf-8")) > max_bytes:
        raise HTTPException(status_code=422, detail=f"instructions exceeds the configured {max_bytes}-byte UTF-8 limit")


@router.post("", response_model=ProjectResponse, status_code=201)
@require_permission("projects", "write")
async def create_project(body: ProjectCreateRequest, request: Request) -> ProjectResponse:
    await asyncio.to_thread(_validate_instructions_length, body.instructions)
    repo = get_project_repo(request)
    return _to_response(await repo.create(name=body.name, instructions=body.instructions, presentation=body.presentation))


@router.get("", response_model=ProjectListResponse)
@require_permission("projects", "read")
async def list_projects(request: Request, status: ProjectStatus | None = None) -> ProjectListResponse:
    repo = get_project_repo(request)
    return ProjectListResponse(projects=[_to_response(r) for r in await repo.list(status=status)])


@router.get("/config", response_model=ProjectsConfigResponse)
@require_permission("projects", "read")
async def get_projects_config(request: Request, config: AppConfig = Depends(get_config)) -> ProjectsConfigResponse:
    """Projects config for the UI (instructions byte cap, trash retention).

    Declared before ``/{project_id}`` so ``config`` is never swallowed as a
    project id. Values come from the live ``projects`` config block; when the
    block is absent the ``ProjectsConfig`` defaults apply.
    """
    return ProjectsConfigResponse(
        instructions_max_bytes=config.projects.instructions_max_bytes,
        trash_retention_days=config.projects.trash_retention_days,
    )


@router.get("/{project_id}", response_model=ProjectResponse)
@require_permission("projects", "read")
async def get_project(project_id: str, request: Request) -> ProjectResponse:
    row = await get_project_repo(request).get(project_id)
    if row is None:
        raise _not_found()
    return _to_response(row)


@router.patch("/{project_id}", response_model=ProjectResponse)
@require_permission("projects", "write")
async def patch_project(project_id: str, body: ProjectPatchRequest, request: Request) -> ProjectResponse:
    await asyncio.to_thread(_validate_instructions_length, body.instructions)
    try:
        row = await get_project_repo(request).patch(project_id, name=body.name, instructions=body.instructions, expected_instructions=body.expected_instructions, presentation=body.presentation)
    except ProjectInstructionsConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if row is None:
        raise _not_found()
    return _to_response(row)


@router.post("/{project_id}/archive", response_model=ProjectResponse)
@require_permission("projects", "write")
async def archive_project(project_id: str, request: Request) -> ProjectResponse:
    row = await get_project_repo(request).set_status(project_id, "archived")
    if row is None:
        raise _not_found()
    return _to_response(row)


@router.post("/{project_id}/restore", response_model=ProjectResponse)
@require_permission("projects", "write")
async def restore_project(project_id: str, request: Request) -> ProjectResponse:
    row = await get_project_repo(request).set_status(project_id, "active")
    if row is None:
        raise _not_found()
    return _to_response(row)


@router.delete("/{project_id}", status_code=204)
@require_permission("projects", "delete")
async def delete_project(project_id: str, request: Request) -> None:
    if not await get_project_repo(request).delete(project_id):
        raise _not_found()


@router.get("/{project_id}/threads", response_model=list[ProjectThreadResponse])
@require_permission("projects", "read")
@require_permission("threads", "read")
async def list_project_threads(project_id: str, request: Request, limit: int = Query(default=100, ge=1, le=1000), offset: int = Query(default=0, ge=0, le=2**63 - 1)) -> list[ProjectThreadResponse]:
    if await get_project_repo(request).get(project_id) is None:
        raise _not_found()
    # Active members only, mirroring the sidebar's `archived: false` lists:
    # an archived chat leaves the project's pages the same way it leaves the
    # sidebar and returns only via the global Archived tab.
    rows = await get_thread_store(request).search(
        project_id=project_id,
        archived=False,
        exclude_managed_workers=True,
        limit=limit,
        offset=offset,
    )
    return [
        ProjectThreadResponse(
            thread_id=r["thread_id"],
            display_name=r.get("display_name"),
            created_at=coerce_iso(r.get("created_at", "")),
            updated_at=coerce_iso(r.get("updated_at", "")),
            metadata=r.get("metadata", {}),
        )
        for r in rows
    ]
