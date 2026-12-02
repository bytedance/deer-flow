"""Provider-neutral source snapshots and install-compatible host preflight."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import posixpath
import re
import shutil
import tempfile
import time
import zipfile
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from deerflow_extension_api import SkillSourceFile, SkillSourceProvider, SkillSourceProviderError, SkillSourceRef, SkillSourceSnapshot

from deerflow.skills.installer import (
    SkillSecurityScanError,
    resolve_and_validate_skill_dir,
    safe_extract_skill_archive,
    scan_archive_preflight_or_raise,
)
from deerflow.skills.security_static_scanner import StaticScanBlockedError, StaticScannerError, enforce_static_scan

SOURCE_FILE_COUNT_LIMIT = 256
SOURCE_FILE_BYTES_LIMIT = 1024 * 1024
SOURCE_TOTAL_BYTES_LIMIT = 8 * 1024 * 1024
SOURCE_ARCHIVE_BYTES_LIMIT = 10 * 1024 * 1024
_SOURCE_REQUESTS_PER_USER_PER_MINUTE = 20
_SOURCE_MAX_CONCURRENT_REQUESTS = 4
_SOURCE_WINDOW_SECONDS = 60.0
_OWNER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
_REPO_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
_SKILL_RE = re.compile(r"[A-Za-z0-9-]{1,64}")
_SNAPSHOT_DIGEST_RE = re.compile(r"[a-f0-9]{64}")

logger = logging.getLogger(__name__)


class SkillSourceError(Exception):
    """A source error safe to expose through the structured API envelope."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        findings: list[dict] | None = None,
        retry_after: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.findings = findings
        self.retry_after = retry_after


@dataclass(frozen=True)
class PreparedSkillSource:
    reference: SkillSourceRef
    source_url: str
    archive_path: Path
    temporary_root: Path
    snapshot_digest: str
    upstream_hash: str | None
    file_count: int
    total_bytes: int
    skill_name: str
    description: str


