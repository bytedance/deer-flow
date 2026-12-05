"""Request-scoped WeKnora bindings, library directory and document selection."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from deerflow.knowledge import KnowledgeRequestContext, RetrievalCatalogPage

from .config import Space, native_id

if TYPE_CHECKING:
    from deerflow_extension_knowledge_suite.platform.models import Connection

_PLATFORM_DSN_ENV = "KNOWLEDGE_PLATFORM_DATABASE_URL"


@dataclass(frozen=True)
class _Binding:
    space: Space
    key: str = field(repr=False)
    connection_id: str | None = None

    def text(self, value: object, limit: int) -> str:
        return value.replace(self.key, "[REDACTED]").strip()[:limit] if isinstance(value, str) else ""


@dataclass(frozen=True)
class _Dataset:
    binding: _Binding
    native_id: str
    name: str
    wiki_enabled: bool = False

    @property
    def id(self) -> str:
        # Recomputed from authorized catalogs; no reverse-map database, truncation,
        # key material or ambiguous concatenation. Key rotation preserves IDs.
        identity = [str(self.binding.space.base_url).rstrip("/"), self.binding.space.tenant_id, self.native_id]
        return "wk1_" + hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def _items(data: object) -> list[dict[str, Any]]:
    # Go nil slices are encoded as null, including an empty search result.
    if data is None:
        return []
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise RuntimeError("Invalid WeKnora list response")
    return data


def _authenticated(context: KnowledgeRequestContext) -> bool:
    user = context.user_id
    return bool(user) and user == user.strip() and getattr(context, "authenticated_user_id", None) == user


def _read_key(variable: str) -> str:
    key = os.getenv(variable, "").strip()
    if not key or not key.isascii() or any(ord(char) < 33 or ord(char) == 127 for char in key):
        raise RuntimeError("WeKnora API key environment variable is missing or invalid")
    return key


def _platform_connections() -> tuple[Connection, ...]:
    # Load the optional sibling only in the explicitly configured mode.
    try:
        from psycopg import Error

        from deerflow_extension_knowledge_suite.platform.postgres import StorageUnavailable
        from deerflow_extension_knowledge_suite.platform.store import Store
    except ImportError:
        raise RuntimeError("WeKnora platform catalog dependencies are not installed") from None
    dsn = os.getenv(_PLATFORM_DSN_ENV, "").strip()
    if not dsn:
        raise RuntimeError("KNOWLEDGE_PLATFORM_DATABASE_URL is required for WeKnora platform catalog")
    try:
        return Store(dsn).tenant_connections()
    except PermissionError:
        raise PermissionError("WeKnora tenant catalog is not enabled") from None
    except (Error, StorageUnavailable, ValueError):
        # Database connection errors must never reveal the DSN or credentials.
        raise RuntimeError("WeKnora tenant catalog is unavailable") from None


def _searchable(document: dict[str, Any]) -> bool:
    return document.get("parse_status") in {"completed", "finalizing"} and document.get("enable_status") == "enabled"


def _pagination(page: int, page_size: int) -> None:
    if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 100:
        raise ValueError("Invalid catalog pagination")


class Catalog:
    def _bindings(self, context: KnowledgeRequestContext) -> list[_Binding]:
        bindings = []
        for space in self.settings.spaces:
            if space.access_mode == "users":
                user_allowed = context.user_id in (space.user_ids or ())
            else:
                # Older harness contexts lack this field; deny shared access instead of raising AttributeError.
                user_allowed = _authenticated(context)
            if not user_allowed or (space.agent_names is not None and context.agent_name not in space.agent_names):
                continue
            bindings.append(_Binding(space, _read_key(space.api_key_env)))
        if not bindings:
            raise PermissionError("No WeKnora space is bound to this user and executing agent")
        return bindings

    async def _platform_datasets(self, context: KnowledgeRequestContext) -> dict[str, _Dataset]:
        if not _authenticated(context):
            raise PermissionError("WeKnora tenant retrieval requires a verified DeerFlow user")
        connections = await asyncio.to_thread(_platform_connections)
        try:
            from deerflow_extension_knowledge_suite.management.catalog import WeKnoraCatalog
        except ImportError:
            raise RuntimeError("WeKnora platform catalog dependencies are not installed") from None
        catalog = WeKnoraCatalog(transport=self._transport)
        result: dict[str, _Dataset] = {}
        for connection in connections:
            space = Space(
                base_url=connection.base_url,
                tenant_id=connection.tenant_id,
                api_key_env=connection.read_api_key_env,
                access_mode="authenticated",
            )
            binding = _Binding(space, _read_key(space.api_key_env), connection.id)
            # The same exact-tenant filter used by Knowledge Center. Never use
            # the management key or the legacy, statically configured catalog.
            library = await catalog.libraries(connection)
            for base in library["items"]:
                dataset = _Dataset(binding, native_id(base["id"]), binding.text(base["title"], 500) or "Unnamed knowledge base")
                if dataset.id in result:
                    raise RuntimeError("Duplicate WeKnora knowledge base")
                result[dataset.id] = dataset
        return result

    async def _datasets(self, context: KnowledgeRequestContext) -> dict[str, _Dataset]:
        if self.settings.use_platform_catalog:
            return await self._platform_datasets(context)
        result: dict[str, _Dataset] = {}
        for binding in self._bindings(context):
            payload = await self._request(binding, "GET", "/api/v1/knowledge-bases")
            bases = _items(payload["data"])
            allowed = binding.space.knowledge_base_ids
            found = {native_id(base.get("id")) for base in bases}
            if allowed is not None and not set(allowed) <= found:
                raise PermissionError("A configured WeKnora knowledge base is unavailable")
            for base in bases:
                base_id = native_id(base.get("id"))
                if allowed is not None and base_id not in allowed:
                    continue
                base_capabilities = base.get("capabilities")
                wiki_enabled = isinstance(base_capabilities, dict) and base_capabilities.get("wiki") is True
                dataset = _Dataset(binding, base_id, binding.text(base.get("name"), 500) or "Unnamed knowledge base", wiki_enabled)
                if dataset.id in result:
                    raise RuntimeError("Duplicate WeKnora knowledge base")
                result[dataset.id] = dataset
                if len(result) > 100:
                    raise RuntimeError("Bind at most 100 knowledge bases using knowledge_base_ids")
        return result

    async def catalog(self, *, context: KnowledgeRequestContext, page: int, page_size: int, search: str) -> RetrievalCatalogPage:
        _pagination(page, page_size)
        datasets = await self._datasets(context)
        items = [{"id": ds.id, "name": ds.name, "selectable": True} for ds in datasets.values() if search.strip().casefold() in ds.name.casefold()]
        start = (page - 1) * page_size
        return RetrievalCatalogPage(items=items[start : start + page_size], total=len(items), page=page, page_size=page_size)

    def _document_in_dataset(self, document: dict[str, Any], dataset: _Dataset) -> bool:
        if document.get("knowledge_base_id") != dataset.native_id:
            return False
        return not self.settings.use_platform_catalog or str(document.get("tenant_id")) == dataset.binding.space.tenant_id

    async def documents(self, dataset_id: str, *, context: KnowledgeRequestContext, page: int, page_size: int, search: str) -> RetrievalCatalogPage:
        _pagination(page, page_size)
        datasets = await self._datasets(context)
        if dataset_id not in datasets:
            raise PermissionError("Selected WeKnora knowledge base is unavailable")
        ds = datasets[dataset_id]
        payload = await self._request(ds.binding, "GET", f"/api/v1/knowledge-bases/{ds.native_id}/knowledge", params={"page": page, "page_size": page_size, "keyword": search})
        items = []
        for doc in _items(payload["data"]):
            if not self._document_in_dataset(doc, ds):
                raise PermissionError("WeKnora returned a document outside the requested base")
            items.append({"id": native_id(doc.get("id")), "name": ds.binding.text(doc.get("title") or doc.get("file_name"), 500) or "Unnamed document", "selectable": _searchable(doc)})
        total = payload.get("total")
        if type(total) is not int or total < 0:
            raise RuntimeError("Invalid WeKnora document total")
        return RetrievalCatalogPage(items=items, total=total, page=page, page_size=page_size)

    async def _document(self, ds: _Dataset, document_id: str) -> dict[str, Any]:
        payload = await self._request(ds.binding, "GET", f"/api/v1/knowledge/{native_id(document_id)}")
        doc = payload["data"]
        if not isinstance(doc, dict):
            raise RuntimeError("Invalid WeKnora document response")
        if doc.get("id") != document_id or not self._document_in_dataset(doc, ds) or not _searchable(doc):
            raise PermissionError("Selected WeKnora document is unavailable or not searchable")
        return doc
