"""Host-authenticated platform routes; no caller-provided identities or credentials."""

import logging
from typing import Literal

import psycopg
from deerflow_extension_api.auth import arequire_plugin_management
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import ValidationError

from deerflow_extension_knowledge_suite.management.contracts import DOCUMENT_UPLOAD_MAX_BYTES, IngestRequest, ManagementCredentialUnavailable, ParseAlreadyFinished, ProcessingOptions

from .models import GrantUpdate, ResourceBinding, Update
from .postgres import StorageUnavailable
from .store import RevisionConflict, administrator
from .wiki.routes import register_wiki_routes
from .workbench import ControlPlane, schemas
from .workbench.operations_routes import register_management_operations
from .workbench.routes import register_routes

NAMESPACE = "knowledge-platform"
logger = logging.getLogger(__name__)


async def principal(request: Request):
    try:
        result = await arequire_plugin_management(request, NAMESPACE, scope="read" if request.method == "GET" else "write")
        if result.is_internal or not result.user_id:
            raise PermissionError
        return result
    except PermissionError:
        raise HTTPException(403, "Knowledge platform access denied") from None


async def management_controls(request: Request, caller) -> bool:
    """Advertise management controls only when their host admissions are present."""
    try:
        administrator(caller)
        await arequire_plugin_management(request, "knowledge-management", scope="read")
        await arequire_plugin_management(request, NAMESPACE, scope="write")
        await arequire_plugin_management(request, "knowledge-management", scope="write")
    except PermissionError:
        return False
    return True


def management_projection(value):
    """Retain readable resource IDs and data, but do not advertise blocked actions."""
    result = dict(value)
    if result.get("role") == "manager":
        result["role"] = "viewer"
    if "operations" in result:
        result["operations"] = [item for item in result["operations"] if item == "browse"]
    for key in ("items", "resources"):
        if key in result:
            result[key] = [management_projection(item) for item in result[key]]
    return result


async def invoke(awaitable, *, report_cancel_conflict: bool = False):
    try:
        return await awaitable
    except PermissionError:
        raise HTTPException(403, "Space or provider access denied") from None
    except RevisionConflict:
        raise HTTPException(409, "Policy changed; reload and reconcile before retrying") from None
    except FileNotFoundError:
        raise HTTPException(404, "Provider resource unavailable") from None
    except FileExistsError:
        raise HTTPException(409, "Resource conflict; reconcile before retrying") from None
    except NotImplementedError:
        raise HTTPException(422, "Unsupported capability or processing option") from None
    except ValueError:
        raise HTTPException(422, "Invalid platform policy or request") from None
    except ManagementCredentialUnavailable:
        raise HTTPException(503, "Management credential is not configured") from None
    except (psycopg.Error, StorageUnavailable) as exc:
        logger.warning("Knowledge platform storage failed: %s", type(exc).__name__)
        raise HTTPException(503, "Policy storage is busy or unavailable; reload policy before retrying") from None
    except RuntimeError as exc:
        # The parser can finish between the preflight read and the cancel POST.
        # Only that operation may expose the adapter's bounded terminal signal.
        if report_cancel_conflict and isinstance(exc, ParseAlreadyFinished):
            raise HTTPException(409, {"code": "parse_already_finished"}) from None
        logger.warning("Knowledge platform provider failed: %s", type(exc).__name__)
        raise HTTPException(502, "Provider request failed; reconcile before retrying a write") from None


async def bounded(request, limit):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, "Platform request exceeds size limit")
        data.extend(chunk)
    return bytes(data)


async def body(request, model):
    data = await bounded(request, 1024 * 1024)
    try:
        return model.model_validate_json(data)
    except ValidationError:
        raise HTTPException(422, "Invalid platform request") from None


