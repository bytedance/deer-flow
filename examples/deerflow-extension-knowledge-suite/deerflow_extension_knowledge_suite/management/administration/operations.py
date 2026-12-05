"""Fixed WeKnora administration operations with a shared private transport."""

import asyncio
import json
import os
from typing import Literal

import httpx

from ..contracts import ManagementCredentialUnavailable
from . import WeKnoraAdministration, _key
from .document_chunks import DocumentChunks
from .model_diagnostics import ModelDiagnostics
from .retrieval_settings import RetrievalSettings

_MAX_REPLY = 4 * 1024 * 1024


class WeKnoraOperations(DocumentChunks, RetrievalSettings, ModelDiagnostics, WeKnoraAdministration):
    async def _wire(self, method, path, *, mode: Literal["read", "manage"], params=None, payload=None, form=None):
        # Private transport, invoked only by the fixed operations exposed by this adapter.
        reference = self._read_ref if mode == "read" else self._write_ref
        key = _key(reference)
        if mode == "manage" and self._read_ref and os.getenv(self._read_ref) == key:
            raise ManagementCredentialUnavailable("Distinct WeKnora credentials are required")
        request = {"params": params} if params else {}
        if payload is not None:
            request["json"] = payload
        if form is not None:
            request["files"] = {name: (None, value) for name, value in form.items()}
        try:
            client = await asyncio.to_thread(
                httpx.AsyncClient,
                base_url=self._base_url,
                transport=self._transport,
                headers={"X-API-Key": key, "X-Tenant-ID": self._tenant},
                follow_redirects=False,
                trust_env=False,
                timeout=40,
            )
            async with client, client.stream(method, path, **request) as response:
                status = response.status_code
                if status in (401, 403):
                    raise PermissionError("WeKnora did not authorize this operation")
                if status == 404:
                    raise FileNotFoundError("WeKnora resource is unavailable")
                if status in (400, 422):
                    raise ValueError("WeKnora rejected this operation")
                if status == 409:
                    raise FileExistsError("Provider conflict; reload before retrying")
                if status != 200:
                    raise RuntimeError("WeKnora request failed; reconcile before retrying")
                buffer = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(buffer) + len(chunk) > _MAX_REPLY:
                        raise RuntimeError("WeKnora response exceeds limit")
                    buffer.extend(chunk)
                result = json.loads(buffer)
        except (httpx.HTTPError, UnicodeError, json.JSONDecodeError, RecursionError):
            # Preserve deliberate 4xx decisions, but never expose decoder or
            # network error text from the upstream response.
            raise RuntimeError("WeKnora response unavailable; reconcile before retrying") from None
        if not isinstance(result, dict) or result.get("success") is not True:
            raise RuntimeError("Invalid WeKnora response envelope")
        return result