class _SourceRateLimiter:
    """Process-local admission control; excess work is rejected, never queued."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._active = 0
        self._requests: dict[str, deque[float]] = defaultdict(deque)
        self._last_prune = 0.0

    async def acquire(self, user_id: str) -> None:
        async with self._lock:
            now = time.monotonic()
            if now - self._last_prune >= _SOURCE_WINDOW_SECONDS:
                for existing_user, entries in list(self._requests.items()):
                    while entries and entries[0] <= now - _SOURCE_WINDOW_SECONDS:
                        entries.popleft()
                    if not entries:
                        del self._requests[existing_user]
                self._last_prune = now
            requests = self._requests[user_id]
            while requests and requests[0] <= now - _SOURCE_WINDOW_SECONDS:
                requests.popleft()
            if self._active >= _SOURCE_MAX_CONCURRENT_REQUESTS:
                raise SkillSourceError(429, "skill_source_rate_limited", "Too many concurrent source requests; try again shortly.", retry_after="1")
            if len(requests) >= _SOURCE_REQUESTS_PER_USER_PER_MINUTE:
                retry_after = max(1, int(_SOURCE_WINDOW_SECONDS - (now - requests[0]) + 0.999))
                raise SkillSourceError(429, "skill_source_rate_limited", "The per-user source request limit was exceeded; try again later.", retry_after=str(retry_after))
            self._active += 1
            requests.append(now)

    def release(self) -> None:
        # Synchronous event-loop bookkeeping cannot be interrupted in a finally.
        self._active -= 1


_source_rate_limiter = _SourceRateLimiter()


@asynccontextmanager
async def _source_request_slot(user_id: str) -> AsyncIterator[None]:
    await _source_rate_limiter.acquire(user_id)
    try:
        yield
    finally:
        _source_rate_limiter.release()


def _provider_from_extensions(extensions: Any) -> SkillSourceProvider | None:
    providers = getattr(extensions, "skill_source_providers", ())
    return providers[0][1] if providers else None


def require_skill_source_provider(extensions: Any) -> SkillSourceProvider:
    provider = _provider_from_extensions(extensions)
    if provider is None:
        raise SkillSourceError(503, "skill_source_not_configured", "This deployment does not have a skill source provider.")
    return provider


async def source_install_available(extensions: Any) -> bool:
    """Evaluate synchronous provider readiness off the request event loop."""
    provider = _provider_from_extensions(extensions)
    if provider is None:
        return False
    try:
        return bool(await asyncio.to_thread(provider.is_available))
    except Exception:
        logger.warning("Skill source provider availability check failed", exc_info=True)
        return False


def parse_skill_source(value: str) -> SkillSourceRef:
    """Parse the sole accepted source grammar without whitespace normalization."""
    if not isinstance(value, str) or not value or len(value) > 256 or not value.isascii() or ".." in value:
        raise SkillSourceError(400, "skill_source_invalid", "Source must be an ASCII owner/repo@skill identifier of at most 256 characters.")
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value):
        raise SkillSourceError(400, "skill_source_invalid", "Source must not contain whitespace or control characters.")
    if value.count("@") != 1:
        raise SkillSourceError(400, "skill_source_invalid", "Source must contain exactly one '@'.")
    repository, slug = value.split("@")
    if repository.count("/") != 1:
        raise SkillSourceError(400, "skill_source_invalid", "Source repository must have exactly one owner and repository segment.")
    owner, repo = repository.split("/")
    if not _OWNER_RE.fullmatch(owner) or not _REPO_RE.fullmatch(repo) or not _SKILL_RE.fullmatch(slug):
        raise SkillSourceError(400, "skill_source_invalid", "Source does not match the owner/repo@skill grammar.")
    return SkillSourceRef(source=f"{owner.lower()}/{repo.lower()}", slug=slug.lower())


def validate_expected_snapshot_digest(value: str) -> str:
    if not isinstance(value, str) or not _SNAPSHOT_DIGEST_RE.fullmatch(value):
        raise SkillSourceError(400, "skill_source_invalid", "expected_snapshot_digest must be exactly 64 lowercase hexadecimal characters.")
    return value


def compute_snapshot_digest(files: Sequence[SkillSourceFile]) -> str:
    """Hash an unambiguous, order-independent versioned snapshot encoding."""
    digest = hashlib.sha256()
    digest.update(b"deerflow-skill-snapshot-v1\0")
    digest.update(len(files).to_bytes(8, "big", signed=False))
    normalized_files = [(posixpath.normpath(file.path).encode("utf-8"), file.content) for file in files]
    for path, content in sorted(normalized_files, key=lambda item: item[0]):
        digest.update(len(path).to_bytes(8, "big", signed=False))
        digest.update(path)
        digest.update(len(content).to_bytes(8, "big", signed=False))
        digest.update(content)
    return digest.hexdigest()


def _snapshot_unusable(message: str, *, findings: list[dict] | None = None) -> SkillSourceError:
    return SkillSourceError(422, "skill_source_snapshot_unusable", message, findings=findings)


def _validate_snapshot(reference: SkillSourceRef, snapshot: SkillSourceSnapshot) -> tuple[list[SkillSourceFile], str | None]:
    if not isinstance(snapshot, SkillSourceSnapshot) or snapshot.reference != reference:
        raise _snapshot_unusable("The source provider returned a snapshot with mismatched identity.")
    if not isinstance(snapshot.source_url, str) or not snapshot.source_url.startswith("https://"):
        raise _snapshot_unusable("The source provider returned an invalid source URL.")
    upstream_hash = snapshot.upstream_hash
    if upstream_hash is not None and not isinstance(upstream_hash, str):
        raise _snapshot_unusable("The source snapshot hash must be a string or null.")
    raw_files = snapshot.files
    if not raw_files:
        raise _snapshot_unusable("The source snapshot has no usable text files; upload a .skill archive instead.")
    if len(raw_files) > SOURCE_FILE_COUNT_LIMIT:
        raise _snapshot_unusable(f"The source contains too many files ({len(raw_files)} > {SOURCE_FILE_COUNT_LIMIT}).")

    files: list[SkillSourceFile] = []
    total_bytes = 0
    for entry in raw_files:
        if not isinstance(entry, SkillSourceFile):
            raise _snapshot_unusable("Every source file must use the provider snapshot contract.")
        raw_path = entry.path
        if not raw_path or raw_path.endswith(("/", "\\")):
            raise _snapshot_unusable("Every source file path must name a file, not a directory.")
        if "\x00" in raw_path:
            raise _snapshot_unusable("A source file path contains a NUL character.")
        path = raw_path.replace("\\", "/")
        if path.startswith("/"):
            raise _snapshot_unusable(f"Source file path is absolute: {raw_path!r}")
        try:
            path.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise _snapshot_unusable("Source paths must be valid UTF-8 text.") from exc
        content = entry.content
        if len(content) > SOURCE_FILE_BYTES_LIMIT:
            raise _snapshot_unusable(f"Source file '{path}' exceeds the 1 MiB UTF-8 content limit.")
        total_bytes += len(content)
        if total_bytes > SOURCE_TOTAL_BYTES_LIMIT:
            raise _snapshot_unusable("The source exceeds the 8 MiB total UTF-8 content limit.")
        files.append(SkillSourceFile(path=path, content=content))
    return files, upstream_hash


def _prepare_snapshot(reference: SkillSourceRef, snapshot: SkillSourceSnapshot, *, app_config: Any) -> PreparedSkillSource:
    """Build and validate a real .skill archive using the installer's gates."""
    files, upstream_hash = _validate_snapshot(reference, snapshot)
    temporary_root = Path(tempfile.mkdtemp(prefix="deerflow-skill-source-"))
    archive_path = temporary_root / "snapshot.skill"
    extraction_root = temporary_root / "extracted"
    prepared = False
    try:
        extraction_root.mkdir()
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for file in files:
                archive.writestr(f"skill/{file.path}", file.content)
        if archive_path.stat().st_size > SOURCE_ARCHIVE_BYTES_LIMIT:
            raise ValueError("The generated .skill archive exceeds the 10 MiB limit.")

        with zipfile.ZipFile(archive_path, "r") as archive:
            scan_archive_preflight_or_raise(archive_path, app_config=app_config)
            safe_extract_skill_archive(archive, extraction_root)
        skill_dir, skill_name, description = resolve_and_validate_skill_dir(extraction_root)
        enforce_static_scan(skill_dir, skill_name=skill_name, app_config=app_config)
        result = PreparedSkillSource(
            reference=reference,
            source_url=snapshot.source_url,
            archive_path=archive_path,
            temporary_root=temporary_root,
            snapshot_digest=compute_snapshot_digest(files),
            upstream_hash=upstream_hash,
            file_count=len(files),
            total_bytes=sum(len(file.content) for file in files),
            skill_name=skill_name,
            description=description,
        )
        prepared = True
        return result
    except SkillSecurityScanError as exc:
        raise _snapshot_unusable(str(exc), findings=exc.findings) from exc
    except StaticScanBlockedError as exc:
        raise _snapshot_unusable(str(exc), findings=exc.findings) from exc
    except StaticScannerError as exc:
        raise _snapshot_unusable(f"Static security scan failed: {exc}") from exc
    except SkillSourceError:
        raise
    except (OSError, UnicodeError, ValueError, zipfile.BadZipFile) as exc:
        raise _snapshot_unusable(str(exc)) from exc
    finally:
        if not prepared:
            shutil.rmtree(temporary_root, ignore_errors=True)


