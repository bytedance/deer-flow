"""Tool for discovering historical uploaded files in the current thread.

Unlike ``<current_uploads>`` which lists only this run's newly uploaded files,
this tool lets the agent discover files uploaded in previous turns on demand.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections import Counter
from pathlib import Path
from stat import S_ISREG
from typing import Annotated, Any

from langchain.tools import tool
from langgraph.config import get_config

from deerflow.agents.middlewares.input_sanitization_middleware import neutralize_untrusted_tags
from deerflow.config.paths import get_paths
from deerflow.runtime.user_context import get_effective_user_id
from deerflow.tools.types import Runtime
from deerflow.uploads.companions import companion_names
from deerflow.uploads.manager import is_upload_staging_file
from deerflow.utils.file_outline import extract_outline_for_file

logger = logging.getLogger(__name__)

_DEFAULT_MAX_RESULTS = 20
_MAX_MAX_RESULTS = 100
_CURSOR_PATTERN = re.compile(r"v1\.([1-9][0-9]{0,19})\.([0-9a-f]{64})", re.ASCII)
_MULTI_PART_EXTENSION_MATCHER = "multi-part-extensions-v1"


def _cursor_error(code: str) -> dict:
    """用固定消息返回续页失败，避免回显游标或主机路径。"""
    return {
        "files": [],
        "error": code,
        "restart_required": True,
        "message": "Upload listing continuation is invalid or has changed. Restart without cursor using the desired filters; discard earlier pages before combining results.",
    }


def _make_cursor(offset: int, revision: str) -> str:
    """把页位置绑定到清单及调用上下文；此校验值不承担授权职责。"""
    digest = hashlib.sha256(f"{offset}:{revision}".encode("ascii")).hexdigest()
    return f"v1.{offset}.{digest}"


def _extension_label(file_path: Path) -> str:
    suffix = file_path.suffix.lower()
    return neutralize_untrusted_tags(suffix) or "(no extension)"


def _format_omitted_summary(omitted: list[str]) -> str:
    counts = Counter(_extension_label(Path(f)) for f in omitted)
    parts = [f"{count} {ext}" for ext, count in sorted(counts.items())]
    return neutralize_untrusted_tags(", ".join(parts))


def _resolve_thread_id(runtime: Runtime) -> str | None:
    """Resolve the current thread id from runtime context or RunnableConfig."""
    thread_id = runtime.context.get("thread_id") if runtime.context else None
    if thread_id:
        return thread_id

    runtime_config = getattr(runtime, "config", None) or {}
    thread_id = runtime_config.get("configurable", {}).get("thread_id")
    if thread_id:
        return thread_id

    try:
        return get_config().get("configurable", {}).get("thread_id")
    except RuntimeError:
        return None


def _resolve_user_id(runtime: Runtime) -> str:
    """Resolve the current user id."""
    from deerflow.runtime.user_context import resolve_runtime_user_id

    return resolve_runtime_user_id(runtime) or get_effective_user_id()


def _normalize_query(query: str | None) -> str | None:
    """Return a stripped query, or None when filtering should be skipped."""
    if not isinstance(query, str):
        return None
    stripped = query.strip()
    return stripped or None


def _normalize_extensions(extensions: list[str] | None) -> frozenset[str] | None:
    """Normalize extension tokens to lowercase dotted suffixes.

    Non-strings, blanks, and a non-list input are dropped. A leading ``*`` is
    stripped so model-supplied glob tokens like ``*.pdf`` still match the
    file name's suffix. An empty result means "no extension filter", matching
    the unfiltered historical behavior.
    """
    if not isinstance(extensions, list):
        return None
    normalized: set[str] = set()
    for item in extensions:
        if not isinstance(item, str):
            continue
        token = item.strip().lower().lstrip("*")
        if not token:
            continue
        if not token.startswith("."):
            token = f".{token}"
        normalized.add(token)
    return frozenset(normalized) or None


def _is_multi_part(extension: str) -> bool:
    return extension.count(".") > 1


def _has_extension(filename: str, suffix: str, extensions: frozenset[str]) -> bool:
    """Whether a file with this name and ``Path.suffix`` has one of the dotted *extensions*.

    A single-part token such as ``.pdf`` is compared with ``Path.suffix``
    exactly as before. A multi-part token such as ``.tar.gz`` is compared with
    the end of the name instead, because ``Path.suffix`` of ``backup.tar.gz``
    is only ``.gz``; both sides are case-folded, and the name must be longer
    than the token, so a dotfile is never its own extension.
    """
    if suffix.lower() in extensions:
        return True
    folded = filename.casefold()
    for extension in extensions:
        if not _is_multi_part(extension):
            continue
        token = extension.casefold()
        if len(folded) > len(token) and folded.endswith(token):
            return True
    return False


def _matcher_revision(extension_filter: frozenset[str] | None) -> list[str]:
    """Matcher version to bind into the cursor revision.

    Multi-part tokens matched nothing before they were compared with the end
    of the name, so a cursor issued for them by the earlier matcher must not
    resume over the new match set. Single-part and unfiltered listings match
    exactly as before and keep their cursors.
    """
    if extension_filter is not None and any(_is_multi_part(extension) for extension in extension_filter):
        return [_MULTI_PART_EXTENSION_MATCHER]
    return []


def _matches_filters(
    filename: str,
    suffix: str,
    query: str | None,
    extensions: frozenset[str] | None,
) -> bool:
    if extensions is not None and not _has_extension(filename, suffix, extensions):
        return False
    if query is not None and query.casefold() not in filename.casefold():
        return False
    return True


def _list_uploaded_files_impl(
    include_outline: bool | list[str] = False,
    max_results: int = _DEFAULT_MAX_RESULTS,
    runtime: Runtime | None = None,
    *,
    query: str | None = None,
    extensions: list[str] | None = None,
    cursor: str | None = None,
    _paths: Any | None = None,
) -> dict:
    """Core implementation — testable without the @tool wrapper."""
    offset = 0
    if cursor is not None:
        if not isinstance(cursor, str) or len(cursor) > 88 or (match := _CURSOR_PATTERN.fullmatch(cursor)) is None:
            return _cursor_error("invalid_cursor")
        offset = int(match[1])

    if runtime is None:
        return {"files": [], "message": "No runtime context available."}

    thread_id = _resolve_thread_id(runtime)
    if thread_id is None:
        return {"files": [], "message": "Thread not found."}

    user_id = _resolve_user_id(runtime)
    paths = _paths or get_paths()
    uploads_dir = paths.sandbox_uploads_dir(thread_id, user_id=user_id)

    if not uploads_dir.exists():
        if cursor is not None:
            return _cursor_error("stale_cursor")
        return {"files": [], "message": "No uploads directory for this thread."}

    # Resolve the set of filenames uploaded in the current run so we can exclude them.
    current_run_filenames: set[str] = set()
    try:
        state = runtime.state
        uploaded = state.get("uploaded_files") if isinstance(state, dict) else getattr(state, "uploaded_files", None)
        if isinstance(uploaded, list):
            for entry in uploaded:
                filename = entry.get("filename") if isinstance(entry, dict) else None
                if isinstance(filename, str) and filename:
                    current_run_filenames.add(filename)
    except Exception:
        if cursor is not None:
            return _cursor_error("stale_cursor")
        logger.warning(
            "Failed to read uploaded_files from runtime.state; current-run files may appear in list_uploaded_files results",
            exc_info=True,
        )

    # Normalize max_results
    max_results = max(1, min(max_results, _MAX_MAX_RESULTS))

    # Normalize include_outline
    if isinstance(include_outline, bool):
        outline_for_all: bool = include_outline
        outline_filenames: set[str] = set()
    else:
        outline_for_all = False
        outline_filenames = set(include_outline)

    # Collect historical files (sorted by mtime descending).
    # Hide only Markdown with an explicit server-owned conversion record.
    candidates: list[tuple[int, Path, int]] = []
    listing_metadata: list[tuple[str, int, int, int]] = []
    try:
        # Collect file entries once, then exclude only registered companions.
        with os.scandir(uploads_dir) as scan:
            entries = [e for e in scan if e.is_file(follow_symlinks=False) and not is_upload_staging_file(e.name)]
        derived_names = companion_names(uploads_dir)

        for entry in entries:
            stat = entry.stat(follow_symlinks=False)
            if not S_ISREG(stat.st_mode):
                continue
            listing_metadata.append((entry.name, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size))
            if entry.name in current_run_filenames:
                continue
            if entry.name in derived_names:
                continue
            candidates.append((stat.st_mtime_ns, Path(entry.path), stat.st_size))
    except OSError:
        if cursor is not None:
            return _cursor_error("stale_cursor")
        return {"files": [], "message": "Failed to read uploads directory."}

    query_filter = _normalize_query(query)
    extension_filter = _normalize_extensions(extensions)
    # 绑定原始文件名和元数据，不把标识或路径编码到模型可见的游标中。
    revision = hashlib.sha256(
        json.dumps(
            [
                str(uploads_dir),
                user_id,
                thread_id,
                query_filter.casefold() if query_filter else None,
                sorted(extension_filter or ()),
                sorted(current_run_filenames),
                sorted(derived_names),
                sorted(listing_metadata),
                *_matcher_revision(extension_filter),
            ],
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("ascii")
    ).hexdigest()
    if cursor is not None and cursor != _make_cursor(offset, revision):
        return _cursor_error("stale_cursor")

    if not candidates:
        if cursor is not None:
            return _cursor_error("stale_cursor")
        return {"files": [], "message": "No historical uploaded files in this thread."}

    if query_filter is not None or extension_filter is not None:
        candidates = [item for item in candidates if _matches_filters(item[1].name, item[1].suffix, query_filter, extension_filter)]
        if not candidates:
            if cursor is not None:
                return _cursor_error("stale_cursor")
            return {
                "files": [],
                "total_count": 0,
                "message": "No uploaded files matched the given filters.",
            }

    # 同一时间戳按原始文件名排序，避免依赖 scandir 的不稳定顺序。
    candidates.sort(key=lambda item: (-item[0], item[1].name))

    total_count = len(candidates)
    if cursor is not None and offset >= total_count:
        return _cursor_error("stale_cursor")
    page_end = offset + max_results
    truncated = total_count > page_end
    visible = candidates[offset:page_end]
    omitted_paths = [p.name for _, p, _ in candidates[page_end:]]

    files: list[dict] = []
    for _, file_path, st_size in visible:
        filename = file_path.name
        file_info: dict = {
            "filename": neutralize_untrusted_tags(filename),
            "size": st_size,
            "path": neutralize_untrusted_tags(f"/mnt/user-data/uploads/{filename}"),
            "extension": neutralize_untrusted_tags(file_path.suffix),
        }

        should_include_outline = outline_for_all or filename in outline_filenames
        if should_include_outline:
            outline, preview = extract_outline_for_file(file_path)
            if outline:
                file_info["outline"] = [{**entry, "title": neutralize_untrusted_tags(entry["title"])} if "title" in entry else entry for entry in outline]
            if preview:
                file_info["outline_preview"] = [neutralize_untrusted_tags(p) for p in preview]

        files.append(file_info)

    result: dict = {
        "files": files,
        "total_count": total_count,
    }

    if truncated:
        result["truncated"] = True
        result["omitted_summary"] = _format_omitted_summary(omitted_paths)
        result["next_cursor"] = _make_cursor(page_end, revision)

    if files:
        result["message"] = f"Found {total_count} historical file(s)."
    else:
        result["message"] = "No historical uploaded files in this thread."

    return result


@tool
def list_uploaded_files(
    runtime: Runtime,
    include_outline: Annotated[
        bool | list[str],
        "Control which files get their document outline (headings/preview) returned. "
        "False (default): no outline for any file — just filename, size, and path. "
        "True: include outline/preview for every .md-convertible file. "
        'list of filenames: include outline/preview only for those specific files (e.g. ["report.md", "data.csv"]).',
    ] = False,
    max_results: Annotated[
        int,
        "Maximum number of files to return (default 20, max 100).",
    ] = _DEFAULT_MAX_RESULTS,
    query: Annotated[
        str | None,
        "Optional case-insensitive substring to match against the filename only (not the virtual path). Omit or leave blank to skip name filtering.",
    ] = None,
    extensions: Annotated[
        list[str] | None,
        'Optional file extensions to keep, e.g. ["pdf", ".PNG"]. With or without a leading dot; matching is case-insensitive. Combined with query using AND. Omit to skip type filtering.',
    ] = None,
    cursor: Annotated[
        str | None,
        "The next_cursor returned by the previous page; keep the same query/extensions when continuing. Omit for the first page. On restart_required, discard previously collected pages and restart from the first page.",
    ] = None,
) -> dict:
    """Discover historical uploaded files available in this thread.

    Returns files that were uploaded in PREVIOUS turns — files uploaded in the
    current run are excluded (they are already listed in <current_uploads>).

    Use this tool when:
    - The user refers to previously uploaded files without naming them (e.g. "analyze those PDFs I uploaded before")
    - You need to check what files are available in this thread
    - You are starting work on a thread and want an overview of available data

    Skip this tool when:
    - The user names a specific file — use read_file or grep directly with the path
    - The file was uploaded in the current run — it's already in <current_uploads>

    Optional filters (`query`, `extensions`) run before the max_results cap, so
    older matching files are not displaced by newer unrelated uploads.

    Continue with next_cursor when present; the last page has no next_cursor.
    Changes to directory metadata, user, thread, filters, or current-run upload
    exclusions invalidate the cursor. Each page contains at most 100 files;
    this enumerates a listing, not a snapshot of file contents.
    """
    return _list_uploaded_files_impl(
        include_outline=include_outline,
        max_results=max_results,
        runtime=runtime,
        query=query,
        extensions=extensions,
        cursor=cursor,
    )
