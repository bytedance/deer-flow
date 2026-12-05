"""WeKnora v0.8.3 read-only provider for DeerFlow.

API and validation approach informed by superbuzzy's feat/weknora-integration.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from deerflow.knowledge import KnowledgeCapabilities

from .catalog import Catalog, _Binding
from .config import Settings
from .search import Search

_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_DOCUMENT_CAPABILITIES = frozenset({"search", "sources", "catalog", "documents", "dataset_filter", "document_filter"})


class WeKnoraProvider(Catalog, Search):
    capabilities = KnowledgeCapabilities(operations=_DOCUMENT_CAPABILITIES | {"entries_search", "entries_dataset_filter"})

    def __init__(self, config: dict[str, Any], *, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = Settings.model_validate(config)
        self._transport = transport
        if self.settings.use_platform_catalog:
            self.capabilities = KnowledgeCapabilities(operations=_DOCUMENT_CAPABILITIES)

    async def _request(self, binding: _Binding, method: str, path: str, *, envelope: bool = True, **kwargs: Any) -> dict[str, Any]:
        # Client per request prevents tenant/credential mutation across users and
        # event loops. SSL trust loading runs off-loop. Never follow redirects
        # carrying privileged credentials.
        try:
            async with await asyncio.to_thread(
                httpx.AsyncClient,
                base_url=str(binding.space.base_url).rstrip("/"),
                headers={"X-API-Key": binding.key, "X-Tenant-ID": binding.space.tenant_id},
                timeout=self.settings.timeout,
                follow_redirects=False,
                trust_env=not self.settings.use_platform_catalog,
                transport=self._transport,
            ) as client:
                async with client.stream(method, path, **kwargs) as response:
                    if response.status_code in {401, 403}:
                        raise PermissionError("WeKnora denied resource access")
                    if response.status_code == 404:
                        raise FileNotFoundError("WeKnora resource is unavailable")
                    if response.status_code != 200:
                        raise RuntimeError("WeKnora request failed")
                    raw = bytearray()
                    async for part in response.aiter_bytes():
                        raw.extend(part)
                        if len(raw) > _MAX_RESPONSE_BYTES:
                            raise RuntimeError("WeKnora response exceeds the supported size")
                    payload = json.loads(raw)
        except (httpx.HTTPError, ValueError):
            # No raw body, URL, request headers or credential-bearing cause.
            raise RuntimeError("WeKnora request failed or returned invalid JSON") from None
        if not isinstance(payload, dict):
            raise RuntimeError("Invalid WeKnora response")
        if not envelope:
            return payload
        if payload.get("success") is not True or "data" not in payload:
            raise RuntimeError("WeKnora returned an unsuccessful response")
        return payload