def build_router(platform, *, management_enabled: bool):
    router = APIRouter(prefix="/api/extensions/knowledge-platform", tags=[NAMESPACE])
    workbench = ControlPlane(platform)

    async def manager(request: Request, caller=Depends(principal)):
        if not management_enabled:
            raise HTTPException(403, "Knowledge management access denied")
        try:
            administrator(caller)
            await arequire_plugin_management(request, "knowledge-management", scope="read" if request.method == "GET" else "write")
            return caller
        except PermissionError:
            raise HTTPException(403, "Knowledge management access denied") from None

    async def summarize(request, caller, view):
        allow_management = management_enabled and await management_controls(request, caller)
        result = await invoke(view(caller))
        return result if allow_management else management_projection(result)

    register_routes(router, workbench, principal=principal, manager=manager, summarize=summarize, invoke=invoke, body=body, bounded=bounded)
    register_wiki_routes(router, platform, principal=principal, manager=manager, invoke=invoke, body=body, bounded=bounded)
    register_management_operations(router, platform, principal=principal, manager=manager, invoke=invoke, body=body, bounded=bounded)

    @router.get("/policy")
    async def policy(caller=Depends(principal)):
        return await invoke(platform.policy(caller))

    @router.put("/policy")
    async def replace(request: Request, caller=Depends(principal)):
        if not caller.is_admin:
            raise HTTPException(403, "Policy changes require an administrator")
        update = await body(request, Update)
        return await invoke(platform.replace(caller, update.policy, update.revision))

    @router.get("/spaces")
    async def spaces(request: Request, caller=Depends(principal)):
        return await summarize(request, caller, platform.spaces)

    @router.get("/spaces/{space}")
    async def effective(space: str, request: Request, caller=Depends(principal)):
        return await summarize(request, caller, lambda principal: platform.effective(principal, space))

    prefix = "/spaces/{space}/resources/{resource}"

    @router.get("/admin/access")
    async def get_access(caller=Depends(manager)):
        return await invoke(platform.access(caller))

    @router.put("/admin/access")
    async def set_access(request: Request, caller=Depends(manager)):
        return await invoke(platform.grant(caller, await body(request, GrantUpdate)))

    @router.put("/admin/resources")
    async def bind_resource(request: Request, caller=Depends(manager)):
        return await invoke(platform.bind(caller, await body(request, ResourceBinding)))

    @router.get("/admin/connections/{connection_id}/candidates")
    async def candidates(connection_id: str, caller=Depends(manager)):
        return await invoke(platform.candidates(caller, connection_id))

    @router.get(prefix + "/documents")
    async def documents(
        space: str,
        resource: str,
        request: Request,
        page: int = Query(default=1, ge=1, le=10000),
        page_size: int = Query(default=20, ge=1, le=100),
        keyword: str | None = Query(default=None, max_length=200),
        file_type: str | None = Query(default=None, pattern=r"^[A-Za-z0-9]{1,20}$"),
        parse_status: schemas.ParseStatus | None = None,
        source: str | None = Query(default=None, pattern=r"^[A-Za-z0-9_-]{1,32}$"),
        tag_ids: str | None = Query(default=None, min_length=1, max_length=1024),
        sort_by: schemas.SortField | None = None,
        sort_order: schemas.SortOrder | None = None,
        caller=Depends(principal),
    ):
        parameters = {
            "keyword": keyword,
            "file_type": file_type,
            "parse_status": parse_status,
            "source": source,
            "tag_ids": tag_ids,
            "sort_by": sort_by,
            "sort_order": sort_order,
        }
        supplied = request.query_params.multi_items()
        if not {key for key, _ in supplied} <= {"page", "page_size", *parameters} or len({key for key, _ in supplied}) != len(supplied):
            raise HTTPException(422, "Unknown or duplicate document filter")
        filters = {key: value for key, value in parameters.items() if value is not None}
        if filters:
            return await invoke(workbench.filtered_documents(caller, space, resource, {"page": page, "page_size": page_size, **filters}))
        return await invoke(platform.documents(caller, space, resource, page, page_size))

    @router.get(prefix + "/documents/{document}/edit")
    async def document_editor(space: Literal["tenant"], resource: schemas.ScopeId, document: schemas.NativeId, caller=Depends(manager)):
        return await invoke(workbench.document(caller, resource, document, edit=True))

    @router.get(prefix + "/capabilities")
    async def capabilities(space: str, resource: str, caller=Depends(manager)):
        return await invoke(platform.invoke(caller, space, resource, "capabilities"))

    @router.post(prefix + "/documents", status_code=202)
    async def ingest(request: Request, space: str, resource: str, caller=Depends(manager)):
        data = await body(request, IngestRequest)
        return await invoke(platform.invoke(caller, space, resource, data.kind, data))

    @router.post(prefix + "/files", status_code=202)
    async def upload(request: Request, space: str, resource: str, filename: str, caller=Depends(manager)):
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/octet-stream":
            raise HTTPException(415, "Use application/octet-stream")
        try:
            options = ProcessingOptions.model_validate_json(request.headers.get("x-processing-options", "{}"))
        except ValidationError:
            raise HTTPException(422, "Invalid processing options") from None
        data = await bounded(request, DOCUMENT_UPLOAD_MAX_BYTES)
        return await invoke(platform.invoke(caller, space, resource, "upload", options, filename=filename, content=data))

    @router.get(prefix + "/documents/{document}")
    async def status(space: str, resource: str, document: str, caller=Depends(manager)):
        return await invoke(platform.invoke(caller, space, resource, "status", document))

    @router.post(prefix + "/documents/{document}/{action}", status_code=202)
    async def process(request: Request, space: str, resource: str, document: str, action: Literal["reprocess", "cancel"], caller=Depends(manager)):
        options = await body(request, ProcessingOptions)
        return await invoke(platform.invoke(caller, space, resource, action, options, document=document), report_cancel_conflict=action == "cancel")

    return router
