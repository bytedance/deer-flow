"""Read-only parsed document segments."""

from . import _key
from ._validation import _display_text, _identity, _numeric


class DocumentChunks:
    async def _read_document(self, kb, document):
        value = await self.execute("document_get", kb=kb, doc=document)
        if str(value.get("tenant_id")) != self._tenant or value.get("id") != document or value.get("knowledge_base_id") != kb:
            raise PermissionError("Document is outside the authorized preview")

    def _display_chunk(self, row, *, kb, document, chunk=None):
        if not isinstance(row, dict):
            raise RuntimeError("Invalid parsed text result")
        if str(row.get("tenant_id")) != self._tenant or row.get("knowledge_base_id") != kb or row.get("knowledge_id") != document:
            raise PermissionError("Chunk is outside the authorized preview")
        if row.get("chunk_type") != "text":
            raise FileNotFoundError("Parsed text chunk is unavailable")
        try:
            identity = _identity(row.get("id"))
        except ValueError:
            raise RuntimeError("Invalid provider chunk identity") from None
        if chunk is not None and identity != chunk:
            raise PermissionError("Chunk is outside the authorized preview")
        # Only the R secret is visible on read-only paths.
        key = _key(self._read_ref)
        if key in identity:
            raise RuntimeError("Invalid provider chunk identity")
        result = {"id": identity, "content": _display_text(row.get("content"), (key,), 12_000)}
        if _numeric(row.get("chunk_index"), int, 0, 1_000_000):
            result["chunk_index"] = row["chunk_index"]
        if type(row.get("is_enabled")) is bool:
            result["is_enabled"] = row["is_enabled"]
        return result

    async def list_chunks(self, kb, document, *, page, page_size):
        kb, document = _identity(kb), _identity(document)
        if not _numeric(page, int, 1, 10_000) or not _numeric(page_size, int, 1, 50):
            raise ValueError("Invalid preview pagination")
        await self._read_document(kb, document)
        result = await self._wire("GET", f"/api/v1/chunks/{document}", mode="read", params={"page": page, "page_size": page_size, "chunk_type": "text"})
        rows, total = result.get("data"), result.get("total")
        if (
            not isinstance(rows, list)
            or not _numeric(total, int, 0, 2**53 - 1)
            or not _numeric(result.get("page"), int, page, page)
            or not _numeric(result.get("page_size"), int, page_size, page_size)
            or len(rows) > page_size
            or len(rows) > total
        ):
            raise RuntimeError("Invalid parsed text pagination")
        items = [self._display_chunk(row, kb=kb, document=document) for row in rows]
        if len({item["id"] for item in items}) != len(items):
            raise RuntimeError("Duplicate parsed text identity")
        return {"items": items, "page": page, "page_size": page_size, "total": total}

    async def chunk(self, kb, document, chunk):
        kb, document, chunk = _identity(kb), _identity(document), _identity(chunk)
        await self._read_document(kb, document)
        result = await self._wire("GET", f"/api/v1/chunks/by-id/{chunk}", mode="read")
        return self._display_chunk(result.get("data"), kb=kb, document=document, chunk=chunk)
