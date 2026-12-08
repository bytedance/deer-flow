import asyncio
import functools
import hashlib
import logging
import mimetypes
import os
import posixpath
import secrets
import stat
import tempfile
import threading
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from starlette.datastructures import MutableHeaders

from app.gateway.authz import SandboxRequestLease, require_permission, try_acquire_sandbox_for_request
from app.gateway.deps import get_run_manager
from app.gateway.internal_auth import get_trusted_internal_owner_user_id
from app.gateway.path_utils import normalize_outputs_virtual_path, resolve_outputs_confined_path, resolve_thread_virtual_path
from deerflow.authz.sandbox_authz import safe_app_config_async
from deerflow.config.paths import make_safe_user_id
from deerflow.runtime import ConflictError, ThreadOperationKind
from deerflow.runtime.user_context import get_effective_user_id
from deerflow.sandbox.sandbox_provider import get_sandbox_provider
from deerflow.utils.atomic_write import cleanup_failed_atomic_write
from deerflow.utils.file_io import await_drained
from deerflow.utils.text_detection import _is_active_content_mime_type, is_text_file_by_content
from deerflow.utils.thread_id import ThreadId

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["artifacts"])

# Active-content MIME classification (``_is_active_content_mime_type``) lives
# in ``deerflow.utils.text_detection``, shared with the project-document shelf.
MAX_SKILL_ARCHIVE_MEMBER_BYTES = 16 * 1024 * 1024
_SKILL_ARCHIVE_READ_CHUNK_SIZE = 64 * 1024
MAX_EDITABLE_ARTIFACT_BYTES = 2 * 1024 * 1024
MAX_VIEWED_IMAGE_BLOB_BYTES = 20 * 1024 * 1024
_ARTIFACT_EDIT_TEMP_PREFIX = ".artifact-edit-"
_ARTIFACT_COPY_BEFORE_STREAM = os.name == "nt"
_artifact_digest_source = threading.local()


class ArtifactUpdateRequest(BaseModel):
    content: str
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ArtifactUpdateResponse(BaseModel):
    path: str
    sha256: str
    size: int


@asynccontextmanager
async def reserve_artifact_write(request: Request, thread_id: str, *, user_id: str) -> AsyncIterator[None]:
    """Serialize an artifact edit against runs and other thread mutations."""
    run_manager = get_run_manager(request)
    async with run_manager.reserve_thread_operation(
        thread_id,
        kind=ThreadOperationKind.artifact_write,
        user_id=user_id,
    ):
        yield


def _normalize_editable_artifact_path(path: str) -> str:
    # The outputs-only rule is shared with channel attachment delivery:
    # ``normalize_outputs_virtual_path`` collapses ``..`` before its prefix check
    # and ``resolve_outputs_confined_path`` re-checks the resolved host path, so
    # neither an encoded ``..`` nor a symlink planted in ``outputs/`` can
    # redirect the edit to a sibling ``user-data/`` directory.
    virtual_path = normalize_outputs_virtual_path(path)
    if ".skill/" in virtual_path or virtual_path.endswith(".skill"):
        raise HTTPException(status_code=415, detail="Skill archives cannot be edited in the artifacts panel")
    return virtual_path


def _load_editable_artifact(actual_path: Path, path: str, expected_sha256: str) -> tuple[bytes, os.stat_result]:
    try:
        file_stat = os.lstat(actual_path)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Artifact not found: {path}") from None
    if stat.S_ISLNK(file_stat.st_mode):
        raise HTTPException(status_code=415, detail="Symlinked artifacts cannot be edited")
    if not stat.S_ISREG(file_stat.st_mode):
        raise HTTPException(status_code=400, detail=f"Path is not a file: {path}")
    if file_stat.st_size > MAX_EDITABLE_ARTIFACT_BYTES:
        raise HTTPException(status_code=413, detail="Artifact is too large to edit")

    with actual_path.open("rb") as handle:
        current = handle.read(MAX_EDITABLE_ARTIFACT_BYTES + 1)
    if len(current) > MAX_EDITABLE_ARTIFACT_BYTES:
        raise HTTPException(status_code=413, detail="Artifact is too large to edit")
    if b"\x00" in current:
        raise HTTPException(status_code=415, detail="Binary artifacts cannot be edited")
    try:
        current.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=415, detail="Only UTF-8 text artifacts can be edited") from None

    current_sha256 = hashlib.sha256(current).hexdigest()
    if current_sha256 != expected_sha256:
        raise HTTPException(status_code=412, detail="Artifact changed since it was opened")
    return current, file_stat


