"""Fixed Gateway paths for parsed text and retrieval settings."""

from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Query, Request
from pydantic import Field, StringConstraints, ValidationError

from ..workbench.schemas import NativeId, NonemptyPatch, Payload, ScopeId
from .operations import ManagementOperations

_Revision = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class RetrievalPatch(NonemptyPatch):
    embedding_top_k: int | None = Field(None, ge=0, le=200)
    vector_threshold: float | None = Field(None, ge=0, le=1, allow_inf_nan=False)
    keyword_threshold: float | None = Field(None, ge=0, le=1, allow_inf_nan=False)
    rerank_top_k: int | None = Field(None, ge=0, le=200)
    rerank_threshold: float | None = Field(None, ge=-10, le=10, allow_inf_nan=False)
    rerank_model_id: NativeId | Literal[""] | None = None
    rrf_k: int | None = Field(None, ge=0, le=1000)
    rrf_vector_weight: float | None = Field(None, ge=0, le=10, allow_inf_nan=False)
    rrf_keyword_weight: float | None = Field(None, ge=0, le=10, allow_inf_nan=False)


class RetrievalUpdate(Payload):
    revision: _Revision
    config: RetrievalPatch


async def _bounded_payload(request, schema, limit, bounded):
    raw = await bounded(request, limit)
    try:
        return schema.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, "Invalid knowledge operation request") from None


def _query_only(request, allowed=()):
    keys = [key for key, _ in request.query_params.multi_items()]
    if not set(keys) <= set(allowed) or len(set(keys)) != len(keys):
        raise HTTPException(422, "Unknown or duplicate query field")


def register_management_operations(router, platform, *, principal, manager, invoke, body, bounded):
    """Register parsed text and retrieval defaults."""
    operations = ManagementOperations(platform)
    chunks = "/libraries/{resource}/documents/{document}/chunks"

    @router.get(chunks)
    async def list_chunks(
        resource: ScopeId,
        document: NativeId,
        request: Request,
        page: int = Query(1, ge=1, le=10_000),
        page_size: int = Query(20, ge=1, le=50),
        caller=Depends(principal),
    ):
        _query_only(request, ("page", "page_size"))
        return await invoke(operations.chunks(caller, resource, document, page=page, page_size=page_size))

    @router.get(chunks + "/{chunk}")
    async def get_chunk(resource: ScopeId, document: NativeId, chunk: NativeId, request: Request, caller=Depends(principal)):
        _query_only(request)
        return await invoke(operations.chunk(caller, resource, document, chunk))

    @router.get("/retrieval/settings")
    async def get_settings(request: Request, caller=Depends(manager)):
        _query_only(request)
        return await invoke(operations.retrieval_settings(caller))

    @router.put("/retrieval/settings")
    async def set_settings(request: Request, caller=Depends(manager)):
        _query_only(request)
        value = await _bounded_payload(request, RetrievalUpdate, 8192, bounded)
        return await invoke(operations.update_retrieval_settings(caller, value.revision, value.config.model_dump(exclude_unset=True)))
