"""Bound document, tag and processing projections; no raw upstream proxy."""

from .scope import native_id, require_identity, upstream_items, upstream_object

_DOCUMENT_FIELDS = {
    "id",
    "knowledge_base_id",
    "tenant_id",
    "type",
    "title",
    "file_name",
    "description",
    "parse_status",
    "enable_status",
    "created_at",
    "updated_at",
    "processed_at",
    "tags",
    "tag_id",
    "tag_ids",
    "file_type",
    "file_size",
    "source",
    "summary_status",
    "last_activity_at",
}


class Documents:
    async def filtered_documents(self, principal, space, resource, params):
        if space != "tenant":
            raise PermissionError("Document filters require tenant mode")
        _, item, connection, adapter = await self._library(principal, resource)
        kb = item["native_base_id"]
        if params.get("tag_ids"):
            requested = params["tag_ids"].split(",")
            if len(requested) > 32 or len(set(requested)) != len(requested):
                raise ValueError("Invalid tag filter")
            await self._check_tags(adapter, connection, kb, requested)
        return await adapter.execute("documents_list", kb=kb, params=params)

    async def _document(self, adapter, connection, kb, doc):
        return require_identity(await adapter.execute("document_get", kb=kb, doc=doc), connection, id=doc, knowledge_base_id=kb)

    async def document(self, principal, resource, doc, *, edit=False):
        _, item, connection, adapter = await self._library(principal, resource, manage=edit)
        row = await self._document(self._adapter(connection) if edit else adapter, connection, item["native_base_id"], doc)
        result = {key: value for key, value in row.items() if key in _DOCUMENT_FIELDS}
        if edit:
            if isinstance(row.get("custom_metadata"), dict):
                result["custom_metadata"] = row["custom_metadata"]
            metadata = row.get("metadata")
            if row.get("type") == "manual" and isinstance(metadata, dict):
                if metadata.get("content_editable") is False:
                    result["metadata"] = {"content_editable": False, "content_preview": metadata["content_preview"]}
                elif isinstance(metadata.get("content"), str):
                    result["metadata"] = {"content": metadata["content"]}
                if "metadata" in result and metadata.get("status") in {"draft", "publish"}:
                    result["metadata"]["status"] = metadata["status"]
        return result

    async def document_stages(self, principal, resource, doc, attempt):
        _, item, connection, _ = await self._library(principal, resource, manage=True)
        kb = item["native_base_id"]
        # Administrative UI, but these are read operations so keep using R.
        adapter = self._adapter(connection)
        await self._document(adapter, connection, kb, doc)
        return await adapter.execute("document_stages", kb=kb, doc=doc, params={"attempt": attempt} if attempt is not None else None)

    async def document_change(self, principal, resource, doc, action, body=None):
        revision, item, connection, adapter = await self._library(principal, resource, manage=True)
        kb = item["native_base_id"]
        row = await self._document(adapter, connection, kb, doc)
        payload = None if body is None else body.model_dump(exclude_unset=True)
        if action == "document_update_manual":
            if row.get("type") != "manual":
                raise ValueError("Only a manual document has editable source content")
            metadata = row.get("metadata")
            # Reject content writes from stale clients whose edit baseline was a preview.
            if isinstance(metadata, dict) and metadata.get("content_editable") is False:
                raise ValueError("The stored Markdown exceeds the editing limit")
            if "status" not in payload:
                # An omitted state defaults to draft upstream and disables the index.
                if not isinstance(metadata, dict) or metadata.get("status") not in {"draft", "publish"}:
                    raise ValueError("Cannot preserve current document publication state")
                payload["status"] = metadata["status"]
        if action == "document_tags_update":
            await self._check_tags(adapter, connection, kb, payload["tag_ids"])
            payload = {"kb_id": kb, "updates": {doc: payload["tag_ids"]}}
        await self._check_revision(principal, revision, connection)
        await adapter.execute(action, kb=kb, doc=doc, data=payload)
        return {"document_id": doc, "submitted": True}

    async def _tag_rows(self, adapter, connection, kb):
        rows = upstream_items(await adapter.execute("tag_list", kb=kb))
        by_id = {}
        for row in rows:
            require_identity(row, connection, knowledge_base_id=kb)
            key = native_id(row.get("id"))
            if key in by_id:
                raise RuntimeError("Duplicate tag identity")
            by_id[key] = row
        return by_id

    async def _check_tags(self, adapter, connection, kb, ids):
        if ids:
            existing = await self._tag_rows(adapter, connection, kb)
            if not {native_id(tag) for tag in ids} <= set(existing):
                raise PermissionError("Tag outside the admitted library")

    async def tags(self, principal, resource):
        _, item, connection, adapter = await self._library(principal, resource)
        return {"items": list((await self._tag_rows(adapter, connection, item["native_base_id"])).values())}

    async def tag_change(self, principal, resource, action, tag=None, body=None):
        revision, item, connection, adapter = await self._library(principal, resource, manage=True)
        kb = item["native_base_id"]
        if tag is not None:
            existing = await self._tag_rows(adapter, connection, kb)
            if tag not in existing:
                raise FileNotFoundError("Tag not admitted")
            if action == "tag_delete":
                # Upstream delete normally only removes unused tags. Refuse to
                # send it if the binding accounting is missing or indicates use.
                row = existing[tag]
                if any(type(row.get(field)) is not int for field in ("knowledge_count", "chunk_count")):
                    raise ValueError("Cannot verify existing tag references")
                if row["knowledge_count"] or row["chunk_count"]:
                    raise ValueError("Remove document or FAQ references before deleting the tag")
        await self._check_revision(principal, revision, connection)
        payload = None if body is None else body.model_dump(exclude_unset=True)
        result = await adapter.execute(action, kb=kb, tag=tag, data=payload)
        if action == "tag_delete":
            return {"deleted": True}
        result = upstream_object(result)
        return require_identity(result, connection, knowledge_base_id=kb, **({"id": tag} if tag else {}))