def _encode_artifact_update(content: str) -> bytes:
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_EDITABLE_ARTIFACT_BYTES:
        raise HTTPException(status_code=413, detail="Artifact is too large to edit")
    if b"\x00" in encoded:
        raise HTTPException(status_code=415, detail="Binary content cannot be saved as an artifact")
    return encoded


def _replace_artifact_atomically(actual_path: Path, content: bytes, file_stat: os.stat_result) -> None:
    temp_fd, temp_path_str = tempfile.mkstemp(prefix=_ARTIFACT_EDIT_TEMP_PREFIX, dir=actual_path.parent)
    temp_path = Path(temp_path_str)
    try:
        # Preserve ownership where possible and keep replacement permissions
        # scoped to the owner/group. The shared outputs directory allows a
        # mounted sandbox to reach the file without making it world-writable.
        if hasattr(os, "fchown"):
            try:
                os.fchown(temp_fd, file_stat.st_uid, file_stat.st_gid)
            except OSError:
                logger.debug("Could not preserve artifact ownership: %s", actual_path, exc_info=True)
        # Windows has no fchmod and uses ACLs rather than POSIX mode bits.
        # Keep the mkstemp permissions there; retain the existing POSIX
        # behavior on platforms that expose descriptor-based chmod.
        if hasattr(os, "fchmod"):
            os.fchmod(temp_fd, stat.S_IMODE(file_stat.st_mode) | 0o660)
        with os.fdopen(temp_fd, "wb") as handle:
            temp_fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, actual_path)
        # Invalidate the SHA-256 cache after a successful edit so the next
        # preview request computes the new digest. Edits are rare, so
        # clearing the whole 256-entry LRU costs nothing (see PR review).
        _sha256_of_file_cached.cache_clear()
    finally:
        # The helper keeps the published case silent (the temp name is already
        # gone), warns when a leftover temp cannot be removed, and never lets a
        # cleanup error replace the edit's outcome.
        cleanup_failed_atomic_write(temp_path, temp_fd if temp_fd >= 0 else None)


def _sync_artifact_to_sandbox(sandbox, virtual_path: str, content: bytes) -> None:
    sandbox.update_file(virtual_path, content)


async def _commit_artifact_update(
    *,
    sandbox,
    virtual_path: str,
    actual_path: Path,
    current: bytes,
    updated: bytes,
    file_stat: os.stat_result,
) -> None:
    """Keep remote/local artifact mutation ownership until commit or rollback."""
    try:
        if sandbox is not None:
            await asyncio.to_thread(_sync_artifact_to_sandbox, sandbox, virtual_path, updated)
        await asyncio.to_thread(_replace_artifact_atomically, actual_path, updated, file_stat)
    except Exception:
        # Non-cancelled failures are logged again by the outer route handler.
        # Keep this inner log because await_drained re-raises caller cancellation
        # after consuming the drained task's exception, which would otherwise make
        # a cancelled-then-failed commit silent.
        logger.exception("Failed to commit artifact update before rollback: %s", virtual_path)
        if sandbox is not None:
            try:
                await asyncio.to_thread(_sync_artifact_to_sandbox, sandbox, virtual_path, current)
            except Exception:
                logger.exception("Failed to roll back remote artifact after artifact update failure: %s", virtual_path)
        raise


def _build_content_disposition(disposition_type: str, filename: str) -> str:
    """Build an RFC 5987 encoded Content-Disposition header value."""
    return f"{disposition_type}; filename*=UTF-8''{quote(filename)}"


def _build_attachment_headers(filename: str, extra_headers: dict[str, str] | None = None) -> dict[str, str]:
    # nosniff: a declared binary/document type must never be reinterpreted as
    # HTML — the transport-level guarantee behind unsandboxed PDF preview.
    headers = {"Content-Disposition": _build_content_disposition("attachment", filename), "X-Content-Type-Options": "nosniff"}
    if extra_headers:
        headers.update(extra_headers)
    return headers


def _slice_byte_range(content: bytes, range_header: str | None) -> tuple[bytes, int, dict[str, str]]:
    """Apply one RFC 9110 byte range to an in-memory archive member."""
    size = len(content)
    headers = {"Accept-Ranges": "bytes"}
    if range_header is None:
        return content, 200, headers

    def unsatisfied() -> HTTPException:
        return HTTPException(
            status_code=416,
            detail="Requested range is not satisfiable",
            headers={"Accept-Ranges": "bytes", "Content-Range": f"bytes */{size}"},
        )

    if not range_header.startswith("bytes=") or "," in range_header:
        raise unsatisfied()
    range_spec = range_header.removeprefix("bytes=")
    if "-" not in range_spec:
        raise unsatisfied()
    start_text, end_text = range_spec.split("-", 1)
    try:
        if start_text:
            start = int(start_text)
            end = size - 1 if not end_text else min(int(end_text), size - 1)
        else:
            suffix_length = int(end_text)
            if suffix_length <= 0:
                raise unsatisfied()
            start = max(size - suffix_length, 0)
            end = size - 1
    except ValueError as exc:
        raise unsatisfied() from exc

    if size == 0 or start < 0 or start >= size or end < start:
        raise unsatisfied()
    ranged_content = content[start : end + 1]
    headers.update(
        {
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Content-Length": str(len(ranged_content)),
        }
    )
    return ranged_content, 206, headers


