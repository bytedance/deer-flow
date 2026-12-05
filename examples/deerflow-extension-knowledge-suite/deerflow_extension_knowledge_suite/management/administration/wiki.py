"""Fixed-path WeKnora v0.8.3 Wiki adapter. Native Wiki responses are bare JSON."""

import asyncio
import json
import re
import unicodedata
from urllib.parse import quote

import httpx

from ..contracts import ManagementCredentialUnavailable
from . import WeKnoraAdministration, _bounded_json, _key
from ._project import clean_output

_PAGE_TYPES = frozenset({"summary", "entity", "concept", "index", "synthesis", "comparison"})
_STATUSES = frozenset({"draft", "published", "archived"})
_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_SLUG_PART = re.compile(r"[\w.-]{1,255}", re.UNICODE)


def wiki_id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("Invalid Wiki resource identity")
    return value


def wiki_slug(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 255:
        raise ValueError("Invalid Wiki slug")
    parts = value.split("/")
    if len(parts) > 20 or any(part in {".", ".."} or not _SLUG_PART.fullmatch(part) for part in parts):
        raise ValueError("Invalid Wiki slug")
    return value


# method, fixed relative path, singular target identity when required
_ROUTES = {
    "pages_list": ("GET", "/pages", None),
    "page_get": ("GET", "/pages/{slug}", "slug"),
    "page_create": ("POST", "/pages", None),
    "page_update": ("PUT", "/pages/{slug}", "slug"),
    "page_delete": ("DELETE", "/pages/{slug}", "slug"),
    "folders_list": ("GET", "/folders", None),
    "folder_create": ("POST", "/folders", None),
    "folder_update": ("PUT", "/folders/{folder}", "folder"),
    "folder_delete": ("DELETE", "/folders/{folder}", "folder"),
    "move_page": ("PUT", "/move-page", None),
    "search": ("GET", "/search", None),
    "stats": ("GET", "/stats", None),
    "graph": ("GET", "/graph", None),
    "revisions": ("GET", "/revisions/{slug}", "slug"),
    "revert": ("POST", "/revert", None),
    "lint": ("GET", "/lint", None),
    "issues_list": ("GET", "/issues", None),
    "issue_update": ("PUT", "/issues/{issue}/status", "issue"),
    "rebuild_links": ("POST", "/rebuild-links", None),
    "auto_fix": ("POST", "/auto-fix", None),
}
_QUERY = {
    "pages_list": "page page_size page_type status query folder_id category_path category_depth sort_by sort_order",
    "folders_list": "parent_id page_types",
    "index": "types limit cursor",
    "search": "q limit",
    "graph": "mode center depth limit types",
    "revisions": "version limit offset",
    "issues_list": "slug status",
}
_BODY = {
    "page_create": "slug title content summary page_type status aliases folder_id",
    "page_update": "title content summary page_type status aliases version",
    "revert": "slug version",
    "move_page": "slug folder_id",
    "folder_create": "name parent_id",
    "folder_update": "name parent_id move_parent",
    "issue_update": "status",
}
_NUMBERS = {"page": (1, 10000), "page_size": (1, 100), "category_depth": (0, 20), "depth": (1, 3), "limit": (1, 200), "version": (1, 2**31 - 1), "offset": (0, 10000)}
_PAGE_TEXT = {"title": 512, "summary": 4000, "content": 400000, "created_at": 40, "updated_at": 40, "edited_at": 40, "edit_source": 16, "last_edit_source": 16}


def _integer(value, low=0, high=2**53 - 1):
    return type(value) is int and low <= value <= high


def _plain(value, limit, *, allow_empty=True):
    return isinstance(value, str) and len(value) <= limit and (allow_empty or bool(value.strip())) and not any(char not in "\n\t\r" and unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value)


def _mapping(value):
    if not isinstance(value, dict):
        raise RuntimeError("Invalid Wiki response object")
    return value


def _rows(value, limit=1000):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > limit or any(not isinstance(v, dict) for v in value):
        raise RuntimeError("Invalid Wiki collection")
    return value


def _opts(value, allowed):
    if not isinstance(value, dict) or not value.keys() <= set(allowed.split()):
        raise ValueError("Unknown Wiki parameters")
    return dict(value)


def _query(action, value):
    result = _opts(value or {}, _QUERY.get(action, ""))
    for key, item in result.items():
        if key in _NUMBERS:
            if not _integer(item, *_NUMBERS[key]):
                raise ValueError("Invalid Wiki query number")
        elif key in {"slug", "center"}:
            wiki_slug(item)
        elif key in {"folder_id", "parent_id"}:
            if item != "":
                wiki_id(item)
        elif key in {"types", "page_types", "page_type"}:
            if not isinstance(item, str) or not set(item.split(",")) <= _PAGE_TYPES:
                raise ValueError("Invalid Wiki page type")
        elif key == "status":
            available = {"pending", "ignored", "resolved"} if action == "issues_list" else _STATUSES
            if not isinstance(item, str) or item not in available:
                raise ValueError("Invalid Wiki status")
        elif key == "sort_by" and item not in {"updated_at", "created_at", "title"}:
            raise ValueError("Invalid Wiki sort")
        elif key == "sort_order" and item not in {"asc", "desc"}:
            raise ValueError("Invalid Wiki sort")
        elif key == "mode" and item not in {"overview", "ego"}:
            raise ValueError("Invalid Wiki graph mode")
        elif not _plain(item, 700 if key in {"cursor", "category_path"} else 200, allow_empty=False) or any(c in "\t\n\r" for c in item):
            raise ValueError("Invalid Wiki query")
    if action == "graph" and (result.get("mode") == "ego") != ("center" in result):
        raise ValueError("Ego graph requires one center")
    if action == "search" and "q" not in result:
        raise ValueError("Search requires a query")
    return result


def _body(action, value):
    if action not in _BODY:
        if value is not None:
            raise ValueError("Wiki operation does not accept a request body")
        return None
    result = _opts(value, _BODY[action])
    required = {
        "page_create": {"slug", "title", "page_type", "content"},
        "page_update": {"version"},
        "revert": {"slug", "version"},
        "move_page": {"slug", "folder_id"},
        "folder_create": {"name"},
        "folder_update": set(),
        "issue_update": {"status"},
    }[action]
    if not required <= result.keys() or not (result.keys() - {"version"}):
        raise ValueError("Missing Wiki edit fields")
    for key, item in result.items():
        if key == "slug":
            wiki_slug(item)
        elif key in {"folder_id", "parent_id"}:
            if item != "":
                wiki_id(item)
        elif key == "status":
            available = {"pending", "ignored", "resolved"} if action == "issue_update" else _STATUSES
            if not isinstance(item, str) or item not in available:
                raise ValueError("Invalid Wiki status")
        elif key == "page_type":
            if not isinstance(item, str) or item not in _PAGE_TYPES:
                raise ValueError("Invalid Wiki page type")
        elif key == "version":
            if not _integer(item, 1, 2**31 - 1):
                raise ValueError("Invalid Wiki version")
        elif key == "move_parent":
            if type(item) is not bool:
                raise ValueError("Invalid Wiki folder move flag")
        elif key == "aliases":
            if not isinstance(item, list) or len(item) > 32 or any(not _plain(s, 160, allow_empty=False) for s in item):
                raise ValueError("Invalid Wiki aliases")
        elif not _plain(item, _PAGE_TEXT.get(key, 255), allow_empty=key not in {"title", "name"}):
            raise ValueError("Invalid Wiki text")
        elif key == "name" and (any(char in item for char in "/\\\t\r\n") or item.strip() in {".", ".."}):
            raise ValueError("Invalid Wiki folder name")
    if action == "page_create":
        result.setdefault("status", "published")
    if action == "folder_update" and ((result.get("move_parent") is True) != ("parent_id" in result) or not ("name" in result or "parent_id" in result)):
        raise ValueError("Wiki folder move requires explicit parent")
    return result


def _scope(row, tenant, kb):
    row = _mapping(row)
    if str(row.get("tenant_id")) != tenant or row.get("knowledge_base_id") != kb:
        raise PermissionError("Wiki result is outside the admitted knowledge base")
    return row


def _fields(row, names):
    val = _mapping(row)
    return {key: child for key in names.split() if (child := val.get(key)) is not None and (_plain(child, _PAGE_TEXT.get(key, 1024)) or type(child) is bool or _integer(child))}


def _slugs(value):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 1000:
        raise RuntimeError("Invalid Wiki link list")
    output = []
    for slug in value:
        try:
            output.append(wiki_slug(slug))
        except ValueError:
            continue
    return list(dict.fromkeys(output))


def _page(row, tenant, kb, *, slug=None, detail=False, revision=False):
    row = _scope(row, tenant, kb)
    try:
        actual = wiki_slug(row.get("slug"))
    except ValueError:
        raise RuntimeError("Invalid Wiki page identity") from None
    if slug is not None and actual != slug:
        raise PermissionError("Wiki response does not match requested page")
    status, page_type = row.get("status"), row.get("page_type")
    if not isinstance(status, str) or not isinstance(page_type, str) or status not in _STATUSES or page_type not in _PAGE_TYPES:
        raise RuntimeError("Invalid Wiki page classification")
    info = _fields(row, "title summary version created_at updated_at sort_order depth edited_at edit_source last_edit_source")
    if not _plain(info.get("title"), 512) or not _integer(info.get("version"), 1, 2**31 - 1):
        raise RuntimeError("Invalid Wiki page metadata")
    info.update(slug=actual, status=row["status"], page_type=row["page_type"])
    if detail:
        if _plain(row.get("content"), 400000):
            info["content"] = row["content"]
        else:
            info["_content_redacted"] = True
    if revision:
        return info
    for field in ("in_links", "out_links"):
        if field in row:
            info[field] = _slugs(row[field])
    if isinstance(path := row.get("category_path"), list) and len(path) <= 20 and all(_plain(part, 255, allow_empty=False) for part in path):
        info["category_path"] = path
    if folder := row.get("folder_id"):
        info["folder_id"] = wiki_id(folder)
    else:
        info["folder_id"] = ""
    if detail:
        # Keep only IDs internal to the platform: stored titles are never evidence of access.
        refs = row.get("source_refs") or []
        sources = []
        if isinstance(refs, list):
            for ref in refs[:24]:
                if isinstance(ref, str) and _ID.fullmatch(ident := ref.split("|", 1)[0].strip()):
                    sources.append(ident)
        info["_source_ids"] = list(dict.fromkeys(sources))[:12]
        aliases = row.get("aliases")
        if isinstance(aliases, list):
            info["aliases"] = [value for value in aliases[:32] if _plain(value, 160)]
    return info


def _folder(row, tenant, kb):
    row = _scope(row, tenant, kb)
    ident = wiki_id(row.get("id"))
    parent = row.get("parent_id") or ""
    if parent:
        wiki_id(parent)
    return {"id": ident, "parent_id": parent, **_fields(row, "name path depth sort_order page_count has_children created_at updated_at")}


def _stats(raw, tenant, kb):
    result = _fields(raw, "total_pages total_links orphan_count pending_tasks pending_issues is_active")
    if isinstance(raw.get("pages_by_type"), dict):
        result["pages_by_type"] = {k: v for k, v in raw["pages_by_type"].items() if k in _PAGE_TYPES and _integer(v)}
    result["recent_updates"] = [_page(row, tenant, kb) for row in _rows(raw.get("recent_updates"), 100)]
    return result


def _project(action, raw, tenant, kb, ids, query, data):
    if action in {"page_delete", "folder_delete"}:
        return {"deleted": True}
    if action in {"page_get", "page_create", "page_update", "move_page", "revert"}:
        return _page(raw, tenant, kb, slug=ids.get("slug") or (data or {}).get("slug"), detail=True)
    if action in {"folder_create", "folder_update"}:
        folder = _folder(raw, tenant, kb)
        if ids.get("folder") is not None and folder["id"] != ids["folder"]:
            raise PermissionError("Wiki result does not match requested folder")
        return folder
    if action == "issues_list":
        return {"issues": [_fields(_scope(row, tenant, kb), "id slug issue_type description status created_at updated_at") for row in _rows(raw)]}
    raw = _mapping(raw)
    if action in {"pages_list", "search"}:
        maximum = query.get("page_size", 20) if action == "pages_list" else 100
        pages = [_page(row, tenant, kb) for row in _rows(raw.get("pages"), maximum)]
        if action == "search":
            return {"pages": pages, "total": len(pages)}
        page, size, total, count = (raw.get(field) for field in ("page", "page_size", "total", "total_pages"))
        if not (_integer(page, 1) and _integer(size, 1, 100) and _integer(total) and _integer(count)) or page != query.get("page", 1) or size != maximum:
            raise RuntimeError("Invalid Wiki pagination")
        if len(pages) != max(0, min(size, total - (page - 1) * size)) or count != (total + size - 1) // size:
            raise RuntimeError("Inconsistent Wiki pagination")
        if len({item["slug"] for item in pages}) != len(pages):
            raise RuntimeError("Repeated Wiki page")
        if query.get("status") and any(item["status"] != query["status"] for item in pages):
            raise RuntimeError("Wiki page status filter was not honored")
        return {"pages": pages, "total": total, "page": page, "page_size": size, "total_pages": count}
    if action == "folders_list":
        parent = query.get("parent_id", "")
        if raw.get("parent_id", "") != parent:
            raise PermissionError("Wiki response does not match requested directory")
        folders = [_folder(row, tenant, kb) for row in _rows(raw.get("folders"))]
        if any(row["parent_id"] != parent for row in folders):
            raise PermissionError("Wiki directory has unbound children")
        return {"parent_id": parent, "folders": folders}
    if action == "stats":
        return _stats(raw, tenant, kb)
    if action == "graph":
        nodes = [_fields(row, "title page_type link_count") | {"slug": wiki_slug(row.get("slug"))} for row in _rows(raw.get("nodes"), 200)]
        seen = {node["slug"] for node in nodes}
        edges = [_fields(row, "source target") for row in _rows(raw.get("edges"), 10000) if isinstance(row.get("source"), str) and isinstance(row.get("target"), str) and row["source"] in seen and row["target"] in seen]
        return {"nodes": nodes, "edges": edges, "meta": _fields(raw.get("meta"), "mode total returned truncated center depth")}
    if action == "revisions":
        if "version" in query:
            version = _page(raw, tenant, kb, slug=ids["slug"], detail=True, revision=True)
            if version["version"] != query["version"]:
                raise PermissionError("Wiki response does not match requested version")
            return version
        return _fields(raw, "total current_version") | {
            "revisions": [_page(row, tenant, kb, slug=ids["slug"], revision=True) for row in _rows(raw.get("revisions"), 200)],
        }
    if action == "lint":
        if raw.get("knowledge_base_id") != kb:
            raise PermissionError("Wiki lint is outside the requested library")
        return _fields(raw, "knowledge_base_id health_score summary") | {
            "issues": [_fields(row, "type severity page_slug target_slug description auto_fixable") for row in _rows(raw.get("issues"))],
        }
    if action == "auto_fix":
        return _fields(raw, "fixed") | {"submitted": True}
    return {"submitted": True}


class WeKnoraWiki(WeKnoraAdministration):
    async def execute(self, action, *, kb, slug=None, folder=None, issue=None, data=None, params=None):
        if not isinstance(action, str) or action not in _ROUTES:
            raise ValueError("Unknown Wiki action")
        method, suffix, target = _ROUTES[action]
        values = {name: value for name, value in (("slug", slug), ("folder", folder), ("issue", issue)) if value is not None}
        if set(values) != ({target} if target else set()):
            raise ValueError("Invalid Wiki route scope")
        kb = wiki_id(kb)
        if target == "slug":
            wiki_slug(slug)
            suffix = suffix.format(slug="/".join(quote(part, safe="") for part in slug.split("/")))
        elif target:
            suffix = suffix.format(**{target: wiki_id(values[target])})
        query, payload = _query(action, params), _body(action, data)
        key = _key(self._read_ref if method == "GET" else self._write_ref)
        held = {key}
        if method != "GET":
            read_key = _key(self._read_ref)
            if key == read_key:
                raise ManagementCredentialUnavailable("Distinct Wiki credentials are required")
            held.add(read_key)
        try:
            client = await asyncio.to_thread(
                httpx.AsyncClient,
                base_url=self._base_url,
                headers={"X-API-Key": key, "X-Tenant-ID": self._tenant},
                follow_redirects=False,
                trust_env=False,
                timeout=20,
                transport=self._transport,
            )
            opts = {"params": query}
            if payload is not None:
                opts["json"] = payload
            async with client, client.stream(method, f"/api/v1/knowledgebase/{kb}/wiki{suffix}", **opts) as response:
                status = response.status_code
                if status in {401, 403}:
                    raise PermissionError("Wiki provider denied access")
                if status == 404:
                    raise FileNotFoundError("Wiki provider resource unavailable")
                if status == 409:
                    raise FileExistsError("Wiki provider reports a resource conflict")
                if status in {400, 422}:
                    raise ValueError("Wiki provider rejected the request")
                if status == 204 and method == "DELETE":
                    return {"deleted": True}
                if status not in {200, 201, 202}:
                    raise RuntimeError("Wiki provider operation failed")
                raw = await _bounded_json(response)
        except (httpx.HTTPError, UnicodeError, json.JSONDecodeError, RecursionError):
            raise RuntimeError("Wiki provider response unavailable") from None
        projected = _project(action, raw, self._tenant, kb, values, query, payload)
        cleaned = clean_output(projected, held)
        if isinstance(projected.get("content"), str) and cleaned.get("content") != projected["content"]:
            cleaned["_content_redacted"] = True
        return cleaned