def discard_prepared_source(prepared: PreparedSkillSource) -> None:
    """Best-effort cleanup which cannot replace the primary request outcome."""
    shutil.rmtree(prepared.temporary_root, ignore_errors=True)


async def prepare_skill_source(source: str, *, provider: SkillSourceProvider, user_id: str, app_config: Any) -> PreparedSkillSource:
    """Fetch, bound, and deterministically preflight one provider snapshot."""
    reference = parse_skill_source(source)
    async with _source_request_slot(user_id):
        try:
            if not await asyncio.to_thread(provider.is_available):
                raise SkillSourceProviderError(503, "skill_source_not_configured", "The skill source provider is not configured.")
            snapshot = await provider.fetch_snapshot(reference)
        except SkillSourceProviderError as error:
            raise SkillSourceError(error.status_code, error.code, error.message, retry_after=error.retry_after) from error
        except Exception as error:
            raise SkillSourceError(503, "skill_source_unavailable", "The skill source provider is unavailable; try again later.") from error
        task = asyncio.ensure_future(asyncio.to_thread(_prepare_snapshot, reference, snapshot, app_config=app_config))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError:
                    continue
            if not task.cancelled() and task.exception() is None:
                prepared = task.result()
                await asyncio.to_thread(discard_prepared_source, prepared)
            raise