def _read_skill_archive_member(zip_ref: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    """Read a .skill archive member while enforcing an uncompressed size cap."""
    if info.file_size > MAX_SKILL_ARCHIVE_MEMBER_BYTES:
        raise HTTPException(status_code=413, detail="Skill archive member is too large to preview")

    chunks: list[bytes] = []
    total_read = 0
    with zip_ref.open(info, "r") as src:
        while chunk := src.read(_SKILL_ARCHIVE_READ_CHUNK_SIZE):
            total_read += len(chunk)
            if total_read > MAX_SKILL_ARCHIVE_MEMBER_BYTES:
                raise HTTPException(status_code=413, detail="Skill archive member is too large to preview")
            chunks.append(chunk)
    return b"".join(chunks)


def _extract_file_from_skill_archive(zip_path: Path, internal_path: str) -> bytes | None:
    """Extract a file from a .skill ZIP archive.

    Args:
        zip_path: Path to the .skill file (ZIP archive).
        internal_path: Path to the file inside the archive (e.g., "SKILL.md").

    Returns:
        The file content as bytes, or None if not found.
    """
    if not zipfile.is_zipfile(zip_path):
        return None

    try:
        with zipfile.ZipFile(zip_path, "r") as zip_ref:
            # A directory entry has no content to serve. Names are normalized as the
            # installer extracts them, so "./skill-name/SKILL.md" keeps resolving.
            infos_by_name = {posixpath.normpath(info.filename.replace("\\", "/")): info for info in zip_ref.infolist() if not info.is_dir()}

            # Try direct path first
            if internal_path in infos_by_name:
                return _read_skill_archive_member(zip_ref, infos_by_name[internal_path])

            # Then exactly one top-level directory prefix (e.g., "skill-name/SKILL.md"),
            # the skill root the installer uses. A deeper entry that only shares the
            # trailing path, such as an eval fixture's SKILL.md, is a different file.
            for name, info in infos_by_name.items():
                _, separator, member_path = name.partition("/")
                if separator and member_path == internal_path:
                    return _read_skill_archive_member(zip_ref, info)

            # Not found
            return None
    except (zipfile.BadZipFile, KeyError):
        return None


def _load_skill_archive_member(actual_skill_path: Path, skill_file_path: str, internal_path: str) -> tuple[bytes, str | None]:
    """Worker-thread body for the ``.skill`` branch of ``get_artifact``.

    The ``exists`` / ``is_file`` probes, the ZIP open+extract, and the MIME
    sniff (``mimetypes`` lazily stats the system MIME database on first use) are
    blocking filesystem IO and must stay off the event loop. Raised
    ``HTTPException``s propagate through ``asyncio.to_thread`` unchanged,
    preserving status codes.
    """
    if not actual_skill_path.exists():
        raise HTTPException(status_code=404, detail=f"Skill file not found: {skill_file_path}")
    if not actual_skill_path.is_file():
        raise HTTPException(status_code=400, detail=f"Path is not a file: {skill_file_path}")
    # A trailing ".skill/" requests no member at all; report that distinctly
    # instead of as a missing member (#8500).
    if not internal_path:
        raise HTTPException(status_code=404, detail=f"No skill archive member requested: {skill_file_path}")
    # Normalize the requested member the same way as the archive's member names,
    # so "./SKILL.md" or "references//guide.md" from a direct API caller resolves
    # like the browser-collapsed path. A result of "." or one that climbs above
    # the archive root names no member.
    member_path = posixpath.normpath(internal_path.replace("\\", "/"))
    if member_path in (".", "..") or member_path.startswith("../"):
        raise HTTPException(status_code=404, detail=f"File '{internal_path}' not found in skill archive")
    content = _extract_file_from_skill_archive(actual_skill_path, member_path)
    if content is None:
        raise HTTPException(status_code=404, detail=f"File '{internal_path}' not found in skill archive")
    mime_type, _ = mimetypes.guess_type(member_path)
    return content, mime_type


def _read_artifact_payload(actual_path: Path, path: str, download: bool) -> tuple[str, str | None]:
    """Worker-thread body for the regular branch of ``get_artifact``.

    Stat probes and MIME sniffing (``mimetypes`` lazily stats the system MIME
    database on first use) are blocking filesystem IO. Returns a
    ``(kind, mime_type)`` plan the handler turns into a streamed
    ``FileResponse``. Inline text and binary previews both use FileResponse so
    clients can request a bounded byte range instead of buffering a whole file.
    """
    if not actual_path.exists():
        raise HTTPException(status_code=404, detail=f"Artifact not found: {path}")
    if not actual_path.is_file():
        raise HTTPException(status_code=400, detail=f"Path is not a file: {path}")
    mime_type, _ = mimetypes.guess_type(actual_path)
    # Active content / explicit download is streamed by FileResponse — no read here.
    if download or _is_active_content_mime_type(mime_type):
        return ("file", mime_type)
    if mime_type and mime_type.startswith("text/"):
        return ("inline_file", mime_type)
    if is_text_file_by_content(actual_path):
        return ("inline_file", mime_type or "text/plain")
    return ("inline_file", mime_type)


def _sha256_of_file(path: Path, *, pinned: tuple[BinaryIO, os.stat_result] | None = None) -> str:
    """Return the hex SHA-256 digest of *path* without loading it whole.

    Computing the digest on the Gateway lets the browser skip its own
    crypto.subtle-based hashing, which is unavailable in non-secure contexts
    (e.g. http://<lan-ip>:<port>) and otherwise breaks artifact preview +
    inline editing (see issue #4864).

    The digest is cached by path and file identity/change metadata so small ``Range``
    requests a browser issues while scrubbing/paginating a preview do not each
    re-hash a potentially huge artifact from scratch (raised in PR review).
    """
    file_stat = path.stat() if pinned is None else pinned[1]
    # Sandbox syncs and other writers can atomically replace a same-size file
    # while preserving its mtime. Identity separates those generations; ctime
    # also invalidates in-place writes where the filesystem exposes change time.
    key = (
        str(path),
        file_stat.st_dev,
        file_stat.st_ino,
        file_stat.st_ctime_ns,
        file_stat.st_mtime_ns,
        file_stat.st_size,
    )
    if pinned is None:
        return _sha256_of_file_cached(*key)

    previous = getattr(_artifact_digest_source, "pinned", None)
    _artifact_digest_source.pinned = (key, pinned[0])
    try:
        return _sha256_of_file_cached(*key)
    finally:
        _artifact_digest_source.pinned = previous


@functools.lru_cache(maxsize=256)
def _sha256_of_file_cached(path: str, device: int, inode: int, ctime_ns: int, mtime_ns: int, size: int) -> str:
    """Cached SHA-256 of *path*; metadata arguments separate file generations."""
    pinned = getattr(_artifact_digest_source, "pinned", None)
    # A nested lookup for a different file must hash its own bytes.
    if pinned is None or pinned[0] != (path, device, inode, ctime_ns, mtime_ns, size):
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    handle = pinned[1]
    previous_offset = handle.tell()
    try:
        handle.seek(0)
        return hashlib.file_digest(handle, "sha256").hexdigest()
    finally:
        handle.seek(previous_offset)


def _artifact_etag(path: Path) -> str:
    """Keep content revisions for editable files and metadata tags for large files."""
    file_stat = path.stat()
    if file_stat.st_size <= MAX_EDITABLE_ARTIFACT_BYTES:
        # Populate the shared cache only with metadata from the hashed handle.
        with path.open("rb") as handle:
            return _artifact_etag_from_handle(path, handle, os.fstat(handle.fileno()))
    return _artifact_stat_etag(file_stat)


def _artifact_stat_etag(file_stat: os.stat_result) -> str:
    # Do not read oversized artifacts just to validate a small byte range.
    # The prefix keeps this opaque validator distinct from an editable SHA-256.
    identity = f"{file_stat.st_dev}:{file_stat.st_ino}:{file_stat.st_ctime_ns}:{file_stat.st_mtime_ns}:{file_stat.st_size}"
    return f'"stat-{hashlib.sha256(identity.encode("ascii")).hexdigest()}"'


def _artifact_etag_from_handle(path: Path, handle: BinaryIO, file_stat: os.stat_result) -> str:
    """Build the validator from the same file generation the response will read."""
    if file_stat.st_size <= MAX_EDITABLE_ARTIFACT_BYTES:
        digest = _sha256_of_file(path, pinned=(handle, file_stat))
        return f'"{digest}"'
    return _artifact_stat_etag(file_stat)


def _prepare_artifact_stream(path: Path) -> tuple[BinaryIO, os.stat_result, str]:
    """Pin one file generation before response headers authorize a byte range."""
    handle = path.open("rb")
    try:
        file_stat = os.fstat(handle.fileno())
        if not stat.S_ISREG(file_stat.st_mode):
            raise RuntimeError(f"File at path {path} is not a file.")
        return handle, file_stat, _artifact_etag_from_handle(path, handle, file_stat)
    except BaseException:
        _close_artifact_handle(handle)
        raise


def _copy_artifact_ranges(handle: BinaryIO, ranges: list[tuple[int, int]]) -> BinaryIO:
    """Pack the selected ranges into a private temporary file in send order."""
    snapshot = tempfile.TemporaryFile(mode="w+b")
    try:
        for start, end in ranges:
            handle.seek(start)
            remaining = end - start
            while remaining:
                chunk = handle.read(min(1 << 20, remaining))
                if not chunk:
                    raise OSError("Artifact was truncated while preparing the response")
                snapshot.write(chunk)
                remaining -= len(chunk)
        snapshot.seek(0)
        return snapshot
    except BaseException:
        _close_artifact_handle(snapshot)
        raise


def _close_artifact_handle(handle: BinaryIO) -> None:
    try:
        handle.close()
    except OSError:
        logger.warning("Could not close artifact response handle", exc_info=True)


class _ArtifactFileResponse(FileResponse):
    """Require an ETag to authorize conditional ranges of replaceable artifacts."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._artifact_handle: BinaryIO | None = None

    async def __call__(self, scope, receive, send) -> None:
        async def prepare() -> None:
            self._artifact_handle, self.stat_result, etag = await asyncio.to_thread(_prepare_artifact_stream, Path(self.path))
            self.headers["etag"] = etag
            self.set_stat_headers(self.stat_result)

        try:
            await await_drained(prepare())
            await super().__call__(scope, receive, send)
        finally:
            if self._artifact_handle is not None:
                handle, self._artifact_handle = self._artifact_handle, None
                await await_drained(asyncio.to_thread(_close_artifact_handle, handle))

    async def _snapshot_windows_body(self, ranges: list[tuple[int, int]], send_header_only: bool) -> bool:
        if not _ARTIFACT_COPY_BEFORE_STREAM:
            return False

        source = self._artifact_handle
        assert source is not None

        async def snapshot() -> None:
            # Windows replacement needs the public handle closed. A private
            # copy also leaves the artifact's link count unchanged for ZIP.
            self._artifact_handle = None if send_header_only else await asyncio.to_thread(_copy_artifact_ranges, source, ranges)
            await asyncio.to_thread(_close_artifact_handle, source)

        await await_drained(snapshot())
        return True

    async def _handle_simple(self, send, send_header_only: bool, send_pathsend: bool) -> None:
        assert self.stat_result is not None
        await self._snapshot_windows_body([(0, self.stat_result.st_size)], send_header_only)

        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        handle = self._artifact_handle
        assert handle is not None
        await await_drained(asyncio.to_thread(handle.seek, 0))
        more_body = True
        while more_body:
            chunk = await await_drained(asyncio.to_thread(handle.read, self.chunk_size))
            more_body = len(chunk) == self.chunk_size
            await send({"type": "http.response.body", "body": chunk, "more_body": more_body})

    async def _handle_single_range(self, send, start: int, end: int, file_size: int, send_header_only: bool) -> None:
        snapshot = await self._snapshot_windows_body([(start, end)], send_header_only)

        headers = MutableHeaders(raw=list(self.raw_headers))
        headers["content-range"] = f"bytes {start}-{end - 1}/{file_size}"
        headers["content-length"] = str(end - start)
        await send({"type": "http.response.start", "status": 206, "headers": headers.raw})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        handle = self._artifact_handle
        assert handle is not None
        if not snapshot:
            await await_drained(asyncio.to_thread(handle.seek, start))
        more_body = True
        while more_body:
            chunk = await await_drained(asyncio.to_thread(handle.read, min(self.chunk_size, end - start)))
            start += len(chunk)
            more_body = len(chunk) == self.chunk_size and start < end
            await send({"type": "http.response.body", "body": chunk, "more_body": more_body})

    async def _handle_multiple_ranges(self, send, ranges: list[tuple[int, int]], file_size: int, send_header_only: bool) -> None:
        snapshot = await self._snapshot_windows_body(ranges, send_header_only)

        boundary = secrets.token_hex(13)
        content_length, header_generator = self.generate_multipart(ranges, boundary, file_size, self.headers["content-type"])
        headers = MutableHeaders(raw=list(self.raw_headers))
        headers["content-type"] = f"multipart/byteranges; boundary={boundary}"
        headers["content-length"] = str(content_length)
        await send({"type": "http.response.start", "status": 206, "headers": headers.raw})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        handle = self._artifact_handle
        assert handle is not None
        for start, end in ranges:
            await send({"type": "http.response.body", "body": header_generator(start, end), "more_body": True})
            if not snapshot:
                await await_drained(asyncio.to_thread(handle.seek, start))
            while start < end:
                chunk = await await_drained(asyncio.to_thread(handle.read, min(self.chunk_size, end - start)))
                if not chunk:
                    raise OSError("Artifact was truncated while streaming a byte range")
                start += len(chunk)
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b"\r\n", "more_body": True})
        await send({"type": "http.response.body", "body": f"--{boundary}--".encode("latin-1"), "more_body": False})

    def _should_use_range(self, http_if_range: str) -> bool:
        # Sandbox syncs can preserve mtimes across replacements, so Last-Modified
        # is not a strong validator. Date-form If-Range must return the full file.
        return http_if_range == self.headers["etag"]


@router.get(
    "/threads/{thread_id}/artifacts/{path:path}",
    summary="Get Artifact File",
    description="Retrieve an artifact file generated by the AI agent. Text and binary files can be viewed inline, while active web content is always downloaded.",
)
@require_permission("threads", "read", owner_check=True)
async def get_artifact(thread_id: ThreadId, path: str, request: Request, download: bool = False) -> Response:
    """Get an artifact file by its path.

    The endpoint automatically detects file types and returns appropriate content types.
    Use the `download` query parameter to force file download for non-active content.

    Args:
        thread_id: The thread ID.
        path: The artifact path with virtual prefix (e.g., mnt/user-data/outputs/file.txt).
        request: FastAPI request object (automatically injected).

    Returns:
        The file content as a FileResponse with appropriate content type:
        - Active content (HTML and XML documents, including XHTML/SVG): Served as download attachment
        - Text files: Plain text with proper MIME type
        - Binary files: Inline display with download option

    Raises:
        HTTPException:
            - 400 if path is invalid or not a file
            - 403 if access denied (path traversal detected)
            - 404 if file not found

    Query Parameters:
        download (bool): If true, forces attachment download for file types that are
            otherwise returned inline or as plain text. Active HTML/XML content
            (including XHTML and SVG) is always downloaded regardless of this flag.

    Example:
        - Get text file inline: `/api/threads/abc123/artifacts/mnt/user-data/outputs/notes.txt`
        - Download file: `/api/threads/abc123/artifacts/mnt/user-data/outputs/data.csv?download=true`
        - Active web content such as `.html`, `.xhtml`, `.svg`, and `.xml` artifacts is always downloaded
    """
    # Trusted internal callers may act on behalf of a thread's owner via the
    # owner-user-id header (honored only after the internal token validates).
    # The header carries the raw platform owner id, while runs store files
    # under the make_safe_user_id bucket (the same normalization the channel
    # file pipeline and the memory router apply), so resolution uses the
    # normalized id. Browser/API callers get None here and fall back to the
    # effective user.
    raw_owner_user_id = get_trusted_internal_owner_user_id(request)
    owner_user_id = make_safe_user_id(raw_owner_user_id) if raw_owner_user_id else None

    # Check if this is a request for a file inside a .skill archive (e.g., xxx.skill/SKILL.md)
    if ".skill/" in path:
        # Split the path at ".skill/" to get the ZIP file path and internal path
        skill_marker = ".skill/"
        marker_pos = path.find(skill_marker)
        skill_file_path = path[: marker_pos + len(".skill")]  # e.g., "mnt/user-data/outputs/my-skill.skill"
        internal_path = path[marker_pos + len(skill_marker) :]  # e.g., "SKILL.md"

        actual_skill_path = await asyncio.to_thread(resolve_thread_virtual_path, thread_id, skill_file_path, user_id=owner_user_id)

        # Offload the stat probes + ZIP open/extract + MIME sniff (blocking filesystem IO).
        content, mime_type = await asyncio.to_thread(_load_skill_archive_member, actual_skill_path, skill_file_path, internal_path)

        # Add cache headers to avoid repeated ZIP extraction (cache for 5 minutes)
        cache_headers = {"Cache-Control": "private, max-age=300"}
        download_name = Path(internal_path).name or actual_skill_path.stem
        if download or _is_active_content_mime_type(mime_type):
            return Response(content=content, media_type=mime_type or "application/octet-stream", headers=_build_attachment_headers(download_name, cache_headers))

        # Archive members are already bounded during extraction. Preserve byte
        # semantics here so the frontend can request only its preview budget,
        # including a final partial UTF-8 sequence.
        request_headers = request.headers if request is not None else {}
        range_header = None if request_headers.get("if-range") else request_headers.get("range")
        ranged_content, status_code, range_headers = _slice_byte_range(content, range_header)
        inline_headers = {
            **cache_headers,
            **range_headers,
            "X-Content-Type-Options": "nosniff",
            # Real SHA-256 so the browser can skip crypto.subtle (unavailable on
            # non-secure contexts) when previewing / editing artifacts (#4864).
            "ETag": f'"{hashlib.sha256(content).hexdigest()}"',
        }

        if mime_type and mime_type.startswith("text/"):
            return Response(content=ranged_content, status_code=status_code, media_type=mime_type, headers=inline_headers)

        # Default to plain text for unknown types that look like text
        try:
            content.decode("utf-8")
            return Response(content=ranged_content, status_code=status_code, media_type="text/plain", headers=inline_headers)
        except UnicodeDecodeError:
            return Response(
                content=ranged_content,
                status_code=status_code,
                media_type=mime_type or "application/octet-stream",
                headers=inline_headers,
            )

    actual_path = await asyncio.to_thread(resolve_thread_virtual_path, thread_id, path, user_id=owner_user_id)

    logger.info(f"Resolving artifact path: thread_id={thread_id}, requested_path={path}, actual_path={actual_path}")

    # Offload path stat + MIME sniff (blocking filesystem IO). Every regular
    # artifact response is streamed by FileResponse; the worker only reports
    # disposition and media type.
    try:
        kind, mime_type = await asyncio.to_thread(_read_artifact_payload, actual_path, path, download)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        blob_response = await _get_viewed_image_blob_response(thread_id, path, request, download=download)
        if blob_response is not None:
            return blob_response
        raise

    if kind == "file":
        # Always force download for active content types to prevent script
        # execution in the application origin when users open generated artifacts.
        headers = {**_build_attachment_headers(actual_path.name)}
        headers["ETag"] = await asyncio.to_thread(_artifact_etag, actual_path)
        return _ArtifactFileResponse(
            path=actual_path,
            filename=actual_path.name,
            media_type=mime_type,
            headers=headers,
        )

    if kind == "inline_file":
        # FileResponse honors byte-Range requests for large text previews and
        headers = {"Content-Disposition": _build_content_disposition("inline", actual_path.name), "X-Content-Type-Options": "nosniff"}
        headers["ETag"] = await asyncio.to_thread(_artifact_etag, actual_path)
        return _ArtifactFileResponse(
            path=actual_path,
            media_type=mime_type,
            headers=headers,
        )

    raise AssertionError(f"Unhandled artifact response kind: {kind!r}")


# Legacy local-file reads allow untracked threads. Shared checkpoint blobs must
# recheck a surviving authorization record, including trusted internal owners.
@require_permission("threads", "read", owner_check=True, require_existing=True)
async def _get_viewed_image_blob_response(
    thread_id: str,
    path: str,
    request: Request,
    *,
    download: bool,
) -> Response | None:
    """Resolve a checkpointed viewed-image blob when this Gateway lacks the file.

    The checkpoint binds the content-addressed reference to the authorized
    thread and virtual path. Metadata and bytes are revalidated before serving;
    an absent or unusable reference leaves the normal artifact 404 in place.
    """
    from deerflow.storage import BlobRef, get_blob_store_if_enabled

    virtual_path = f"/{path.lstrip('/')}"
    try:
        store = await asyncio.to_thread(get_blob_store_if_enabled)
        if store is None:
            return None

        from app.gateway.services import build_thread_checkpoint_state_accessor

        accessor, config = await build_thread_checkpoint_state_accessor(request, thread_id=thread_id)
        snapshot = await accessor.aget(config)
        values = getattr(snapshot, "values", None)
        viewed_images = values.get("viewed_images") if isinstance(values, dict) else None
        metadata = viewed_images.get(virtual_path) if isinstance(viewed_images, dict) else None
        if metadata is None and isinstance(viewed_images, dict):
            metadata = viewed_images.get(path)
        if not isinstance(metadata, dict):
            return None

        expected_size = metadata.get("size")
        expected_sha256 = metadata.get("sha256")
        mime_type = metadata.get("mime_type")
        if (
            isinstance(expected_size, bool)
            or not isinstance(expected_size, int)
            or not 0 <= expected_size <= MAX_VIEWED_IMAGE_BLOB_BYTES
            or not isinstance(expected_sha256, str)
            or not isinstance(mime_type, str)
            or not mime_type.startswith("image/")
        ):
            return None
        # A cold mimetypes database stats/reads system files during its first lookup.
        path_mime_type, _ = await asyncio.to_thread(mimetypes.guess_type, virtual_path)
        if path_mime_type != mime_type:
            return None
        blob_ref_data = metadata.get("blob_ref")
        if not isinstance(blob_ref_data, dict):
            return None
        blob_ref = BlobRef.model_validate(blob_ref_data)
        if blob_ref.kind != "viewed-image" or blob_ref.sha256 != expected_sha256 or blob_ref.size != expected_size or blob_ref.content_type != mime_type:
            return None
        content = await asyncio.to_thread(store.get_bytes, blob_ref)
        if len(content) != expected_size or hashlib.sha256(content).hexdigest() != expected_sha256:
            return None
    except Exception as exc:
        logger.warning("Could not resolve viewed-image blob for thread artifact (%s)", type(exc).__name__)
        return None

    etag = f'"{expected_sha256}"'
    headers = {
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
        "Accept-Ranges": "bytes",
    }
    if download or _is_active_content_mime_type(mime_type):
        headers.update(_build_attachment_headers(Path(virtual_path).name, headers))
    else:
        headers["Content-Disposition"] = _build_content_disposition("inline", Path(virtual_path).name)

    range_header = request.headers.get("range") if request is not None else None
    if_range = request.headers.get("if-range") if request is not None else None
    if if_range and if_range != etag:
        range_header = None
    ranged_content, status_code, range_headers = _slice_byte_range(content, range_header)
    headers.update(range_headers)
    return Response(content=ranged_content, status_code=status_code, media_type=mime_type, headers=headers)


@router.put(
    "/threads/{thread_id}/artifacts/{path:path}",
    response_model=ArtifactUpdateResponse,
    summary="Update Artifact File",
    description="Replace an existing UTF-8 text artifact after verifying that its content has not changed.",
)
@require_permission("threads", "write", owner_check=True, require_existing=True)
async def update_artifact(
    thread_id: ThreadId,
    path: str,
    body: ArtifactUpdateRequest,
    request: Request,
) -> ArtifactUpdateResponse:
    """Update an existing text artifact while the thread has no active run.

    For non-mounted providers, the sandbox copy is written before the host file
    so a local replacement failure can restore the previous remote bytes. The
    complete remote/local mutation is drained across caller cancellation before
    either reservation is released. Under ``authorization.enabled``, a caller
    denied ``sandbox:execute`` skips sandbox sync and updates only the host file.
    """
    virtual_path = _normalize_editable_artifact_path(path)
    raw_owner_user_id = get_trusted_internal_owner_user_id(request)
    effective_user_id = make_safe_user_id(raw_owner_user_id) if raw_owner_user_id else get_effective_user_id()

    sandbox_lease: SandboxRequestLease | None = None
    sandbox = None
    try:
        async with reserve_artifact_write(request, thread_id, user_id=effective_user_id):
            actual_path = await asyncio.to_thread(
                resolve_outputs_confined_path,
                thread_id,
                virtual_path,
                user_id=effective_user_id,
            )
            current, file_stat = await asyncio.to_thread(
                _load_editable_artifact,
                actual_path,
                virtual_path,
                body.expected_sha256,
            )
            updated = _encode_artifact_update(body.content)

            sandbox_provider = get_sandbox_provider()
            if not bool(getattr(sandbox_provider, "uses_thread_data_mounts", False)):
                # Phase 3: enforce sandbox:execute before acquiring — a denied
                # role skips the sandbox sync; the host-side artifact update
                # still completes (the agent cannot consume the sandbox copy
                # anyway when sandbox execution is denied).
                sandbox_lease = await try_acquire_sandbox_for_request(
                    request,
                    sandbox_provider,
                    thread_id,
                    user_id=effective_user_id,
                    app_config=await safe_app_config_async(),
                    owner_prefix="gateway:artifact",
                )
                sandbox = sandbox_lease.sandbox
                if not sandbox_lease.denied and sandbox is None:
                    raise RuntimeError("Failed to acquire sandbox for artifact update")

            # A cancelled request must not release the thread-operation reservation
            # or sandbox request lease while either mutation is still running in a
            # worker thread. Drain the complete remote/local transaction so it
            # reaches a coherent commit or rollback before cancellation propagates.
            await await_drained(
                _commit_artifact_update(
                    sandbox=sandbox,
                    virtual_path=virtual_path,
                    actual_path=actual_path,
                    current=current,
                    updated=updated,
                    file_stat=file_stat,
                )
            )
    except ConflictError:
        raise HTTPException(status_code=409, detail="Thread has a run in flight. Save after the run finishes.") from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to update artifact %s for thread %s", path, thread_id)
        raise HTTPException(status_code=500, detail="Failed to update artifact") from None
    finally:
        if sandbox_lease is not None:
            try:
                await sandbox_lease.release()
            except Exception:
                logger.warning(
                    "Failed to release sandbox request lease after artifact update: %s",
                    sandbox_lease.sandbox_id,
                    exc_info=True,
                )

    content_sha256 = hashlib.sha256(updated).hexdigest()
    return ArtifactUpdateResponse(
        path=virtual_path,
        sha256=content_sha256,
        size=len(updated),
    )
