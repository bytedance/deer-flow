"""Bounded skills.sh snapshot retrieval without installation or code execution."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

import httpx
from deerflow_extension_api import SkillSourceFile, SkillSourceProviderError, SkillSourceRef, SkillSourceSnapshot

_API_BASE = "https://skills.sh/api/v1/skills"
_SITE_BASE = "https://skills.sh"
_CONNECT_TIMEOUT_SECONDS = 3.0
_TOTAL_TIMEOUT_SECONDS = 15.0
_RESPONSE_MAX_BYTES = 12 * 1024 * 1024


def _unusable(message: str) -> SkillSourceProviderError:
    return SkillSourceProviderError(422, "skill_source_snapshot_unusable", message)


def _valid_retry_after(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return value
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if isinstance(parsed, datetime) and parsed.tzinfo is not None else None


def _quoted_parts(reference: SkillSourceRef) -> tuple[str, ...]:
    return tuple(quote(part, safe="") for part in (*reference.source.split("/"), reference.slug))


def _api_url(reference: SkillSourceRef) -> str:
    return "/".join((_API_BASE, *_quoted_parts(reference)))


def _source_url(reference: SkillSourceRef) -> str:
    return "/".join((_SITE_BASE, *_quoted_parts(reference)))


def _parse_snapshot(reference: SkillSourceRef, payload: Any) -> tuple[list[SkillSourceFile], str | None]:
    if not isinstance(payload, dict):
        raise _unusable("The skills.sh response must be a JSON object.")
    response_source = payload.get("source")
    response_slug = payload.get("slug")
    response_id = payload.get("id")
    if not all(isinstance(value, str) for value in (response_source, response_slug, response_id)):
        raise _unusable("The skills.sh response has no valid source identity.")
    id_source, separator, id_slug = response_id.rpartition("/")
    if response_source.casefold() != reference.source or response_slug != reference.slug or not separator or id_source.casefold() != reference.source or id_slug != reference.slug:
        raise _unusable("The skills.sh response source identity does not match the request.")

    upstream_hash = payload.get("hash")
    if upstream_hash is not None and not isinstance(upstream_hash, str):
        raise _unusable("The skills.sh response hash must be a string or null.")
    raw_files = payload.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise _unusable("The skills.sh snapshot has no usable text files; upload a .skill archive instead.")

    files: list[SkillSourceFile] = []
    for entry in raw_files:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or not isinstance(entry.get("contents"), str):
            raise _unusable("Every skills.sh file must contain string path and contents fields.")
        try:
            content = entry["contents"].encode("utf-8")
            entry["path"].encode("utf-8")
        except UnicodeEncodeError as exc:
            raise _unusable("Source paths and file contents must be valid UTF-8 text.") from exc
        files.append(SkillSourceFile(path=entry["path"], content=content))
    return files, upstream_hash


class SkillsShProvider:
    """Fetch source bytes from skills.sh; the host owns all install policy."""

    def is_available(self) -> bool:
        return bool((os.environ.get("VERCEL_OIDC_TOKEN") or "").strip())

    async def fetch_snapshot(self, reference: SkillSourceRef) -> SkillSourceSnapshot:
        token = (os.environ.get("VERCEL_OIDC_TOKEN") or "").strip()
        if not token:
            raise SkillSourceProviderError(503, "skill_source_not_configured", "This deployment does not have skills.sh credentials.")

        timeout = httpx.Timeout(_TOTAL_TIMEOUT_SECONDS, connect=_CONNECT_TIMEOUT_SECONDS)
        try:
            async with asyncio.timeout(_TOTAL_TIMEOUT_SECONDS):
                # TLS trust initialization is synchronous in HTTPX.
                client = await asyncio.to_thread(httpx.AsyncClient, timeout=timeout, trust_env=False, follow_redirects=False)
                async with client:
                    async with client.stream(
                        "GET",
                        _api_url(reference),
                        headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "Accept-Encoding": "identity"},
                    ) as response:
                        if response.status_code in (401, 403):
                            raise SkillSourceProviderError(503, "skill_source_auth_failed", "skills.sh authentication failed; check the Vercel OIDC credential source and expiry.")
                        if response.status_code == 404:
                            raise SkillSourceProviderError(404, "skill_source_not_found", "The requested skill source was not found.")
                        if response.status_code == 429:
                            raise SkillSourceProviderError(
                                429,
                                "skill_source_rate_limited",
                                "skills.sh rate limited the request; try again later.",
                                retry_after=_valid_retry_after(response.headers.get("retry-after")),
                            )
                        if response.status_code != 200:
                            raise SkillSourceProviderError(503, "skill_source_unavailable", "skills.sh is unavailable; try again later.")
                        chunks: list[bytes] = []
                        size = 0
                        async for chunk in response.aiter_bytes():
                            size += len(chunk)
                            if size > _RESPONSE_MAX_BYTES:
                                raise _unusable("The skills.sh JSON response exceeds the 12 MiB limit.")
                            chunks.append(chunk)
        except SkillSourceProviderError:
            raise
        except (TimeoutError, httpx.TimeoutException, httpx.RequestError) as exc:
            raise SkillSourceProviderError(503, "skill_source_unavailable", "skills.sh is unavailable; try again later.") from exc

        try:
            payload = await asyncio.to_thread(json.loads, b"".join(chunks))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _unusable("The skills.sh response is not valid UTF-8 JSON.") from exc
        files, upstream_hash = _parse_snapshot(reference, payload)
        return SkillSourceSnapshot(reference=reference, source_url=_source_url(reference), files=files, upstream_hash=upstream_hash)
