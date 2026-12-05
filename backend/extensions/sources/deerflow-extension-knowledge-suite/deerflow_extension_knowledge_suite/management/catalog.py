"""Read-only WeKnora v0.8.3 catalog client. No management key fallback."""

import asyncio
import json
import os
import re
import unicodedata
from datetime import UTC, datetime

import httpx

from ._document_tags import project_document_tags
from .contracts import ManagementCredentialUnavailable
from .weknora import resource_id

_CARD_TIMESTAMP = re.compile(
    r"(?P<clock>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.(?P<fraction>[0-9]{1,9}))?(?P<zone>Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _card_description(value, secrets):
    if not isinstance(value, str) or len(value) > 2000 or any(secret and secret in value for secret in secrets):
        return None
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if any(char not in "\n\t" and unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value):
        return None
    return value


def _card_timestamp(value):
    if not isinstance(value, str) or len(value) > 35:
        return None
    match = _CARD_TIMESTAMP.fullmatch(value)
    if not match or match["zone"] == "-00:00":
        return None
    try:
        moment = datetime.fromisoformat(match["clock"] + match["zone"]).astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    fraction = (match["fraction"] or "").rstrip("0")
    timestamp = moment.isoformat(timespec="seconds").removesuffix("+00:00")
    if timestamp == "0001-01-01T00:00:00" and not fraction:
        return None  # Go's zero time means no recorded timestamp.
    # Go timestamps carry up to nanoseconds; date formatting uses the first
    # whole seconds and preserves the source fraction without rounding.
    return timestamp + ("." + fraction if fraction else "") + "Z"


class WeKnoraCatalog:
    def __init__(self, *, transport=None):
        self.transport = transport

    async def _get(self, connection, path, *, params=None):
        key = os.getenv(connection.read_api_key_env, "").strip()
        if not key or not key.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in key):
            raise ManagementCredentialUnavailable("Catalog credential is unavailable")
        try:
            client = await asyncio.to_thread(
                httpx.AsyncClient,
                base_url=str(connection.base_url).rstrip("/"),
                headers={"X-API-Key": key, "X-Tenant-ID": connection.tenant_id},
                timeout=15,
                follow_redirects=False,
                trust_env=False,
                transport=self.transport,
            )
            async with client, client.stream("GET", path, params=params) as response:
                if response.status_code in {401, 403}:
                    raise PermissionError("Catalog access denied by provider")
                if response.status_code == 404:
                    raise FileNotFoundError("Provider resource unavailable")
                if response.status_code != 200:
                    raise RuntimeError("Catalog request failed")
                payload = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(payload) + len(chunk) > 4 * 1024 * 1024:
                        raise RuntimeError("Catalog response is too large")
                    payload.extend(chunk)
            data = json.loads(payload)
        except (httpx.HTTPError, ValueError) as exc:
            raise RuntimeError(f"Invalid catalog response ({type(exc).__name__})") from None
        if not isinstance(data, dict) or data.get("success") is not True or not isinstance(data.get("data"), list):
            raise RuntimeError("Invalid catalog envelope")
        return data, key

    @staticmethod
    def _title(value, key):
        return value[:300] if isinstance(value, str) and value.strip() and key not in value else ""

    @staticmethod
    def _resource_id(value, key):
        try:
            if not isinstance(value, str) or key in value:
                raise ValueError
            return resource_id(value)
        except ValueError:
            raise RuntimeError("Invalid provider resource identity") from None

    async def libraries(self, connection, *, include_card_metadata: bool = False):
        payload, key = await self._get(connection, "/api/v1/knowledge-bases")
        if len(payload["data"]) > 1000:
            raise RuntimeError("Catalog response has too many entries")
        # Display is opt-in. Search and authorization use the default and
        # never read the management environment or optional card fields.
        manager = ""
        if include_card_metadata:
            management_ref = getattr(connection, "api_key_env", None)
            # Redaction only; the preceding outbound request always used R.
            if isinstance(management_ref, str) and management_ref:
                manager = os.getenv(management_ref, "").strip()
        items = []
        for row in payload["data"]:
            if not isinstance(row, dict):
                raise RuntimeError("Invalid catalog entry")
            if str(row.get("tenant_id")) != connection.tenant_id:
                continue
            item = {"id": self._resource_id(row.get("id"), key), "title": self._title(row.get("name"), key)}
            if include_card_metadata:
                description = _card_description(row.get("description"), (key, manager))
                if description is not None:
                    item["description"] = description
                count = row.get("knowledge_count")
                # The provider fills this field for document bases only.
                # Omit other types and never display a rounded browser count.
                if row.get("type") in (None, "document") and type(count) is int and 0 <= count < 2**53:
                    item["document_count"] = count
                if (updated_at := _card_timestamp(row.get("updated_at"))) is not None:
                    item["updated_at"] = updated_at
            items.append(item)
        return {"items": items}

    async def documents(self, connection, base: str, *, page: int, page_size: int):
        payload, key = await self._get(
            connection,
            f"/api/v1/knowledge-bases/{resource_id(base)}/knowledge",
            params={"page": page, "page_size": page_size},
        )
        total = payload.get("total")
        if type(total) is not int or total < 0 or payload.get("page") != page or payload.get("page_size") != page_size or len(payload["data"]) > page_size:
            raise RuntimeError("Invalid catalog pagination")
        items = []
        for row in payload["data"]:
            if not isinstance(row, dict) or row.get("knowledge_base_id") != base or str(row.get("tenant_id")) != connection.tenant_id:
                raise RuntimeError("Catalog response crosses knowledge base scope")
            status = row.get("parse_status")
            allowed = {"pending", "unprocessed", "processing", "parsing", "finalizing", "completed", "failed", "cancelled"}
            items.append(
                {
                    "id": self._resource_id(row.get("id"), key),
                    "title": self._title(row.get("title") or row.get("file_name"), key),
                    "status": status if isinstance(status, str) and status in allowed and key not in status else "unknown",
                    **project_document_tags(row, tenant_id=connection.tenant_id, knowledge_base_id=base, secret=key),
                }
            )
        return {"page": page, "page_size": page_size, "total": total, "items": items}
