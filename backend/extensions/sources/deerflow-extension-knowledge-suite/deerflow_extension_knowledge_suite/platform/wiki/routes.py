"""Fixed HTTP surface for the standalone Wiki control plane (W01–W09)."""

from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request
from pydantic import Field, StringConstraints, model_validator

from deerflow_extension_knowledge_suite.management.administration.wiki import _NUMBERS, _query

from ..workbench.schemas import NativeId, NonemptyPatch, Payload, ScopeId
from .service import Wiki

PageType = Literal["summary", "entity", "concept", "index", "synthesis", "comparison"]
Slug = Annotated[str, StringConstraints(min_length=1, max_length=255)]
FolderID = NativeId | Literal[""]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
FolderName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Markdown = Annotated[str, StringConstraints(max_length=400_000)]
Summary = Annotated[str, StringConstraints(max_length=4000)]
Aliases = Annotated[list[Annotated[str, StringConstraints(min_length=1, max_length=160)]], Field(max_length=32)]
Version = Annotated[int, Field(ge=1, le=2**31 - 1)]


class PageCreate(Payload):
    slug: Slug
    title: Title
    page_type: PageType
    content: Markdown
    summary: Summary | None = None
    status: Literal["published"] = "published"
    aliases: Aliases | None = None
    folder_id: FolderID | None = None


class PagePatch(NonemptyPatch):
    version: Version
    title: Title | None = None
    page_type: PageType | None = None
    content: Markdown | None = None
    summary: Summary | None = None
    status: Literal["published"] | None = None
    aliases: Aliases | None = None

    @model_validator(mode="after")
    def edits(self):
        if not self.model_fields_set - {"version"}:
            raise ValueError("Provide at least one edit")
        return self


class FolderCreate(Payload):
    name: FolderName
    parent_id: FolderID = ""


class FolderPatch(NonemptyPatch):
    name: FolderName | None = None
    parent_id: FolderID | None = None
    move_parent: bool = False


class MovePage(Payload):
    slug: Slug
    folder_id: FolderID


class Confirm(Payload):
    confirm: Literal[True]


class Revert(Confirm):
    slug: Slug
    version: Version


class IssuePatch(Payload):
    status: Literal["pending", "ignored", "resolved"]


def _filters(request, action):
    values = {}
    for key, value in request.query_params.multi_items():
        if key in values or len(value) > 700:
            raise HTTPException(422, "Invalid Wiki parameters")
        if key in _NUMBERS:
            if not value.isascii() or not value.isdecimal() or len(value) > 10:
                raise HTTPException(422, "Invalid Wiki query number")
            value = int(value)
        values[key] = value
    try:
        return _query(action, values)
    except (ValueError, TypeError):
        raise HTTPException(422, "Invalid Wiki parameters") from None


def register_wiki_routes(router, platform, *, principal, manager, invoke, body, bounded):
    wiki = Wiki(platform)
    base = "/libraries/{resource}/wiki"

    def read(action, dependency, *, path_slug=False):
        if path_slug:

            async def endpoint(request: Request, resource: ScopeId, slug: Slug, caller=Depends(dependency)):
                return await invoke(wiki.read(caller, resource, action, slug=slug, params=_filters(request, action)))
        else:

            async def endpoint(request: Request, resource: ScopeId, caller=Depends(dependency)):
                return await invoke(wiki.read(caller, resource, action, params=_filters(request, action)))

        return endpoint

    async def payload(request, schema):
        _filters(request, "")
        if schema is None:
            if await bounded(request, 1024):
                raise HTTPException(422, "Wiki operation does not accept a body")
            return None
        return (await body(request, schema)).model_dump(exclude_unset=True)

    def write(action, schema, target=None):
        if target == "slug":

            async def endpoint(request: Request, resource: ScopeId, slug: Slug, caller=Depends(manager)):
                return await invoke(wiki.write(caller, resource, action, slug=slug, data=await payload(request, schema)))
        elif target == "folder":

            async def endpoint(request: Request, resource: ScopeId, folder: NativeId, caller=Depends(manager)):
                return await invoke(wiki.write(caller, resource, action, folder=folder, data=await payload(request, schema)))
        elif target == "issue":

            async def endpoint(request: Request, resource: ScopeId, issue: NativeId, caller=Depends(manager)):
                return await invoke(wiki.write(caller, resource, action, issue=issue, data=await payload(request, schema)))
        else:

            async def endpoint(request: Request, resource: ScopeId, caller=Depends(manager)):
                return await invoke(wiki.write(caller, resource, action, data=await payload(request, schema)))

        return endpoint

    for path, action, dependency, slug in (
        ("/pages", "pages_list", principal, False),
        ("/pages/{slug:path}", "page_get", principal, True),
        ("/folders", "folders_list", principal, False),
        ("/index", "index", principal, False),
        ("/search", "search", principal, False),
        ("/stats", "stats", principal, False),
        ("/graph", "graph", principal, False),
        ("/revisions/{slug:path}", "revisions", manager, True),
        ("/lint", "lint", manager, False),
        ("/issues", "issues_list", manager, False),
    ):
        router.add_api_route(base + path, read(action, dependency, path_slug=slug), methods=["GET"], name=f"wiki_{action}")
    for method, path, action, schema, target in (
        ("POST", "/pages", "page_create", PageCreate, None),
        ("PUT", "/pages/{slug:path}", "page_update", PagePatch, "slug"),
        ("DELETE", "/pages/{slug:path}", "page_delete", None, "slug"),
        ("POST", "/revert", "revert", Revert, None),
        ("PUT", "/move-page", "move_page", MovePage, None),
        ("POST", "/folders", "folder_create", FolderCreate, None),
        ("PUT", "/folders/{folder}", "folder_update", FolderPatch, "folder"),
        ("DELETE", "/folders/{folder}", "folder_delete", None, "folder"),
        ("PUT", "/issues/{issue}/status", "issue_update", IssuePatch, "issue"),
        ("POST", "/rebuild-links", "rebuild_links", Confirm, None),
        ("POST", "/auto-fix", "auto_fix", Confirm, None),
    ):
        router.add_api_route(base + path, write(action, schema, target), methods=[method], name=f"wiki_{action}", status_code=201 if action in {"page_create", "folder_create"} else 200)
