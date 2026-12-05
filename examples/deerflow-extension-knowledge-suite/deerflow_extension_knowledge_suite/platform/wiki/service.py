"""Tenant-scoped Wiki service. Viewer aggregates use only published pages."""

from collections import deque

from deerflow_extension_knowledge_suite.management.administration.wiki import WeKnoraWiki, wiki_id, wiki_slug

from ..store import RevisionConflict
from ..workbench.scope import Scope, require_identity
from .views import page_display, published_graph, published_index, published_stats, safe_markdown

_ADMIN_READS = frozenset({"revisions", "lint", "issues_list"})
_READS = frozenset({"pages_list", "page_get", "folders_list", "index", "search", "stats", "graph"}) | _ADMIN_READS
_WRITES = frozenset(
    {
        "page_create",
        "page_update",
        "page_delete",
        "revert",
        "move_page",
        "folder_create",
        "folder_update",
        "folder_delete",
        "issue_update",
        "rebuild_links",
        "auto_fix",
    }
)
# Derived aggregates must either have a complete visible set or report unavailable.
_CATALOG_SIZE = 100
_CATALOG_LIMIT = 1000
_MAX_FOLDER_READS = 100
# WeKnora's merged knowledge view (more than one page type) is the
# only directory mode that includes newly created empty folders.
_ALL_FOLDER_TYPES = "summary,entity,concept,index,synthesis,comparison"


class Wiki(Scope):
    async def _admit(self, principal, resource, *, write=False, admin_read=False):
        if admin_read:
            await self._scope(principal, manage=True)
        revision, item, connection, administration = await self._library(principal, resource, manage=write)
        kb = item["native_base_id"]
        settings = require_identity(await administration.execute("library_get", kb=kb), connection, id=kb)
        strategy = settings.get("indexing_strategy")
        if not isinstance(strategy, dict) or strategy.get("wiki_enabled") is not True:
            raise NotImplementedError("Wiki is disabled for the admitted library")
        adapter = WeKnoraWiki(
            connection.base_url,
            connection.tenant_id,
            connection.read_api_key_env,
            connection.api_key_env if write else None,
            transport=self.platform.transport,
        )
        return revision, connection, kb, adapter, administration

    async def _catalog(self, wiki, kb, *, viewer=True):
        opts = {"page": 1, "page_size": _CATALOG_SIZE, "sort_by": "title", "sort_order": "asc"}
        if viewer:
            opts["status"] = "published"
        response = await wiki.execute("pages_list", kb=kb, params=opts)
        if response["total"] > _CATALOG_LIMIT:
            raise RuntimeError("Published Wiki catalog exceeds verification limit")
        pages = {row["slug"]: row for row in response["pages"]}
        for index in range(2, response["total_pages"] + 1):
            current = await wiki.execute("pages_list", kb=kb, params=opts | {"page": index})
            if (current["total"], current["total_pages"]) != (response["total"], response["total_pages"]):
                raise RevisionConflict("Published Wiki catalog changed while reading it")
            for row in current["pages"]:
                if row["slug"] in pages:
                    raise RevisionConflict("Published Wiki catalog changed while reading it")
                pages[row["slug"]] = row
        if len(pages) != response["total"]:
            raise RuntimeError("Incomplete published Wiki catalog")
        return pages

    async def _folder_children(self, wiki, kb, parent):
        return (await wiki.execute("folders_list", kb=kb, params={"parent_id": parent, "page_types": _ALL_FOLDER_TYPES}))["folders"]

    async def _visible_folders(self, wiki, kb, parent, pages):
        # Only descend through paths already proven by a published page.
        direct, branches = {}, set()
        for page in pages.values():
            if page.get("folder_id") and (parts := tuple(page.get("category_path", ()))):
                direct[parts] = direct.get(parts, 0) + 1
                branches.update(parts[:index] for index in range(1, len(parts) + 1))
        prefix, queue, checked = {}, deque([("", ())]), 0
        while queue:
            current, path = queue.popleft()
            if current in prefix or checked >= _MAX_FOLDER_READS:
                raise RuntimeError("Cannot verify Wiki directories")
            prefix[current] = path
            checked += 1
            children = await self._folder_children(wiki, kb, current)
            visible = []
            for row in children:
                child_path = (*path, row.get("name", ""))
                if child_path in branches:
                    count = direct.get(child_path, 0)
                    has_children = any(len(branch) == len(child_path) + 1 and branch[:-1] == child_path for branch in branches)
                    visible.append({**row, "page_count": count, "has_children": has_children})
                    if has_children:
                        queue.append((row["id"], child_path))
            if current == parent:
                return {"parent_id": parent, "folders": visible}
        raise FileNotFoundError("Wiki directory not available")

    async def _require_folder(self, wiki, kb, target):
        if not target:
            return
        wiki_id(target)
        queue, visited = deque([""]), set()
        while queue:
            parent = queue.popleft()
            if parent in visited or len(visited) >= _MAX_FOLDER_READS:
                raise RuntimeError("Cannot verify Wiki directory")
            visited.add(parent)
            for row in await self._folder_children(wiki, kb, parent):
                if row["id"] == target:
                    return
                if row.get("has_children") is True:
                    queue.append(row["id"])
        raise FileNotFoundError("Wiki directory not admitted")

    async def _detail(self, wiki, administration, connection, kb, slug, *, viewer):
        page = await wiki.execute("page_get", kb=kb, slug=slug)
        if viewer and page["status"] != "published":
            raise FileNotFoundError("Wiki page not available")
        # Read backlink titles only from independently admitted rows; never
        # forward the joined titles supplied by native GetPage.
        redacted = await self._catalog(wiki, kb) if viewer else None
        if redacted is not None and slug not in redacted:
            raise FileNotFoundError("Wiki page not available")
        result = page_display(page, visible=redacted)
        if redacted is not None:
            result["in_link_titles"] = {linked: redacted[linked]["title"] for linked in result["in_links"]}
        else:
            result["content_editable"] = isinstance(page.get("content"), str) and not page.get("_content_redacted") and page["content"] == result.get("content")
        refs = []
        for doc_id in page.get("_source_ids", []):
            try:
                found = require_identity(await administration.execute("document_get", kb=kb, doc=doc_id), connection, id=doc_id, knowledge_base_id=kb)
            except (PermissionError, FileNotFoundError, RuntimeError, ValueError):
                continue
            title = found.get("title") or found.get("file_name")
            if isinstance(title, str) and title.strip():
                refs.append({"id": doc_id, "title": title[:512]})
        if refs:
            result["sources"] = refs
        return result

    async def read(self, principal, resource, action, *, slug=None, params=None):
        if action not in _READS:
            raise ValueError("Unknown Wiki read")
        query = dict(params or {})
        _, connection, kb, wiki, administration = await self._admit(principal, resource, admin_read=action in _ADMIN_READS)
        viewer = not principal.is_admin
        if action == "page_get":
            return await self._detail(wiki, administration, connection, kb, wiki_slug(slug), viewer=viewer)
        if viewer and action in {"pages_list", "search"}:
            if action == "search":
                query["query"] = query.pop("q")
                if "limit" in query:
                    query["page_size"] = min(query.pop("limit"), 100)
            result = await wiki.execute("pages_list", kb=kb, params=query | {"status": "published"})
            # The current result alone cannot prove that a link target outside
            # this page of results is published.
            visible = {row["slug"] for row in result["pages"]}
            result["pages"] = [page_display(row, visible=visible) for row in result["pages"]]
            return result
        if action == "index":
            # Native GetIndex creates a default page when the index is missing.
            # Construct both roles' directories without that hidden write.
            visible = await self._catalog(wiki, kb, viewer=viewer)
            return published_index({slug: page for slug, page in visible.items() if page["status"] != "archived"}, query)
        if viewer and action in {"folders_list", "stats", "graph"}:
            pages = await self._catalog(wiki, kb)
            if action == "folders_list":
                if page_types := query.get("page_types"):
                    types = set(page_types.split(","))
                    pages = {slug: page for slug, page in pages.items() if page["page_type"] in types}
                return await self._visible_folders(wiki, kb, query.get("parent_id", ""), pages)
            if action == "stats":
                return published_stats(pages)
            return published_graph(pages, query)
        if action == "folders_list":
            query.setdefault("page_types", _ALL_FOLDER_TYPES)
        args = {"slug": wiki_slug(slug)} if slug is not None else {}
        result = await wiki.execute(action, kb=kb, params=query, **args)
        if action in {"pages_list", "search"}:
            result["pages"] = [page_display(page) for page in result["pages"]]
        if action == "revisions" and "content" in result:
            result["content"] = safe_markdown(result["content"])
        return result

    async def write(self, principal, resource, action, *, slug=None, folder=None, issue=None, data=None):
        if action not in _WRITES:
            raise ValueError("Unknown Wiki write")
        revision, connection, kb, wiki, _ = await self._admit(principal, resource, write=True)
        data = dict(data) if data is not None else None
        if action in {"revert", "rebuild_links", "auto_fix"}:
            if data is None or data.pop("confirm", None) is not True:
                raise ValueError("Confirm the selected Wiki action")
            if action != "revert":
                data = None
        if action == "page_create" and (data or {}).get("status", "published") != "published":
            raise ValueError("New Wiki pages must be published")
        if action == "page_update" and data is not None and "status" in data and data["status"] != "published":
            raise ValueError("Publishing uses the published status")
        if action in {"page_create", "page_update"} and data:
            for name in ("content", "summary"):
                if isinstance(value := data.get(name), str) and safe_markdown(value) != value:
                    raise ValueError("Wiki content cannot contain raw HTML or protected attachments here")
        found = None if action == "page_create" else (slug or (data or {}).get("slug"))
        if found:
            existing = await wiki.execute("page_get", kb=kb, slug=wiki_slug(found))
            if action == "page_update":
                content = existing.get("content")
                if "content" in data and (not isinstance(content, str) or existing.get("_content_redacted") or safe_markdown(content) != content):
                    raise ValueError("This page has content requiring the original Wiki editor")
                if "summary" in data and (summary := existing.get("summary")) and safe_markdown(summary) != summary:
                    raise ValueError("This page has a summary requiring the original Wiki editor")
        for candidate in (folder, (data or {}).get("folder_id"), (data or {}).get("parent_id")):
            await self._require_folder(wiki, kb, candidate)
        if issue is not None:
            issues = await wiki.execute("issues_list", kb=kb)
            if not any(row.get("id") == issue for row in issues["issues"]):
                raise FileNotFoundError("Wiki issue not admitted")
        await self._check_revision(principal, revision, connection)
        result = await wiki.execute(action, kb=kb, slug=slug, folder=folder, issue=issue, data=data)
        return page_display(result) if action in {"page_create", "page_update", "move_page", "revert"} else result
